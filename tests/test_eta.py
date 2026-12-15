"""Tests for the route-following ETA model (no Home Assistant needed)."""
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
DLAT = 1 / 111_195  # degrees per metre north
DLON = DLAT / 0.7585  # degrees per metre east at this latitude


def _at(east_m, north_m):
    return (HOME[0] + north_m * DLAT, HOME[1] + east_m * DLON)


def _line(a, b, step=50):
    """Points every ``step`` metres from a to b (in metres east, north)."""
    n = max(1, int(round(((b[0] - a[0]) ** 2 + (b[1] - a[1]) ** 2) ** 0.5 / step)))
    return [(a[0] + (b[0] - a[0]) * i / n, a[1] + (b[1] - a[1]) * i / n)
            for i in range(n)]


def _winding():
    """A school-bus loop: it passes 400 m from the house early, drives
    1.5 km away, and only then comes back to the house.

    School (400, 1500) -> south to (400, 0) -> on south to (400, -1500)
    -> west to (-400, -1500) -> north to (-400, 0) -> east to the house
    -> on east to (800, 0).
    """
    legs = [((400, 1500), (400, 0)), ((400, 0), (400, -1500)),
            ((400, -1500), (-400, -1500)), ((-400, -1500), (-400, 0)),
            ((-400, 0), (0, 0)), ((0, 0), (800, 0))]
    pts = []
    for a, b in legs:
        pts += _line(a, b)
    pts.append((800, 0))
    return pts


def _straight():
    """3 km north to 1 km south, past the house."""
    return _line((0, 3000), (0, -1000), 100) + [(0, -1000)]


def _t(day, hh, mm):
    return datetime(2026, 12, day, hh, mm, tzinfo=TZ).timestamp()


