"""Passes the collar's and base station's sealed messages to our server, and replies back.

Home Assistant cannot read either: only the collar and the server have the key.
"""

import asyncio
import logging
import struct
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import dt as dt_util

from . import path, trace
from .const import CLUSTER, CONF_SERVER, DOMAIN, ENDPOINT, PIECE, SIGNAL_SENT, SUBENTRY_FAMILY, TRIES
from .coordinator import FamilyCoordinator
from .lan import Lan
from .recorder import (
    TraceRecorder,
    async_remove_trace_store,
    response_protocol,
    response_sockets,
    target_from_url,
)

_LOGGER = logging.getLogger(__name__)


@dataclass
class Runtime:
    """What the config entry owns."""

    relay: "Relay"
    lan: Lan | None = None
    # the identity each base station over Zigbee last named in a message of its own
    base_identities: dict[str, bytes] = field(default_factory=dict)
    # one coordinator for each linked family subentry
    families: dict[str, FamilyCoordinator] = field(default_factory=dict)
    recorder: TraceRecorder | None = None


type SunspotConfigEntry = ConfigEntry[Runtime]


def _zha_loaded(hass: HomeAssistant) -> bool:
    return bool(hass.config_entries.async_loaded_entries("zha"))


def _zha_device(hass: HomeAssistant, ieee: str):
    """The ZHA device for this IEEE, when ZHA is loaded and knows it."""
    if not _zha_loaded(hass):
        return None
    try:
        import zigpy.types as t
        from homeassistant.components.zha.helpers import get_zha_gateway

        return get_zha_gateway(hass).get_device(t.EUI64.convert(ieee))
    except (ImportError, ValueError, AttributeError):
        return None


def _zha_stops(hass: HomeAssistant, ieee: str, message: bytes, identities: dict[str, bytes]) -> list[bytes]:
    """Home Assistant's stop, with the base's before it when a base carried the message."""
    device = _zha_device(hass, ieee)
    own = path.base_identity(message)
    if own is not None:
        identities[ieee] = own
    stops = []
    if getattr(device, "model", None) == "sunspot-base" and own is None:
        name = identities.get(ieee)
        stops.append(path.stop(path.KIND_BASE, path.LINK_ZIGBEE, None, None, None, name))
    signal = getattr(device, "rssi", None)
    quality = getattr(device, "lqi", None)
    stops.append(path.stop(path.KIND_HOME_ASSISTANT, path.LINK_ZIGBEE, None, signal, quality, None))
    return stops


def _deliver_lock(hass: HomeAssistant, ieee: str) -> asyncio.Lock:
    """One lock per Zigbee device so a trace acknowledgement never cuts into a reply."""
    locks = hass.data.setdefault(f"{DOMAIN}_deliver_locks", {})
    lock = locks.get(ieee)
    if lock is None:
        lock = asyncio.Lock()
        locks[ieee] = lock
    return lock


def _stop_facts(stops: list[bytes] | None) -> tuple[int, int | None, int | None]:
    """Extract (link, signal, quality) from Home Assistant's own last stop."""
    try:
        if not stops or len(stops[-1]) < 6:
            return trace.LINK_ZIGBEE, None, None
        own = stops[-1]
        link = own[1]
        raw_signal = struct.unpack("<b", own[4:5])[0]
        signal = None if raw_signal == path.UNKNOWN_SIGNAL else raw_signal
        raw_quality = own[5]
        quality = None if raw_quality == path.UNKNOWN_QUALITY else raw_quality
        return link, signal, quality
    except (IndexError, TypeError, ValueError, struct.error):
        return trace.LINK_ZIGBEE, None, None


