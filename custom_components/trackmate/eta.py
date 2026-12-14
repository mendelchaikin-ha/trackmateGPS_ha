"""Learned arrival time (ETA) to home for each vehicle.

Each bus teaches itself its own route. While a bus moves, its recent
positions are kept in a short trail. When it reaches its closest point to
home (inside ``arrive_radius``) and drives away again, every position in the
trail becomes a sample: "from this spot, at this time of day, heading this
way, the bus reached home N seconds later".

Samples are kept per grid cell of about 110 m, a dozen per cell at most, so
the whole table for a bus is a few kilobytes. To estimate, the samples in the
bus's cell and the cells around it are compared by time of day, and the
median of the closest ones is the answer (a small k-nearest-neighbour).

Until a spot has been learned, a moving bus that is getting closer gets a
plain distance estimate instead, marked ``method: estimate``.

This module has no Home Assistant imports so it can be tested on its own.
"""

from __future__ import annotations

import math
import statistics
from collections import deque
from dataclasses import dataclass
from datetime import datetime, tzinfo
from typing import Any

EARTH_R = 6_371_000.0

# Grid cell size in degrees: ~111 m north-south, ~110 m east-west in NYC.
CELL_LAT = 0.001
CELL_LON = 0.0013

ARRIVE_RADIUS = 300.0  # metres from home that count as "at the house"
EXIT_MARGIN = 75.0  # metres past the radius before an arrival is final
LOOKBACK = 50 * 60  # seconds of trail learned from before an arrival
TRAIL_MAX = 50 * 60  # seconds of trail kept
MAX_PER_CELL = 12  # samples kept per cell (newest win)
K_NEAREST = 5
TOD_WINDOW = 75  # minutes of time-of-day difference still comparable
NEIGHBOUR_PENALTY = 10  # minutes added to samples from a neighbouring cell
MOVE_MIN = 25.0  # metres between fixes that count as movement

# Fallback for spots not learned yet.
ROAD_FACTOR = 1.35  # road distance / straight-line distance
FALLBACK_SPEED = 5.0  # m/s (18 km/h), city bus with stops
FALLBACK_MAX_DIST = 6000.0
APPROACH_WINDOW = 180  # seconds to look back for "getting closer"
APPROACH_MIN = 40.0  # metres closer within that window


def distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in metres."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_R * math.asin(min(1.0, math.sqrt(a)))


def bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    x = math.sin(dl) * math.cos(p2)
    y = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(x, y)) + 360) % 360


