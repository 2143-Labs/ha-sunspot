"""Shows whether a linked base station's radio answers."""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import SunspotConfigEntry
from .coordinator import FamilyCoordinator
from .entity import FamilyEntity


class BaseRadioProblem(FamilyEntity, BinarySensorEntity):
    """On when the base station's radio is a problem, unknown when not told."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_translation_key = "radio_problem"

    def __init__(self, coordinator: FamilyCoordinator, base_id: str, name: str) -> None:
        """For this base station."""
        super().__init__(coordinator, "base", base_id, name, "radio_problem")

    @property
    def is_on(self) -> bool | None:
        """False is a problem; null is unknown."""
        item: dict[str, Any] | None = self._item()
        if item is None:
            return None
        radio_ok = item.get("radio_ok")
        if radio_ok is None:
            return None
        return not bool(radio_ok)


@callback
def _setup_family(hass: HomeAssistant, coordinator: FamilyCoordinator, async_add_entities) -> None:
    known: dict[str, BaseRadioProblem] = {}

    @callback
    def sync() -> None:
        data = coordinator.data
        current: dict[str, dict[str, Any]] = {}
        if data is not None:
            for item in data.bases:
                if item.get("id") is not None:
                    current[str(item["id"])] = item
        new = []
        for base_id, item in current.items():
            if base_id not in known:
                entity = BaseRadioProblem(coordinator, base_id, str(item.get("name") or base_id))
                known[base_id] = entity
                new.append(entity)
        if new:
            async_add_entities(new, config_subentry_id=coordinator.subentry_id)
        for base_id in list(known):
            if base_id in current:
                continue
            entity = known.pop(base_id)
            if entity.hass is not None:
                hass.async_create_task(entity.async_remove(force_remove=True))

    sync()
    coordinator.async_add_listener(sync)


async def async_setup_entry(
    hass: HomeAssistant, entry: SunspotConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """One radio problem sensor for each base station of each linked family."""
    runtime = getattr(entry, "runtime_data", None)
    families = getattr(runtime, "families", {}) or {}
    for coordinator in families.values():
        _setup_family(hass, coordinator, async_add_entities)
