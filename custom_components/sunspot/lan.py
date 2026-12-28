"""Relays a base station's sealed messages over UDP (contracts/device/base.md, section 6).

Home Assistant always speaks first: it polls each base it finds through Matter every
5 s, and the base answers with the message in flight, if any.
"""

import asyncio
import ipaddress
import logging
import secrets
import socket
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_track_time_interval

from . import path, trace
from .recorder import socket_info

_LOGGER = logging.getLogger(__name__)

PORT = 2144
POLL_SECS = 5
DISCOVER_SECS = 60
# how long a base's answer holds the poll back to the address that answered
ANSWER_TIMEOUT = 15.0
VENDOR = "2143 Labs"
PRODUCT = "Sunspot base station"

POLL = 0xB0
ANSWER = 0xB1
REPLY = 0xB2
MAX_DATAGRAM = 1200
MIN_MESSAGE = 30


class _Endpoint(asyncio.DatagramProtocol):
    """One socket of a base: its protocol."""

    def __init__(self, lan: "Lan", base: "_Base", family: int) -> None:
        self.lan = lan
        self.base = base
        self.family = family
        self.transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport

    def connection_lost(self, exc: Exception | None) -> None:
        self.transport = None

    def datagram_received(self, data: bytes, addr: tuple) -> None:
        self.lan._received(self.base, self, data, addr)

    def error_received(self, exc: Exception) -> None:
        _LOGGER.debug("a base (%s) address did not answer: %r", self.base.identifier, exc)


@dataclass
class _Base:
    """What we know about one base station."""

    node_id: int
    identifier: tuple[str, str]
    config_entry_id: str
    addresses: list[str] = field(default_factory=list)
    active: str | None = None
    answered_at: float = 0.0
    endpoints: dict[int, _Endpoint] = field(default_factory=dict)


class _Reply:
    """Sends the server's reply back to the base as one 0xB2 datagram."""

    def __init__(
        self,
        lan: "Lan",
        base: _Base,
        endpoint: _Endpoint,
        addr: tuple,
        base_identity: bytes | None = None,
    ) -> None:
        self._lan = lan
        self._endpoint = endpoint
        self._addr = addr
        self._base_identity = base_identity
        self.identifier = base.identifier
        self.config_entry_id = base.config_entry_id

    def _record(self, reply: bytes, result: int, size: int) -> None:
        recorder = self._lan._recorder
        if recorder is None:
            return
        try:
            header = trace.message_header(reply)
            msg = (header[0], header[2]) if header is not None else None
            dev = header[1] if header is not None else self._base_identity
            own = None
            if self._endpoint.transport is not None:
                own = socket_info(self._endpoint.transport.get_extra_info("sockname"))
            remote = socket_info(self._addr)
            ctx = {}
            if own is not None:
                ctx["own_socket"] = own
            if remote is not None:
                ctx["remote_socket"] = remote
            recorder.record(
                kind=trace.KIND_SENT,
                link=trace.LINK_HOME_NETWORK,
                result=result,
                message=msg,
                device=dev,
                size=size,
                context=ctx or None,
            )
        except Exception as error:  # noqa: BLE001
            _LOGGER.debug("trace reply record failed (%s)", type(error).__name__)

    async def __call__(self, reply: bytes) -> bool:
        if len(reply) + 5 > MAX_DATAGRAM:
            self._record(reply, trace.RESULT_TOO_LONG, len(reply) + 5)
            return False
        if self._endpoint.transport is None:
            self._record(reply, trace.RESULT_RADIO_ERROR, len(reply) + 5)
            return False
        try:
            self._endpoint.transport.sendto(
                bytes([REPLY]) + self._lan._token + reply,
                self._addr,
            )
        except OSError:
            self._record(reply, trace.RESULT_RADIO_ERROR, len(reply) + 5)
            return False
        self._record(reply, trace.RESULT_SENT_NO_ACK, len(reply) + 5)
        return True


