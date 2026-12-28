"""The way a message travelled, outside its sealed body (messages.md, 4.5).

A stop is 14 octets. A base station that carried a collar's message writes its
own stop first; Home Assistant writes the last stop, and fills in how long it
held the message when it sends it.
"""

from collections.abc import Iterable

KIND_BASE = 1
KIND_HOME_ASSISTANT = 2

LINK_ZIGBEE = 1
LINK_HOME_NETWORK = 3

MAX_STOPS = 4
UNKNOWN_HELD = 65535
UNKNOWN_SIGNAL = 127
UNKNOWN_QUALITY = 255

_ZERO_IDENTITY = bytes(8)


def _cut(value: int, low: int, high: int) -> int:
    return max(low, min(high, value))


def stop(
    kind: int,
    link: int,
    held: int | None,
    rssi: int | None,
    quality: int | None,
    identity: bytes | None = None,
) -> bytes:
    """One stop of 14 octets; None is unknown and values outside their range are cut."""
    held_value = UNKNOWN_HELD if held is None else _cut(held, 0, UNKNOWN_HELD)
    # 127 and 255 are the unknown marks, so a real reading stops before them
    signal = UNKNOWN_SIGNAL if rssi is None else _cut(rssi, -128, 126)
    quality_value = UNKNOWN_QUALITY if quality is None else _cut(quality, 0, 254)
    name = bytes(identity)[:8].ljust(8, b"\0") if identity else _ZERO_IDENTITY
    octets = bytes((_cut(kind, 0, 255), _cut(link, 0, 255)))
    return octets + held_value.to_bytes(2, "little") + bytes((signal & 0xFF, quality_value)) + name


def encode(stops: Iterable[bytes]) -> bytes:
    """The stops, nearest the device first; a path holds at most four."""
    stops = list(stops)
    if len(stops) > MAX_STOPS:
        stops = stops[-MAX_STOPS:]
    return b"".join(stops)


def with_held(stop_bytes: bytes, seconds: int | None) -> bytes:
    """The same stop with how long the carrier held the message."""
    held = UNKNOWN_HELD if seconds is None else _cut(seconds, 0, UNKNOWN_HELD)
    return stop_bytes[:2] + held.to_bytes(2, "little") + stop_bytes[4:]


def base_identity(message: bytes) -> bytes | None:
    """The base's identity when octets 1-8 of the message name a base station."""
    if len(message) < 9:
        return None
    identity = bytes(message[1:9])
    # base.md, section 4: octet 2 of a base's identity has its top bit set
    return identity if identity[2] & 0x80 else None
