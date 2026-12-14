"""Quiet-tracker problem sensors for Trackmate GPS."""

from __future__ import annotations

import time

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .bus_entity import BusInfoEntity, setup_per_bus
from .status import tracker_quiet


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    setup_per_bus(hass, entry, async_add_entities, [TrackmateQuietSensor])


class TrackmateQuietSensor(BusInfoEntity, BinarySensorEntity):
    """On when the bus's tracker has stopped reporting."""

    key = "tracker_quiet"
    _attr_name = "Tracker quiet"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def value(self, now: float) -> bool | None:
        return tracker_quiet(self.speed, self.recorded, now)

    @property
    def is_on(self) -> bool | None:
        return self.value(time.time())
