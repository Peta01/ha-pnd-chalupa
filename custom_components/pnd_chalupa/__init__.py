"""PND ČEZ Distribuce – spotřeba chalupy po čtvrthodinách."""
from __future__ import annotations

import aiohttp

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_create_clientsession

from .const import DB_FILE
from .coordinator import PndCoordinator
from .pnd import PndClient
from .storage import IntervalStore

PLATFORMS = [Platform.DATETIME, Platform.SENSOR]

type PndConfigEntry = ConfigEntry[PndCoordinator]


async def async_setup_entry(hass: HomeAssistant, entry: PndConfigEntry) -> bool:
    # vlastní cookie jar: session PND/CAS nesmí sdílet cookies s jinými integracemi
    session = async_create_clientsession(hass, cookie_jar=aiohttp.CookieJar())
    client = PndClient(session, entry.data[CONF_USERNAME], entry.data[CONF_PASSWORD])
    store = IntervalStore(hass.config.path(DB_FILE))
    await hass.async_add_executor_job(store.init)

    coordinator = PndCoordinator(hass, entry, client, store)
    await coordinator.async_config_entry_first_refresh()
    coordinator.async_schedule_daily()
    coordinator.schedule_retry_if_incomplete()
    entry.runtime_data = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: PndConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
