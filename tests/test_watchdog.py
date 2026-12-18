"""The coordinator restarts a stopped or hung listener and keeps warning
while reconnecting fails."""

from __future__ import annotations

import asyncio
import logging
import time
from unittest.mock import AsyncMock, MagicMock

from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.trackmate import coordinator as coord_mod
from custom_components.trackmate.api import TrackmateConnectionError
from custom_components.trackmate.const import DOMAIN
from custom_components.trackmate.coordinator import TrackmateCoordinator


def _client():
    c = MagicMock()
    c.live = True
    c.logged_in = True
    c.vehicles.return_value = {"11": {"id": "11", "latitude": 1.0,
                                      "longitude": 2.0}}
    c.connect_live = AsyncMock(return_value=c.vehicles.return_value)
    c.fetch_latest = AsyncMock(return_value=False)
    c.disconnect_live = AsyncMock()
    c.login = AsyncMock()
    return c


async def _coordinator(hass, client):
    entry = MockConfigEntry(domain=DOMAIN, data={}, options={})
    entry.add_to_hass(hass)
    coord = TrackmateCoordinator(hass, entry, client)
    coord.data = client.vehicles.return_value
    return coord


async def test_hung_listener_is_restarted(hass, caplog):
    client = _client()

    async def hang():
        await asyncio.Event().wait()

    client.poll_live = AsyncMock(side_effect=hang)
    coord = await _coordinator(hass, client)
    coord.start_listener()
    await asyncio.sleep(0)
    first = coord._listener
    coord._last_activity = time.monotonic() - coord_mod._STUCK_AFTER - 1
    with caplog.at_level(logging.WARNING):
        await coord._async_update_data()
    await asyncio.sleep(0)
    assert first.cancelled() or first.cancelling()
    assert coord._listener is not first and not coord._listener.done()
    assert "made no progress" in caplog.text
    coord._listener.cancel()


async def test_stopped_listener_is_restarted(hass):
    client = _client()
    coord = await _coordinator(hass, client)
    done = hass.loop.create_future()
    done.set_result(None)
    coord._listener = done
    client.poll_live = AsyncMock(side_effect=asyncio.Event().wait)
    await coord._async_update_data()
    assert coord._listener is not done and not coord._listener.done()
    coord._listener.cancel()


async def test_repeat_failures_warn_again(hass, caplog, monkeypatch):
    monkeypatch.setattr(coord_mod, "_BACKOFF_START", 0)
    client = _client()
    client.live = False
    errors = iter(["SignalR negotiate failed (404)",
                   "SignalR negotiate failed (404)",
                   "SignalR negotiate failed (500)"])

    async def fail():
        try:
            raise TrackmateConnectionError(next(errors))
        except StopIteration:
            await asyncio.Event().wait()

    client.connect_live = AsyncMock(side_effect=fail)
    coord = await _coordinator(hass, client)
    with caplog.at_level(logging.WARNING):
        coord.start_listener()
        for _ in range(20):
            await asyncio.sleep(0)
    coord._listener.cancel()
    warnings = [r.getMessage() for r in caplog.records
                if r.levelno == logging.WARNING]
    assert warnings[0].startswith("Trackmate live connection lost")
    assert any("500" in w and "3 tries" in w for w in warnings)
    assert sum("(404)" in w for w in warnings) == 1


async def test_latest_positions_checked_while_live(hass):
    client = _client()
    calls = 0

    async def poll():
        nonlocal calls
        calls += 1
        if calls > 1:
            await asyncio.Event().wait()
        return False

    client.poll_live = AsyncMock(side_effect=poll)
    client.fetch_latest = AsyncMock(return_value=True)
    coord = await _coordinator(hass, client)
    coord._last_latest = time.monotonic() - coord_mod._LATEST_EVERY - 1
    coord.start_listener()
    for _ in range(10):
        await asyncio.sleep(0)
    client.fetch_latest.assert_awaited_once()
    coord._listener.cancel()
