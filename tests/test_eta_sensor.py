"""ETA sensor set up through Home Assistant with a fake TrackMate client."""
import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.trackmate.const import DOMAIN

VERSION = 2

HOME = (40.659637, -73.935364)


def _veh(lat, lon):
    return {"bus5": {"id": "bus5", "name": "ULY BUS 5", "latitude": lat,
                     "longitude": lon, "speed": 20, "heading": 180,
                     "last_update": None, "source": "signalr"}}


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


async def test_eta_sensor(hass):
    hass.config.latitude, hass.config.longitude = HOME
    state = {"v": _veh(HOME[0] + 0.02, HOME[1])}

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
    entry = MockConfigEntry(domain=DOMAIN, version=VERSION, data={
        "flaresolverr_url": "http://x", "username": "u", "password": "p"})
    entry.add_to_hass(hass)
    with patch("custom_components.trackmate.TrackmateClient",
               return_value=client):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    sensors = sorted(s.entity_id for s in hass.states.async_all("sensor"))
    assert sensors == ["sensor.uly_bus_5_eta_home", "sensor.uly_bus_5_speed",
                       "sensor.uly_bus_5_status"], sensors
    eid = "sensor.uly_bus_5_eta_home"
    tracker = "device_tracker.uly_bus_5_uly_bus_5"
    assert hass.states.get(tracker).attributes["map_label"] == "5🚌"
    assert hass.states.get(tracker).attributes["minutes_home"] is None
    assert hass.states.get(eid).state == "unknown"

    coord = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    # First the bus drives south past the house: that is a learned route.
    t = time.time() + 10
    for i in range(40):
        coord.eta.ingest(_veh(HOME[0] + 0.02 - 0.001 * i, HOME[1]),
                         now=t + 25 * i)
    assert coord.eta.trips("bus5") == 1
    # A week later it drives the same way: the estimate follows that route.
    t += 7 * 86400  # same kind of day: routes are learned per kind of day
    for i in range(8):
        state["v"] = _veh(HOME[0] + 0.02 - 0.001 * i, HOME[1])
        coord.eta.ingest(state["v"], now=t + 25 * i)
    with patch("custom_components.trackmate.eta_manager.time.time",
               return_value=t + 25 * 7), \
         patch("custom_components.trackmate.sensor.time.time",
               return_value=t + 25 * 7):
        coord.async_set_updated_data(state["v"])
        await hass.async_block_till_done()
    st = hass.states.get(eid)
    assert st.attributes["method"] == "route"
    # Closest to the house at step 20; now at step 7: 13 steps of 25 s.
    assert 5 <= int(st.state) <= 6, st.state
    assert st.attributes["unit_of_measurement"] == "min"
    with patch("custom_components.trackmate.eta_manager.time.time",
               return_value=t + 25 * 7), \
         patch("custom_components.trackmate.device_tracker.time.time",
               return_value=t + 25 * 7):
        coord.async_set_updated_data(dict(state["v"]))
        await hass.async_block_till_done()
    tr = hass.states.get(tracker).attributes
    assert tr["minutes_home"] == int(st.state)
    assert tr["map_label"] == f"5 - {st.state}min"

    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
