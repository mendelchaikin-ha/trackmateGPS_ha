"""Coordinator for Trackmate GPS.

A background listener keeps one SignalR connection open and pushes each
batch of positions to Home Assistant as it arrives. The coordinator's
regular refresh is only a safety net: while the listener is healthy it
returns the positions already held, without any network traffic.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    POLL_TIMEOUT,
    TrackmateAuthError,
    TrackmateClient,
    TrackmateConnectionError,
    TrackmateError,
)
from .eta_manager import EtaManager
from .const import (
    CONF_SCAN_INTERVAL,
    CONF_SESSION_REFRESH,
    CONF_VEHICLE_IDS,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_SESSION_REFRESH,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

# Wait between reconnect attempts, doubling up to the maximum.
_BACKOFF_START = 5
_BACKOFF_MAX = 300
# The listener counts as healthy if a poll finished this recently.
_HEALTHY_WITHIN = POLL_TIMEOUT + 30


class TrackmateCoordinator(DataUpdateCoordinator[dict[str, Any]]):

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry,
                 client: TrackmateClient) -> None:
        self.client = client
        self.entry = entry
        self._last_login = time.monotonic()
        self._refresh_mins = entry.options.get(
            CONF_SESSION_REFRESH, DEFAULT_SESSION_REFRESH)
        self._last_poll_ok = 0.0
        self._listener: asyncio.Task | None = None
        self.eta = EtaManager(hass, entry.entry_id)

        super().__init__(
            hass, _LOGGER, name=DOMAIN,
            update_interval=timedelta(
                seconds=entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)),
        )

    # ── Helpers ───────────────────────────────────────────────────────────

    def _filtered(self, vehicles: dict[str, Any]) -> dict[str, Any]:
        selected = self.entry.options.get(CONF_VEHICLE_IDS, [])
        if selected:
            return {k: v for k, v in vehicles.items() if k in selected}
        return vehicles

    def _push(self) -> None:
        data = self._filtered(self.client.vehicles())
        if data:
            self.eta.ingest(data)
            self.async_set_updated_data(data)

    def _listener_healthy(self) -> bool:
        return (self._listener is not None and not self._listener.done()
                and time.monotonic() - self._last_poll_ok < _HEALTHY_WITHIN)

    def start_listener(self) -> None:
        """Start (or restart) the background listener."""
        if self._listener is not None and not self._listener.done():
            return
        self._listener = self.entry.async_create_background_task(
            self.hass, self._listen(), name=f"{DOMAIN} live positions")

    # ── Background listener ───────────────────────────────────────────────

    async def _listen(self) -> None:
        backoff = _BACKOFF_START
        failing = False
        while True:
            try:
                if (time.monotonic() - self._last_login) / 60 > self._refresh_mins:
                    # Periodic fresh login, as before the rework.
                    await self.client.disconnect_live()
                    await self.client.login()
                    self._last_login = time.monotonic()
                if not self.client.live:
                    await self.client.connect_live()
                    self._push()

                started = time.monotonic()
                new = await self.client.poll_live()
                self._last_poll_ok = time.monotonic()
                if failing:
                    _LOGGER.info("Trackmate live connection restored")
                    failing = False
                backoff = _BACKOFF_START
                if new:
                    self._push()
                elif time.monotonic() - started < 1:
                    # Guard against a server that answers instantly with nothing.
                    await asyncio.sleep(1)

            except asyncio.CancelledError:
                raise
            except TrackmateAuthError as e:
                _LOGGER.error("Trackmate login rejected: %s", e)
                self.client.reset_live()
                self.entry.async_start_reauth(self.hass)
                return
            except TrackmateError as e:
                self.client.reset_live()
                if failing:
                    _LOGGER.debug("Trackmate reconnect failed: %s", e)
                else:
                    _LOGGER.warning(
                        "Trackmate live connection lost, reconnecting: %s", e)
                    failing = True
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, _BACKOFF_MAX)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Unexpected Trackmate listener error")
                self.client.reset_live()
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, _BACKOFF_MAX)

    # ── Safety-net refresh ────────────────────────────────────────────────

    async def _async_update_data(self) -> dict[str, Any]:
        if self._listener_healthy():
            return self._filtered(self.client.vehicles())

        if self.data:
            # The listener reconnects by itself; keep the last positions.
            if self._listener is not None and self._listener.done():
                _LOGGER.debug("Restarting Trackmate listener")
                self.start_listener()
            return self.data

        # First refresh: open the connection and get every vehicle.
        try:
            vehicles = await self.client.connect_live()
        except TrackmateAuthError as e:
            raise ConfigEntryAuthFailed(str(e)) from e
        except TrackmateError as e:
            raise UpdateFailed(str(e)) from e
        self._last_login = time.monotonic()
        data = self._filtered(vehicles)
        self.eta.ingest(data)
        return data
