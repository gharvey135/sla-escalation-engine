"""SLA policy loaded from YAML and validated up front, so a typo in the config
fails at startup rather than at 2am when the first P1 needs a deadline."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, time
from importlib import resources
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

from .business_time import WEEKDAYS, Calendar

LEVELS = ("warn", "escalate", "breach")
ROLES = ("assignee", "team_lead", "manager", "customer_success")


class PolicyError(ValueError):
    pass


@dataclass(frozen=True)
class Target:
    calendar: str
    first_response_s: int
    resolution_s: int


@dataclass(frozen=True)
class Team:
    team_lead: str
    manager: str


@dataclass(frozen=True)
class Policy:
    calendars: dict[str, Calendar]
    targets: dict[str, dict[str, Target]]  # priority -> tier -> target
    thresholds: dict[str, float]
    tiers: tuple[str, ...]
    top_tiers: frozenset[str]
    default_priority: str
    default_tier: str
    default_team: str
    teams: dict[str, Team]
    customer_success: str
    channels: dict[str, str]
    reprioritize_min_remaining: float = 0.25
    clock_skew_tolerance_s: int = 120

    @property
    def priorities(self) -> tuple[str, ...]:
        return tuple(self.targets)

    def target(self, priority: str, tier: str) -> Target:
        return self.targets[priority][tier]

    def calendar_for(self, priority: str, tier: str) -> Calendar:
        return self.calendars[self.target(priority, tier).calendar]


def _parse_time(value: str, where: str) -> time | None:
    if value in ("24:00", "24:00:00"):
        return None
    try:
        return time.fromisoformat(value)
    except ValueError as exc:
        raise PolicyError(f"{where}: bad time {value!r}") from exc


def _parse_calendar(name: str, raw: dict[str, Any]) -> Calendar:
    if raw.get("always_on"):
        return Calendar(name=name, always_on=True)
    tz = raw.get("timezone")
    try:
        ZoneInfo(tz)
    except (ZoneInfoNotFoundError, TypeError, ValueError) as exc:
        raise PolicyError(f"calendar {name}: unknown timezone {tz!r}") from exc
    hours: dict[int, tuple[time, time | None]] = {}
    for day, window in (raw.get("hours") or {}).items():
        if day not in WEEKDAYS:
            raise PolicyError(f"calendar {name}: unknown weekday {day!r}")
        open_t = _parse_time(window[0], f"calendar {name} {day}")
        close_t = _parse_time(window[1], f"calendar {name} {day}")
        if open_t is None or (close_t is not None and close_t <= open_t):
            raise PolicyError(f"calendar {name} {day}: window must open before it closes, same day")
        hours[WEEKDAYS.index(day)] = (open_t, close_t)
    if not hours:
        raise PolicyError(f"calendar {name}: no working hours and not always_on")
    holidays = frozenset(h if isinstance(h, date) else date.fromisoformat(str(h)) for h in raw.get("holidays") or [])
    return Calendar(name=name, timezone=tz, hours=hours, holidays=holidays)


def parse_policy(raw: dict[str, Any]) -> Policy:
    calendars = {name: _parse_calendar(name, c) for name, c in (raw.get("calendars") or {}).items()}
    tiers = tuple(raw.get("tiers") or ())
    if not tiers:
        raise PolicyError("tiers: at least one tier is required")

    thresholds = {level: float((raw.get("thresholds") or {}).get(level, 0)) for level in LEVELS}
    values = [thresholds[level] for level in LEVELS]
    if not (0 < values[0] < values[1] < values[2]):
        raise PolicyError(f"thresholds must be ascending and positive: {thresholds}")

    targets: dict[str, dict[str, Target]] = {}
    for priority, spec in (raw.get("targets") or {}).items():
        cal = spec.get("calendar")
        if cal not in calendars:
            raise PolicyError(f"targets.{priority}: unknown calendar {cal!r}")
        targets[priority] = {}
        for tier in tiers:
            try:
                fr = int(spec["first_response_minutes"][tier]) * 60
                res = int(spec["resolution_minutes"][tier]) * 60
            except (KeyError, TypeError) as exc:
                raise PolicyError(f"targets.{priority}: missing target for tier {tier!r}") from exc
            if fr <= 0 or res <= 0:
                raise PolicyError(f"targets.{priority}.{tier}: targets must be positive")
            targets[priority][tier] = Target(cal, fr, res)
    if not targets:
        raise PolicyError("targets: at least one priority is required")

    teams = {name: Team(t["team_lead"], t["manager"]) for name, t in (raw.get("teams") or {}).items()}
    defaults = raw.get("defaults") or {}
    policy = Policy(
        calendars=calendars,
        targets=targets,
        thresholds=thresholds,
        tiers=tiers,
        top_tiers=frozenset(raw.get("top_tiers") or ()),
        default_priority=defaults.get("priority", ""),
        default_tier=defaults.get("tier", ""),
        default_team=defaults.get("team", ""),
        teams=teams,
        customer_success=raw.get("customer_success", ""),
        channels=dict(raw.get("channels") or {}),
        reprioritize_min_remaining=float(raw.get("reprioritize_min_remaining", 0.25)),
        clock_skew_tolerance_s=int(raw.get("clock_skew_tolerance_seconds", 120)),
    )
    if policy.default_priority not in targets:
        raise PolicyError(f"defaults.priority {policy.default_priority!r} is not a configured priority")
    if policy.default_tier not in tiers:
        raise PolicyError(f"defaults.tier {policy.default_tier!r} is not a configured tier")
    if policy.default_team not in teams:
        raise PolicyError(f"defaults.team {policy.default_team!r} is not a configured team")
    missing = [r for r in ROLES if r not in policy.channels]
    if missing:
        raise PolicyError(f"channels: no channel for roles {missing}")
    return policy


def load_policy(path: str | Path | None = None) -> Policy:
    if path is None:
        text = resources.files("sla_engine").joinpath("defaults/policy.yaml").read_text()
    else:
        text = Path(path).read_text()
    return parse_policy(yaml.safe_load(text))
