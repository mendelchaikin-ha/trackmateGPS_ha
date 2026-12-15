"""Plain helpers for bus status, the quiet-tracker check and map labels."""

from __future__ import annotations

import re
from typing import Any

MOVING_SPEED = 3  # at or above this speed (mph) the bus counts as moving
QUIET_WHILE_MOVING = 30 * 60  # no report this long after it was moving
QUIET_ANY = 3 * 60 * 60  # no report this long at all

STATUS_MOVING = "moving"
STATUS_STOPPED = "stopped"
STATUS_OFFLINE = "offline"
STATUSES = [STATUS_MOVING, STATUS_STOPPED, STATUS_OFFLINE]

_BUS_NUMBER = re.compile(r"\bBUS\s*#?\s*(\d+)\b", re.IGNORECASE)


def as_speed(value: Any) -> float | None:
    try:
        speed = float(value)
    except (TypeError, ValueError):
        return None
    return speed if speed >= 0 else None


def bus_status(speed: float | None, recorded: float | None,
               now: float) -> str | None:
    """moving, stopped or offline, or None before the first report."""
    if recorded is None:
        return None
    if now - recorded > QUIET_ANY:
        return STATUS_OFFLINE
    if speed is not None and speed >= MOVING_SPEED:
        return STATUS_MOVING
    return STATUS_STOPPED


def tracker_quiet(speed: float | None, recorded: float | None,
                  now: float) -> bool | None:
    """True when the tracker stopped reporting, None before any report.

    A parked bus reports less often, so a short silence only counts when
    the last report had the bus moving.
    """
    if recorded is None:
        return None
    age = now - recorded
    if age > QUIET_ANY:
        return True
    moving = speed is not None and speed >= MOVING_SPEED
    return moving and age > QUIET_WHILE_MOVING


def short_name(name: str) -> str:
    """A marker-sized name: "ULY BUS 5 - 0541..." -> "5🚌"."""
    base = name.split(" - ")[0].strip() or name
    if m := _BUS_NUMBER.search(base):
        return f"{m.group(1)}🚌"
    return base


def map_label(name: str, minutes: int | None) -> str:
    """What a map marker shows: "2 - 73min" with an ETA, else "2🚌"."""
    short = short_name(name)
    if minutes is None:
        return short
    return f"{short.removesuffix('🚌').strip()} - {minutes}min"
