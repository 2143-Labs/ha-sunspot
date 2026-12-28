"""Version-2 trace frames, hop records and uncompressed log chunks (contracts/trace/trace.md)."""

from __future__ import annotations

import hashlib
import ipaddress
import struct
from collections.abc import Iterable
from typing import Any

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESCCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

TRACE_INFO = b"sunspot trace 1"
FRAME_HOP = 0x20
FRAME_CHUNK = 0x21
FRAME_ACK = 0x22
DIR_FROM_NODE = 0x83
DIR_FROM_SERVER = 0x84

MAX_HOP_BODY = 221
MAX_HOP_ITEMS = 200
MAX_HOP_FRAME = 250
MAX_CHUNK_BODY = 991
MAX_CHUNK_FRAME = 1020
MAX_UNPACKED = 8192
TRACE_ACK_LEN = 30
MAX_BATCH_CHUNKS = 16
MAX_BATCH_BODY = 16640

COMP_NONE = 0

KIND_SENT = 1
KIND_RECEIVED = 2
KIND_ATTEMPT_BEGAN = 3
KIND_ATTEMPT_ENDED = 4
KIND_LINK_CHANGED = 5
KIND_DROPPED = 6
KIND_CONTEXT = 7
KIND_GAP = 8

LINK_UNKNOWN = 0
LINK_ZIGBEE = 1
LINK_BLUETOOTH = 2
LINK_HOME_NETWORK = 3
LINK_INTERNET = 4
LINK_LTE = 5
LINK_SATELLITE = 6
LINK_LORA = 7
LINK_MESHTASTIC = 8
LINK_MESHCORE = 9
LINK_WIFI = 10

STOP_BASE = 1
STOP_HOME_ASSISTANT = 2

RESULT_NONE = 0
RESULT_ACKNOWLEDGED = 1
RESULT_SENT_NO_ACK = 2
RESULT_NO_ACK = 3
RESULT_NO_ANSWER = 4
RESULT_REFUSED = 5
RESULT_NO_NETWORK = 6
RESULT_NOT_REGISTERED = 7
RESULT_QUEUE_FULL = 8
RESULT_EXPIRED = 9
RESULT_REPLACED = 10
RESULT_TOO_LONG = 11
RESULT_NOT_ALLOWED = 12
RESULT_NAME_NOT_FOUND = 13
RESULT_RADIO_ERROR = 14
RESULT_GONE = 15
RESULT_JOINED = 16
RESULT_STABLE = 17
RESULT_SHAKY = 18
RESULT_CUT_OFF = 19

ROUTINE_RESULTS = frozenset(
    {
        RESULT_NONE,
        RESULT_ACKNOWLEDGED,
        RESULT_SENT_NO_ACK,
        RESULT_JOINED,
        RESULT_STABLE,
    }
)

TEXT_LIMITS: dict[int, tuple[str, int]] = {
    14: ("wifi_name", 32),
    15: ("own_name", 32),
    16: ("software", 24),
    17: ("instance_id", 32),
    19: ("radio_type", 16),
    22: ("protocol", 16),
}

# Writer priority order from contracts/trace/trace.md, section 4.
ITEM_PRIORITY = (
    1,
    2,
    3,
    4,
    5,
    6,
    7,
    8,
    9,
    11,
    17,
    18,
    10,
    22,
    12,
    13,
    14,
    15,
    16,
    19,
    21,
)


def is_important(kind: int, result: int) -> bool:
    """Whether a record belongs in the important ring (contracts/trace/trace.md, section 6.4)."""
    return kind in (KIND_LINK_CHANGED, KIND_DROPPED, KIND_GAP) or result not in ROUTINE_RESULTS


def _clamp_i8(value: int) -> int:
    return max(-128, min(127, int(value)))


def trace_key(key: bytes) -> bytes:
    """Derive the 16-octet trace key from a carrier or device key."""
    if len(key) != 16:
        raise ValueError("key must be 16 octets")
    return HKDF(
        algorithm=hashes.SHA256(),
        length=16,
        salt=None,
        info=TRACE_INFO,
    ).derive(key)


