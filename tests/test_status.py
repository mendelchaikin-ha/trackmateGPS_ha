"""Bus status, quiet tracker, map labels, and their entities."""
import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.trackmate.const import DOMAIN
from custom_components.trackmate.status import (
    bus_status, map_label, short_name, tracker_quiet)

NOW = 1_800_000_000.0


def test_bus_status():
    assert bus_status(None, None, NOW) is None
    assert bus_status(25, NOW - 30, NOW) == "moving"
    assert bus_status(0, NOW - 30, NOW) == "stopped"
    assert bus_status(2, NOW - 30, NOW) == "stopped"
    assert bus_status(None, NOW - 30, NOW) == "stopped"
    assert bus_status(25, NOW - 4 * 3600, NOW) == "offline"


def test_tracker_quiet():
    assert tracker_quiet(0, None, NOW) is None
    assert tracker_quiet(0, NOW - 60, NOW) is False
    assert tracker_quiet(0, NOW - 45 * 60, NOW) is False  # parked, fine
    assert tracker_quiet(30, NOW - 10 * 60, NOW) is False
    assert tracker_quiet(30, NOW - 45 * 60, NOW) is True  # went silent driving
    assert tracker_quiet(0, NOW - 4 * 3600, NOW) is True


def test_labels():
    assert short_name("ULY BUS 5 - 054122106874") == "5🚌"
    assert short_name("2🚌 - 054120082857") == "2🚌"
    assert short_name("BCM") == "BCM"
    assert map_label("ULY BUS 5 - 054122106874", None) == "5🚌"
    assert map_label("ULY BUS 5 - 054122106874", 7) == "5 - 7min"
    assert map_label("ULY BUS 5", 0) == "5 - 0min"
    assert map_label("2🚌 - 054120082857", 73) == "2 - 73min"
    assert map_label("BCM", 4) == "BCM - 4min"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


def _veh(speed, stamp):
    return {"bus5": {"id": "bus5", "name": "ULY BUS 5", "latitude": 40.7,
                     "longitude": -73.9, "speed": speed, "heading": 0,
                     "last_update": stamp, "source": "signalr"}}


async def test_status_entities(hass):
    from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
    hass.config.units = US_CUSTOMARY_SYSTEM
    now = time.time()
    state = {"v": _veh(25, now - 60)}
    client = MagicMock()
    client.login = AsyncMock(return_value=True)
    client.close = AsyncMock()
    client.connect_live = AsyncMock(side_effect=lambda: state["v"])
    client.disconnect_live = AsyncMock()
    client.vehicles = MagicMock(side_effect=lambda: state["v"])
    client.live = True

    async def _poll():
        await asyncio.sleep(3600)
        return False

    client.poll_live = _poll
    entry = MockConfigEntry(domain=DOMAIN, version=2, data={
        "flaresolverr_url": "http://x", "username": "u", "password": "p"})
    entry.add_to_hass(hass)
    with patch("custom_components.trackmate.TrackmateClient",
               return_value=client):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert hass.states.get("sensor.uly_bus_5_status").state == "moving"
    assert hass.states.get("sensor.uly_bus_5_speed").state == "25"
    assert hass.states.get(
        "binary_sensor.uly_bus_5_tracker_quiet").state == "off"

    coord = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    # The tracker goes silent while the bus was driving.
    later = now + 45 * 60
    with patch("custom_components.trackmate.bus_entity.time.time",
               return_value=later), \
         patch("custom_components.trackmate.sensor.time.time",
               return_value=later), \
         patch("custom_components.trackmate.binary_sensor.time.time",
               return_value=later):
        coord.async_set_updated_data(dict(state["v"]))
        await hass.async_block_till_done()
    assert hass.states.get(
        "binary_sensor.uly_bus_5_tracker_quiet").state == "on"

    # A list entry with no report keeps the last known report.
    state["v"] = {"bus5": {"id": "bus5", "name": "ULY BUS 5",
                           "latitude": None, "longitude": None,
                           "speed": None, "last_update": None,
                           "source": "vehicle_list"}}
    coord.async_set_updated_data(dict(state["v"]))
    await hass.async_block_till_done()
    assert hass.states.get("sensor.uly_bus_5_speed").state == "25"

    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
