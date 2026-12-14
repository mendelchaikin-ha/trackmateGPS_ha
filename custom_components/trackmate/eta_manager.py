"""Keeps one learned-ETA model per vehicle and saves them to disk."""

from __future__ import annotations

import logging
import time
from datetime import timezone
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .eta import BusEta, Estimate, parse_record_time

_LOGGER = logging.getLogger(__name__)

STORE_VERSION = 1
SAVE_DELAY = 30  # seconds
STALE_POSITION = 10 * 60  # ignore positions TrackMate recorded longer ago
STALE_ESTIMATE = 15 * 60  # no ETA when the last fix is older than this
REFEED_AFTER = 60  # re-add an unchanged position this often (a waiting bus)


class EtaManager:
    """Feeds vehicle positions to their BusEta models."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self.hass = hass
        self._store: Store[dict[str, Any]] = Store(
            hass, STORE_VERSION, f"{DOMAIN}.eta.{entry_id}")
        self._tz = dt_util.get_time_zone(hass.config.time_zone) or timezone.utc
        self._saved: dict[str, Any] = {}
        self._buses: dict[str, BusEta] = {}
        self._fed: dict[str, tuple[tuple[Any, ...], float]] = {}

    async def async_load(self) -> None:
        data = await self._store.async_load() or {}
        self._saved = data.get("buses") or {}

    def _data(self) -> dict[str, Any]:
        buses = dict(self._saved)
        buses.update({vid: b.to_dict() for vid, b in self._buses.items()})
        return {"buses": buses}

    def bus(self, vid: str) -> BusEta:
        if (b := self._buses.get(vid)) is None:
            b = BusEta(self.hass.config.latitude, self.hass.config.longitude,
                       self._tz)
            b.load(self._saved.get(vid))
            self._buses[vid] = b
        return b

    def ingest(self, vehicles: dict[str, dict[str, Any]],
               now: float | None = None) -> None:
        """Add the latest positions. Called whenever new data arrives."""
        now = time.time() if now is None else now
        learned = False
        for vid, vd in vehicles.items():
            lat, lon = vd.get("latitude"), vd.get("longitude")
            if not lat or not lon:
                continue
            recorded = parse_record_time(vd.get("last_update"), self._tz)
            if recorded is not None and now - recorded > STALE_POSITION:
                # An old position, e.g. a parked bus after a reconnect.
                continue
            sig = (lat, lon, vd.get("last_update"))
            prev = self._fed.get(vid)
            if prev is not None and prev[0] == sig and now - prev[1] < REFEED_AFTER:
                continue
            self._fed[vid] = (sig, now)
            bus = self.bus(vid)
            if bus.update(now, float(lat), float(lon)):
                learned = True
                _LOGGER.info("Trackmate learned a trip home for %s (%d so far)",
                             vd.get("name", vid), bus.trips)
        if learned:
            self._store.async_delay_save(self._data, SAVE_DELAY)

    def estimate(self, vid: str, now: float | None = None
                 ) -> tuple[Estimate, float] | None:
        """(estimate, arrival epoch seconds) for a vehicle, or None."""
        now = time.time() if now is None else now
        bus = self._buses.get(vid)
        if bus is None or bus.last_fix is None:
            return None
        if now - bus.last_fix > STALE_ESTIMATE:
            return None
        est = bus.estimate()
        if est is None:
            return None
        return est, bus.last_fix + est.seconds

    def trips(self, vid: str) -> int:
        return self.bus(vid).trips

    def minutes(self, vid: str, now: float | None = None) -> int | None:
        """Whole minutes until the bus reaches home, or None."""
        now = time.time() if now is None else now
        res = self.estimate(vid, now)
        if res is None:
            return None
        return max(0, round((res[1] - now) / 60))