def message_hash(frame: bytes) -> bytes:
    """First 8 octets of SHA-256 of a sealed message frame."""
    return hashlib.sha256(frame).digest()[:8]


def message_header(frame: bytes) -> tuple[int, bytes, int] | None:
    """Parse a version-1 message header into (type, device, counter), or None."""
    if len(frame) < 30 or (frame[0] >> 4) != 1:
        return None
    msg_type = frame[0] & 0x0F
    device = bytes(frame[1:9])
    (counter,) = struct.unpack("<I", frame[9:13])
    return msg_type, device, counter


def _seal_frame(key: bytes, first: int, device: bytes, counter: int, direction: int, body: bytes) -> bytes:
    if len(device) != 8:
        raise ValueError("device identity must be 8 octets")
    if not (0 <= counter <= 0xFFFFFFFF):
        raise ValueError("counter out of u32 range")
    header = bytes([first]) + device + struct.pack("<I", counter)
    nonce = device + struct.pack("<I", counter) + bytes([direction])
    sealed = AESCCM(key, tag_length=16).encrypt(nonce, body, header)
    return header + sealed


def _open_frame(
    key: bytes,
    expected_first: int,
    direction: int,
    min_len: int,
    max_len: int,
    frame: bytes,
) -> tuple[bytes, int, bytes]:
    if not frame:
        raise ValueError("empty frame")
    if frame[0] != expected_first:
        raise ValueError(f"unexpected first octet 0x{frame[0]:02x}")
    if len(frame) < min_len or len(frame) > max_len:
        raise ValueError(f"bad frame length {len(frame)}")
    header = frame[:13]
    device = header[1:9]
    (counter,) = struct.unpack("<I", header[9:13])
    nonce = device + header[9:13] + bytes([direction])
    body = AESCCM(key, tag_length=16).decrypt(nonce, frame[13:], header)
    return device, counter, body


def seal_hop(key: bytes, device: bytes, counter: int, body: bytes) -> bytes:
    """Seal a 0x20 hop record frame."""
    if not (1 <= len(body) <= MAX_HOP_BODY):
        raise ValueError("bad hop body length")
    return _seal_frame(key, FRAME_HOP, device, counter, DIR_FROM_NODE, body)


def open_hop(key: bytes, frame: bytes) -> tuple[bytes, int, bytes]:
    """Open a 0x20 hop record frame."""
    return _open_frame(key, FRAME_HOP, DIR_FROM_NODE, 30, MAX_HOP_FRAME, frame)


def seal_chunk(key: bytes, device: bytes, counter: int, body: bytes) -> bytes:
    """Seal a 0x21 log chunk frame."""
    if not (1 <= len(body) <= MAX_CHUNK_BODY):
        raise ValueError("bad chunk body length")
    return _seal_frame(key, FRAME_CHUNK, device, counter, DIR_FROM_NODE, body)


def open_chunk(key: bytes, frame: bytes) -> tuple[bytes, int, bytes]:
    """Open a 0x21 log chunk frame."""
    return _open_frame(key, FRAME_CHUNK, DIR_FROM_NODE, 30, MAX_CHUNK_FRAME, frame)


def seal_trace_ack(key: bytes, device: bytes, counter: int) -> bytes:
    """Seal a 30-octet 0x22 trace acknowledgement."""
    return _seal_frame(key, FRAME_ACK, device, counter, DIR_FROM_SERVER, b"\x00")


def open_trace_ack(key: bytes, frame: bytes) -> tuple[bytes, int]:
    """Open and verify a 30-octet 0x22 trace acknowledgement."""
    device, counter, body = _open_frame(key, FRAME_ACK, DIR_FROM_SERVER, TRACE_ACK_LEN, TRACE_ACK_LEN, frame)
    if body != b"\x00":
        raise ValueError("ack body must be 0x00")
    return device, counter


def encode_varint(value: int) -> bytes:
    """Encode an unsigned integer in shortest LEB128 form (at most u32::MAX)."""
    if value < 0 or value > 0xFFFFFFFF:
        raise ValueError(f"varint out of u32 range: {value}")
    out = bytearray()
    while True:
        low = value & 0x7F
        value >>= 7
        if value == 0:
            out.append(low)
            return bytes(out)
        out.append(low | 0x80)


