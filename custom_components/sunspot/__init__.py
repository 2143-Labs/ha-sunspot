"""Passes the collar's sealed messages to our server, and its replies back.

Home Assistant cannot read either: only the collar and the server have the key.
"""

import logging
from collections.abc import Callable

import aiohttp
import zigpy.types as t
from homeassistant.components.zha.helpers import get_zha_gateway
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import dt as dt_util
from zigpy.exceptions import ZigbeeException
from zigpy.zcl.foundation import Status

from .const import CLUSTER, CONF_SERVER, DOMAIN, ENDPOINT, PIECE, SIGNAL_SENT, TRIES

_LOGGER = logging.getLogger(__name__)

type SunspotConfigEntry = ConfigEntry[Relay]


class Relay:
    """One message at a time for each collar."""

    def __init__(self, hass: HomeAssistant, server: str) -> None:
        """Relay to this server."""
        self._hass = hass
        self._url = f"{server}/v1/messages?settings=1"
        self._sending: dict[str, bytes] = {}
        self._next: dict[str, bytes] = {}
        self._trouble: dict[str, str] = {}

    @callback
    def take(self, ieee: str, message: bytes, start: Callable) -> None:
        """Send this message once the one before it is done."""
        if ieee not in self._sending:
            self._sending[ieee] = message
            start(self._run(ieee))
        elif self._sending[ieee] != message:
            self._next[ieee] = message

    async def _run(self, ieee: str) -> None:
        try:
            while True:
                await self._relay(ieee, self._sending[ieee])
                if ieee not in self._next:
                    return
                self._sending[ieee] = self._next.pop(ieee)
        finally:
            del self._sending[ieee]

    async def _relay(self, ieee: str, message: bytes) -> None:
        """Anything that fails here is repeated by the collar itself."""
        try:
            async with async_get_clientsession(self._hass).post(
                self._url,
                data=message,
                headers={"Content-Type": "application/octet-stream"},
                timeout=aiohttp.ClientTimeout(total=30),
            ) as response:
                if response.status != 200:
                    self._failed(ieee, f"the server refused a message with status {response.status}")
                    return
                reply = await response.read()
        except (aiohttp.ClientError, TimeoutError) as error:
            self._failed(ieee, f"the server could not be reached ({type(error).__name__})")
            return
        if not await self._deliver(ieee, reply):
            self._failed(ieee, "the collar did not take the server's reply")
            return
        if self._trouble.pop(ieee, None):
            _LOGGER.info("%s: messages reach the server again", ieee)
        async_dispatcher_send(self._hass, SIGNAL_SENT, ieee, dt_util.utcnow())

    async def _deliver(self, ieee: str, reply: bytes) -> bool:
        device = get_zha_gateway(self._hass).get_device(t.EUI64.convert(ieee))
        if device is None:
            return False
        cluster = device.device.endpoints[ENDPOINT].in_clusters[CLUSTER]
        # A piece whose answer got lost cannot be repeated alone: the collar has
        # moved on. Offset 0 always starts over.
        for _ in range(TRIES):
            try:
                for offset in range(0, len(reply), PIECE):
                    answer = await cluster.deliver(offset, len(reply), t.LVBytes(reply[offset : offset + PIECE]))
                    if answer.status != Status.SUCCESS:
                        break
                else:
                    return True
            except (ZigbeeException, TimeoutError) as error:
                _LOGGER.debug("%s: a piece did not arrive: %r", ieee, error)
        return False

    def _failed(self, ieee: str, trouble: str) -> None:
        # once, not at every one of the collar's repeats
        if self._trouble.get(ieee) != trouble:
            self._trouble[ieee] = trouble
            _LOGGER.warning("%s: %s; the collar will try again", ieee, trouble)


async def async_setup_entry(hass: HomeAssistant, entry: SunspotConfigEntry) -> bool:
    """Listen for what the quirk passes on."""
    relay = entry.runtime_data = Relay(hass, entry.data[CONF_SERVER])
    await hass.config_entries.async_forward_entry_setups(entry, [Platform.SENSOR])

    @callback
    def from_collar(event: Event) -> None:
        if event.data.get("cluster_id") == CLUSTER and event.data.get("command") == "outbox":
            relay.take(
                event.data["device_ieee"],
                bytes.fromhex(event.data["args"]["message"]),
                lambda job: entry.async_create_background_task(hass, job, f"{DOMAIN} relay"),
            )

    entry.async_on_unload(hass.bus.async_listen("zha_event", from_collar))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: SunspotConfigEntry) -> bool:
    """Stop."""
    return await hass.config_entries.async_unload_platforms(entry, [Platform.SENSOR])