class ZhaWay:
    """Sends a reply or trace acknowledgement to a collar, or a base station, over Zigbee."""

    def __init__(self, hass: HomeAssistant, ieee: str, recorder: TraceRecorder | None = None) -> None:
        self._hass = hass
        self._ieee = ieee
        self._recorder = recorder
        self.identifier = ("zha", ieee)
        self.config_entry_id: str | None = None
        if _zha_loaded(hass):
            try:
                from homeassistant.components.zha.helpers import get_config_entry

                self.config_entry_id = get_config_entry(hass).entry_id
            except (ImportError, ValueError, AttributeError):
                pass

    def _record_piece(
        self,
        payload: bytes,
        size: int,
        result: int,
        *,
        tries: int | None = None,
        status: int | None = None,
    ) -> None:
        if self._recorder is None:
            return
        try:
            header = trace.message_header(payload)
            msg = (header[0], header[2]) if header is not None else None
            dev = header[1] if header is not None else (payload[1:9] if len(payload) >= 9 else None)
            self._recorder.record(
                kind=trace.KIND_SENT,
                link=trace.LINK_ZIGBEE,
                result=result,
                message=msg,
                device=dev,
                size=size,
                tries=tries,
                status=status,
            )
        except Exception as error:  # noqa: BLE001
            _LOGGER.debug("trace piece record failed (%s)", type(error).__name__)

    async def __call__(self, reply: bytes) -> bool:
        if not _zha_loaded(self._hass):
            return False
        import zigpy.types as t
        from homeassistant.components.zha.helpers import get_zha_gateway
        from zigpy.exceptions import ZigbeeException
        from zigpy.zcl.foundation import Status

        device = get_zha_gateway(self._hass).get_device(t.EUI64.convert(self._ieee))
        if device is None:
            return False
        cluster = device.device.endpoints[ENDPOINT].in_clusters[CLUSTER]
        # A piece whose answer got lost cannot be repeated alone: the collar has
        # moved on. Offset 0 always starts over.
        async with _deliver_lock(self._hass, self._ieee):
            for attempt in range(1, TRIES + 1):
                piece_len = 0
                try:
                    for offset in range(0, len(reply), PIECE):
                        chunk = reply[offset : offset + PIECE]
                        piece_len = len(chunk)
                        answer = await cluster.deliver(offset, len(reply), t.LVBytes(chunk))
                        if answer.status != Status.SUCCESS:
                            self._record_piece(
                                reply,
                                piece_len,
                                trace.RESULT_REFUSED,
                                tries=attempt,
                                status=int(answer.status),
                            )
                            break
                        self._record_piece(reply, piece_len, trace.RESULT_ACKNOWLEDGED, tries=attempt)
                    else:
                        return True
                except (ZigbeeException, TimeoutError) as error:
                    self._record_piece(reply, piece_len or len(reply), trace.RESULT_NO_ACK, tries=attempt)
                    _LOGGER.debug("%s: a piece did not arrive: %r", self._ieee, error)
        return False

    async def deliver_trace_ack(self, ack: bytes) -> bool:
        """Send one 30-octet 0x22 trace acknowledgement without cutting into a reply."""
        if not _zha_loaded(self._hass):
            return False
        import zigpy.types as t
        from homeassistant.components.zha.helpers import get_zha_gateway
        from zigpy.exceptions import ZigbeeException
        from zigpy.zcl.foundation import Status

        device = get_zha_gateway(self._hass).get_device(t.EUI64.convert(self._ieee))
        if device is None:
            return False
        cluster = device.device.endpoints[ENDPOINT].in_clusters[CLUSTER]
        async with _deliver_lock(self._hass, self._ieee):
            try:
                answer = await cluster.deliver(0, len(ack), t.LVBytes(ack))
                if answer.status == Status.SUCCESS:
                    self._record_piece(ack, len(ack), trace.RESULT_ACKNOWLEDGED, tries=1)
                    return True
                self._record_piece(ack, len(ack), trace.RESULT_REFUSED, tries=1, status=int(answer.status))
                return False
            except (ZigbeeException, TimeoutError) as error:
                self._record_piece(ack, len(ack), trace.RESULT_NO_ACK, tries=1)
                _LOGGER.debug("%s: trace ack did not arrive: %r", self._ieee, error)
                return False


@dataclass
class _Waiting:
    """One message waiting to be sent."""

    message: bytes
    deliver: Callable[[bytes], Awaitable[bool]]
    stops: list[bytes] | None
    taken_at: float


