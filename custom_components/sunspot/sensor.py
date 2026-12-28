"""When a collar's or base station's message last reached our server."""

from datetime import UTC, datetime

from homeassistant.components.sensor import RestoreSensor, SensorDeviceClass, SensorEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import SunspotConfigEntry
from .const import DOMAIN, SIGNAL_SENT
from .coordinator import FamilyCoordinator
from .entity import FamilyEntity

SUFFIX = "-last_sent"


def _device(hass: HomeAssistant, identifier: tuple[str, str] | None, config_entry_id: str | None):
    if not identifier or not config_entry_id:
        return None
    try:
        return dr.async_get(hass).async_get_device_by_identifier(identifier, config_entry_id)
    except (ValueError, KeyError):
        return None


async def async_setup_entry(
    hass: HomeAssistant, entry: SunspotConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """One for each device seen before, and for each new one."""
    entity_registry = er.async_get(hass)
    known = {
        entity.unique_id.removesuffix(SUFFIX)
        for entity in er.async_entries_for_config_entry(entity_registry, entry.entry_id)
        if entity.unique_id.endswith(SUFFIX)
    }
    async_add_entities(LastSent(hass, key) for key in known)

    runtime = getattr(entry, "runtime_data", None)
    families = getattr(runtime, "families", {}) or {}
    for coordinator in families.values():
        _setup_family(hass, coordinator, async_add_entities)

    @callback
    def sent(
        key: str,
        at: datetime,
        identifier: tuple[str, str] | None = None,
        config_entry_id: str | None = None,
    ) -> None:
        if key not in known:
            known.add(key)
            async_add_entities([LastSent(hass, key, at, identifier, config_entry_id)])

    entry.async_on_unload(async_dispatcher_connect(hass, SIGNAL_SENT, sent))


@callback
def _setup_family(hass: HomeAssistant, coordinator: FamilyCoordinator, async_add_entities) -> None:
    known: dict[tuple[str, str], LastHeard] = {}

    @callback
    def sync() -> None:
        data = coordinator.data
        current: dict[tuple[str, str], dict] = {}
        if data is not None:
            for kind, items in (("collar", data.collars), ("base", data.bases)):
                for item in items:
                    if item.get("id") is not None:
                        current[(kind, str(item["id"]))] = item
        new = []
        for (kind, device_id), item in current.items():
            if (kind, device_id) not in known:
                entity = LastHeard(coordinator, kind, device_id, str(item.get("name") or device_id))
                known[(kind, device_id)] = entity
                new.append(entity)
        if new:
            async_add_entities(new, config_subentry_id=coordinator.subentry_id)
        for key in list(known):
            if key in current:
                continue
            entity = known.pop(key)
            if entity.hass is not None:
                hass.async_create_task(entity.async_remove(force_remove=True))

    sync()
    coordinator.async_add_listener(sync)


class LastHeard(FamilyEntity, SensorEntity):
    """When our server last heard from this collar or base station."""

    _attr_translation_key = "last_heard"
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, coordinator: FamilyCoordinator, kind: str, device_id: str, name: str) -> None:
        """For this collar or base station."""
        super().__init__(coordinator, kind, device_id, name, "last_heard")

    @property
    def native_value(self) -> datetime | None:
        """Unix seconds to a UTC datetime."""
        item = self._item()
        if item is None:
            return None
        heard = item.get("last_heard")
        if heard is None:
            return None
        try:
            return datetime.fromtimestamp(float(heard), UTC)
        except (TypeError, ValueError, OverflowError, OSError):
            return None


class LastSent(RestoreSensor):
    """Shown with the device's own entities."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "last_sent"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self,
        hass: HomeAssistant,
        key: str,
        at: datetime | None = None,
        identifier: tuple[str, str] | None = None,
        config_entry_id: str | None = None,
    ) -> None:
        """For this device."""
        self._hass = hass
        self._key = key
        self._identifier = identifier
        self._config_entry_id = config_entry_id
        self._attr_unique_id = f"{key}{SUFFIX}"
        self._attr_native_value = at
        self.device_entry = None
        self._resolve_device()

    def _resolve_device(self) -> None:
        entity_registry = er.async_get(self._hass)
        entity_id = entity_registry.async_get_entity_id("sensor", DOMAIN, self._attr_unique_id)
        if entity_id and (registry_entry := entity_registry.async_get(entity_id)) and registry_entry.device_id:
            self.device_entry = dr.async_get(self._hass).async_get(registry_entry.device_id)
        if self.device_entry is None:
            self.device_entry = _device(self._hass, self._identifier, self._config_entry_id)

    async def async_added_to_hass(self) -> None:
        """Take up the old value, and listen for new ones."""
        if self._attr_native_value is None and (last := await self.async_get_last_sensor_data()):
            self._attr_native_value = last.native_value
        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL_SENT, self._sent))

    @callback
    def _sent(
        self,
        key: str,
        at: datetime,
        identifier: tuple[str, str] | None = None,
        config_entry_id: str | None = None,
    ) -> None:
        if key != self._key:
            return
        self._attr_native_value = at
        device = _device(self.hass, identifier, config_entry_id)
        if device is not None and (self.device_entry is None or self.device_entry.id != device.id):
            self.device_entry = device
            entity_registry = er.async_get(self.hass)
            entity_id = entity_registry.async_get_entity_id("sensor", DOMAIN, self._attr_unique_id)
            if (
                entity_id
                and (registry_entry := entity_registry.async_get(entity_id))
                and registry_entry.device_id != device.id
            ):
                entity_registry.async_update_entity(entity_id, device_id=device.id)
        self.async_write_ha_state()
