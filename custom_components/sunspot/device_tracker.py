"""Shows each linked collar's newest position."""

from __future__ import annotations

from typing import Any

from homeassistant.components.device_tracker import SourceType, TrackerEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import SunspotConfigEntry
from .coordinator import FamilyCoordinator
from .entity import FamilyEntity


class CollarTracker(FamilyEntity, TrackerEntity):
    """GPS tracker for one collar, without a battery."""

    _attr_translation_key = "location"
    _attr_source_type = SourceType.GPS

    def __init__(self, coordinator: FamilyCoordinator, collar_id: str, name: str) -> None:
        """For this collar."""
        super().__init__(coordinator, "collar", collar_id, name, "tracker")

    def _position(self) -> dict[str, Any] | None:
        item = self._item()
        if item is None:
            return None
        position = item.get("position")
        return position if isinstance(position, dict) else None

    @property
    def latitude(self) -> float | None:
        """Latitude of the newest position."""
        position = self._position()
        value = position.get("lat") if position else None
        return None if value is None else float(value)

    @property
    def longitude(self) -> float | None:
        """Longitude of the newest position."""
        position = self._position()
        value = position.get("lon") if position else None
        return None if value is None else float(value)

    @property
    def location_accuracy(self) -> float | None:
        """How far off the newest position may be, in metres."""
        position = self._position()
        value = position.get("accuracy_m") if position else None
        return None if value is None else float(value)


@callback
def _setup_family(hass: HomeAssistant, coordinator: FamilyCoordinator, async_add_entities) -> None:
    known: dict[str, CollarTracker] = {}

    @callback
    def sync() -> None:
        data = coordinator.data
        current: dict[str, dict[str, Any]] = {}
        if data is not None:
            for item in data.collars:
                if item.get("id") is not None:
                    current[str(item["id"])] = item
        new = []
        for collar_id, item in current.items():
            if collar_id not in known:
                entity = CollarTracker(coordinator, collar_id, str(item.get("name") or collar_id))
                known[collar_id] = entity
                new.append(entity)
        if new:
            async_add_entities(new, config_subentry_id=coordinator.subentry_id)
        for collar_id in list(known):
            if collar_id in current:
                continue
            entity = known.pop(collar_id)
            if entity.hass is not None:
                hass.async_create_task(entity.async_remove(force_remove=True))

    sync()
    coordinator.async_add_listener(sync)


async def async_setup_entry(
    hass: HomeAssistant, entry: SunspotConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """One GPS tracker for each collar of each linked family."""
    runtime = getattr(entry, "runtime_data", None)
    families = getattr(runtime, "families", {}) or {}
    for coordinator in families.values():
        _setup_family(hass, coordinator, async_add_entities)
