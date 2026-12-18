"""Coordinator for Trackmate GPS.

A background listener keeps one SignalR connection open and pushes each
batch of positions to Home Assistant as it arrives. The coordinator's
regular refresh is a safety net: while the listener is healthy it returns
the positions already held, without any network traffic, and when the
listener has stopped or hung it starts a new one.
"""

from __future__ import annotations

import asyncio
import logging
import math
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
# A listener that makes no progress for this long is stuck and restarted.
_STUCK_AFTER = 10 * 60
# Read every vehicle's latest position over HTTP this often, in case a
# push was missed.
_LATEST_EVERY = 5 * 60
# While reconnecting fails, repeat the warning this often.
_WARN_EVERY = 30 * 60


class TrackmateCoordinator(DataUpdateCoordinator[dict[str, Any]]):

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry,
                 client: TrackmateClient) -> None:
        self.client = client
        self.entry = entry
        self._last_login = time.monotonic()
        self._refresh_mins = entry.options.get(
            CONF_SESSION_REFRESH, DEFAULT_SESSION_REFRESH)
        # No poll has succeeded yet. Not 0.0: the clock counts from boot, so
        # 0.0 reads as "just now" for the first minutes after a reboot.
        self._last_poll_ok = -math.inf
        self._last_activity = 0.0
        self._last_latest = time.monotonic()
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
        self._last_activity = time.monotonic()
        self._listener = self.entry.async_create_background_task(
            self.hass, self._listen(), name=f"{DOMAIN} live positions")

    def _listener_stuck(self) -> bool:
        """True when a running listener has made no progress for too long.

        Each pass of the listener loop (a poll, a reconnect try, a backoff
        wait) marks progress, and none of them can take 10 minutes.
        """
        if self._listener is None or self._listener.done():
            return False
        return time.monotonic() - self._last_activity > _STUCK_AFTER

    def _watchdog(self) -> None:
        """Restart a listener that stopped or hung."""
        if self._listener is not None and self._listener.done():
            if not self._listener.cancelled() and self._listener.exception():
                _LOGGER.warning("Trackmate listener stopped (%s), restarting",
                                self._listener.exception())
            else:
                _LOGGER.debug("Restarting Trackmate listener")
            self.start_listener()
        elif self._listener_stuck():
            _LOGGER.warning(
                "Trackmate listener made no progress for %d minutes, "
                "restarting it", _STUCK_AFTER // 60)
            self._listener.cancel()
            self.client.reset_live()
            self._listener = None
            self.start_listener()

    # ── Background listener ───────────────────────────────────────────────

    async def _listen(self) -> None:
        backoff = _BACKOFF_START
        failing = False
        failures = 0
        last_warned = 0.0
        last_error = ""
        while True:
            self._last_activity = time.monotonic()
            try:
                if (time.monotonic() - self._last_login) / 60 > self._refresh_mins:
                    # Periodic fresh login, as before the rework.
                    await self.client.disconnect_live()
                    await self.client.login()
                    self._last_login = time.monotonic()
                if not self.client.live:
                    await self.client.connect_live()
                    self._last_latest = time.monotonic()
                    self._push()
                elif time.monotonic() - self._last_latest > _LATEST_EVERY:
                    self._last_latest = time.monotonic()
                    try:
                        if await self.client.fetch_latest():
                            self._push()
                    except TrackmateConnectionError as e:
                        _LOGGER.debug("Latest positions check failed: %s", e)
                        if not self.client.logged_in:
                            raise

                started = time.monotonic()
                new = await self.client.poll_live()
                self._last_poll_ok = time.monotonic()
                if failing:
                    _LOGGER.warning(
                        "Trackmate live connection restored after %d "
                        "failed tries", failures)
                    failing = False
                    failures = 0
                    last_error = ""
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
                failures += 1
                now = time.monotonic()
                if not failing:
                    _LOGGER.warning(
                        "Trackmate live connection lost, reconnecting: %s", e)
                    failing = True
                    last_warned = now
                elif str(e) != last_error or now - last_warned > _WARN_EVERY:
                    _LOGGER.warning(
                        "Trackmate still cannot reconnect after %d tries: %s",
                        failures, e)
                    last_warned = now
                else:
                    _LOGGER.debug("Trackmate reconnect failed: %s", e)
                last_error = str(e)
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
            # The listener reconnects by itself; keep the last positions
            # and restart it if it stopped or hung.
            self._watchdog()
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
