"""When a collar's message last reached our server."""

from datetime import datetime

from homeassistant.components.sensor import RestoreSensor, SensorDeviceClass
from homeassistant.components.zha.helpers import get_config_entry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import SunspotConfigEntry
from .const import SIGNAL_SENT

SUFFIX = "-last_sent"


async def async_setup_entry(
    hass: HomeAssistant, entry: SunspotConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """One for each collar seen before, and for each new one."""
    known = {
        entity.unique_id.removesuffix(SUFFIX)
        for entity in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    }
    async_add_entities(LastSent(hass, ieee) for ieee in known)

    @callback
    def sent(ieee: str, at: datetime) -> None:
        if ieee not in known:
            known.add(ieee)
            async_add_entities([LastSent(hass, ieee, at)])

    entry.async_on_unload(async_dispatcher_connect(hass, SIGNAL_SENT, sent))


class LastSent(RestoreSensor):
    """Shown with the collar's own entities."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "last_sent"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, hass: HomeAssistant, ieee: str, at: datetime | None = None) -> None:
        """For this collar."""
        self._ieee = ieee
        self._attr_unique_id = f"{ieee}{SUFFIX}"
        self._attr_native_value = at
        # ZHA's own device, so that this shows up with the collar's settings
        self.device_entry = dr.async_get(hass).async_get_device_by_identifier(
            ("zha", ieee), get_config_entry(hass).entry_id
        )

    async def async_added_to_hass(self) -> None:
        """Take up the old value, and listen for new ones."""
        if self._attr_native_value is None and (last := await self.async_get_last_sensor_data()):
            self._attr_native_value = last.native_value
        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL_SENT, self._sent))

    @callback
    def _sent(self, ieee: str, at: datetime) -> None:
        if ieee == self._ieee:
            self._attr_native_value = at
            self.async_write_ha_state()
