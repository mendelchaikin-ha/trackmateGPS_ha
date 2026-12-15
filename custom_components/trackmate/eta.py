"""Arrival time (ETA) to home for each vehicle, learned from its own routes.

A school bus does not drive straight to the house. It winds through the
neighbourhood, stops, and may pass within a few blocks long before it gets
there, so distance alone says little about when it will arrive.

So each bus learns the routes it actually drives. While a bus moves, its
recent positions are kept in a trail. When it reaches its closest point to
home (inside ``arrive_radius``) and drives away again, the trail before that
moment is saved as a route: the path in order, and for each point on it how
many seconds were left until the bus reached the house. A long wait (a bus
parked at school) starts the route afresh, so a route begins when the bus
sets off.

To estimate, the bus's position is placed on each learned route it is on,
and the last few minutes of its trail must fit the same route in the same
order, so a bus driving the other way, or on a street it only crosses later,
does not count. Only routes from the same kind of day are used (Sunday,
Friday, Saturday, or Monday to Thursday), since schools run different
schedules on those days. Routes whose arrival time of day is far from now
are left out. The answer is the median of the best fits, marked ``method: route``.

When no learned route fits, there is no estimate, rather than a guess. A bus
inside the radius with nothing that fits shows ``method: here``.

This module has no Home Assistant imports so it can be tested on its own.
"""

from __future__ import annotations

import bisect
import math
import statistics
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, tzinfo
from typing import Any

EARTH_R = 6_371_000.0
M_PER_DEG = EARTH_R * math.pi / 180

ARRIVE_RADIUS = 300.0  # metres from home that count as "at the house"
EXIT_MARGIN = 75.0  # metres past the radius before an arrival is final
LOOKBACK = 50 * 60  # seconds of trail a route can reach back
REVISIT = 15 * 60  # passes this close together count as one visit
TRAIL_MAX = LOOKBACK + REVISIT + 5 * 60  # seconds of trail kept
FAR = 2000.0  # metres away that end a visit at once
MAX_ROUTES = 24  # routes kept per bus and kind of day (newest win)
POINT_SPACING = 30.0  # metres between stored route points
STOP_RADIUS = 40.0  # metres a waiting bus may drift
LONG_WAIT = 8 * 60  # a wait this long starts a new route (bus parked)
MIN_ROUTE_POINTS = 5
MIN_ROUTE_PATH = 400.0  # metres driven before an arrival counts as a trip

MATCH_DIST = 70.0  # metres from a route that still count as on it
CHECK_BACK = 10 * 60  # seconds of recent trail checked against a route
CHECK_SPACING = 40.0  # metres between the trail points checked
CHECK_POINTS = 8
PACE_SLACK = 3.0  # the bus may be this many times slower than on the route
CHECK_SLACK = 120.0  # plus this many seconds
MISS_COST = 200.0  # cost of a trail point that does not fit the route
SCORE_MAX = 60.0  # average metres off the route that still fits
TOD_LIMIT = 45  # minutes between predicted and learned arrival time of day
TOD_WEIGHT = 0.5  # metres of score per minute of time-of-day difference
K_ROUTES = 5
WAIT_CHECK = 3 * 60  # seconds still before a bus counts as waiting
MAX_WAIT = 60 * 60  # longest wait for the usual departure that is added
HOLD = 120  # seconds an estimate keeps counting down through a brief misfit

# Kind of day by weekday (Monday is 0). Schools run other schedules on Friday
# and Sunday, so each kind of day learns and matches its own routes.
DAY_KINDS = ("wk", "wk", "wk", "wk", "fri", "sat", "sun")


def distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in metres."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_R * math.asin(min(1.0, math.sqrt(a)))


def _tod_diff(a: int, b: int) -> int:
    d = abs(a - b) % 1440
    return min(d, 1440 - d)


def _seg(px: float, py: float, ax: float, ay: float, bx: float, by: float
         ) -> tuple[float, float]:
    """(distance from P to segment AB, position 0..1 of the closest point)."""
    dx, dy = bx - ax, by - ay
    ll = dx * dx + dy * dy
    t = 0.0 if ll == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / ll))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy)), t


@dataclass
class Fix:
    ts: float
    lat: float
    lon: float
    x: float
    y: float
    dist: float


@dataclass
class Estimate:
    seconds: float
    method: str  # "route" or "here"
    distance: float
    samples: int = 0