def _usable(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    return not (ip.version == 6 and ip.is_link_local)


def _matter_entry(hass: HomeAssistant):
    entries = hass.config_entries.async_loaded_entries("matter")
    return entries[0] if entries else None


class Lan:
    """Polls the base stations Matter knows, and relays their messages."""

    def __init__(self, hass: HomeAssistant, relay, start: Callable, recorder=None) -> None:
        self._hass = hass
        self._relay = relay
        self._start = start
        self._recorder = recorder if recorder is not None else getattr(relay, "_recorder", None)
        self._token = secrets.randbits(32).to_bytes(4, "little")
        self._bases: dict[int, _Base] = {}
        self._unsubs: list[Callable[[], None]] = []
        self._stopped = False
        self._notice: str | None = None

    def start(self) -> None:
        """Start discovery and polling."""
        self._stopped = False
        self._unsubs.append(async_track_time_interval(self._hass, self._discover, timedelta(seconds=DISCOVER_SECS)))
        self._unsubs.append(async_track_time_interval(self._hass, self._poll, timedelta(seconds=POLL_SECS)))
        self._start(self._discover())

    @callback
    def stop(self) -> None:
        """Stop timers, sockets and tasks."""
        self._stopped = True
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        for base in list(self._bases.values()):
            self._close(base)
        self._bases.clear()

    def _notice_once(self, message: str, error: Exception | None = None) -> None:
        if self._notice != message:
            self._notice = message
            if error is None:
                _LOGGER.info(message)
            else:
                _LOGGER.warning("%s (%r); only Zigbee messages are relayed", message, error)

    def _close(self, base: _Base) -> None:
        for endpoint in base.endpoints.values():
            if endpoint.transport is not None:
                endpoint.transport.close()
        base.endpoints.clear()

    def _remove(self, base: _Base) -> None:
        self._close(base)

    async def _discover(self, _now=None) -> None:
        """Find the base stations among Matter's nodes."""
        if self._stopped:
            return
        entry = _matter_entry(self._hass)
        if entry is None:
            self._notice_once("The Matter integration is not loaded; only Zigbee messages are relayed")
            for base in list(self._bases.values()):
                self._remove(base)
            self._bases.clear()
            return
        try:
            from homeassistant.components.matter.helpers import get_matter, get_node_device_identifier
        except (ImportError, AttributeError) as error:
            self._notice_once("The Matter integration's helpers changed", error)
            for base in list(self._bases.values()):
                self._remove(base)
            self._bases.clear()
            return
        try:
            client = get_matter(self._hass).matter_client
            server_info = client.server_info
            nodes = client.get_nodes()
            get_ip_addresses = client.get_node_ip_addresses
        except (AttributeError, IndexError, TypeError) as error:
            self._notice_once("The Matter integration's helpers changed", error)
            for base in list(self._bases.values()):
                self._remove(base)
            self._bases.clear()
            return
        self._notice = None

        seen: set[int] = set()
        for node in nodes:
            info = getattr(node, "device_info", None)
            if (
                info is None
                or getattr(info, "vendorName", None) != VENDOR
                or getattr(info, "productName", None) != PRODUCT
            ):
                continue
            node_id = node.node_id
            # one that is known keeps its old addresses if this fails
            seen.add(node_id)
            try:
                addresses = await get_ip_addresses(node_id)
            except Exception as error:  # noqa: BLE001
                _LOGGER.debug("no addresses for base node %s: %r", node_id, error)
                continue
            if self._stopped:
                return
            addresses = [address for address in addresses or [] if _usable(address)]
            identifier = get_node_device_identifier(server_info, node_id)
            if node_id in self._bases:
                base = self._bases[node_id]
                base.identifier = identifier
                base.config_entry_id = entry.entry_id
                base.addresses = addresses
                if base.active not in addresses:
                    base.active = None
            else:
                await self._add(node_id, identifier, entry.entry_id, addresses)

        for node_id in list(self._bases):
            if node_id not in seen:
                self._remove(self._bases.pop(node_id))

    async def _add(self, node_id: int, identifier: tuple[str, str], entry_id: str, addresses: list[str]) -> None:
        base = _Base(node_id=node_id, identifier=identifier, config_entry_id=entry_id, addresses=addresses)
        self._bases[node_id] = base
        for family in (socket.AF_INET, socket.AF_INET6):
            try:
                endpoint = await self._open(base, family)
            except OSError as error:
                _LOGGER.debug("no socket family %s for base %s: %r", family, identifier, error)
                continue
            if self._stopped:
                for each in (*base.endpoints.values(), endpoint):
                    if each.transport is not None:
                        each.transport.close()
                return
            base.endpoints[family] = endpoint

    async def _open(self, base: _Base, family: int) -> _Endpoint:
        loop = self._hass.loop
        sock = socket.socket(family, socket.SOCK_DGRAM)
        try:
            if family == socket.AF_INET6:
                sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                sock.bind(("::", 0))
            else:
                sock.bind(("0.0.0.0", 0))
            sock.setblocking(False)
            endpoint = _Endpoint(self, base, family)
            await loop.create_datagram_endpoint(lambda: endpoint, sock=sock)
        except OSError:
            sock.close()
            raise
        return endpoint

    @callback
    def _poll(self, _now=None) -> None:
        """Ask every base whether it has a message."""
        if self._stopped:
            return
        now = self._hass.loop.time()
        for base in self._bases.values():
            if not base.addresses:
                continue
            if base.active is not None and base.active in base.addresses and now - base.answered_at <= ANSWER_TIMEOUT:
                targets = [base.active]
            else:
                base.active = None
                targets = base.addresses
            for address in targets:
                endpoint = base.endpoints.get(socket.AF_INET6 if ":" in address else socket.AF_INET)
                if endpoint is None or endpoint.transport is None:
                    continue
                try:
                    endpoint.transport.sendto(bytes([POLL]) + self._token, (address, PORT))
                except OSError as error:
                    _LOGGER.debug("could not poll a base address: %r", error)

    @callback
    def _received(self, base: _Base, endpoint: _Endpoint, data: bytes, addr: tuple) -> None:
        if not data or data[0] != ANSWER or len(data) < 13 or len(data) > MAX_DATAGRAM:
            return
        if data[1:5] != self._token:
            return
        identity = data[5:13]
        message = data[13:]
        if message and len(message) < MIN_MESSAGE:
            return
        matched = next((address for address in base.addresses if _same(address, addr[0])), None)
        if matched is not None:
            base.active = matched
        base.answered_at = self._hass.loop.time()
        if not message:
            return
        stops = []
        if path.base_identity(message) is None:
            stops.append(path.stop(path.KIND_BASE, path.LINK_ZIGBEE, None, None, None, identity))
        stops.append(path.stop(path.KIND_HOME_ASSISTANT, path.LINK_HOME_NETWORK, None, None, None, None))
        self._relay.take(
            identity.hex(),
            message,
            _Reply(self, base, endpoint, (addr[0], addr[1]), identity),
            self._start,
            stops,
        )


def _same(address: str, other: str) -> bool:
    try:
        return ipaddress.ip_address(address.split("%", 1)[0]) == ipaddress.ip_address(other.split("%", 1)[0])
    except ValueError:
        return False
