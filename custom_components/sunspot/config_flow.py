"""The carrier's server, and each linked family's app address and code."""

from __future__ import annotations

from typing import Any

import aiohttp
import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentry,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.core import callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.network import NoURLAvailableError, get_url
from yarl import URL

from .const import (
    CONF_ADDRESS,
    CONF_CODE,
    CONF_FAMILY_ID,
    CONF_SEND_ADDRESS,
    CONF_SERVER,
    CONF_TOKEN,
    CONF_TRACE_OWNER,
    DEFAULT_APP,
    DEFAULT_SERVER,
    DOMAIN,
    OWNER_NONE,
    SUBENTRY_FAMILY,
)
from .links import address_error, async_redeem, issue_id, normalize_address
from .recorder import MAX_ADDRESS_BYTES


class SunspotConfigFlow(ConfigFlow, domain=DOMAIN):
    """Ask for the server and see that it is one."""

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Choose the owning family for packet history and whether to share this Home Assistant's address."""
        return SunspotOptionsFlow()

    @classmethod
    @callback
    def async_get_supported_subentry_types(cls, config_entry: ConfigEntry) -> dict[str, type[ConfigSubentryFlow]]:
        """A family linked for Home Assistant."""
        return {SUBENTRY_FAMILY: SunspotFamilySubentryFlow}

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


class SunspotOptionsFlow(OptionsFlow):
    """Choose the owning family for packet history and whether to share this Home Assistant's address."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show and save packet history options without storing secrets in the config entry."""
        entry = self.config_entry
        families = list(entry.get_subentries_of_type(SUBENTRY_FAMILY))
        if not families:
            return self.async_abort(reason="no_families")

        runtime = getattr(entry, "runtime_data", None)
        recorder = getattr(runtime, "recorder", None)
        current_owner = recorder.owner if recorder is not None else families[0].subentry_id
        current_send_address = recorder.send_address if recorder is not None else False

        try:
            ha_url: str | None = get_url(self.hass, prefer_external=True)
        except NoURLAvailableError:
            ha_url = None
        if ha_url is not None and len(ha_url.encode("utf-8")) > MAX_ADDRESS_BYTES:
            ha_url = None

        if user_input is not None:
            raw_owner = str(user_input.get(CONF_TRACE_OWNER, OWNER_NONE))
            chosen_owner = raw_owner if raw_owner and raw_owner != OWNER_NONE else None
            if recorder is not None:
                if chosen_owner != current_owner or (chosen_owner is None and current_owner is None):
                    await recorder.async_set_owner(chosen_owner)
                elif chosen_owner is not None and ha_url is not None and CONF_SEND_ADDRESS in user_input:
                    await recorder.async_set_send_address(bool(user_input[CONF_SEND_ADDRESS]), ha_url)
            # Keep entry.options empty; carrier state and address switch live in the private store.
            return self.async_create_entry(data={})

        choices = {sub.subentry_id: sub.title for sub in families}
        choices[OWNER_NONE] = "None"
        default_owner = current_owner if current_owner in choices else OWNER_NONE
        owner_name = choices.get(current_owner) if current_owner else None

        schema: dict[Any, Any] = {vol.Required(CONF_TRACE_OWNER, default=default_owner): vol.In(choices)}
        if ha_url is None:
            address_note = "Home Assistant has no address set."
        elif owner_name is None:
            address_note = "No family is chosen. Packet history for this Home Assistant is off."
        else:
            address_note = (
                f"Send this Home Assistant's address ({ha_url}) to Sunspot. "
                f"Everyone in {owner_name} can see it on the path page."
            )
            schema[vol.Required(CONF_SEND_ADDRESS, default=current_send_address)] = bool

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(schema),
            description_placeholders={"address_note": address_note},
        )


class SunspotFamilySubentryFlow(ConfigSubentryFlow):
    """Link one family of the Sunspot app with an 8-character code."""

    def _form(self, step_id: str, address: str, errors: dict[str, str]) -> SubentryFlowResult:
        return self.async_show_form(
            step_id=step_id,
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_ADDRESS, default=address): str,
                    vol.Required(CONF_CODE): str,
                }
            ),
            errors=errors,
        )

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        """Ask for the app address and code, and link the family."""
        return await self._async_link("user", DEFAULT_APP, None, user_input)

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        """Let a stopped link be linked again with a new code."""
        subentry = self._get_reconfigure_subentry()
        address = str(subentry.data.get(CONF_ADDRESS, DEFAULT_APP))
        return await self._async_link("reconfigure", address, subentry, user_input)

    async def _async_link(
        self,
        step_id: str,
        default_address: str,
        subentry: ConfigSubentry | None,
        user_input: dict[str, Any] | None,
    ) -> SubentryFlowResult:
        errors: dict[str, str] = {}
        address = default_address
        if user_input is not None:
            raw_address = str(user_input.get(CONF_ADDRESS, default_address))
            error = address_error(raw_address)
            if error is not None:
                errors[CONF_ADDRESS] = error
                address = raw_address
            else:
                address = normalize_address(raw_address)
                redeemed, code_error = await async_redeem(self.hass, address, str(user_input.get(CONF_CODE, "")))
                if code_error is not None:
                    errors[CONF_CODE] = code_error
                else:
                    entry = self._get_entry()
                    current = subentry.subentry_id if subentry is not None else None
                    if any(
                        other.subentry_id != current and other.data.get(CONF_FAMILY_ID) == redeemed.family_id
                        for other in entry.get_subentries_of_type(SUBENTRY_FAMILY)
                    ):
                        errors[CONF_CODE] = "already_linked"
                    else:
                        data = {
                            CONF_ADDRESS: address,
                            CONF_TOKEN: redeemed.token,
                            CONF_FAMILY_ID: redeemed.family_id,
                        }
                        if subentry is not None:
                            self.hass.config_entries.async_update_subentry(
                                entry,
                                subentry,
                                title=redeemed.family_name,
                                unique_id=redeemed.family_id,
                                data=data,
                            )
                            ir.async_delete_issue(self.hass, DOMAIN, issue_id(subentry.subentry_id))
                            return self.async_abort(reason="reconfigure_successful", translation_domain="homeassistant")
                        return self.async_create_entry(
                            title=redeemed.family_name, data=data, unique_id=redeemed.family_id
                        )
        return self._form(step_id, address, errors)