class _Reader:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.pos = 0

    def remaining(self) -> int:
        return len(self.data) - self.pos

    def take(self, n: int) -> bytes:
        if self.pos + n > len(self.data):
            raise ValueError("unexpected end of input")
        out = self.data[self.pos : self.pos + n]
        self.pos += n
        return out

    def u8(self) -> int:
        return self.take(1)[0]

    def i8(self) -> int:
        return struct.unpack("<b", self.take(1))[0]

    def u16(self) -> int:
        return struct.unpack("<H", self.take(2))[0]

    def u32(self) -> int:
        return struct.unpack("<I", self.take(4))[0]

    def u64(self) -> int:
        return struct.unpack("<Q", self.take(8))[0]

    def varint(self) -> int:
        value = 0
        for index in range(5):
            octet = self.u8()
            shift = index * 7
            if index == 4:
                if octet == 0 or octet > 0x0F:
                    raise ValueError("invalid 5th varint octet")
                return value | (octet << shift)
            if (octet & 0x80) == 0:
                if index > 0 and octet == 0:
                    raise ValueError("non-canonical varint")
                return value | (octet << shift)
            value |= (octet & 0x7F) << shift
        raise ValueError("varint too long")


def _encode_socket(sock: dict[str, Any]) -> bytes | None:
    try:
        raw_ip = str(sock["ip"]).split("%", 1)[0]
        ip = ipaddress.ip_address(raw_ip)
        port = int(sock["port"])
    except (KeyError, TypeError, ValueError):
        return None
    if not (0 <= port <= 0xFFFF):
        return None
    port_bytes = struct.pack("<H", port)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if isinstance(ip, ipaddress.IPv4Address):
        return b"\x04" + ip.packed + port_bytes
    return b"\x06" + ip.packed + port_bytes


def _decode_socket(val: bytes) -> dict[str, Any]:
    if not val:
        raise ValueError("empty socket")
    family = val[0]
    if family == 4:
        if len(val) != 7:
            raise ValueError("bad ipv4 socket len")
        ip = ipaddress.IPv4Address(val[1:5])
        (port,) = struct.unpack("<H", val[5:7])
        return {"ip": str(ip), "port": port}
    if family == 6:
        if len(val) != 19:
            raise ValueError("bad ipv6 socket len")
        ip6 = ipaddress.IPv6Address(val[1:17])
        ip: ipaddress.IPv4Address | ipaddress.IPv6Address = ip6.ipv4_mapped if ip6.ipv4_mapped is not None else ip6
        (port,) = struct.unpack("<H", val[17:19])
        return {"ip": str(ip), "port": port}
    raise ValueError(f"bad socket family {family}")


