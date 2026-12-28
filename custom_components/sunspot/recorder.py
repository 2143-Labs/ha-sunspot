"""Carrier registration, packet log ring, chunk upload and collar chunk forwarding."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import struct
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

import aiohttp
from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import instance_id
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from yarl import URL

from . import trace
from .const import (
    CONF_ADDRESS,
    CONF_FAMILY_ID,
    CONF_TOKEN,
    SOFTWARE,
    SUBENTRY_FAMILY,
    TRACE_STORE_KEY,
    TRACE_STORE_VERSION,
)

_LOGGER = logging.getLogger(__name__)

MAX_RECORDS = 5000
CHUNK_FLUSH_BYTES = 900
FLUSH_INTERVAL_SECS = 300
COUNTER_STEP = 1000
COUNTER_RESERVE_WHEN = 750
COUNTER_RETRY_SECS = 300
MAX_PENDING_CHUNKS = 16
COLLAR_404_BACKOFF_SECS = 86400.0
PIECE_TIMEOUT_SECS = 60.0
MAX_REASSEMBLIES = 2
MAX_ADDRESS_BYTES = 200
HTTP_TIMEOUT = aiohttp.ClientTimeout(total=15)


@dataclass(frozen=True)
class ZhaInfo:
    """Only the safe Zigbee fields needed for hop records, never keys."""

    pan_id: int | None
    extended_pan_id: str | None
    channel: int | None
    coordinator: str | None
    radio_type: str | None


@dataclass
class _PartialChunk:
    """In-flight reassembly of one collar's 0x0101 trace chunk."""

    counter: int
    total: int
    buf: bytearray
    last_at: float


def _octets8_hex(value: Any) -> str | None:
    """Convert an IEEE address or extended PAN ID to 16 lowercase hex digits, MSB first."""
    if value is None:
        return None
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).hex() if len(value) == 8 else None
    text = str(value).replace(":", "").replace("-", "").strip().lower()
    if len(text) == 16:
        try:
            bytes.fromhex(text)
        except ValueError:
            return None
        return text
    return None


def socket_info(raw: Any) -> dict[str, Any] | None:
    """Convert an asyncio transport sockname/peername tuple to {'ip', 'port'}, or None."""
    if not isinstance(raw, tuple) or len(raw) < 2:
        return None
    host, port = raw[0], raw[1]
    if not isinstance(host, str) or not isinstance(port, int) or not (0 <= port <= 0xFFFF):
        return None
    clean = host.split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(clean)
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return {"ip": str(ip), "port": port}


def response_sockets(response: aiohttp.ClientResponse) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Read (own_socket, remote_socket) from an aiohttp response's protocol transport."""
    proto = getattr(response, "_protocol", None)
    transport = getattr(proto, "transport", None) if proto is not None else None
    if transport is None:
        return None, None
    try:
        own = socket_info(transport.get_extra_info("sockname"))
        remote = socket_info(transport.get_extra_info("peername"))
    except Exception:  # noqa: BLE001
        return None, None
    return own, remote


def response_protocol(response: aiohttp.ClientResponse) -> str | None:
    """Return e.g. 'HTTP/1.1' from an aiohttp response."""
    version = getattr(response, "version", None)
    major = getattr(version, "major", None)
    minor = getattr(version, "minor", None)
    if isinstance(major, int) and isinstance(minor, int):
        return f"HTTP/{major}.{minor}"
    return None


def target_from_url(url_str: str) -> dict[str, Any] | None:
    """Parse tag-10 target {'port', 'host'} from a server URL."""
    try:
        parsed = URL(url_str)
    except ValueError:
        return None
    if not parsed.host or parsed.port is None:
        return None
    host = parsed.host
    if len(host.encode("utf-8")) > 64:
        return None
    return {"port": int(parsed.port), "host": host}


def zha_network_info(hass: HomeAssistant) -> ZhaInfo | None:
    """Read safe Zigbee network attributes from ZHA; never touch or format network_info as a whole."""
    if not hass.config_entries.async_loaded_entries("zha"):
        return None
    try:
        from homeassistant.components.zha.helpers import get_zha_gateway

        gateway = get_zha_gateway(hass)
        state = gateway.application_controller.state
        net = state.network_info
        node = state.node_info
        pan_id = int(net.pan_id) if getattr(net, "pan_id", None) is not None else None
        ext_pan = _octets8_hex(getattr(net, "extended_pan_id", None))
        channel = int(net.channel) if getattr(net, "channel", None) is not None else None
        coord = _octets8_hex(getattr(node, "ieee", None))
    except Exception:  # noqa: BLE001
        return None
    radio_type: str | None = None
    try:
        rt = getattr(gateway, "radio_type", None)
        if rt is not None:
            name = getattr(rt, "name", None)
            radio_type = name if isinstance(name, str) and name else (rt if isinstance(rt, str) and rt else None)
    except Exception:  # noqa: BLE001
        radio_type = None
    return ZhaInfo(
        pan_id=pan_id,
        extended_pan_id=ext_pan,
        channel=channel,
        coordinator=coord,
        radio_type=radio_type,
    )


def _store(hass: HomeAssistant) -> Store[dict[str, Any]]:
    return Store(hass, TRACE_STORE_VERSION, TRACE_STORE_KEY, private=True)


async def async_remove_trace_store(hass: HomeAssistant) -> None:
    """Remove the private trace store when the config entry is deleted."""
    await _store(hass).async_remove()


