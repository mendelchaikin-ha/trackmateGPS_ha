"""Device tracker platform for Trackmate GPS."""

from __future__ import annotations

import logging
import time
from datetime import timedelta
from typing import Any

from homeassistant.components.device_tracker import SourceType, TrackerEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_USERNAME, DOMAIN
from .coordinator import TrackmateCoordinator
from .status import map_label

TICK = timedelta(seconds=30)

_LOGGER = logging.getLogger(__name__)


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
        new = [TrackmateTracker(coordinator, entry, vid, vd)
               for vid, vd in coordinator.data.items() if vid not in known]
        if new:
            known.update(t._vid for t in new)
            async_add_entities(new)

    _check_new()
    entry.async_on_unload(coordinator.async_add_listener(_check_new))


class TrackmateTracker(CoordinatorEntity[TrackmateCoordinator], TrackerEntity,
                       RestoreEntity):
    """A single TrackmateGPS vehicle."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: TrackmateCoordinator,
                 entry: ConfigEntry, vid: str, vdata: dict[str, Any]) -> None:
        super().__init__(coordinator)
        self._vid = vid
        self._entry = entry
        username = entry.data.get(CONF_USERNAME, "default")
        vname = vdata.get("name", vid)

        self._attr_unique_id = f"trackmate_{username}_{vid}"
        self._attr_name = vname
        self._vname = str(vname)
        self._shown_label: str | None = None
        self._attr_icon = "mdi:car-connected"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, f"{username}_{vid}")},
            "name": vname,
            "manufacturer": "TrackmateGPS",
            "model": "GPS Tracker",
            "via_device": (DOMAIN, f"account_{username}"),
        }
        
        # Last known position, kept when the server has none to send.
        self._last_latitude: float | None = vdata.get("latitude")
        self._last_longitude: float | None = vdata.get("longitude")
        self._last_attributes: dict[str, Any] = {}

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(async_track_time_interval(
            self.hass, self._tick, TICK))
        eta = getattr(self.coordinator, "eta", None)
        if eta is not None and eta.needs_history(self._vid):
            # A bus with no learned routes yet learns them from the last
            # days of its own history, in the background.
            self._entry.async_create_background_task(
                self.hass,
                eta.async_learn_from_history(self._vid, self.entity_id,
                                             self._vname),
                f"trackmate_history_{self._vid}")
        if self._last_latitude is not None:
            return
        # After a restart, start from where the bus was last seen.
        if (last := await self.async_get_last_state()) is None:
            return
        lat = last.attributes.get("latitude")
        lon = last.attributes.get("longitude")
        if isinstance(lat, (int, float)) and isinstance(lon, (int, float)) \
                and (lat, lon) != (0, 0):
            self._last_latitude, self._last_longitude = float(lat), float(lon)
            for k in ("speed", "heading", "trackmate_last_update"):
                if k in last.attributes:
                    self._last_attributes[k] = last.attributes[k]

    @property
    def _vd(self) -> dict[str, Any] | None:
        return (self.coordinator.data or {}).get(self._vid)

    @property
    def source_type(self) -> SourceType:
        return SourceType.GPS

    @property
    def latitude(self) -> float | None:
        if (d := self._vd) and d.get("latitude") is not None:
            self._last_latitude = d["latitude"]
        return self._last_latitude

    @property
    def longitude(self) -> float | None:
        if (d := self._vd) and d.get("longitude") is not None:
            self._last_longitude = d["longitude"]
        return self._last_longitude

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        if d := self._vd:
            for k in ("speed", "heading"):
                if d.get(k) is not None:
                    self._last_attributes[k] = d[k]
            if d.get("last_update"):
                self._last_attributes["trackmate_last_update"] = d["last_update"]
            self._last_attributes["trackmate_source"] = d.get("source", "unknown")
        attrs = dict(self._last_attributes)
        minutes = self._minutes()
        attrs["minutes_home"] = minutes
        attrs["map_label"] = self._shown_label = map_label(self._vname, minutes)
        return attrs

    def _minutes(self) -> int | None:
        eta = getattr(self.coordinator, "eta", None)
        return None if eta is None else eta.minutes(self._vid, time.time())

    @callback
    def _tick(self, _now: Any) -> None:
        # Keep the map label counting down between position updates.
        if self._shown_label is None or not self.available:
            return
        if map_label(self._vname, self._minutes()) != self._shown_label:
            self.async_write_ha_state()

    @property
    def available(self) -> bool:
        # CHANGED: Available if we have current data OR cached position
        # This prevents going unavailable during transient failures
        
        # If we have current data for this vehicle, definitely available
        if self._vid in (self.coordinator.data or {}):
            return super().available
        
        # If coordinator is working (even if this vehicle not in current data),
        # stay available if we have cached position
        if super().available and self._last_latitude is not None and self._last_longitude is not None:
            return True
        
        # If we have cached position, stay available even if coordinator failed
        # (coordinator might be returning cached data that doesn't include this vehicle)
        if self._last_latitude is not None and self._last_longitude is not None:
            return True
        
        # No current data and no cached position - unavailable
        return False