def encode_items(items: dict[str, Any], max_len: int) -> bytes:
    """Encode TLV items in priority order, omitting items that do not fit."""
    out = bytearray()

    def push(tag: int, val: bytes) -> None:
        if len(val) <= 255 and len(out) + 2 + len(val) <= max_len:
            out.append(tag)
            out.append(len(val))
            out.extend(val)

    for tag in ITEM_PRIORITY:
        if tag == 1 and "stop_kind" in items:
            push(1, bytes([int(items["stop_kind"]) & 0xFF]))
        elif tag == 2 and "link" in items:
            push(2, bytes([int(items["link"]) & 0xFF]))
        elif tag == 3 and "signal" in items:
            push(3, struct.pack("<b", _clamp_i8(items["signal"])))
        elif tag == 4 and "quality" in items:
            quality = int(items["quality"])
            if 0 <= quality <= 254:
                push(4, bytes([quality]))
        elif tag == 5 and "held_ms" in items:
            held = max(0, min(0xFFFFFFFF, int(items["held_ms"])))
            push(5, struct.pack("<I", held))
        elif tag == 6 and "zigbee" in items:
            z = items["zigbee"]
            ext = bytes.fromhex(z["extended_pan_id"])
            if len(ext) == 8:
                val = struct.pack("<H", int(z["pan_id"]) & 0xFFFF) + ext + bytes([int(z["channel"]) & 0xFF])
                push(6, val)
        elif tag == 7 and "parent" in items:
            push(7, struct.pack("<H", int(items["parent"]) & 0xFFFF))
        elif tag == 8 and "own_socket" in items:
            encoded = _encode_socket(items["own_socket"])
            if encoded is not None:
                push(8, encoded)
        elif tag == 9 and "remote_socket" in items:
            encoded = _encode_socket(items["remote_socket"])
            if encoded is not None:
                push(9, encoded)
        elif tag == 10 and "target" in items:
            target = items["target"]
            host = str(target["host"]).encode("utf-8")
            port = int(target["port"])
            if 1 <= len(host) <= 64 and 0 <= port <= 0xFFFF:
                push(10, struct.pack("<H", port) + host)
        elif tag == 11 and "prev_rtt" in items:
            prev = items["prev_rtt"]
            ms = max(0, min(0xFFFF, int(prev["ms"])))
            push(11, struct.pack("<HB", ms, int(prev["result"]) & 0xFF))
        elif tag == 12 and "waiting" in items:
            push(12, bytes([max(0, min(255, int(items["waiting"])))]))
        elif tag == 13 and "wifi_signal" in items:
            push(13, struct.pack("<b", _clamp_i8(items["wifi_signal"])))
        elif tag == 18 and "coordinator" in items:
            coord = bytes.fromhex(items["coordinator"])
            if len(coord) == 8:
                push(18, coord)
        elif tag == 21 and "lora" in items:
            lora = items["lora"]
            push(
                21,
                struct.pack(
                    "<BIIB",
                    int(lora["firmware"]) & 0xFF,
                    int(lora["frequency_hz"]) & 0xFFFFFFFF,
                    int(lora["bandwidth_hz"]) & 0xFFFFFFFF,
                    int(lora["spreading_factor"]) & 0xFF,
                ),
            )
        elif tag in TEXT_LIMITS:
            field, limit = TEXT_LIMITS[tag]
            if items.get(field):
                raw = str(items[field]).encode("utf-8")
                if 1 <= len(raw) <= limit:
                    push(tag, raw)

    return bytes(out)


def decode_items(data: bytes) -> dict[str, Any]:
    """Decode TLV items, refusing duplicate tags, tag 20, bad text or bad lengths."""
    cur = _Reader(data)
    seen: set[int] = set()
    items: dict[str, Any] = {}
    while cur.remaining() > 0:
        tag = cur.u8()
        length = cur.u8()
        val = cur.take(length)
        if tag in seen:
            raise ValueError(f"duplicate tag {tag}")
        seen.add(tag)

        if tag == 1:
            if length != 1:
                raise ValueError("bad tag 1 len")
            items["stop_kind"] = val[0]
        elif tag == 2:
            if length != 1:
                raise ValueError("bad tag 2 len")
            items["link"] = val[0]
        elif tag == 3:
            if length != 1:
                raise ValueError("bad tag 3 len")
            items["signal"] = struct.unpack("<b", val)[0]
        elif tag == 4:
            if length != 1:
                raise ValueError("bad tag 4 len")
            items["quality"] = val[0]
        elif tag == 5:
            if length != 4:
                raise ValueError("bad tag 5 len")
            (items["held_ms"],) = struct.unpack("<I", val)
        elif tag == 6:
            if length != 11:
                raise ValueError("bad tag 6 len")
            (pan_id,) = struct.unpack("<H", val[0:2])
            items["zigbee"] = {
                "pan_id": pan_id,
                "extended_pan_id": val[2:10].hex(),
                "channel": val[10],
            }
        elif tag == 7:
            if length != 2:
                raise ValueError("bad tag 7 len")
            (items["parent"],) = struct.unpack("<H", val)
        elif tag == 8:
            items["own_socket"] = _decode_socket(val)
        elif tag == 9:
            items["remote_socket"] = _decode_socket(val)
        elif tag == 10:
            if not (3 <= length <= 66):
                raise ValueError("bad tag 10 len")
            (port,) = struct.unpack("<H", val[0:2])
            items["target"] = {"port": port, "host": val[2:].decode("utf-8")}
        elif tag == 11:
            if length != 3:
                raise ValueError("bad tag 11 len")
            ms, res = struct.unpack("<HB", val)
            items["prev_rtt"] = {"ms": ms, "result": res}
        elif tag == 12:
            if length != 1:
                raise ValueError("bad tag 12 len")
            items["waiting"] = val[0]
        elif tag == 13:
            if length != 1:
                raise ValueError("bad tag 13 len")
            items["wifi_signal"] = struct.unpack("<b", val)[0]
        elif tag == 18:
            if length != 8:
                raise ValueError("bad tag 18 len")
            items["coordinator"] = val.hex()
        elif tag == 20:
            raise ValueError("reserved tag 20 refused")
        elif tag == 21:
            if length != 10:
                raise ValueError("bad tag 21 len")
            fw, freq, bw, sf = struct.unpack("<BIIB", val)
            items["lora"] = {
                "firmware": fw,
                "frequency_hz": freq,
                "bandwidth_hz": bw,
                "spreading_factor": sf,
            }
        elif tag in TEXT_LIMITS:
            field, limit = TEXT_LIMITS[tag]
            if not (1 <= length <= limit):
                raise ValueError(f"bad tag {tag} len")
            items[field] = val.decode("utf-8")
    return items


