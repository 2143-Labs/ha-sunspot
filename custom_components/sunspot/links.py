"""Redeeming a Home Assistant link code, and checking the app address."""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass, field

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from yarl import URL

TIMEOUT = aiohttp.ClientTimeout(total=10)


@dataclass(frozen=True)
class Redeemed:
    """What a link code gives: a token for one family."""

    token: str = field(repr=False)
    family_id: str
    family_name: str


def issue_id(subentry_id: str) -> str:
    """The repair issue for one stopped family link."""
    return f"link_stopped_{subentry_id}"


def normalize_code(code: str) -> str:
    """As the server accepts it: upper case, without spaces or hyphens."""
    return re.sub(r"[\s-]", "", code).upper()


def _is_local(host: str) -> bool:
    host = host.lower().rstrip(".")
    if host == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return bool(address.is_private or address.is_loopback or address.is_link_local)


def address_error(value: str) -> str | None:
    """'invalid_url', 'https_required', or None when the address may be used."""
    raw = value.strip()
    if not raw:
        return "invalid_url"
    try:
        url = URL(raw)
    except ValueError:
        return "invalid_url"
    if url.scheme not in ("http", "https") or not url.host:
        return "invalid_url"
    if url.scheme == "http" and not _is_local(url.host):
        return "https_required"
    return None


def normalize_address(value: str) -> str:
    """The address saved in the subentry, without a last slash."""
    return value.strip().rstrip("/")


async def async_redeem(hass: HomeAssistant, address: str, code: str) -> tuple[Redeemed | None, str | None]:
    """Redeem a code at the app server; return (link, error key)."""
    session = async_get_clientsession(hass)
    try:
        async with session.post(
            f"{address}/api/links/redeem",
            json={"code": normalize_code(code)},
            timeout=TIMEOUT,
        ) as response:
            if response.status in (400, 404, 422):
                return None, "wrong_code"
            if response.status == 429:
                return None, "too_many_tries"
            if response.status != 200:
                return None, "cannot_connect"
            body = await response.json(content_type=None)
    except (aiohttp.ClientError, TimeoutError, ValueError):
        return None, "cannot_connect"
    try:
        token = body["token"]
        family = body["family"]
        family_id = family["id"]
        family_name = family["name"]
    except (KeyError, TypeError):
        return None, "cannot_connect"
    if not isinstance(token, str) or not token or not isinstance(family_id, str) or not family_id:
        return None, "cannot_connect"
    name = family_name if isinstance(family_name, str) and family_name else family_id
    return Redeemed(token=token, family_id=family_id, family_name=name), None