class TraceRecorder:
    """Owns Home Assistant's carrier identity, counters, packet ring and collar chunk forwarding."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        server: str,
        start: Callable[[Any], Any],
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._server = server.rstrip("/")
        self._trace_url = f"{self._server}/v1/trace"
        self._target = target_from_url(self._server)
        self._start = start
        self._store: Store[dict[str, Any]] | None = None
        self._store_broken = False
        self._lock = asyncio.Lock()

        self._owner: str | None = None
        self._owner_family_id: str | None = None
        self._owner_explicit_none = False
        self._send_address = False
        self._address_url: str | None = None
        self._address_needs_put = False
        self._pending_deletes: list[str] = []

        self._carrier_id: bytes | None = None
        self._carrier_key: bytes | None = None
        self._trace_key: bytes | None = None
        self._counter = 0
        self._counter_limit = 0
        self._counter_limits: dict[str, int] = {}

        self._ready = False
        self._disabled = False
        self._stopped = False
        self._closed = False
        self._reserve_scheduled = False
        self._counter_retry_at = 0.0

        self._records: list[dict[str, Any]] = []
        self._ring_bytes: dict[int, int] = {0: 0, 1: 0}
        self._pending_chunks: list[dict[str, Any]] = []
        self._gap_lost = 0
        self._gap_from_s = 0
        self._gap_to_s = 0

        self._dirty = False
        self._last_save_at = 0.0
        self._flush_scheduled = False
        self._retry_after = 0.0
        self._401_retried_owner = False
        self._failed_owners: set[str] = set()
        self._prev_rtt: tuple[int, int] | None = None
        self._instance_id: str | None = None

        self._reassemblies: dict[str, _PartialChunk] = {}
        self._collar_404_at: float | None = None
        self._unsub_timer: Callable[[], None] | None = None
        self._unsub_stop: Callable[[], None] | None = None

    def __repr__(self) -> str:
        """Never include carrier key, trace key or link token."""
        return (
            f"<TraceRecorder owner={self._owner!r} ready={self._ready} "
            f"records={len(self._records)} pending={len(self._pending_chunks)}>"
        )

    @property
    def owner(self) -> str | None:
        """Subentry ID of the owning family, or None."""
        return self._owner

    @property
    def send_address(self) -> bool:
        """Whether sharing Home Assistant's web address is turned on."""
        return self._send_address

    @property
    def ready(self) -> bool:
        """Whether the carrier is registered and counters are persisted."""
        return self._ready and not self._disabled and self._carrier_id is not None and self._trace_key is not None

    @property
    def disabled(self) -> bool:
        """Whether an older server (404) disabled own recording until restart."""
        return self._disabled

    def _family_subentries(self) -> list[ConfigSubentry]:
        return list(self._entry.get_subentries_of_type(SUBENTRY_FAMILY))

    def _subentry(self, subentry_id: str | None) -> ConfigSubentry | None:
        if not subentry_id:
            return None
        sub = self._entry.subentries.get(subentry_id)
        if sub is not None and sub.subentry_type == SUBENTRY_FAMILY:
            return sub
        return None

    def _family_id(self, subentry_id: str | None) -> str | None:
        sub = self._subentry(subentry_id)
        if sub is None:
            return None
        value = sub.data.get(CONF_FAMILY_ID)
        return value if isinstance(value, str) else None

    def _clear_family_consent(self, old_owner: str | None, old_family_id: str | None) -> None:
        """Drop consent and buffered history that belonged to another family."""
        if old_owner is not None and self._send_address and self._address_url:
            sub = self._subentry(old_owner)
            if (
                sub is not None
                and old_family_id is not None
                and sub.data.get(CONF_FAMILY_ID) == old_family_id
                and old_owner not in self._pending_deletes
            ):
                self._pending_deletes.append(old_owner)
        self._send_address = False
        self._address_url = None
        self._address_needs_put = False
        self._records.clear()
        self._ring_bytes = {0: 0, 1: 0}
        self._pending_chunks.clear()
        self._gap_lost = 0
        self._gap_from_s = 0
        self._gap_to_s = 0

    @staticmethod
    def _stored_int(stored: dict[str, Any], key: str) -> int:
        value = stored.get(key)
        return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0

    async def async_load(self) -> None:
        """Load persisted state from the private store and pick the owning family."""
        try:
            self._store = _store(self._hass)
            path = getattr(self._store, "path", None)
            existed_before = bool(path) and Path(path).exists()
            stored = await self._store.async_load()
            if stored is None and existed_before:
                raise OSError("unreadable packet history store")
            if isinstance(stored, dict):
                self._owner = stored.get("owner") if isinstance(stored.get("owner"), str) else None
                self._owner_family_id = (
                    stored.get("owner_family_id") if isinstance(stored.get("owner_family_id"), str) else None
                )
                self._owner_explicit_none = bool(stored.get("owner_explicit_none", False))
                self._send_address = bool(stored.get("send_address", False))
                raw_addr = stored.get("address_url")
                self._address_url = raw_addr if isinstance(raw_addr, str) and raw_addr else None
                self._address_needs_put = self._send_address and self._address_url is not None
                raw_deletes = stored.get("pending_deletes")
                if isinstance(raw_deletes, list):
                    self._pending_deletes = [s for s in raw_deletes if isinstance(s, str)]
                raw_cid = stored.get("carrier_id")
                raw_ckey = stored.get("carrier_key")
                if (
                    isinstance(raw_cid, str)
                    and len(raw_cid) == 16
                    and isinstance(raw_ckey, str)
                    and len(raw_ckey) == 32
                ):
                    try:
                        self._carrier_id = bytes.fromhex(raw_cid)
                        self._carrier_key = bytes.fromhex(raw_ckey)
                    except ValueError:
                        self._carrier_id = None
                        self._carrier_key = None
                raw_limits = stored.get("counter_limits")
                if isinstance(raw_limits, dict):
                    for cid, lim in raw_limits.items():
                        if isinstance(cid, str) and isinstance(lim, int) and lim >= 0:
                            self._counter_limits[cid] = lim
                raw_records = stored.get("records")
                if isinstance(raw_records, list):
                    self._records = [r for r in raw_records if isinstance(r, dict)][:MAX_RECORDS]
                    self._recompute_ring_bytes()
                raw_pending = stored.get("pending_chunks")
                if isinstance(raw_pending, list):
                    self._pending_chunks = [
                        c
                        for c in raw_pending
                        if isinstance(c, dict)
                        and isinstance(c.get("carrier"), str)
                        and isinstance(c.get("counter"), int)
                        and isinstance(c.get("frame"), str)
                    ]
                self._gap_lost = self._stored_int(stored, "gap_lost")
                self._gap_from_s = self._stored_int(stored, "gap_from_s")
                self._gap_to_s = self._stored_int(stored, "gap_to_s")
        except Exception as error:  # noqa: BLE001
            self._store_broken = True
            self._store = None
            self._disabled = True
            self._ready = False
            self._owner = None
            self._owner_family_id = None
            self._send_address = False
            self._address_url = None
            self._address_needs_put = False
            self._records.clear()
            self._ring_bytes = {0: 0, 1: 0}
            self._pending_chunks.clear()
            self._gap_lost = 0
            self._gap_from_s = 0
            self._gap_to_s = 0
            _LOGGER.warning(
                "Could not read packet history store; recording is off until restart (%s)",
                type(error).__name__,
            )
            self._last_save_at = self._hass.loop.time()
            return

        families = self._family_subentries()
        family_ids = [s.subentry_id for s in families]
        changed = False
        if not family_ids:
            self._owner = None
            self._owner_family_id = None
            self._send_address = False
            self._address_url = None
            self._address_needs_put = False
            self._records.clear()
            self._ring_bytes = {0: 0, 1: 0}
            self._pending_chunks.clear()
            self._gap_lost = 0
            self._gap_from_s = 0
            self._gap_to_s = 0
        elif self._owner_explicit_none:
            self._owner = None
            self._owner_family_id = None
        elif self._owner not in family_ids:
            self._clear_family_consent(self._owner, self._owner_family_id)
            self._owner = family_ids[0]
            self._owner_family_id = self._family_id(self._owner)
            changed = True
        else:
            current_family = self._family_id(self._owner)
            if self._owner_family_id != current_family:
                self._clear_family_consent(self._owner, self._owner_family_id)
                self._owner_family_id = current_family
                changed = True
            else:
                self._owner_family_id = current_family
        if changed:
            await self._save_unlocked()
        self._last_save_at = self._hass.loop.time()

    def start(self) -> None:
        """Start the 5-minute flush timer, stop listener and background carrier registration."""
        self._stopped = False
        self._unsub_timer = async_track_time_interval(
            self._hass, self._on_timer, timedelta(seconds=FLUSH_INTERVAL_SECS)
        )
        if self._unsub_stop is None:
            self._unsub_stop = self._hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self.async_on_home_stop)
        self._start(self._async_startup())

    def _sync_clean_counter_limit(self) -> None:
        """Persist the next unused counter as the limit on a clean stop."""
        # 0: not registered since the start, so the stored limit still holds.
        if self._carrier_id is not None and self._counter > 0:
            self._counter_limits[self._carrier_id.hex()] = self._counter

    async def async_on_home_stop(self, _event: Any = None) -> None:
        """Save the ring and exact counter when Home Assistant stops."""
        self._unsub_stop = None
        self._stopped = True
        if self._unsub_timer is not None:
            self._unsub_timer()
            self._unsub_timer = None
        async with self._lock:
            if not self._closed:
                self._sync_clean_counter_limit()
                await self._save_unlocked()
                self._closed = True

    async def async_unload(self) -> None:
        """Stop timers and save state before unload, then refuse all further store writes."""
        self._stopped = True
        if self._unsub_timer is not None:
            self._unsub_timer()
            self._unsub_timer = None
        if self._unsub_stop is not None:
            self._unsub_stop()
            self._unsub_stop = None
        async with self._lock:
            if not self._closed:
                self._sync_clean_counter_limit()
                await self._save_unlocked()
                self._closed = True

    def _recompute_ring_bytes(self) -> None:
        self._ring_bytes = {0: 0, 1: 0}
        for item in self._records:
            ring = 1 if item.get("ring") == 1 else 0
            self._ring_bytes[ring] += self._estimate_entry_size(item)

    @staticmethod
    def _estimate_entry_size(item: dict[str, Any]) -> int:
        size = 32
        ctx = item.get("ctx")
        if isinstance(ctx, dict):
            size += 40
        return size

    def _serialized_state(self) -> dict[str, Any]:
        return {
            "owner": self._owner,
            "owner_family_id": self._owner_family_id,
            "owner_explicit_none": self._owner_explicit_none,
            "send_address": self._send_address,
            "address_url": self._address_url,
            "pending_deletes": list(self._pending_deletes),
            "carrier_id": self._carrier_id.hex() if self._carrier_id is not None else None,
            "carrier_key": self._carrier_key.hex() if self._carrier_key is not None else None,
            "counter_limits": dict(self._counter_limits),
            "records": list(self._records),
            "pending_chunks": list(self._pending_chunks),
            "gap_lost": self._gap_lost,
            "gap_from_s": self._gap_from_s,
            "gap_to_s": self._gap_to_s,
        }

    async def _write_store_unlocked(self) -> bool:
        if self._closed or self._store_broken or self._store is None:
            return False
        try:
            await self._store.async_save(self._serialized_state())
        except Exception as error:  # noqa: BLE001
            _LOGGER.debug("packet history store write failed (%s)", type(error).__name__)
            return False
        return True

    async def _save_unlocked(self) -> bool:
        ok = await self._write_store_unlocked()
        if ok:
            self._dirty = False
            self._last_save_at = self._hass.loop.time()
        return ok

    async def _save_and_verify_unlocked(
        self,
        *,
        expected_limit_key: str | None = None,
        expected_limit: int | None = None,
        expected_carrier_id: str | None = None,
        expected_carrier_key: str | None = None,
    ) -> bool:
        """Save and read the store back through a fresh Store before trusting a counter limit."""
        if not await self._write_store_unlocked():
            return False
        try:
            fresh = _store(self._hass)
            loaded = await fresh.async_load()
        except Exception as error:  # noqa: BLE001
            _LOGGER.debug("packet history store read-back failed (%s)", type(error).__name__)
            return False
        if not isinstance(loaded, dict):
            return False
        if expected_limit_key is not None:
            limits = loaded.get("counter_limits")
            if not isinstance(limits, dict) or limits.get(expected_limit_key) != expected_limit:
                return False
        if expected_carrier_id is not None and loaded.get("carrier_id") != expected_carrier_id:
            return False
        if expected_carrier_key is not None and loaded.get("carrier_key") != expected_carrier_key:
            return False
        if loaded.get("owner") != self._owner or loaded.get("owner_family_id") != self._owner_family_id:
            return False
        self._dirty = False
        self._last_save_at = self._hass.loop.time()
        return True

    async def _async_startup(self) -> None:
        if self._stopped:
            return
        try:
            self._instance_id = await instance_id.async_get(self._hass)
        except Exception:  # noqa: BLE001
            self._instance_id = None
        await self._process_pending_deletes()
        if self._owner is not None and not self._stopped:
            await self._register_current_or_next()
            if self.ready and not self._stopped:
                if self._send_address and self._address_url:
                    await self._sync_address_put()
                if self._pending_chunks or self._any_ring_over_threshold():
                    await self.async_flush(force=False)

    async def _register_current_or_next(self) -> bool:
        """Register the current owner, advancing to the next family on 401."""
        while self._owner is not None and not self._stopped and not self._disabled:
            status = await self._register_owner(self._owner)
            if status == "ok":
                return True
            if status == "disabled":
                return False
            if status == "unauthorized":
                if not await self._advance_to_next_family():
                    return False
                continue
            # temporary failure: stay unready and retry on timer
            return False
        return False

    async def _link_status(self, session: aiohttp.ClientSession, address: str, token: str) -> int | None:
        try:
            async with session.get(
                f"{address}/api/link/collars",
                headers={"Authorization": f"Bearer {token}"},
                timeout=HTTP_TIMEOUT,
            ) as response:
                return response.status
        except (aiohttp.ClientError, TimeoutError):
            return None

    async def _disable_until_restart(self) -> None:
        async with self._lock:
            self._disabled = True
            self._ready = False
            self._records.clear()
            self._ring_bytes = {0: 0, 1: 0}
            self._pending_chunks.clear()
            self._gap_lost = 0
            self._gap_from_s = 0
            self._gap_to_s = 0
            await self._save_unlocked()

    async def _register_owner(self, subentry_id: str) -> str:
        """POST /api/link/carrier for one family subentry. Returns 'ok', 'unauthorized', 'disabled', or 'error'."""
        sub = self._subentry(subentry_id)
        if sub is None:
            return "unauthorized"
        self._ready = False
        address = str(sub.data[CONF_ADDRESS]).rstrip("/")
        token = str(sub.data[CONF_TOKEN])
        session = async_get_clientsession(self._hass)
        body: Any = None
        try:
            async with session.post(
                f"{address}/api/link/carrier",
                headers={"Authorization": f"Bearer {token}"},
                timeout=HTTP_TIMEOUT,
            ) as response:
                status = response.status
                if status == 200:
                    try:
                        body = await response.json(content_type=None)
                    except ValueError:
                        return "error"
        except (aiohttp.ClientError, TimeoutError) as error:
            _LOGGER.debug("carrier registration failed (%s)", type(error).__name__)
            return "error"

        if status == 404:
            await self._disable_until_restart()
            _LOGGER.info("Sunspot server does not support packet history yet; recording off until restart")
            return "disabled"
        if status == 401:
            # Older servers answer 401 to an unknown route; only a live link route proves the link is gone.
            collars_status = await self._link_status(session, address, token)
            if collars_status == 200:
                await self._disable_until_restart()
                _LOGGER.info("Sunspot server has no carrier trace route; recording off until restart")
                return "disabled"
            if collars_status == 401:
                return "unauthorized"
            return "error"
        if status != 200:
            _LOGGER.debug("carrier registration answered %s", status)
            return "error"

        try:
            raw_id = body["id"]
            raw_key = body["key"]
            now_val = int(body["now"])
            if not isinstance(raw_id, str) or len(raw_id) != 16:
                return "error"
            if not isinstance(raw_key, str) or len(raw_key) != 32:
                return "error"
            carrier_id = bytes.fromhex(raw_id)
            carrier_key = bytes.fromhex(raw_key)
            derived = trace.trace_key(carrier_key)
        except (KeyError, TypeError, ValueError):
            return "error"

        cid_hex = carrier_id.hex()
        async with self._lock:
            if self._owner != subentry_id or self._stopped or self._store_broken:
                return "error"
            # Again under the lock: another registration may have made it true.
            self._ready = False
            old_id = self._carrier_id
            old_key = self._carrier_key
            old_trace_key = self._trace_key
            old_counter = self._counter
            old_limit = self._counter_limit
            old_map_value = self._counter_limits.get(cid_hex)
            old_pending = list(self._pending_chunks)
            key_changed = self._carrier_key is not None and self._carrier_key != carrier_key
            stored_limit = self._counter_limits.get(cid_hex, 0)
            first_counter = max(stored_limit, now_val, 1)
            new_limit = first_counter + COUNTER_STEP
            if new_limit > 0xFFFFFFFF:
                return "error"
            self._carrier_id = carrier_id
            self._carrier_key = carrier_key
            self._trace_key = derived
            self._counter = first_counter
            self._counter_limit = new_limit
            self._counter_limits[cid_hex] = new_limit
            if key_changed:
                self._pending_chunks.clear()
            else:
                self._pending_chunks = [c for c in self._pending_chunks if c.get("carrier") == cid_hex]
            ok = await self._save_and_verify_unlocked(
                expected_limit_key=cid_hex,
                expected_limit=new_limit,
                expected_carrier_id=cid_hex,
                expected_carrier_key=carrier_key.hex(),
            )
            if not ok:
                self._carrier_id = old_id
                self._carrier_key = old_key
                self._trace_key = old_trace_key
                self._counter = old_counter
                self._counter_limit = old_limit
                if old_map_value is None:
                    self._counter_limits.pop(cid_hex, None)
                else:
                    self._counter_limits[cid_hex] = old_map_value
                self._pending_chunks = old_pending
                _LOGGER.debug("counter limit was not persisted; not sealing")
                return "error"
            self._counter_retry_at = 0.0
            self._ready = True
        return "ok"

    async def _advance_to_next_family(self) -> bool:
        """Move ownership to the next linked family that has not failed 401."""
        async with self._lock:
            if self._owner is not None:
                self._failed_owners.add(self._owner)
            families = [s.subentry_id for s in self._family_subentries()]
            next_owner = next((fid for fid in families if fid not in self._failed_owners), None)
            self._clear_family_consent(self._owner, self._owner_family_id)
            self._owner = next_owner
            self._owner_family_id = self._family_id(next_owner)
            self._ready = False
            self._carrier_id = None
            self._carrier_key = None
            self._trace_key = None
            self._401_retried_owner = False
            await self._save_unlocked()
            return next_owner is not None

    async def _take_counter_unlocked(self) -> int | None:
        if self._stopped or not self.ready or self._carrier_id is None or self._carrier_key is None:
            return None
        if self._counter > 0xFFFFFFFF:
            return None
        if self._counter >= self._counter_limit:
            if self._hass.loop.time() < self._counter_retry_at:
                return None
            cid_hex = self._carrier_id.hex()
            old_limit = self._counter_limit
            old_map_value = self._counter_limits.get(cid_hex)
            new_limit = old_limit + COUNTER_STEP
            if new_limit > 0xFFFFFFFF:
                return None
            self._counter_limits[cid_hex] = new_limit
            ok = await self._save_and_verify_unlocked(
                expected_limit_key=cid_hex,
                expected_limit=new_limit,
                expected_carrier_id=cid_hex,
                expected_carrier_key=self._carrier_key.hex(),
            )
            if not ok:
                if old_map_value is None:
                    self._counter_limits.pop(cid_hex, None)
                else:
                    self._counter_limits[cid_hex] = old_map_value
                self._counter_retry_at = self._hass.loop.time() + COUNTER_RETRY_SECS
                _LOGGER.debug("counter limit was not persisted; not sealing")
                return None
            self._counter_retry_at = 0.0
            self._counter_limit = new_limit
        counter = self._counter
        self._counter += 1
        return counter

    def _schedule_reserve(self) -> None:
        if self._reserve_scheduled or self._store_broken or not self.ready or self._stopped:
            return
        if self._hass.loop.time() < self._counter_retry_at:
            return
        self._reserve_scheduled = True
        self._start(self._reserve_limit())

    async def _reserve_limit(self) -> None:
        try:
            async with self._lock:
                if self._stopped or self._store_broken or not self.ready:
                    return
                if self._carrier_id is None or self._carrier_key is None:
                    return
                if self._counter_limit - self._counter > COUNTER_RESERVE_WHEN:
                    return
                if self._hass.loop.time() < self._counter_retry_at:
                    return
                new_limit = self._counter_limit + COUNTER_STEP
                if new_limit > 0xFFFFFFFF:
                    return
                cid_hex = self._carrier_id.hex()
                old_map_value = self._counter_limits.get(cid_hex)
                self._counter_limits[cid_hex] = new_limit
                ok = await self._save_and_verify_unlocked(
                    expected_limit_key=cid_hex,
                    expected_limit=new_limit,
                    expected_carrier_id=cid_hex,
                    expected_carrier_key=self._carrier_key.hex(),
                )
                if ok:
                    self._counter_limit = new_limit
                    self._counter_retry_at = 0.0
                else:
                    if old_map_value is None:
                        self._counter_limits.pop(cid_hex, None)
                    else:
                        self._counter_limits[cid_hex] = old_map_value
                    self._counter_retry_at = self._hass.loop.time() + COUNTER_RETRY_SECS
                    _LOGGER.debug("counter reservation was not persisted")
        finally:
            self._reserve_scheduled = False

    def _take_counter_for_hop(self) -> int | None:
        if self._stopped or not self.ready or self._carrier_id is None or self._trace_key is None:
            return None
        if self._counter >= self._counter_limit:
            if self._counter_limit - self._counter <= COUNTER_RESERVE_WHEN:
                self._schedule_reserve()
            return None
        counter = self._counter
        self._counter += 1
        if self._counter_limit - self._counter <= COUNTER_RESERVE_WHEN:
            self._schedule_reserve()
        return counter

    async def async_set_owner(self, new_owner: str | None) -> None:
        """Change the owning family (or None to disable and empty the ring)."""
        async with self._lock:
            old_owner = self._owner
            old_family = self._owner_family_id
            new_family = self._family_id(new_owner)
            if (
                new_owner == old_owner
                and new_family == old_family
                and (new_owner is not None or self._owner_explicit_none)
            ):
                return
            if old_owner is not None and self._send_address and self._address_url:
                sub = self._subentry(old_owner)
                if (
                    sub is not None
                    and old_family is not None
                    and sub.data.get(CONF_FAMILY_ID) == old_family
                    and old_owner not in self._pending_deletes
                ):
                    self._pending_deletes.append(old_owner)
            self._owner = new_owner
            self._owner_family_id = new_family
            self._owner_explicit_none = new_owner is None
            self._send_address = False
            self._address_url = None
            self._address_needs_put = False
            self._ready = False
            self._carrier_id = None
            self._carrier_key = None
            self._trace_key = None
            self._401_retried_owner = False
            self._failed_owners.clear()
            self._records.clear()
            self._ring_bytes = {0: 0, 1: 0}
            self._pending_chunks.clear()
            self._gap_lost = 0
            self._gap_from_s = 0
            self._gap_to_s = 0
            await self._save_unlocked()
        await self._process_pending_deletes()
        if new_owner is not None and not self._disabled and not self._stopped:
            await self._register_owner(new_owner)

    async def async_set_send_address(self, enabled: bool, ha_url: str | None) -> None:
        """Turn sharing Home Assistant's web address on (PUT) or off (DELETE until 204)."""
        if enabled:
            if not ha_url or len(ha_url.encode("utf-8")) > MAX_ADDRESS_BYTES:
                return
            async with self._lock:
                self._send_address = True
                self._address_url = ha_url
                self._address_needs_put = True
                if self._owner in self._pending_deletes:
                    self._pending_deletes.remove(self._owner)
                await self._save_unlocked()
            await self._sync_address_put()
        else:
            async with self._lock:
                self._send_address = False
                self._address_needs_put = False
                if self._owner is not None and self._owner not in self._pending_deletes:
                    self._pending_deletes.append(self._owner)
                await self._save_unlocked()
            await self._process_pending_deletes()

    async def _sync_address_put(self) -> bool:
        if not self._send_address or not self._address_url or self._owner is None:
            return False
        sub = self._subentry(self._owner)
        if sub is None:
            return False
        address = str(sub.data[CONF_ADDRESS]).rstrip("/")
        token = str(sub.data[CONF_TOKEN])
        session = async_get_clientsession(self._hass)
        try:
            async with session.put(
                f"{address}/api/link/carrier/address",
                json={"address": self._address_url},
                headers={"Authorization": f"Bearer {token}"},
                timeout=HTTP_TIMEOUT,
            ) as response:
                if response.status == 204:
                    self._address_needs_put = False
                    return True
        except (aiohttp.ClientError, TimeoutError):
            pass
        return False

    async def _process_pending_deletes(self) -> None:
        if not self._pending_deletes:
            return
        session = async_get_clientsession(self._hass)
        completed: list[str] = []
        for subentry_id in list(self._pending_deletes):
            sub = self._subentry(subentry_id)
            if sub is None:
                # Subentry was removed; no link token remains to call DELETE with.
                completed.append(subentry_id)
                continue
            address = str(sub.data[CONF_ADDRESS]).rstrip("/")
            token = str(sub.data[CONF_TOKEN])
            try:
                async with session.delete(
                    f"{address}/api/link/carrier/address",
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=HTTP_TIMEOUT,
                ) as response:
                    if response.status in (204, 401):
                        completed.append(subentry_id)
            except (aiohttp.ClientError, TimeoutError):
                continue
        if completed:
            async with self._lock:
                changed = False
                for subentry_id in completed:
                    if subentry_id in self._pending_deletes:
                        self._pending_deletes.remove(subentry_id)
                        changed = True
                if changed:
                    await self._save_unlocked()

    def set_prev_rtt(self, millis: int, result: int) -> None:
        """Remember the last HTTPS round trip and result for hop tag 11."""
        self._prev_rtt = (max(0, min(0xFFFF, int(millis))), int(result) & 0xFF)

    async def async_seal_hop(
        self,
        message: bytes,
        *,
        link: int,
        held_ms: int,
        waiting: int,
        signal: int | None = None,
        quality: int | None = None,
    ) -> bytes | None:
        """Build and seal a 0x20 hop record for a version-1 message, or None."""
        if not self.ready or self._stopped:
            return None
        header = trace.message_header(message)
        if header is None:
            return None
        _msg_type, device_bytes, msg_counter = header
        items: dict[str, Any] = {
            "stop_kind": trace.STOP_HOME_ASSISTANT,
            "link": link,
            "held_ms": max(0, held_ms),
            "waiting": max(0, min(255, waiting)),
            "software": SOFTWARE,
        }
        if signal is not None:
            items["signal"] = signal
        if quality is not None and 0 <= quality <= 254:
            items["quality"] = quality
        if self._target is not None:
            items["target"] = self._target
        if self._prev_rtt is not None:
            items["prev_rtt"] = {"ms": self._prev_rtt[0], "result": self._prev_rtt[1]}
        location_name = getattr(self._hass.config, "location_name", None)
        if isinstance(location_name, str) and location_name:
            items["own_name"] = location_name
        if self._instance_id:
            items["instance_id"] = self._instance_id

        zinfo = zha_network_info(self._hass)
        if zinfo is not None:
            if zinfo.pan_id is not None and zinfo.extended_pan_id is not None and zinfo.channel is not None:
                items["zigbee"] = {
                    "pan_id": zinfo.pan_id,
                    "extended_pan_id": zinfo.extended_pan_id,
                    "channel": zinfo.channel,
                }
            if zinfo.coordinator is not None:
                items["coordinator"] = zinfo.coordinator
            if zinfo.radio_type is not None:
                items["radio_type"] = zinfo.radio_type

        body = trace.encode_hop(
            {
                "device": device_bytes.hex(),
                "counter": msg_counter,
                "message_hash": trace.message_hash(message).hex(),
                "items": items,
            }
        )
        counter = self._take_counter_for_hop()
        if counter is None or self._carrier_id is None or self._trace_key is None:
            return None
        return trace.seal_hop(self._trace_key, self._carrier_id, counter, body)

    @callback
    def record(
        self,
        *,
        kind: int,
        link: int,
        result: int,
        message: tuple[int, int] | None = None,
        device: bytes | str | None = None,
        size: int | None = None,
        signal: int | None = None,
        quality: int | None = None,
        tries: int | None = None,
        round_trip_ms: int | None = None,
        status: int | None = None,
        context: dict[str, Any] | None = None,
    ) -> None:
        """Append one record to the in-memory ring; schedules flush at 900 octets."""
        if self._owner is None or self._disabled or self._stopped:
            return
        ts_ms = int(time.time() * 1000)
        ring = 1 if trace.is_important(kind, result) else 0
        rec: dict[str, Any] = {"kind": kind, "link": link, "result": result}
        if message is not None:
            rec["message"] = {"type": int(message[0]), "counter": int(message[1])}
        if device is not None:
            dev_hex = device.hex() if isinstance(device, (bytes, bytearray)) else str(device)
            if len(dev_hex) == 16:
                rec["device"] = dev_hex
        if size is not None:
            rec["size"] = max(0, int(size))
        if signal is not None:
            rec["signal"] = max(-128, min(127, int(signal)))
        if quality is not None and 0 <= quality <= 254:
            rec["quality"] = int(quality)
        if tries is not None:
            rec["tries"] = max(0, min(255, int(tries)))
        if round_trip_ms is not None:
            rec["round_trip_ms"] = max(0, min(0xFFFFFFFF, int(round_trip_ms)))
        if status is not None:
            rec["status"] = max(0, min(0xFFFF, int(status)))

        ctx_clean = {k: v for k, v in context.items() if v is not None} if context else None
        entry: dict[str, Any] = {"ring": ring, "ts_ms": ts_ms, "rec": rec}
        if ctx_clean:
            entry["ctx"] = ctx_clean

        if len(self._records) >= MAX_RECORDS:
            self._drop_one_record()

        self._records.append(entry)
        self._ring_bytes[ring] += self._estimate_entry_size(entry)
        self._dirty = True

        if (
            self.ready
            and not self._flush_scheduled
            and len(self._pending_chunks) < MAX_PENDING_CHUNKS
            and self._ring_bytes[ring] >= CHUNK_FLUSH_BYTES
        ):
            self._flush_scheduled = True
            self._start(self._run_scheduled_flush())

    def _drop_one_record(self) -> None:
        drop_index = next((i for i, item in enumerate(self._records) if item.get("ring") == 0), 0)
        dropped = self._records.pop(drop_index)
        ring = 1 if dropped.get("ring") == 1 else 0
        self._ring_bytes[ring] = max(0, self._ring_bytes[ring] - self._estimate_entry_size(dropped))
        ts_s = max(0, int(dropped.get("ts_ms", 0)) // 1000)
        self._gap_lost += 1
        if self._gap_from_s == 0 or ts_s < self._gap_from_s:
            self._gap_from_s = ts_s
        self._gap_to_s = max(self._gap_to_s, ts_s)

    def _any_ring_over_threshold(self) -> bool:
        return self._ring_bytes[0] >= CHUNK_FLUSH_BYTES or self._ring_bytes[1] >= CHUNK_FLUSH_BYTES

    @callback
    def _on_timer(self, _now: Any = None) -> None:
        if self._stopped:
            return
        self._start(self.async_flush(force=True))

    async def _run_scheduled_flush(self) -> None:
        try:
            await self.async_flush(force=False)
        finally:
            self._flush_scheduled = False

    async def async_flush(self, *, force: bool = True) -> None:
        """Pack records into chunks, save before sending, and upload pending chunks."""
        if self._stopped:
            return
        await self._process_pending_deletes()
        if self._owner is not None and not self._disabled and not self._ready:
            await self._register_current_or_next()
        if self.ready and self._send_address and self._address_needs_put:
            await self._sync_address_put()

        if not self.ready:
            # While server is away, save buffered records at most every 5 minutes.
            if self._dirty and (force or self._hass.loop.time() - self._last_save_at >= FLUSH_INTERVAL_SECS):
                async with self._lock:
                    if self._dirty:
                        await self._save_unlocked()
            return

        # Pack important ring first, then routine ring.
        while len(self._pending_chunks) < MAX_PENDING_CHUNKS and not self._stopped:
            packed_any = False
            for ring in (1, 0):
                if len(self._pending_chunks) >= MAX_PENDING_CHUNKS:
                    break
                if not force and self._ring_bytes[ring] < CHUNK_FLUSH_BYTES:
                    continue
                if await self._pack_and_seal_one(ring):
                    packed_any = True
            if not packed_any:
                break

        if self._pending_chunks and not self._stopped and self._hass.loop.time() >= self._retry_after:
            await self._send_pending_chunks()
        if self._dirty and (force or self._hass.loop.time() - self._last_save_at >= FLUSH_INTERVAL_SECS):
            async with self._lock:
                if self._dirty:
                    await self._save_unlocked()

    async def _pack_and_seal_one(self, ring: int) -> bool:
        """Pack one uncompressed chunk for `ring`, seal it, and save BEFORE sending."""
        async with self._lock:
            if not self.ready or self._carrier_id is None or self._trace_key is None:
                return False
            indices = [i for i, item in enumerate(self._records) if (1 if item.get("ring") == 1 else 0) == ring]
            if not indices and not (ring == 1 and self._gap_lost > 0):
                return False

            # 1 octet compression + 18 octets chunk header = 19 octets overhead.
            budget = trace.MAX_CHUNK_BODY - 19
            packed_records: list[dict[str, Any]] = []
            consumed_indices: list[int] = []
            used_bytes = 0
            ctx_ids: dict[bytes, int] = {}
            first_ts_ms: int | None = None
            prev_ts_ms = 0

            emit_gap = ring == 1 and self._gap_lost > 0
            if emit_gap:
                gap_ts_ms = int(time.time() * 1000)
                if indices:
                    gap_ts_ms = min(gap_ts_ms, int(self._records[indices[0]]["ts_ms"]))
                first_ts_ms = gap_ts_ms
                prev_ts_ms = gap_ts_ms
                gap_rec = {
                    "kind": trace.KIND_GAP,
                    "since_ms": 0,
                    "lost": self._gap_lost,
                    "from": {"boot": 0, "uptime_ms": 0, "unix_time": self._gap_from_s},
                    "to": {"boot": 0, "uptime_ms": 0, "unix_time": self._gap_to_s},
                }
                gap_encoded = trace.encode_record(gap_rec)
                if len(gap_encoded) <= budget:
                    packed_records.append(gap_rec)
                    used_bytes += len(gap_encoded)
                else:
                    emit_gap = False

            for idx in indices:
                item = self._records[idx]
                ts_ms = int(item.get("ts_ms", 0))
                if first_ts_ms is None:
                    first_ts_ms = ts_ms
                    prev_ts_ms = ts_ms
                    since_ms = 0
                else:
                    since_ms = max(0, min(0xFFFFFFFF, ts_ms - prev_ts_ms))

                add_recs: list[dict[str, Any]] = []
                add_bytes = 0
                rec_copy = dict(item["rec"])
                rec_copy["since_ms"] = since_ms

                ctx = item.get("ctx")
                new_ctx_key: bytes | None = None
                new_ctx_id: int | None = None
                if isinstance(ctx, dict) and ctx:
                    encoded_items = trace.encode_items(ctx, 255)
                    if encoded_items:
                        cid = ctx_ids.get(encoded_items)
                        if cid is None and len(ctx_ids) < 256:
                            cid = len(ctx_ids)
                            ctx_rec = {"kind": trace.KIND_CONTEXT, "id": cid, "items": ctx}
                            ctx_encoded = trace.encode_record(ctx_rec)
                            add_recs.append(ctx_rec)
                            add_bytes += len(ctx_encoded)
                            new_ctx_key = encoded_items
                            new_ctx_id = cid
                        if cid is not None:
                            rec_copy["context"] = cid

                rec_encoded = trace.encode_record(rec_copy)
                add_recs.append(rec_copy)
                add_bytes += len(rec_encoded)

                if used_bytes + add_bytes > budget:
                    if not consumed_indices and not packed_records:
                        # Single oversized record cannot fit; drop it so it never blocks the ring.
                        consumed_indices.append(idx)
                    break

                if new_ctx_key is not None and new_ctx_id is not None:
                    ctx_ids[new_ctx_key] = new_ctx_id
                packed_records.extend(add_recs)
                used_bytes += add_bytes
                consumed_indices.append(idx)
                prev_ts_ms = max(prev_ts_ms, ts_ms)

            if not packed_records:
                for idx in reversed(consumed_indices):
                    self._records.pop(idx)
                self._recompute_ring_bytes()
                return False

            unix_time = min(0xFFFFFFFF, max(0, (first_ts_ms or 0) // 1000))
            head = {"ring": ring, "boot": 0, "uptime_ms": 0, "unix_time": unix_time}
            body = trace.pack_uncompressed(head, packed_records)
            counter = await self._take_counter_unlocked()
            if counter is None:
                return False
            frame = trace.seal_chunk(self._trace_key, self._carrier_id, counter, body)

            for idx in reversed(consumed_indices):
                self._records.pop(idx)
            self._recompute_ring_bytes()
            if emit_gap:
                self._gap_lost = 0
                self._gap_from_s = 0
                self._gap_to_s = 0
            self._pending_chunks.append({"carrier": self._carrier_id.hex(), "counter": counter, "frame": frame.hex()})
            await self._save_unlocked()
            return True

    async def _send_pending_chunks(self) -> None:
        if not self.ready or self._carrier_id is None or self._trace_key is None:
            return
        cid_hex = self._carrier_id.hex()
        batch = [c for c in self._pending_chunks if c.get("carrier") == cid_hex][: trace.MAX_BATCH_CHUNKS]
        if not batch:
            return
        try:
            payload = trace.encode_trace_batch(bytes.fromhex(c["frame"]) for c in batch)
        except ValueError:
            async with self._lock:
                self._pending_chunks = [c for c in self._pending_chunks if c not in batch]
                await self._save_unlocked()
            return

        session = async_get_clientsession(self._hass)
        try:
            async with session.post(
                self._trace_url,
                data=payload,
                headers={"Content-Type": "application/octet-stream"},
                timeout=HTTP_TIMEOUT,
            ) as response:
                status = response.status
                retry_after = response.headers.get("Retry-After")
                body = await response.read()
        except (aiohttp.ClientError, TimeoutError):
            return

        if status == 200:
            self._401_retried_owner = False
            acked: set[int] = set()
            for raw_ack in trace.decode_trace_acks(body):
                try:
                    dev, ctr = trace.open_trace_ack(self._trace_key, raw_ack)
                except Exception as error:  # noqa: BLE001
                    _LOGGER.debug("ignored trace ack that did not open (%s)", type(error).__name__)
                    continue
                if dev == self._carrier_id:
                    acked.add(ctr)
                    _LOGGER.info("trace chunk %d acknowledged", ctr)
            if acked:
                async with self._lock:
                    self._pending_chunks = [
                        c
                        for c in self._pending_chunks
                        if not (c.get("carrier") == cid_hex and c.get("counter") in acked)
                    ]
                    await self._save_unlocked()
            return

        if status == 401:
            await self._handle_chunk_401()
            return

        if status == 404:
            await self._disable_until_restart()
            _LOGGER.info("Sunspot device server does not accept traces yet; recording off until restart")
            return

        if status == 429:
            delay = FLUSH_INTERVAL_SECS
            if retry_after:
                try:
                    delay = max(1, min(3600, int(retry_after)))
                except ValueError:
                    pass
            self._retry_after = self._hass.loop.time() + delay
            return

        if status == 400:
            async with self._lock:
                self._pending_chunks = [c for c in self._pending_chunks if c not in batch]
                await self._save_unlocked()

    async def _handle_chunk_401(self) -> None:
        """On 401 for our own chunk: ask the owning family once more, then move to the next family."""
        if self._owner is None or self._stopped:
            return
        if not self._401_retried_owner:
            self._401_retried_owner = True
            old_id = self._carrier_id
            old_key = self._carrier_key
            res = await self._register_owner(self._owner)
            if res == "ok":
                if self._carrier_id == old_id and self._carrier_key == old_key and self._pending_chunks:
                    await self._send_pending_chunks()
                return
            if res in ("disabled", "error"):
                return
        if await self._advance_to_next_family():
            await self._register_current_or_next()

    @callback
    def take_collar_piece(
        self,
        ieee: str,
        piece: bytes,
        deliver_ack: Callable[[bytes], Awaitable[bool]],
    ) -> None:
        """Reassemble 0x0101 pieces per collar (up to two at once) and forward completed chunks once."""
        if self._stopped:
            return
        parsed = trace.parse_trace_piece(piece)
        if parsed is None:
            return
        counter, offset, total, payload = parsed
        now = self._hass.loop.time()

        # Drop stale reassemblies (60 s without a piece).
        for key in [k for k, p in self._reassemblies.items() if now - p.last_at > PIECE_TIMEOUT_SECS]:
            del self._reassemblies[key]

        partial = self._reassemblies.get(ieee)
        if offset == 0:
            if partial is None and len(self._reassemblies) >= MAX_REASSEMBLIES:
                return
            partial = _PartialChunk(counter=counter, total=total, buf=bytearray(payload), last_at=now)
            self._reassemblies[ieee] = partial
        else:
            if partial is None or partial.counter != counter or partial.total != total:
                return
            if offset < len(partial.buf):
                if offset + len(payload) <= len(partial.buf):
                    # Duplicate piece already held: ignore.
                    return
                del self._reassemblies[ieee]
                return
            if offset > len(partial.buf):
                # Hole in offsets: drop the partial chunk.
                del self._reassemblies[ieee]
                return
            partial.buf.extend(payload)
            partial.last_at = now

        if len(partial.buf) == partial.total:
            del self._reassemblies[ieee]
            chunk = bytes(partial.buf)
            if len(chunk) < 30 or chunk[0] != trace.FRAME_CHUNK:
                return
            (hdr_counter,) = struct.unpack("<I", chunk[9:13])
            if hdr_counter != counter:
                return
            self._start(self._forward_collar_chunk(ieee, chunk, deliver_ack))

    async def _forward_collar_chunk(
        self,
        ieee: str,
        chunk: bytes,
        deliver_ack: Callable[[bytes], Awaitable[bool]],
    ) -> None:
        """Forward one completed collar chunk to POST /v1/trace once and deliver its 0x22 ack."""
        if self._stopped:
            return
        now = self._hass.loop.time()
        if self._collar_404_at is not None and now - self._collar_404_at < COLLAR_404_BACKOFF_SECS:
            return
        try:
            payload = trace.encode_trace_batch([chunk])
        except ValueError:
            return
        session = async_get_clientsession(self._hass)
        try:
            async with session.post(
                self._trace_url,
                data=payload,
                headers={"Content-Type": "application/octet-stream"},
                timeout=HTTP_TIMEOUT,
            ) as response:
                if response.status == 404:
                    self._collar_404_at = self._hass.loop.time()
                    return
                if response.status != 200:
                    return
                body = await response.read()
        except (aiohttp.ClientError, TimeoutError):
            return
        acks = trace.decode_trace_acks(body)
        if not acks or acks[0][0] != trace.FRAME_ACK:
            return
        try:
            await deliver_ack(acks[0])
        except Exception as error:  # noqa: BLE001
            _LOGGER.debug("%s: trace ack delivery failed: %r", ieee, error)