def encode_hop(hop: dict[str, Any]) -> bytes:
    """Encode a hop record body (at most 221 octets)."""
    items_bytes = encode_items(hop.get("items", {}), MAX_HOP_ITEMS)
    return (
        bytes([1])
        + bytes.fromhex(hop["device"])
        + struct.pack("<I", hop["counter"])
        + bytes.fromhex(hop["message_hash"])
        + items_bytes
    )


def decode_hop(body: bytes) -> dict[str, Any]:
    """Decode a hop record body."""
    if not (21 <= len(body) <= MAX_HOP_BODY):
        raise ValueError("bad hop body length")
    if body[0] != 1:
        raise ValueError(f"unsupported hop format {body[0]}")
    (counter,) = struct.unpack("<I", body[9:13])
    return {
        "device": body[1:9].hex(),
        "counter": counter,
        "message_hash": body[13:21].hex(),
        "items": decode_items(body[21:]),
    }


def encode_record(rec: dict[str, Any]) -> bytes:
    """Encode one record (kinds 1 to 8)."""
    kind = rec["kind"]
    out = bytearray()
    if 1 <= kind <= 6:
        out.append(kind)
        out.append(rec["link"])
        out.append(rec["result"])
        out.extend(encode_varint(rec["since_ms"]))

        mask = 0
        fields = bytearray()
        if "context" in rec:
            mask |= 1 << 0
            fields.append(rec["context"])
        if "message" in rec:
            mask |= 1 << 1
            fields.append(rec["message"]["type"])
            fields.extend(struct.pack("<I", rec["message"]["counter"]))
        if "size" in rec:
            mask |= 1 << 2
            fields.extend(encode_varint(rec["size"]))
        if "signal" in rec:
            mask |= 1 << 3
            fields.extend(struct.pack("<b", _clamp_i8(rec["signal"])))
        if "quality" in rec:
            mask |= 1 << 4
            fields.append(rec["quality"])
        if "snr" in rec:
            mask |= 1 << 5
            fields.extend(struct.pack("<b", _clamp_i8(rec["snr"])))
        if "sequence" in rec:
            mask |= 1 << 6
            fields.append(rec["sequence"])
        if "tries" in rec:
            mask |= 1 << 7
            fields.append(rec["tries"])
        if "round_trip_ms" in rec:
            mask |= 1 << 8
            fields.extend(encode_varint(rec["round_trip_ms"]))
        if "status" in rec:
            mask |= 1 << 9
            fields.extend(struct.pack("<H", rec["status"]))
        if "run" in rec:
            mask |= 1 << 10
            run = rec["run"]
            fields.extend(encode_varint(run["count"]))
            fields.extend(encode_varint(run["since_last_ms"]))
            fields.extend(encode_varint(run["span_ms"]))
            if "signal" in rec:
                fields.extend(struct.pack("<bb", _clamp_i8(run["lowest_signal"]), _clamp_i8(run["highest_signal"])))
            else:
                fields.extend(b"\x00\x00")
        if "peer" in rec:
            mask |= 1 << 11
            fields.extend(struct.pack("<H", rec["peer"]))
        if "device" in rec:
            mask |= 1 << 12
            fields.extend(bytes.fromhex(rec["device"]))

        out.extend(struct.pack("<H", mask))
        out.extend(fields)
    elif kind == KIND_CONTEXT:
        item_bytes = encode_items(rec["items"], 255)
        out.extend([KIND_CONTEXT, 0, 0, 0, rec["id"], len(item_bytes)])
        out.extend(item_bytes)
    elif kind == KIND_GAP:
        out.extend([KIND_GAP, 0, 0])
        out.extend(encode_varint(rec["since_ms"]))
        out.extend(encode_varint(rec["lost"]))
        for side in ("from", "to"):
            mark = rec[side]
            out.extend(struct.pack("<HQI", mark["boot"], mark["uptime_ms"], mark["unix_time"]))
    else:
        raise ValueError(f"unsupported kind {kind}")
    return bytes(out)