def _drive(bus, pts, t, step=10.0, wait_at_start=0, upto=None):
    """Feed positions every ``step`` seconds. Returns (times, learned?)."""
    learned = False
    times = []
    for _ in range(int(wait_at_start // 60)):
        learned |= bus.update(t, *_at(*pts[0]))
        t += 60
    for p in pts[:upto]:
        times.append(t)
        learned |= bus.update(t, *_at(*p))
        t += step
    return times, learned


def _leave(bus, t):
    """Drive off far away so the visit closes."""
    for i in range(1, 5):
        bus.update(t + 20 * i, *_at(800 + 600 * i, -1000))


def _learn_days(bus, pts, days=(7, 8, 9), hh=15, mm=30, step=10.0, **kw):
    for day in days:
        times, _ = _drive(bus, pts, _t(day, hh, mm), step, **kw)
        _leave(bus, times[-1])
    return bus


def test_distance():
    assert abs(eta.distance_m(40.0, -74.0, 40.001, -74.0) - 111.2) < 1


def test_learns_straight_route():
    bus = _learn_days(eta.BusEta(*HOME, TZ), _straight())
    assert bus.trips == 3 and len(bus.routes) == 3
    pts = _straight()
    _drive(bus, pts, _t(10, 15, 31), upto=12)
    est = bus.estimate()
    assert est is not None and est.method == "route"
    # Closest approach is point 30; the bus is at point 11.
    assert abs(est.seconds - (30 - 11) * 10) <= 20, est.seconds


def test_near_pass_is_not_close():
    """The bug: 400 m away early in the loop is not 'about 3 minutes'."""
    pts = _winding()
    bus = _learn_days(eta.BusEta(*HOME, TZ), pts, step=12.0)
    arrive = next(i for i, p in enumerate(pts) if p == (0, 0))
    near = next(i for i, p in enumerate(pts) if p == (400, 0))
    _drive(bus, pts, _t(10, 15, 30), step=12.0, upto=near + 1)
    est = bus.estimate()
    assert est is not None and est.method == "route"
    expected = (arrive - near) * 12
    assert expected > 10 * 60
    assert abs(est.seconds - expected) <= 60, (est.seconds, expected)


def test_no_estimate_without_a_route():
    """No straight-line guess any more: a bus on an unknown road gets none."""
    bus = eta.BusEta(*HOME, TZ)
    _drive(bus, _straight(), _t(10, 15, 30), upto=25)
    assert bus.estimate() is None


def test_driving_the_route_backwards_does_not_fit():
    bus = _learn_days(eta.BusEta(*HOME, TZ), _straight())
    t = _t(10, 15, 30)
    # On the same street, 1 to 2 km north, but driving away from the house.
    for p in _line((0, 1000), (0, 2000), 100):
        bus.update(t, *_at(*p))
        t += 10
    assert bus.estimate() is None


def test_waiting_at_the_start_counts_to_the_usual_departure():
    pts = _straight()
    bus = _learn_days(eta.BusEta(*HOME, TZ), pts, hh=15, mm=30)
    # Parked at the start from 15:10; it usually leaves at 15:30.
    t = _t(10, 15, 10)
    for _ in range(6):
        bus.update(t, *_at(*pts[0]))
        t += 60
    est = bus.estimate()  # at 15:15
    assert est is not None
    expected = 15 * 60 + 30 * 10
    assert abs(est.seconds - expected) <= 90, (est.seconds, expected)


def test_other_time_of_day_not_used():
    bus = _learn_days(eta.BusEta(*HOME, TZ), _straight(), hh=7, mm=30)
    _drive(bus, _straight(), _t(10, 13, 0), upto=12)
    assert bus.estimate() is None


def test_here_inside_radius_without_a_route():
    bus = eta.BusEta(*HOME, TZ)
    _drive(bus, _straight(), _t(10, 15, 30), upto=29)
    est = bus.estimate()
    assert est is not None and est.method == "here"


def test_no_estimate_just_after_passing():
    bus = _learn_days(eta.BusEta(*HOME, TZ), _straight())
    _drive(bus, _straight(), _t(10, 15, 30))
    # Now 1 km past the house, driving away.
    assert bus._left is not None
    assert bus.estimate() is None


def test_loop_back_is_one_visit():
    """Out of the radius and back in within minutes: one arrival, the closest."""
    bus = eta.BusEta(*HOME, TZ)
    pts = _line((0, 3000), (0, 250), 100) + _line((0, 250), (0, 500), 50) \
        + _line((0, 500), (0, 20), 50) + _line((0, 20), (0, -3000), 100)
    times, learned = _drive(bus, pts, _t(10, 15, 30))
    assert learned and bus.trips == 1
    closest = times[next(i for i, p in enumerate(pts) if p == (0, 20))]
    assert bus.routes[0].arrived == closest


def test_holds_through_a_brief_misfit():
    bus = _learn_days(eta.BusEta(*HOME, TZ), _straight())
    pts = _straight()
    times, _ = _drive(bus, pts, _t(10, 15, 31), upto=12)
    first = bus.estimate()
    # A GPS jump 300 m sideways for one fix.
    bus.update(times[-1] + 10, *_at(300, pts[12][1]))
    est = bus.estimate()
    assert est is not None and est.method == "route"
    assert abs(est.seconds - (first.seconds - 10)) <= 5


def test_parked_near_home_is_not_a_trip():
    bus = eta.BusEta(*HOME, TZ)
    t = 1_765_000_000.0
    for _ in range(20):
        bus.update(t, *_at(0, -220))
        t += 60
    for i in range(1, 5):
        bus.update(t + 60 * i, *_at(0, -1000 - 600 * i))
    assert bus.trips == 0 and not bus.routes


def test_round_trip_storage():
    bus = _learn_days(eta.BusEta(*HOME, TZ), _straight(), days=(7, 8))
    other = eta.BusEta(*HOME, TZ)
    other.load(bus.to_dict())
    assert other.trips == 2 and len(other.routes) == 2
    assert other.routes[0].rem == [round(r) for r in bus.routes[0].rem]


def test_loads_old_cell_data():
    bus = eta.BusEta(*HOME, TZ)
    bus.load({"cells": {"1:2": [[60, 900, 1]]}, "trips": 4,
              "last_arrival": 1.0})
    assert bus.trips == 4 and bus.routes == []


def test_max_routes():
    """The newest MAX_ROUTES are kept for each kind of day."""
    bus = eta.BusEta(*HOME, TZ)
    sunday = _learn_days(eta.BusEta(*HOME, TZ), _straight(), days=(6,))
    bus.merge(sunday)
    n, i = 0, 0
    while n < eta.MAX_ROUTES + 5:
        i += 1
        start = _t(1, 7, 0) + i * 86400  # December 2, 2026 onwards
        if datetime.fromtimestamp(start, TZ).weekday() > 3:
            continue  # Monday to Thursday only
        times, _ = _drive(bus, _straight(), start)
        _leave(bus, times[-1])
        n += 1
    kinds = [r.day for r in bus.routes]
    assert kinds.count("wk") == eta.MAX_ROUTES
    assert kinds.count("sun") == 1  # not pushed out by the weekdays


def test_sunday_uses_only_sunday_routes():
    """Sunday runs another schedule, so weekday routes are not used."""
    bus = _learn_days(eta.BusEta(*HOME, TZ), _straight())  # Mon-Wed Dec 7-9
    _drive(bus, _straight(), _t(13, 15, 30), upto=12)  # Sunday
    assert bus.estimate() is None

    bus = _learn_days(eta.BusEta(*HOME, TZ), _straight(), days=(6, 7, 8))
    _drive(bus, _straight(), _t(13, 15, 30), upto=12)  # Sunday
    est = bus.estimate()
    assert est is not None and est.method == "route" and est.samples == 1


def test_friday_uses_only_friday_routes():
    bus = _learn_days(eta.BusEta(*HOME, TZ), _straight(), days=(4, 11), hh=12)
    _drive(bus, _straight(), _t(17, 12, 0), upto=12)  # Thursday
    assert bus.estimate() is None
    _drive(bus, _straight(), _t(18, 12, 0), upto=12)  # Friday
    est = bus.estimate()
    assert est is not None and est.samples == 2
    assert {r.day for r in bus.routes} == {"fri"}


def test_seeded_is_stored():
    bus = eta.BusEta(*HOME, TZ)
    bus.seeded = 2
    other = eta.BusEta(*HOME, TZ)
    other.load(bus.to_dict())
    assert other.seeded == 2
    other.load({"routes": [], "trips": 3})
    assert other.seeded == 0


def test_merge_skips_known_routes():
    a = _learn_days(eta.BusEta(*HOME, TZ), _straight(), days=(7, 8))
    b = _learn_days(eta.BusEta(*HOME, TZ), _straight(), days=(8, 9))
    assert a.merge(b) == 1
    assert len(a.routes) == 3 and a.trips == 3


def test_parse_record_time():
    ts = eta.parse_record_time("12/11/26 05:19 AM", TZ)
    assert datetime.fromtimestamp(ts, TZ).strftime("%H:%M") == "05:19"
    assert eta.parse_record_time("/Date(1765448340000)/", TZ) == 1765448340
    assert eta.parse_record_time("2026-12-11T05:19:00", TZ) is not None
    assert eta.parse_record_time("garbage", TZ) is None
    assert eta.parse_record_time(None, TZ) is None