class Relay:
    """One message at a time for each collar or base station."""

    def __init__(self, hass: HomeAssistant, server: str, recorder: TraceRecorder | None = None) -> None:
        """Relay to this server."""
        self._hass = hass
        self._url = f"{server}/v1/messages?settings=1"
        self._target = target_from_url(self._url)
        self._recorder = recorder
        self._sending: dict[str, _Waiting] = {}
        self._next: dict[str, _Waiting] = {}
        self._trouble: dict[str, str] = {}

    def _record_safe(self, **kwargs) -> None:
        if self._recorder is None:
            return
        try:
            self._recorder.record(**kwargs)
        except Exception as error:  # noqa: BLE001
            _LOGGER.debug("trace record failed (%s)", type(error).__name__)

    def _set_prev_rtt_safe(self, millis: int, result: int) -> None:
        if self._recorder is None:
            return
        try:
            self._recorder.set_prev_rtt(millis, result)
        except Exception as error:  # noqa: BLE001
            _LOGGER.debug("trace rtt update failed (%s)", type(error).__name__)

    @callback
    def take(
        self,
        key: str,
        message: bytes,
        deliver: Callable[[bytes], Awaitable[bool]],
        start: Callable,
        stops: list[bytes] | None = None,
    ) -> None:
        """Send this message once the one before it is done; stops end with Home Assistant's own."""
        waiting = _Waiting(message, deliver, stops, self._hass.loop.time())
        link, signal, quality = _stop_facts(stops)
        header = trace.message_header(message)
        self._record_safe(
            kind=trace.KIND_RECEIVED,
            link=link,
            result=trace.RESULT_ACKNOWLEDGED,
            message=(header[0], header[2]) if header is not None else None,
            device=header[1] if header is not None else None,
            size=len(message),
            signal=signal,
            quality=quality,
        )
        if key not in self._sending:
            self._sending[key] = waiting
            start(self._run(key))
        elif self._sending[key].message != message:
            old = self._next.get(key)
            if old is not None and old.message != message:
                old_link, _, _ = _stop_facts(old.stops)
                old_hdr = trace.message_header(old.message)
                self._record_safe(
                    kind=trace.KIND_DROPPED,
                    link=old_link,
                    result=trace.RESULT_REPLACED,
                    message=(old_hdr[0], old_hdr[2]) if old_hdr is not None else None,
                    device=old_hdr[1] if old_hdr is not None else None,
                    size=len(old.message),
                )
            self._next[key] = waiting

    async def _run(self, key: str) -> None:
        try:
            while True:
                await self._relay(key, self._sending[key])
                if key not in self._next:
                    return
                self._sending[key] = self._next.pop(key)
        finally:
            del self._sending[key]

    async def _relay(self, key: str, waiting: _Waiting) -> None:
        """Anything that fails here is repeated by the collar itself."""
        headers = {"Content-Type": "application/octet-stream"}
        now = self._hass.loop.time()
        held_secs = max(0.0, now - waiting.taken_at)
        if waiting.stops:
            stops = (*waiting.stops[:-1], path.with_held(waiting.stops[-1], int(held_secs)))
            headers["Sunspot-Path"] = path.encode(stops).hex()
        if self._recorder is not None:
            try:
                link, signal, quality = _stop_facts(waiting.stops)
                hop = await self._recorder.async_seal_hop(
                    waiting.message,
                    link=link,
                    held_ms=int(held_secs * 1000),
                    waiting=len(self._next),
                    signal=signal,
                    quality=quality,
                )
                if hop is not None:
                    headers["Sunspot-Hops"] = hop.hex()
            except Exception as error:  # noqa: BLE001
                _LOGGER.debug("trace hop failed (%s)", type(error).__name__)

        header = trace.message_header(waiting.message)
        msg_info = (header[0], header[2]) if header is not None else None
        dev_info = header[1] if header is not None else None
        started = self._hass.loop.time()
        try:
            async with async_get_clientsession(self._hass).post(
                self._url,
                data=waiting.message,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=30),
            ) as response:
                own_sock, remote_sock = response_sockets(response)
                proto = response_protocol(response)
                status = response.status
                reply = await response.read() if status == 200 else b""
        except aiohttp.ClientConnectorDNSError as error:
            rtt_ms = max(0, int((self._hass.loop.time() - started) * 1000))
            self._set_prev_rtt_safe(rtt_ms, trace.RESULT_NAME_NOT_FOUND)
            self._record_safe(
                kind=trace.KIND_SENT,
                link=trace.LINK_INTERNET,
                result=trace.RESULT_NAME_NOT_FOUND,
                message=msg_info,
                device=dev_info,
                size=len(waiting.message),
                round_trip_ms=rtt_ms,
                context={"target": self._target} if self._target else None,
            )
            self._failed(key, f"the server could not be reached ({type(error).__name__})")
            return
        except (aiohttp.ClientError, TimeoutError) as error:
            rtt_ms = max(0, int((self._hass.loop.time() - started) * 1000))
            self._set_prev_rtt_safe(rtt_ms, trace.RESULT_NO_ANSWER)
            self._record_safe(
                kind=trace.KIND_SENT,
                link=trace.LINK_INTERNET,
                result=trace.RESULT_NO_ANSWER,
                message=msg_info,
                device=dev_info,
                size=len(waiting.message),
                round_trip_ms=rtt_ms,
                context={"target": self._target} if self._target else None,
            )
            self._failed(key, f"the server could not be reached ({type(error).__name__})")
            return

        rtt_ms = max(0, int((self._hass.loop.time() - started) * 1000))
        req_result = trace.RESULT_ACKNOWLEDGED if status == 200 else trace.RESULT_REFUSED
        self._set_prev_rtt_safe(rtt_ms, req_result)
        ctx: dict[str, object] = {}
        if own_sock is not None:
            ctx["own_socket"] = own_sock
        if remote_sock is not None:
            ctx["remote_socket"] = remote_sock
        if self._target is not None:
            ctx["target"] = self._target
        if proto is not None:
            ctx["protocol"] = proto
        self._record_safe(
            kind=trace.KIND_SENT,
            link=trace.LINK_INTERNET,
            result=req_result,
            message=msg_info,
            device=dev_info,
            size=len(waiting.message),
            round_trip_ms=rtt_ms,
            status=status,
            context=ctx or None,
        )
        if status != 200:
            self._failed(key, f"the server refused a message with status {status}")
            return
        if not await waiting.deliver(reply):
            self._failed(key, "the collar did not take the server's reply")
            return
        if self._trouble.pop(key, None):
            _LOGGER.info("%s: messages reach the server again", key)
        async_dispatcher_send(
            self._hass,
            SIGNAL_SENT,
            key,
            dt_util.utcnow(),
            getattr(waiting.deliver, "identifier", None),
            getattr(waiting.deliver, "config_entry_id", None),
        )

    def _failed(self, key: str, trouble: str) -> None:
        # once, not at every one of the collar's repeats
        if self._trouble.get(key) != trouble:
            self._trouble[key] = trouble
            _LOGGER.warning("%s: %s; the collar will try again", key, trouble)


