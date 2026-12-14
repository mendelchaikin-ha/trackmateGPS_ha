"""ETA-home sensors for Trackmate GPS."""

from __future__ import annotations

import time
from datetime import timedelta
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTime
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import CONF_USERNAME, DOMAIN
from .coordinator import TrackmateCoordinator

TICK = timedelta(seconds=30)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: TrackmateCoordinator = \
        hass.data[DOMAIN][entry.entry_id]["coordinator"]
    known: set[str] = set()

    @callback
    def _check_new() -> None:
        if not coordinator.data:
            return
        new = [TrackmateEtaSensor(coordinator, entry, vid, vd)
               for vid, vd in coordinator.data.items() if vid not in known]
        if new:
            known.update(s.vid for s in new)
            async_add_entities(new)

    _check_new()
    entry.async_on_unload(coordinator.async_add_listener(_check_new))


class TrackmateEtaSensor(CoordinatorEntity[TrackmateCoordinator], SensorEntity):
    """Minutes until a bus reaches its closest point to home."""

    _attr_has_entity_name = True
    _attr_name = "ETA home"
    _attr_icon = "mdi:bus-clock"
    _attr_device_class = SensorDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _attr_suggested_display_precision = 0

    def __init__(self, coordinator: TrackmateCoordinator, entry: ConfigEntry,
                 vid: str, vdata: dict[str, Any]) -> None:
        super().__init__(coordinator)
        self.vid = vid
        username = entry.data.get(CONF_USERNAME, "default")
        self._attr_unique_id = f"trackmate_{username}_{vid}_eta_home"
        # Same device as the tracker; whichever platform starts first makes it.
        self._attr_device_info = {
            "identifiers": {(DOMAIN, f"{username}_{vid}")},
            "name": vdata.get("name", vid),
            "manufacturer": "TrackmateGPS",
            "model": "GPS Tracker",
        }
        self._minutes: int | None = None
        self._attrs: dict[str, Any] = {}

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._refresh()
        self.async_on_remove(async_track_time_interval(
            self.hass, self._tick, TICK))

    @property
    def available(self) -> bool:
        return True  # "unknown" means no ETA; it never needs to go unavailable

    @property
    def native_value(self) -> int | None:
        return self._minutes

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return self._attrs

    def _refresh(self) -> bool:
        """Recompute; True if anything shown changed."""
        now = time.time()
        res = self.coordinator.eta.estimate(self.vid, now)
        trips = self.coordinator.eta.trips(self.vid)
        if res is None:
            minutes, attrs = None, {"learned_trips": trips}
        else:
            est, arrives = res
            minutes = max(0, round((arrives - now) / 60))
            attrs = {
                "arrives_at": dt_util.utc_from_timestamp(
                    60 * round(arrives / 60)).isoformat(),
                "method": est.method,
                "distance_m": round(est.distance),
                "learned_trips": trips,
            }
        changed = minutes != self._minutes or attrs != self._attrs
        self._minutes, self._attrs = minutes, attrs
        return changed

    @callback
    def _handle_coordinator_update(self) -> None:
        if self._refresh():
            self.async_write_ha_state()

    @callback
    def _tick(self, _now: Any) -> None:
        if self._minutes is not None and self._refresh():
            self.async_write_ha_state()
