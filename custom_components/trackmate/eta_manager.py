"""Keeps one learned-ETA model per vehicle and saves them to disk."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .eta import BusEta, Estimate, parse_record_time
from .usual import moving, usual_arrival

_LOGGER = logging.getLogger(__name__)

STORE_VERSION = 1
SAVE_DELAY = 30  # seconds
STALE_POSITION = 10 * 60  # ignore positions TrackMate recorded longer ago
STALE_ESTIMATE = 15 * 60  # no ETA when the last fix is older than this
REFEED_AFTER = 60  # re-add an unchanged position this often (a waiting bus)

SEED_DAYS = 21  # days of recorder history to learn from (as far as kept)
SEED_VERSION = 2  # bump to read history again after a model change
SEED_CHUNK = timedelta(hours=3)  # read history in small pieces (memory)
SEED_DELAY = 90  # seconds after startup before reading history
SEED_PAUSE = 1.0  # seconds between pieces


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
        self._seeding: set[str] = set()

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
        """(estimate, arrival epoch seconds) for a vehicle, or None.

        A learned-route fit wins. With none, a bus that is not moving gets
        the time it usually arrives (method "usual"); a moving bus with no
        fit gets no estimate.
        """
        now = time.time() if now is None else now
        bus = self.bus(vid)
        if bus.last_fix is not None and now - bus.last_fix <= STALE_ESTIMATE:
            est = bus.estimate()
            if est is not None:
                return est, bus.last_fix + est.seconds
        if moving(bus, now):
            return None
        arrives = usual_arrival(bus, now)
        if arrives is None:
            return None
        dist = bus._trail[-1].dist if bus._trail else None  # noqa: SLF001
        return Estimate(max(0.0, arrives - now), "usual", dist), arrives

    # ── Learning from history ────────────────────────────────────────────

    def needs_history(self, vid: str) -> bool:
        return self.bus(vid).seeded < SEED_VERSION and vid not in self._seeding

    async def async_learn_from_history(self, vid: str, entity_id: str,
                                       name: str = "") -> None:
        """Teach a bus its routes from its tracker's recorder history.

        Runs once, in the background, a few hours of history at a time.
        """
        if not self.needs_history(vid):
            return
        self._seeding.add(vid)
        try:
            from homeassistant.components.recorder import get_instance
        except ImportError:
            return
        try:
            await asyncio.sleep(SEED_DELAY)
            recorder = get_instance(self.hass)
            model = BusEta(self.hass.config.latitude,
                           self.hass.config.longitude, self._tz)
            end = dt_util.utcnow()
            start = end - timedelta(days=SEED_DAYS)
            while start < end:
                stop = min(start + SEED_CHUNK, end)
                rows = await recorder.async_add_executor_job(
                    self._read_history, entity_id, start, stop)
                for ts, lat, lon in rows:
                    model.update(ts, lat, lon)
                start = stop
                await asyncio.sleep(SEED_PAUSE)
            model.end_visit()
            bus = self.bus(vid)
            added = bus.merge(model)
            bus.seeded = SEED_VERSION
            _LOGGER.info("Trackmate learned %d routes for %s from history",
                         added, name or vid)
            self._store.async_delay_save(self._data, SAVE_DELAY)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - history is a bonus, never fatal
            _LOGGER.warning("Trackmate could not read history for %s",
                            name or vid, exc_info=True)
        finally:
            self._seeding.discard(vid)

    def _read_history(self, entity_id: str, start: datetime, end: datetime
                      ) -> list[tuple[float, float, float]]:
        """Positions (epoch, lat, lon) of one tracker. Runs in the recorder."""
        from homeassistant.components.recorder import history

        states = history.state_changes_during_period(
            self.hass, start, end, entity_id,
            include_start_time_state=False).get(entity_id, [])
        out: list[tuple[float, float, float]] = []
        for st in states:
            attrs = st.attributes
            lat, lon = attrs.get("latitude"), attrs.get("longitude")
            if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)) \
                    or not lat or not lon:
                continue
            ts = st.last_updated.timestamp()
            recorded = parse_record_time(attrs.get("trackmate_last_update"), self._tz)
            if recorded is not None and ts - recorded > STALE_POSITION:
                continue  # an old position repeated, as when live updates ingest
            out.append((ts, float(lat), float(lon)))
        return out

    def trips(self, vid: str) -> int:
        return self.bus(vid).trips

    def minutes(self, vid: str, now: float | None = None) -> int | None:
        """Whole minutes until the bus reaches home, or None."""
        now = time.time() if now is None else now
        res = self.estimate(vid, now)
        if res is None:
            return None
        return max(0, round((res[1] - now) / 60))