def _platforms(runtime: Runtime) -> list[Platform]:
    platforms = [Platform.SENSOR]
    if runtime.families:
        platforms.extend([Platform.DEVICE_TRACKER, Platform.BINARY_SENSOR])
    return platforms


async def async_setup_entry(hass: HomeAssistant, entry: SunspotConfigEntry) -> bool:
    """Listen for what the quirk passes on, poll base stations over UDP, and read linked families."""

    def start(job):
        return entry.async_create_background_task(hass, job, f"{DOMAIN} relay")

    recorder = TraceRecorder(hass, entry, entry.data[CONF_SERVER], start)
    await recorder.async_load()
    runtime = entry.runtime_data = Runtime(Relay(hass, entry.data[CONF_SERVER], recorder), recorder=recorder)
    for subentry in entry.get_subentries_of_type(SUBENTRY_FAMILY):
        runtime.families[subentry.subentry_id] = FamilyCoordinator(hass, entry, subentry)
    for coordinator in runtime.families.values():
        await coordinator.async_refresh()
    entry.async_on_unload(entry.add_update_listener(_reload_on_subentry_change))
    await hass.config_entries.async_forward_entry_setups(entry, _platforms(runtime))

    @callback
    def from_collar(event: Event) -> None:
        if event.data.get("cluster_id") != CLUSTER:
            return
        command = event.data.get("command")
        if command == "outbox":
            ieee = event.data["device_ieee"]
            message = bytes.fromhex(event.data["args"]["message"])
            runtime.relay.take(
                ieee,
                message,
                ZhaWay(hass, ieee, recorder),
                start,
                _zha_stops(hass, ieee, message, runtime.base_identities),
            )
        elif command == "trace":
            ieee = event.data["device_ieee"]
            piece_hex = event.data.get("args", {}).get("piece")
            if not isinstance(piece_hex, str) or not piece_hex:
                return
            try:
                piece = bytes.fromhex(piece_hex)
            except ValueError:
                return
            way = ZhaWay(hass, ieee, recorder)
            recorder.take_collar_piece(ieee, piece, way.deliver_trace_ack)

    entry.async_on_unload(hass.bus.async_listen("zha_event", from_collar))
    runtime.lan = Lan(hass, runtime.relay, start, recorder)
    runtime.lan.start()
    recorder.start()
    return True


async def _reload_on_subentry_change(hass: HomeAssistant, entry: SunspotConfigEntry) -> None:
    """Rebuild coordinators and entities after a family is added, changed or removed."""
    hass.config_entries.async_schedule_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: SunspotConfigEntry) -> bool:
    """Stop."""
    runtime = entry.runtime_data
    if runtime.lan is not None:
        runtime.lan.stop()
    if runtime.recorder is not None:
        await runtime.recorder.async_unload()
    for coordinator in runtime.families.values():
        await coordinator.async_shutdown()
    return await hass.config_entries.async_unload_platforms(entry, _platforms(runtime))


async def async_remove_entry(hass: HomeAssistant, entry: SunspotConfigEntry) -> None:
    """Remove the private trace store when the integration is deleted."""
    await async_remove_trace_store(hass)
