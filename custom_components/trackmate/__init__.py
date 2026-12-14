"""The Trackmate GPS integration."""

from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady

from .api import TrackmateAuthError, TrackmateClient, TrackmateConnectionError
from .const import CONF_FLARESOLVERR_URL, CONF_PASSWORD, CONF_USERNAME, DOMAIN
from .coordinator import TrackmateCoordinator

_LOGGER = logging.getLogger(__name__)
PLATFORMS = [Platform.DEVICE_TRACKER, Platform.SENSOR, Platform.BINARY_SENSOR]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Trackmate GPS from a config entry."""
    client = TrackmateClient(
        fs_url=entry.data[CONF_FLARESOLVERR_URL],
        username=entry.data[CONF_USERNAME],
        password=entry.data[CONF_PASSWORD],
    )
    try:
        _LOGGER.info("Trackmate: logging in for %s (this may take 30-60s)",
                     entry.data[CONF_USERNAME])
        await client.login()
        _LOGGER.info("Trackmate: login successful")
    except TrackmateConnectionError as e:
        _LOGGER.warning("Trackmate: connection failed, will retry: %s", e)
        await client.close()
        raise ConfigEntryNotReady(str(e)) from e
    except TrackmateAuthError as e:
        _LOGGER.error("Trackmate: auth failed: %s", e)
        await client.close()
        raise ConfigEntryAuthFailed(str(e)) from e
    except Exception as e:
        _LOGGER.exception("Trackmate: unexpected login error")
        await client.close()
        raise ConfigEntryNotReady(str(e)) from e

    coordinator = TrackmateCoordinator(hass, entry, client)
    await coordinator.eta.async_load()
    await coordinator.async_config_entry_first_refresh()
    coordinator.start_listener()

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = {
        "coordinator": coordinator, "client": client,
    }

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_update_listener))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    if ok := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        data = hass.data[DOMAIN].pop(entry.entry_id)
        await data["client"].close()
    return ok


async def _update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload on options change."""
    await hass.config_entries.async_reload(entry.entry_id)