def decode_record(cur: _Reader, contexts: set[int]) -> dict[str, Any]:
    """Decode one record from a chunk."""
    kind = cur.u8()
    link = cur.u8()
    result = cur.u8()
    since_ms = cur.varint()

    if 1 <= kind <= 6:
        mask = cur.u16()
        if mask & ~0x1FFF:
            raise ValueError(f"unknown mask bits 0x{mask:04x}")
        rec: dict[str, Any] = {
            "kind": kind,
            "link": link,
            "result": result,
            "since_ms": since_ms,
        }
        if mask & (1 << 0):
            cid = cur.u8()
            if cid not in contexts:
                raise ValueError(f"undefined context {cid}")
            rec["context"] = cid
        if mask & (1 << 1):
            mtype = cur.u8()
            mctr = cur.u32()
            rec["message"] = {"type": mtype, "counter": mctr}
        if mask & (1 << 2):
            rec["size"] = cur.varint()
        if mask & (1 << 3):
            rec["signal"] = cur.i8()
        if mask & (1 << 4):
            rec["quality"] = cur.u8()
        if mask & (1 << 5):
            rec["snr"] = cur.i8()
        if mask & (1 << 6):
            rec["sequence"] = cur.u8()
        if mask & (1 << 7):
            rec["tries"] = cur.u8()
        if mask & (1 << 8):
            rec["round_trip_ms"] = cur.varint()
        if mask & (1 << 9):
            rec["status"] = cur.u16()
        if mask & (1 << 10):
            if kind not in (KIND_SENT, KIND_RECEIVED):
                raise ValueError("run only allowed on kind 1 or 2")
            count = cur.varint()
            if count == 0:
                raise ValueError("run count must be > 0")
            since_last_ms = cur.varint()
            span_ms = cur.varint()
            lo = cur.i8()
            hi = cur.i8()
            run_obj: dict[str, Any] = {
                "count": count,
                "since_last_ms": since_last_ms,
                "span_ms": span_ms,
            }
            if "signal" in rec:
                run_obj["lowest_signal"] = lo
                run_obj["highest_signal"] = hi
            rec["run"] = run_obj
        if mask & (1 << 11):
            rec["peer"] = cur.u16()
        if mask & (1 << 12):
            rec["device"] = cur.take(8).hex()
        return rec

    if kind == KIND_CONTEXT:
        if link != 0 or result != 0 or since_ms != 0:
            raise ValueError("context record must have link=0, result=0, since_ms=0")
        cid = cur.u8()
        if cid in contexts:
            raise ValueError(f"duplicate context id {cid}")
        contexts.add(cid)
        length = cur.u8()
        items = decode_items(cur.take(length))
        return {"kind": KIND_CONTEXT, "id": cid, "items": items}

    if kind == KIND_GAP:
        if link != 0 or result != 0:
            raise ValueError("gap record must have link=0, result=0")
        lost = cur.varint()
        from_mark = {"boot": cur.u16(), "uptime_ms": cur.u64(), "unix_time": cur.u32()}
        to_mark = {"boot": cur.u16(), "uptime_ms": cur.u64(), "unix_time": cur.u32()}
        return {
            "kind": KIND_GAP,
            "since_ms": since_ms,
            "lost": lost,
            "from": from_mark,
            "to": to_mark,
        }

    raise ValueError(f"unsupported record kind {kind}")


