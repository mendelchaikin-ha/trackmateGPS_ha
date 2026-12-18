"""Tests for the 'usually here' fallback (no Home Assistant needed)."""
import importlib.util
import pathlib
import sys
import types
from datetime import datetime
from zoneinfo import ZoneInfo

_dir = pathlib.Path(__file__).parents[1] / "custom_components/trackmate"
_pkg = types.ModuleType("tm_usual_pkg")
_pkg.__path__ = [str(_dir)]
sys.modules["tm_usual_pkg"] = _pkg


def _load(name):
    spec = importlib.util.spec_from_file_location(
        f"tm_usual_pkg.{name}", _dir / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


eta = _load("eta")
usual = _load("usual")

TZ = ZoneInfo("America/New_York")
HOME = (40.659637, -73.935364)
DLAT = 1 / 111_195
DLON = DLAT / 0.7585


def _ts(h, m, s=0, day=15):  # 2026-12-15 is a Tuesday
    return datetime(2026, 12, day, h, m, s, tzinfo=TZ).timestamp()


def _pos(east_m, north_m):
    return HOME[0] + north_m * DLAT, HOME[1] + east_m * DLON


def _bus(arrivals):
    """A bus that has learned routes arriving at the given (day, h, m)."""
    bus = eta.BusEta(*HOME, TZ)
    for day, h, m in arrivals:
        arrived = _ts(h, m, day=day)
        pts = [(600.0, *_pos(0, 1500)), (300.0, *_pos(0, 750)),
               (0.0, *_pos(0, 0))]
        bus.routes.append(bus._route(arrived, pts))
    return bus


WEEKDAY = [(14, 8, 20), (10, 8, 19), (9, 8, 22), (8, 16, 5), (11, 8, 0)]


def test_usual_time_while_parked():
    bus = _bus(WEEKDAY)  # the 11th was a Friday: not used on a Tuesday
    # Parked 1.4 km away with only half-hourly heartbeats.
    bus.update(_ts(7, 18), *_pos(-500, 1300))
    bus.update(_ts(7, 48), *_pos(-500, 1301))
    now = _ts(8, 2)
    assert not usual.moving(bus, now)
    assert usual.usual_arrival(bus, now) == _ts(8, 20)


def test_no_usual_time_once_moving():
    bus = _bus(WEEKDAY)
    bus.update(_ts(7, 48), *_pos(-500, 1300))
    bus.update(_ts(8, 1), *_pos(-200, 1300))  # set off after a long silence
    assert usual.moving(bus, _ts(8, 2))
    bus.update(_ts(8, 1, 30), *_pos(-180, 1300))
    bus.update(_ts(8, 2), *_pos(-170, 1300))  # crawling in traffic
    assert usual.moving(bus, _ts(8, 2, 10))


def test_gps_jitter_is_not_moving():
    bus = _bus(WEEKDAY)
    for k, m in enumerate((0, 5, 2, 7)):
        bus.update(_ts(7, 50 + 2 * k), *_pos(m, 1300))
    assert not usual.moving(bus, _ts(8, 0))


def test_usual_window():
    bus = _bus(WEEKDAY)
    assert usual.usual_arrival(bus, _ts(5, 30)) is None  # over 2 h ahead
    assert usual.usual_arrival(bus, _ts(8, 30)) == _ts(8, 20)  # bus late
    assert usual.usual_arrival(bus, _ts(14, 30)) == _ts(16, 5)
    assert usual.usual_arrival(bus, _ts(22, 0)) is None


def test_no_usual_time_after_the_run_came_by():
    bus = _bus(WEEKDAY)
    bus.last_visit = _ts(8, 21)
    assert usual.usual_arrival(bus, _ts(8, 30)) is None


def test_other_kind_of_day_not_used():
    bus = _bus([(11, 8, 0)])  # Friday only
    assert usual.usual_arrival(bus, _ts(7, 30)) is None
    assert usual.usual_arrival(bus, _ts(7, 30, day=18)) == _ts(8, 0, day=18)
