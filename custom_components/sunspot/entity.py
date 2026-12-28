"""Shared parts of a linked collar's or base station's entities."""

from __future__ import annotations

from typing import Any

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import FamilyCoordinator, device_identifier


class FamilyEntity(CoordinatorEntity[FamilyCoordinator]):
    """Belongs to one collar or base station of a linked family."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, coordinator: FamilyCoordinator, kind: str, device_id: str, name: str, suffix: str) -> None:
        """For this collar or base station."""
        super().__init__(coordinator)
        self._kind = kind
        self._device_id = str(device_id)
        self._fallback_name = name or self._device_id
        self._attr_unique_id = f"link-{coordinator.family_id}-{kind}-{self._device_id}-{suffix}"

    def _item(self) -> dict[str, Any] | None:
        data = self.coordinator.data
        if data is None:
            return None
        items = data.collars if self._kind == "collar" else data.bases
        for item in items:
            if str(item.get("id")) == self._device_id:
                return item
        return None

    @property
    def available(self) -> bool:
        """Only while the server answers and still names this device."""
        return super().available and self._item() is not None

    @property
    def device_info(self) -> DeviceInfo:
        """Group the collar's or base station's entities under one device."""
        item = self._item() or {}
        return DeviceInfo(
            identifiers={(DOMAIN, device_identifier(self.coordinator.family_id, self._kind, self._device_id))},
            name=item.get("name") or self._fallback_name,
            manufacturer="2143 Labs",
            model="Collar" if self._kind == "collar" else "Base station",
        )