def pack_uncompressed(head: dict[str, Any], records: list[dict[str, Any]]) -> bytes:
    """Pack records into a compression-0 chunk body (at most 991 octets)."""
    unpacked = bytearray(
        struct.pack(
            "<BBHQIH",
            1,
            head["ring"],
            head["boot"],
            head["uptime_ms"],
            head["unix_time"],
            len(records),
        )
    )
    for rec in records:
        unpacked.extend(encode_record(rec))
    if len(unpacked) > MAX_CHUNK_BODY - 1:
        raise ValueError("uncompressed chunk too large")
    return bytes([COMP_NONE]) + bytes(unpacked)


def unpack_chunk(body: bytes) -> dict[str, Any]:
    """Unpack a compression-0 chunk body."""
    if not (1 <= len(body) <= MAX_CHUNK_BODY):
        raise ValueError("bad chunk body length")
    if body[0] != COMP_NONE:
        raise ValueError(f"unsupported compression {body[0]}")
    unpacked = body[1:]
    if not (18 <= len(unpacked) <= MAX_UNPACKED):
        raise ValueError(f"bad unpacked length {len(unpacked)}")
    cur = _Reader(unpacked)
    fmt = cur.u8()
    if fmt != 1:
        raise ValueError(f"unsupported chunk format {fmt}")
    ring = cur.u8()
    if ring > 1:
        raise ValueError(f"invalid ring {ring}")
    boot = cur.u16()
    uptime_ms = cur.u64()
    unix_time = cur.u32()
    count = cur.u16()
    contexts: set[int] = set()
    records = [decode_record(cur, contexts) for _ in range(count)]
    if cur.remaining() != 0:
        raise ValueError("trailing octets after record_count records")
    return {
        "head": {
            "ring": ring,
            "boot": boot,
            "uptime_ms": uptime_ms,
            "unix_time": unix_time,
        },
        "records": records,
    }


def encode_trace_batch(chunks: Iterable[bytes]) -> bytes:
    """Encode 1 to 16 sealed chunk frames for POST /v1/trace."""
    out = bytearray()
    count = 0
    for chunk in chunks:
        count += 1
        if count > MAX_BATCH_CHUNKS:
            raise ValueError("too many chunks in batch")
        if not (30 <= len(chunk) <= MAX_CHUNK_FRAME):
            raise ValueError("bad chunk frame length")
        out.extend(struct.pack("<H", len(chunk)))
        out.extend(chunk)
    if count == 0 or len(out) > MAX_BATCH_BODY:
        raise ValueError("bad trace batch length")
    return bytes(out)


def decode_trace_acks(data: bytes) -> list[bytes]:
    """Slice concatenated 30-octet 0x22 acknowledgements."""
    if len(data) % TRACE_ACK_LEN != 0:
        return [data[i : i + TRACE_ACK_LEN] for i in range(0, len(data) - (len(data) % TRACE_ACK_LEN), TRACE_ACK_LEN)]
    return [data[i : i + TRACE_ACK_LEN] for i in range(0, len(data), TRACE_ACK_LEN)]


def parse_trace_piece(piece: bytes) -> tuple[int, int, int, bytes] | None:
    """Parse a Zigbee 0x0101 piece into (counter, offset, total, payload), or None."""
    if not (9 <= len(piece) <= 60):
        return None
    counter, offset, total = struct.unpack("<IHH", piece[:8])
    payload = piece[8:]
    if not (30 <= total <= MAX_CHUNK_FRAME):
        return None
    if not payload or offset + len(payload) > total:
        return None
    return counter, offset, total, payload
