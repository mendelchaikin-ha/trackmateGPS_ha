"""A bus with no learned routes learns them from recorder history."""
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from homeassistant.core import State

from custom_components.trackmate import eta_manager
from custom_components.trackmate.eta_manager import EtaManager

HOME = (40.659637, -73.935364)


def _trip(start):
    """Positions every 25 s, 2 km north to 1 km south, past the house."""
    return [(start + 25 * i, HOME[0] + 0.018 - 0.001 * i, HOME[1])
            for i in range(28)]


async def test_learns_routes_from_history(hass):
    hass.config.latitude, hass.config.longitude = HOME
    mgr = EtaManager(hass, "entry")
    await mgr.async_load()
    assert mgr.needs_history("bus5")

    now = datetime.now(timezone.utc).timestamp()
    rows = _trip(now - 3 * 86400) + _trip(now - 2 * 86400)
    asked = []

    def fake_read(entity_id, start, end):
        asked.append((entity_id, start, end))
        return [r for r in rows if start.timestamp() <= r[0] < end.timestamp()]

    recorder = MagicMock()

    async def run(func, *args):
        return func(*args)

    recorder.async_add_executor_job = run
    with patch.object(eta_manager, "SEED_DELAY", 0), \
         patch.object(eta_manager, "SEED_PAUSE", 0), \
         patch("homeassistant.components.recorder.get_instance",
               return_value=recorder), \
         patch.object(mgr, "_read_history", side_effect=fake_read):
        await mgr.async_learn_from_history("bus5", "device_tracker.bus5")

    assert len(mgr.bus("bus5").routes) == 2
    assert mgr.trips("bus5") == 2
    assert not mgr.needs_history("bus5")
    # Read in pieces of a few hours, over the last three weeks.
    span = asked[-1][2] - asked[0][1]
    days = eta_manager.SEED_DAYS
    assert timedelta(days=days - 0.1) < span <= timedelta(days=days, minutes=1)
    assert all(e - s <= eta_manager.SEED_CHUNK for _, s, e in asked)


async def test_reads_history_again_after_an_upgrade(hass):
    """A bus that learned before the kind-of-day change reads history once
    more; routes it already had are not added twice."""
    hass.config.latitude, hass.config.longitude = HOME
    mgr = EtaManager(hass, "entry")
    await mgr.async_load()
    now = datetime.now(timezone.utc).timestamp()
    rows = _trip(now - 3 * 86400) + _trip(now - 2 * 86400)
    for ts, lat, lon in _trip(now - 2 * 86400):
        mgr.bus("bus5").update(ts, lat, lon)
    mgr.bus("bus5").end_visit()
    for i in range(1, 5):  # drive off so the visit closes
        mgr.bus("bus5").update(now - 2 * 86400 + 900 + 60 * i,
                               HOME[0] - 0.03 * i, HOME[1])
    assert len(mgr.bus("bus5").routes) == 1
    assert mgr.needs_history("bus5")  # learned before, but not seeded

    recorder = MagicMock()

    async def run(func, *args):
        return func(*args)

    recorder.async_add_executor_job = run
    with patch.object(eta_manager, "SEED_DELAY", 0), \
         patch.object(eta_manager, "SEED_PAUSE", 0), \
         patch("homeassistant.components.recorder.get_instance",
               return_value=recorder), \
         patch.object(mgr, "_read_history", side_effect=lambda e, s, t: [
             r for r in rows if s.timestamp() <= r[0] < t.timestamp()]):
        await mgr.async_learn_from_history("bus5", "device_tracker.bus5")

    assert len(mgr.bus("bus5").routes) == 2
    assert not mgr.needs_history("bus5")
    assert mgr.bus("bus5").seeded == eta_manager.SEED_VERSION


async def test_read_history_skips_stale_positions(hass):
    hass.config.latitude, hass.config.longitude = HOME
    hass.config.time_zone = "America/New_York"
    mgr = EtaManager(hass, "entry")
    when = datetime(2026, 12, 14, 20, 0, tzinfo=timezone.utc)  # 3 PM local
    fresh = State("device_tracker.bus5", "not_home", {
        "latitude": 40.66, "longitude": -73.93,
        "trackmate_last_update": "12/14/26 02:59 PM"}, last_updated=when)
    stale = State("device_tracker.bus5", "not_home", {
        "latitude": 40.66, "longitude": -73.93,
        "trackmate_last_update": "12/14/26 10:18 AM"}, last_updated=when)
    blank = State("device_tracker.bus5", "unavailable", {},
                  last_updated=when)
    with patch("homeassistant.components.recorder.history."
               "state_changes_during_period",
               return_value={"device_tracker.bus5": [fresh, stale, blank]}):
        rows = mgr._read_history("device_tracker.bus5", when, when)
    assert rows == [(when.timestamp(), 40.66, -73.93)]
