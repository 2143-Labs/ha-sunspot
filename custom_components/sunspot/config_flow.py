"""One field: the server."""

from typing import Any

import aiohttp
import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from yarl import URL

from .const import CONF_SERVER, DEFAULT_SERVER, DOMAIN


class SunspotConfigFlow(ConfigFlow, domain=DOMAIN):
    """Ask for the server and see that it is one."""

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show the form, or take its answer."""
        errors = {}
        server = DEFAULT_SERVER
        if user_input is not None:
            server = user_input[CONF_SERVER].strip().rstrip("/")
            if error := await self._error(server):
                errors[CONF_SERVER] = error
            else:
                return self.async_create_entry(title="Sunspot", data={CONF_SERVER: server})
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema({vol.Required(CONF_SERVER, default=server): str}),
            errors=errors,
        )

    async def _error(self, server: str) -> str | None:
        try:
            url = URL(server)
        except ValueError:
            return "invalid_url"
        if url.scheme not in ("http", "https") or not url.host:
            return "invalid_url"
        try:
            async with async_get_clientsession(self.hass).get(
                f"{server}/healthz", timeout=aiohttp.ClientTimeout(total=10)
            ) as response:
                if response.status == 200 and (await response.content.read(16)).strip() == b"ok":
                    return None
        except (aiohttp.ClientError, TimeoutError):
            pass
        return "cannot_connect"