def quadrant(bearing: float | None) -> int | None:
    """0=N, 1=E, 2=S, 3=W; None when not moving."""
    if bearing is None:
        return None
    return int(((bearing + 45) % 360) // 90)


def cell_of(lat: float, lon: float) -> tuple[int, int]:
    return (math.floor(lat / CELL_LAT), math.floor(lon / CELL_LON))


def _key(cell: tuple[int, int]) -> str:
    return f"{cell[0]}:{cell[1]}"


def _tod_diff(a: int, b: int) -> int:
    d = abs(a - b) % 1440
    return min(d, 1440 - d)


@dataclass
class Fix:
    ts: float
    lat: float
    lon: float
    quad: int | None
    dist: float


@dataclass
class Estimate:
    seconds: float
    method: str  # "learned", "estimate" or "here"
    distance: float
    samples: int = 0


class BusEta:
    """Learns and estimates one vehicle's arrival time at home."""

    def __init__(self, home_lat: float, home_lon: float, tz: tzinfo,
                 arrive_radius: float = ARRIVE_RADIUS) -> None:
        self.home = (home_lat, home_lon)
        self.tz = tz
        self.radius = arrive_radius
        self.cells: dict[str, list[list[int]]] = {}
        self.trips = 0
        self.last_arrival: float | None = None
        self._trail: deque[Fix] = deque()
        self._approach: Fix | None = None  # closest fix inside the radius
        self._last_moving: Fix | None = None

    # ── Persistence ──────────────────────────────────────────────────────

    def to_dict(self) -> dict[str, Any]:
        return {"cells": self.cells, "trips": self.trips,
                "last_arrival": self.last_arrival}

    def load(self, data: dict[str, Any] | None) -> None:
        if not data:
            return
        cells = data.get("cells") or {}
        self.cells = {
            k: [list(s) for s in v if isinstance(s, list) and len(s) == 3]
            for k, v in cells.items() if isinstance(v, list)
        }
        self.trips = int(data.get("trips") or 0)
        self.last_arrival = data.get("last_arrival")

    @property
    def last_fix(self) -> float | None:
        return self._trail[-1].ts if self._trail else None

    # ── Feeding positions ────────────────────────────────────────────────

    def _tod(self, ts: float) -> int:
        t = datetime.fromtimestamp(ts, self.tz)
        return t.hour * 60 + t.minute

    def update(self, ts: float, lat: float, lon: float) -> bool:
        """Add a position. Returns True when a trip was just learned."""
        if not lat or not lon:
            return False
        if self._trail and ts <= self._trail[-1].ts:
            return False

        dist = distance_m(lat, lon, *self.home)
        quad = None
        ref = self._last_moving or (self._trail[-1] if self._trail else None)
        if ref is not None and distance_m(ref.lat, ref.lon, lat, lon) >= MOVE_MIN:
            quad = quadrant(bearing_deg(ref.lat, ref.lon, lat, lon))
        fix = Fix(ts, lat, lon, quad, dist)
        if quad is not None or self._last_moving is None:
            self._last_moving = fix

        learned = False
        if dist <= self.radius:
            if self._approach is None or dist < self._approach.dist:
                self._approach = fix
        elif self._approach is not None and dist > self.radius + EXIT_MARGIN:
            learned = self._learn(self._approach.ts)
            self._approach = None

        self._trail.append(fix)
        while self._trail and ts - self._trail[0].ts > TRAIL_MAX:
            self._trail.popleft()
        return learned

    def _learn(self, arrived: float) -> bool:
        """Turn the trail before ``arrived`` into samples."""
        per_cell: dict[str, Fix] = {}
        for f in self._trail:
            if f.ts >= arrived:
                break
            if arrived - f.ts > LOOKBACK or f.dist <= self.radius:
                continue
            # The last fix in a cell wins: when a bus waits somewhere, what
            # matters is the time from when it moved on.
            per_cell[_key(cell_of(f.lat, f.lon))] = f
        if len(per_cell) < 3:
            return False  # parked nearby or too little data: not a trip
        for key, f in per_cell.items():
            samples = self.cells.setdefault(key, [])
            samples.append([int(arrived - f.ts), self._tod(f.ts),
                            -1 if f.quad is None else f.quad])
            del samples[:-MAX_PER_CELL]
        self.trips += 1
        self.last_arrival = arrived
        self._trail = deque(f for f in self._trail if f.ts >= arrived)
        return True

    # ── Estimating ───────────────────────────────────────────────────────

    def estimate(self) -> Estimate | None:
        """ETA from the latest position, in seconds from that fix."""
        if not self._trail:
            return None
        cur = self._trail[-1]
        if self._approach is not None:
            return Estimate(0, "here", cur.dist)

        quad = cur.quad
        if quad is None and self._last_moving is not None \
                and cur.ts - self._last_moving.ts < 120:
            quad = self._last_moving.quad
        tod = self._tod(cur.ts)
        ci, cj = cell_of(cur.lat, cur.lon)
        scored: list[tuple[float, int]] = []
        for di in (-1, 0, 1):
            for dj in (-1, 0, 1):
                for secs, s_tod, s_quad in self.cells.get(_key((ci + di, cj + dj)), ()):
                    if quad is not None and s_quad >= 0 and s_quad != quad:
                        continue
                    d = _tod_diff(tod, s_tod)
                    if d > TOD_WINDOW:
                        continue
                    pen = 0 if (di == 0 and dj == 0) else NEIGHBOUR_PENALTY
                    scored.append((d + pen, secs))
        if scored:
            scored.sort()
            best = [s for _, s in scored[:K_NEAREST]]
            return Estimate(statistics.median(best), "learned", cur.dist, len(best))

        if cur.dist <= FALLBACK_MAX_DIST and self._approaching(cur):
            return Estimate(cur.dist * ROAD_FACTOR / FALLBACK_SPEED,
                            "estimate", cur.dist)
        return None

    def _approaching(self, cur: Fix) -> bool:
        """True if the bus got noticeably closer within the last minutes."""
        for f in self._trail:
            if cur.ts - f.ts <= APPROACH_WINDOW:
                return f.dist - cur.dist >= APPROACH_MIN
        return False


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
