"""Polls one linked family's collars and base stations."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import aiohttp
from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    CONF_ADDRESS,
    CONF_FAMILY_ID,
    CONF_TOKEN,
    DOMAIN,
    LINK_POLL_SECS,
)
from .links import issue_id

_LOGGER = logging.getLogger(__name__)

TIMEOUT = aiohttp.ClientTimeout(total=15)


@dataclass(frozen=True)
class FamilyData:
    """The last good answer for one family."""

    collars: tuple[dict[str, Any], ...] = ()
    bases: tuple[dict[str, Any], ...] = ()


def device_identifier(family_id: str, kind: str, device_id: str) -> str:
    """The device registry identifier of a collar or base station."""
    return f"link-{family_id}-{kind}-{device_id}"


class _Stopped(Exception):
    """The server said 401 for this link."""


class FamilyCoordinator(DataUpdateCoordinator[FamilyData]):
    """Reads the collars and base stations of one family every 30 seconds."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, subentry: ConfigSubentry) -> None:
        """For one family subentry."""
        self.entry = entry
        self.subentry_id = subentry.subentry_id
        self.family_id = str(subentry.data[CONF_FAMILY_ID])
        self.address = str(subentry.data[CONF_ADDRESS]).rstrip("/")
        self.family_name = subentry.title
        self._token = str(subentry.data[CONF_TOKEN])
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN} {subentry.title}",
            config_entry=entry,
            update_interval=timedelta(seconds=LINK_POLL_SECS),
        )

    def __repr__(self) -> str:
        """Without the token."""
        return f"<FamilyCoordinator family={self.family_id} name={self.family_name!r}>"

    @property
    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"}

    async def _get(self, session: aiohttp.ClientSession, path: str) -> list[dict[str, Any]]:
        try:
            async with session.get(f"{self.address}{path}", headers=self._headers, timeout=TIMEOUT) as response:
                if response.status == 401:
                    raise _Stopped
                if response.status != 200:
                    raise UpdateFailed(f"Sunspot app server answered {response.status}")
                body = await response.json(content_type=None)
        except _Stopped:
            raise
        except UpdateFailed:
            raise
        except (aiohttp.ClientError, TimeoutError, ValueError) as error:
            raise UpdateFailed(f"The Sunspot app server could not be reached ({type(error).__name__})") from error
        if not isinstance(body, list):
            raise UpdateFailed("The Sunspot app server answered with something other than a list")
        return [item for item in body if isinstance(item, dict)]

    async def _async_update_data(self) -> FamilyData:
        session = async_get_clientsession(self.hass)
        try:
            collars = await self._get(session, "/api/link/collars")
            bases = await self._get(session, "/api/link/bases")
        except _Stopped:
            self._stopped()
            raise UpdateFailed("Sunspot stopped this family link. Link it again.") from None
        self._clear_issue()
        data = FamilyData(collars=tuple(collars), bases=tuple(bases))
        self._prune(data)
        return data

    def _stopped(self) -> None:
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id(self.subentry_id),
            config_entry_id=self.entry.entry_id,
            config_subentry_id=self.subentry_id,
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key="link_stopped",
            translation_placeholders={"family": self.family_name},
        )

    def _clear_issue(self) -> None:
        ir.async_delete_issue(self.hass, DOMAIN, issue_id(self.subentry_id))

    def _prune(self, data: FamilyData) -> None:
        """Remove devices of this link that the latest complete answer did not name."""
        current = {("collar", str(item.get("id"))) for item in data.collars if item.get("id") is not None}
        current |= {("base", str(item.get("id"))) for item in data.bases if item.get("id") is not None}
        expected = {(DOMAIN, device_identifier(self.family_id, kind, device_id)) for kind, device_id in current}
        prefix = f"link-{self.family_id}-"
        registry = dr.async_get(self.hass)
        entities = er.async_get(self.hass)
        for device in list(dr.async_entries_for_config_entry(registry, self.entry.entry_id)):
            if device.config_entry_id != self.entry.entry_id:
                continue
            if device.config_subentry_id not in (None, self.subentry_id):
                continue
            ours = [ident for ident in device.identifiers if ident[0] == DOMAIN and ident[1].startswith(prefix)]
            if not ours or any(ident in expected for ident in ours):
                continue
            for entity in list(er.async_entries_for_device(entities, device.id, include_disabled_entities=True)):
                entities.async_remove(entity.entity_id)
            registry.async_remove_device(device.id)