@dataclass
class Route:
    """One learned trip: points in driving order with seconds left."""

    arrived: float
    tod: int
    day: str
    rem: list[float]
    lat: list[float]
    lon: list[float]
    xs: list[float] = field(default_factory=list)
    ys: list[float] = field(default_factory=list)
    neg: list[float] = field(default_factory=list)  # -rem, ascending
    box: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)

    def place(self, to_xy) -> None:
        self.xs, self.ys = [], []
        for la, lo in zip(self.lat, self.lon):
            x, y = to_xy(la, lo)
            self.xs.append(x)
            self.ys.append(y)
        self.neg = [-r for r in self.rem]
        self.box = (min(self.xs), max(self.xs), min(self.ys), max(self.ys))

    def to_list(self) -> dict[str, Any]:
        return {"a": round(self.arrived),
                "p": [[round(r), round(la, 5), round(lo, 5)]
                      for r, la, lo in zip(self.rem, self.lat, self.lon)]}


class BusEta:
    """Learns and estimates one vehicle's arrival time at home."""

    def __init__(self, home_lat: float, home_lon: float, tz: tzinfo,
                 arrive_radius: float = ARRIVE_RADIUS) -> None:
        self.home = (home_lat, home_lon)
        self.tz = tz
        self.radius = arrive_radius
        self._kx = M_PER_DEG * math.cos(math.radians(home_lat))
        self.routes: list[Route] = []
        self.trips = 0
        self.seeded = 0  # version of the history reading done for this bus
        self.last_arrival: float | None = None
        self.last_visit: float | None = None  # last time at the house
        self._trail: deque[Fix] = deque()
        self._approach: Fix | None = None  # closest fix inside the radius
        self._left: float | None = None  # when the bus left the radius
        self._cache: tuple[float, Estimate | None] | None = None
        self._held: tuple[float, float, int] | None = None  # fit ts, arrival, n

    def _xy(self, lat: float, lon: float) -> tuple[float, float]:
        return ((lon - self.home[1]) * self._kx, (lat - self.home[0]) * M_PER_DEG)

    def _tod(self, ts: float) -> int:
        t = datetime.fromtimestamp(ts, self.tz)
        return t.hour * 60 + t.minute

    def _day(self, ts: float) -> str:
        """Kind of day: 'sun', 'fri', 'sat' or 'wk' (Monday to Thursday)."""
        return DAY_KINDS[datetime.fromtimestamp(ts, self.tz).weekday()]

    def _keep(self, routes: list[Route]) -> list[Route]:
        """Newest MAX_ROUTES routes of each kind of day, oldest first."""
        count: dict[str, int] = {}
        kept = []
        for r in sorted(routes, key=lambda r: r.arrived, reverse=True):
            if count.get(r.day, 0) < MAX_ROUTES:
                count[r.day] = count.get(r.day, 0) + 1
                kept.append(r)
        kept.reverse()
        return kept

    def _sod(self, ts: float) -> int:
        t = datetime.fromtimestamp(ts, self.tz)
        return t.hour * 3600 + t.minute * 60 + t.second

    # ── Persistence ──────────────────────────────────────────────────────

    def to_dict(self) -> dict[str, Any]:
        return {"routes": [r.to_list() for r in self.routes],
                "trips": self.trips, "last_arrival": self.last_arrival,
                "seeded": self.seeded}

    def load(self, data: dict[str, Any] | None) -> None:
        if not data:
            return
        self.trips = int(data.get("trips") or 0)
        self.seeded = int(data.get("seeded") or 0)
        self.last_arrival = data.get("last_arrival")
        routes = []
        for item in data.get("routes") or []:
            try:
                arrived = float(item["a"])
                pts = [(float(r), float(la), float(lo)) for r, la, lo in item["p"]]
            except (KeyError, TypeError, ValueError):
                continue
            if len(pts) >= 2:
                routes.append(self._route(arrived, pts))
        self.routes = self._keep(routes)
        self._cache = None

    def _route(self, arrived: float, pts: list[tuple[float, float, float]]) -> Route:
        r = Route(arrived, self._tod(arrived), self._day(arrived), [p[0] for p in pts],
                  [p[1] for p in pts], [p[2] for p in pts])
        r.place(self._xy)
        return r

    def merge(self, other: "BusEta") -> int:
        """Add routes learned elsewhere (from history). Returns how many."""
        have = [r.arrived for r in self.routes]
        new = [r for r in other.routes
               if all(abs(r.arrived - a) > 120 for a in have)]
        if not new:
            return 0
        self.routes = self._keep(self.routes + new)
        self.trips += len(new)
        latest = max(r.arrived for r in self.routes)
        if self.last_arrival is None or latest > self.last_arrival:
            self.last_arrival = latest
        self._cache = None
        return len(new)

    @property
    def last_fix(self) -> float | None:
        return self._trail[-1].ts if self._trail else None

    # ── Feeding positions ────────────────────────────────────────────────

    def update(self, ts: float, lat: float, lon: float) -> bool:
        """Add a position. Returns True when a trip was just learned."""
        if not lat or not lon:
            return False
        if self._trail and ts <= self._trail[-1].ts:
            return False

        x, y = self._xy(lat, lon)
        fix = Fix(ts, lat, lon, x, y, distance_m(lat, lon, *self.home))

        learned = False
        if fix.dist <= self.radius:
            self._left = None
            if self._approach is None or fix.dist < self._approach.dist:
                self._approach = fix
        elif self._approach is not None and fix.dist > self.radius + EXIT_MARGIN:
            # Gone past the house. It may loop back for a closer pass, so the
            # visit ends once it has stayed away a while or gone far.
            if self._left is None:
                self._left = ts
            if ts - self._left >= REVISIT or fix.dist > FAR:
                self.last_visit = self._approach.ts
                learned = self._learn(self._approach.ts)
                self._approach = None
                self._left = None

        self._trail.append(fix)
        while self._trail and ts - self._trail[0].ts > TRAIL_MAX:
            self._trail.popleft()
        return learned

    def end_visit(self) -> bool:
        """Finish a visit that is still open (end of a stretch of history)."""
        if self._approach is None or self._left is None:
            return False
        self.last_visit = self._approach.ts
        learned = self._learn(self._approach.ts)
        self._approach = None
        self._left = None
        return learned

    def _learn(self, arrived: float) -> bool:
        """Save the trail up to ``arrived`` as a route."""
        fixes = [f for f in self._trail if arrived - LOOKBACK <= f.ts <= arrived]
        self._trail = deque(f for f in self._trail if f.ts >= arrived)

        # Start after the last long wait: a parked bus has not set off yet.
        start, i, n = 0, 0, len(fixes)
        while i < n:
            j = i
            while j + 1 < n and math.hypot(fixes[j + 1].x - fixes[i].x,
                                           fixes[j + 1].y - fixes[i].y) <= STOP_RADIUS:
                j += 1
            if j + 1 < n and fixes[j + 1].ts - fixes[j].ts >= LONG_WAIT:
                j += 1  # the tracker was quiet; the path in between is unknown
            if fixes[j].ts - fixes[i].ts >= LONG_WAIT:
                start = j
            i = j + 1
        fixes = fixes[start:]

        # One point every POINT_SPACING metres, timed when the bus left it.
        pts: list[list[float]] = []
        path = 0.0
        for f in fixes:
            if pts:
                step = math.hypot(f.x - pts[-1][1], f.y - pts[-1][2])
                if step < POINT_SPACING:
                    pts[-1][0] = f.ts
                    continue
                path += step
            pts.append([f.ts, f.x, f.y, f.lat, f.lon])
        if len(pts) < MIN_ROUTE_POINTS or path < MIN_ROUTE_PATH:
            return False  # parked nearby or too little data: not a trip

        route = self._route(arrived, [(max(0.0, arrived - p[0]), p[3], p[4])
                                      for p in pts])
        self.routes = self._keep(self.routes + [route])
        self.trips += 1
        self.last_arrival = arrived
        self._cache = None
        return True

    # ── Estimating ───────────────────────────────────────────────────────

    def estimate(self) -> Estimate | None:
        """ETA from the latest position, in seconds from that fix."""
        if not self._trail:
            return None
        cur = self._trail[-1]
        if self._cache is not None and self._cache[0] == cur.ts:
            return self._cache[1]
        est = self._estimate(cur)
        self._cache = (cur.ts, est)
        return est

    def _estimate(self, cur: Fix) -> Estimate | None:
        if self._left is not None:
            self._held = None
            return None  # just passed the house and driving away
        recent = self._recent(cur)
        waiting = self._waiting(cur)
        fits: list[tuple[float, float]] = []
        day = self._day(cur.ts)
        for route in self.routes:
            if route.day != day:
                continue  # another kind of day runs another schedule
            m = self._fit(route, cur, recent)
            if m is None:
                continue
            score, rem = m
            if waiting and rem >= route.rem[0] - 30:
                # Parked where this route sets off: add the wait until the
                # time it usually leaves.
                wait = (self._sod(route.arrived - route.rem[0])
                        - self._sod(cur.ts)) % 86400
                if wait < MAX_WAIT:
                    rem += wait
            td = _tod_diff(self._tod(cur.ts + rem), route.tod)
            if td > TOD_LIMIT:
                continue
            fits.append((score + td * TOD_WEIGHT, rem))
        if fits:
            fits.sort()
            best = [rem for _, rem in fits[:K_ROUTES]]
            secs = statistics.median(best)
            self._held = (cur.ts, cur.ts + secs, len(best))
            return Estimate(secs, "route", cur.dist, len(best))
        if self._held is not None and cur.ts - self._held[0] <= HOLD:
            # A moment off the known routes (a detour, a GPS jump): keep
            # counting down from the last fit rather than going blank.
            return Estimate(max(0.0, self._held[1] - cur.ts), "route",
                            cur.dist, self._held[2])
        if self._approach is not None:
            return Estimate(0, "here", cur.dist)
        return None

    def _waiting(self, cur: Fix) -> bool:
        """True if the bus has stood still for a few minutes."""
        if cur.ts - self._trail[0].ts < WAIT_CHECK:
            return False
        for f in reversed(self._trail):
            if math.hypot(f.x - cur.x, f.y - cur.y) > STOP_RADIUS:
                return False
            if cur.ts - f.ts >= WAIT_CHECK:
                return True
        return False

    def _recent(self, cur: Fix) -> list[tuple[float, float, float]]:
        """Recent trail points (age, x, y), spaced out, newest first."""
        out: list[tuple[float, float, float]] = []
        lx, ly = cur.x, cur.y
        for f in reversed(self._trail):
            age = cur.ts - f.ts
            if age > CHECK_BACK:
                break
            if math.hypot(f.x - lx, f.y - ly) >= CHECK_SPACING:
                out.append((age, f.x, f.y))
                lx, ly = f.x, f.y
        if len(out) > CHECK_POINTS:
            step = len(out) / CHECK_POINTS
            out = [out[int(k * step)] for k in range(CHECK_POINTS)]
        return out

    def _fit(self, r: Route, cur: Fix, recent) -> tuple[float, float] | None:
        """(score, seconds left) of the best place for the bus on route r."""
        x0, x1, y0, y1 = r.box
        if not (x0 - MATCH_DIST <= cur.x <= x1 + MATCH_DIST
                and y0 - MATCH_DIST <= cur.y <= y1 + MATCH_DIST):
            return None
        xs, ys, rem = r.xs, r.ys, r.rem
        n = len(xs)
        # Places on the route near the bus; one per stretch that passes by.
        cands: list[tuple[float, float]] = []
        run: tuple[float, float] | None = None
        for i in range(n - 1):
            d, t = _seg(cur.x, cur.y, xs[i], ys[i], xs[i + 1], ys[i + 1])
            if d <= MATCH_DIST:
                here = (d, rem[i] + t * (rem[i + 1] - rem[i]))
                if run is None or here[0] < run[0]:
                    run = here
            elif run is not None:
                cands.append(run)
                run = None
        if run is not None:
            cands.append(run)

        best: tuple[float, float] | None = None
        for d, left in cands:
            total, count = d, 1
            for age, px, py in recent:
                lo, hi = left - 15, left + PACE_SLACK * age + CHECK_SLACK
                if lo > rem[0]:
                    continue  # before this route began
                # Segments whose time-left range overlaps [lo, hi].
                a = max(0, bisect.bisect_left(r.neg, -hi) - 1)
                b = min(n - 2, bisect.bisect_right(r.neg, -lo) - 1)
                cost = MISS_COST
                for i in range(a, b + 1):
                    dd, _ = _seg(px, py, xs[i], ys[i], xs[i + 1], ys[i + 1])
                    if dd < cost:
                        cost = dd
                total += cost
                count += 1
            score = total / count
            if score <= SCORE_MAX and (best is None or score < best[0]):
                best = (score, left)
        return best


_TIME_FORMATS = (
    "%m/%d/%y %I:%M %p",
    "%m/%d/%y %I:%M:%S %p",
    "%m/%d/%Y %I:%M %p",
    "%m/%d/%Y %I:%M:%S %p",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%dT%H:%M:%S.%f",
    "%Y-%m-%d %H:%M:%S",
)


def parse_record_time(value: Any, tz: tzinfo) -> float | None:
    """Epoch seconds of TrackMate's record time, or None if unreadable.

    TrackMate sends local times like "12/11/26 05:19 AM", ISO strings, or
    "/Date(1702289940000)/".
    """
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value) / (1000 if value > 1e11 else 1)
    text = str(value).strip()
    if text.startswith("/Date(") and text.endswith(")/"):
        num = text[6:-2].split("+")[0].split("-")[0]
        try:
            return int(num) / 1000
        except ValueError:
            return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=tz)
        return dt.timestamp()
    except ValueError:
        pass
    for fmt in _TIME_FORMATS:
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=tz).timestamp()
        except ValueError:
            continue
    return None
