"""'Usually here' fallback for a bus that has not set off yet.

The learned-route ETA (eta.py) only answers once the bus is on a route it
knows. A bus parked somewhere new, or only sending its half-hourly heartbeat,
has no route fit, so the sensor would be blank all morning.

Until the bus is moving, this gives the time of day it usually reaches the
house on this kind of day instead, marked ``method: usual``. As soon as the
bus moves, the fallback stops: then either a route fits (``method: route``)
or there is no estimate, as before.

No Home Assistant imports, so it can be tested on its own.
"""

from __future__ import annotations

import math
import statistics

from .eta import STOP_RADIUS, WAIT_CHECK, BusEta

USUAL_AHEAD = 120  # minutes ahead a usual arrival may be
USUAL_LATE = 30  # minutes past a usual arrival it still shows (bus late)
USUAL_GROUP = 20  # minutes: arrivals this close to the next one count with it
MOVE_FRESH = 5 * 60  # seconds: a fix older than this cannot show movement
VISITED = 45 * 60  # seconds: an arrival this soon after the last visit is done


def moving(bus: BusEta, now: float) -> bool:
    """True if the bus's recent fixes show it driving."""
    trail = bus._trail  # noqa: SLF001 - same package
    if not trail:
        return False
    cur = trail[-1]
    if now - cur.ts > MOVE_FRESH:
        return False  # only old fixes: parked (heartbeats) or offline
    # Fixes of the last few minutes, plus the one before them however old
    # (a bus that just set off after a long silence has only that to compare).
    for k in range(len(trail) - 2, -1, -1):
        f = trail[k]
        if math.hypot(f.x - cur.x, f.y - cur.y) > STOP_RADIUS:
            return True
        if cur.ts - f.ts > WAIT_CHECK:
            break
    return False


def usual_arrival(bus: BusEta, now: float) -> float | None:
    """Epoch seconds of the next usual arrival at home, or None.

    Uses the arrival times of day of routes learned on the same kind of day.
    """
    day = bus._day(now)  # noqa: SLF001
    now_tod = bus._tod(now)  # noqa: SLF001
    diffs: list[int] = []
    for r in bus.routes:
        if r.day != day:
            continue
        d = (r.tod - now_tod) % 1440
        if d > 720:
            d -= 1440
        if not -USUAL_LATE <= d <= USUAL_AHEAD:
            continue
        at = now + d * 60
        if bus.last_visit is not None and abs(at - bus.last_visit) < VISITED:
            continue  # this run already came by
        diffs.append(d)
    if not diffs:
        return None
    diffs.sort()
    group = [d for d in diffs if d <= diffs[0] + USUAL_GROUP]
    minutes = statistics.median(group)
    # Whole minute of day, as the learned times are.
    return 60 * math.floor((now + minutes * 60) / 60)
