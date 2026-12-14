"""Shared base for per-bus status entities (status, speed, quiet tracker)."""

from __future__ import annotations

import time
from datetime import timedelta, timezone
from typing import Any, Callable

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import CONF_USERNAME, DOMAIN
from .coordinator import TrackmateCoordinator
from .eta import parse_record_time
from .status import as_speed

STATUS_TICK = timedelta(seconds=60)


def setup_per_bus(
    hass: HomeAssistant, entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
    factories: list[Callable[[TrackmateCoordinator, ConfigEntry, str,
                              dict[str, Any]], Entity]],
) -> None:
    """Add one entity per factory for every bus, now and as buses appear."""
    coordinator: TrackmateCoordinator = \
        hass.data[DOMAIN][entry.entry_id]["coordinator"]
    known: set[str] = set()

    @callback
    def _check_new() -> None:
        if not coordinator.data:
            return
        new_vids = [vid for vid in coordinator.data if vid not in known]
        if not new_vids:
            return
        known.update(new_vids)
        async_add_entities([
            f(coordinator, entry, vid, coordinator.data[vid])
            for vid in new_vids for f in factories])

    _check_new()
    entry.async_on_unload(coordinator.async_add_listener(_check_new))


class BusInfoEntity(CoordinatorEntity[TrackmateCoordinator]):
    """Remembers a bus's last report and re-checks it every minute."""

    _attr_has_entity_name = True
    key = ""

    def __init__(self, coordinator: TrackmateCoordinator, entry: ConfigEntry,
                 vid: str, vdata: dict[str, Any]) -> None:
        super().__init__(coordinator)
        self.vid = vid
        username = entry.data.get(CONF_USERNAME, "default")
        self._attr_unique_id = f"trackmate_{username}_{vid}_{self.key}"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, f"{username}_{vid}")},
            "name": vdata.get("name", vid),
            "manufacturer": "TrackmateGPS",
            "model": "GPS Tracker",
        }
        tz = dt_util.get_time_zone(coordinator.hass.config.time_zone)
        self._tz = tz or timezone.utc
        self.speed: float | None = None
        self.recorded: float | None = None
        self._shown: Any = None
        self._read()

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(async_track_time_interval(
            self.hass, self._tick, STATUS_TICK))

    @property
    def available(self) -> bool:
        return True  # "unknown" until the bus first reports

    def _read(self) -> None:
        vd = (self.coordinator.data or {}).get(self.vid) or {}
        recorded = parse_record_time(vd.get("last_update"), self._tz)
        if recorded is None:
            return  # no new report (e.g. only the vehicle list); keep the last
        self.recorded = recorded
        self.speed = as_speed(vd.get("speed"))

    def value(self, now: float) -> Any:
        raise NotImplementedError

    @callback
    def _handle_coordinator_update(self) -> None:
        self._read()
        new = self.value(time.time())
        if new != self._shown:
            self._shown = new
            self.async_write_ha_state()

    @callback
    def _tick(self, _now: Any) -> None:
        new = self.value(time.time())
        if new != self._shown:
            self._shown = new
            self.async_write_ha_state()
