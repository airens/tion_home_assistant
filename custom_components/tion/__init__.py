"""The TION integration."""
from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import TionApi, Tokens
from .const import CONF_REFRESH_TOKEN, DEFAULT_SCAN_INTERVAL, DOMAIN
from .coordinator import TionCoordinator

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.CLIMATE, Platform.SENSOR]

DATA_API = "api"
DATA_COORDINATOR = "coordinator"
DATA_OPTIONS = "options"


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up TION from a config entry."""
    session = async_get_clientsession(hass)
    tokens = Tokens(
        access_token=entry.data["access_token"],
        refresh_token=entry.data[CONF_REFRESH_TOKEN],
        renew_session_token=entry.data.get("renew_session_token", ""),
    )

    def _store_tokens(new_tokens: Tokens) -> None:
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, **new_tokens.as_dict()}
        )

    api = TionApi(session, tokens, on_tokens=_store_tokens)
    coordinator = TionCoordinator(
        hass, api, entry.options.get("scan_interval", DEFAULT_SCAN_INTERVAL)
    )
    await coordinator.async_config_entry_first_refresh()

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
        DATA_API: api,
        DATA_COORDINATOR: coordinator,
        DATA_OPTIONS: dict(entry.options),
    }
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        data = hass.data[DOMAIN].pop(entry.entry_id)
        await data[DATA_API].close()
    return unload_ok


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the entry only when options change, not when tokens rotate."""
    stored = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
    if stored.get(DATA_OPTIONS) == dict(entry.options):
        return
    await hass.config_entries.async_reload(entry.entry_id)
