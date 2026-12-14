"""Tests for the learned ETA model (no Home Assistant needed)."""
import importlib.util
import pathlib
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

_path = pathlib.Path(__file__).parents[1] / "custom_components/trackmate/eta.py"
_spec = importlib.util.spec_from_file_location("trackmate_eta", _path)
eta = importlib.util.module_from_spec(_spec)
sys.modules["trackmate_eta"] = eta
_spec.loader.exec_module(eta)

TZ = ZoneInfo("America/New_York")
HOME = (40.659637, -73.935364)


def _route():
    """Points every ~100 m: 3 km north to south past the house, then on."""
    start = (HOME[0] + 0.027, HOME[1] + 0.0015)  # ~3 km north
    end = (HOME[0] - 0.009, HOME[1] + 0.0015)  # ~1 km past
    n = 40
    return [(start[0] + (end[0] - start[0]) * i / n,
             start[1] + (end[1] - start[1]) * i / n) for i in range(n + 1)]


def _drive(bus, day, hh, mm, step=25.0, wait_at_start=0):
    """Feed one trip. Returns (ts of each point, learned?)."""
    t = datetime(2026, 12, day, hh, mm, tzinfo=TZ).timestamp()
    pts = _route()
    learned = False
    times = []
    for _ in range(int(wait_at_start // 60)):
        learned |= bus.update(t, *pts[0])
        t += 60
    for p in pts:
        times.append(t)
        learned |= bus.update(t, *p)
        t += step
    return times, learned


def test_distance():
    assert abs(eta.distance_m(40.0, -74.0, 40.001, -74.0) - 111.2) < 1


def test_learns_and_estimates():
    bus = eta.BusEta(*HOME, TZ)
    for day in (7, 8, 9):
        _, learned = _drive(bus, day, 7, 30)
        assert learned
    assert bus.trips == 3

    # Day 4: stop halfway and ask.
    pts = _route()
    t = datetime(2026, 12, 10, 7, 32, tzinfo=TZ).timestamp()
    for p in pts[:12]:
        bus.update(t, *p)
        t += 25
    est = bus.estimate()
    assert est is not None and est.method == "learned"
    # Closest approach is point 30 (house is 3.0 of 4.0 km along).
    expected = (30 - 11) * 25
    assert abs(est.seconds - expected) <= 50, (est.seconds, expected)


def test_waiting_bus_counts_from_departure():
    bus = eta.BusEta(*HOME, TZ)
    for day in (7, 8, 9):
        _drive(bus, day, 7, 30, wait_at_start=600)
    t = datetime(2026, 12, 10, 7, 25, tzinfo=TZ).timestamp()
    bus.update(t, *_route()[0])
    est = bus.estimate()
    assert est is not None
    assert abs(est.seconds - 30 * 25) <= 60


def test_other_time_of_day_not_used():
    bus = eta.BusEta(*HOME, TZ)
    for day in (7, 8, 9):
        _drive(bus, day, 7, 30)
    # Same spot at 1 PM, parked: nothing learned for that time, not approaching.
    t = datetime(2026, 12, 10, 13, 0, tzinfo=TZ).timestamp()
    bus.update(t, *_route()[5])
    bus.update(t + 60, *_route()[5])
    assert bus.estimate() is None


def test_fallback_when_approaching():
    bus = eta.BusEta(*HOME, TZ)
    pts = _route()
    t = 1_765_000_000.0
    for p in pts[:10]:
        bus.update(t, *p)
        t += 25
    est = bus.estimate()
    assert est is not None and est.method == "estimate"


def test_here_inside_radius():
    bus = eta.BusEta(*HOME, TZ)
    pts = _route()
    t = 1_765_000_000.0
    for p in pts[:30]:
        bus.update(t, *p)
        t += 25
    est = bus.estimate()
    assert est is not None and est.method == "here"


def test_parked_near_home_is_not_a_trip():
    bus = eta.BusEta(*HOME, TZ)
    t = 1_765_000_000.0
    near = (HOME[0] - 0.002, HOME[1])
    far = (HOME[0] - 0.006, HOME[1])
    for _ in range(20):
        bus.update(t, *near)
        t += 60
    assert not bus.update(t, *far)
    assert bus.trips == 0


def test_round_trip_storage():
    bus = eta.BusEta(*HOME, TZ)
    for day in (7, 8):
        _drive(bus, day, 7, 30)
    other = eta.BusEta(*HOME, TZ)
    other.load(bus.to_dict())
    assert other.cells == bus.cells and other.trips == 2


def test_max_samples_per_cell():
    bus = eta.BusEta(*HOME, TZ)
    for i in range(20):
        _drive(bus, 1 + i, 7, 30)
    assert all(len(v) <= eta.MAX_PER_CELL for v in bus.cells.values())


def test_parse_record_time():
    ts = eta.parse_record_time("12/11/26 05:19 AM", TZ)
    assert datetime.fromtimestamp(ts, TZ).strftime("%H:%M") == "05:19"
    assert eta.parse_record_time("/Date(1765448340000)/", TZ) == 1765448340
    assert eta.parse_record_time("2026-12-11T05:19:00", TZ) is not None
    assert eta.parse_record_time("garbage", TZ) is None
    assert eta.parse_record_time(None, TZ) is None
