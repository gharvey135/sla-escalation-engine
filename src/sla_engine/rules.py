"""SLA rules: the ticket state machine, the two SLA clocks and the escalation ladder.

Everything here is a pure function of (state, event, policy, now). Nothing reads
the database, the wall clock or the network; the orchestrator in engine.py does
that and calls in here to decide what should happen.
"""

from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from enum import StrEnum

from .business_time import Calendar, add_business_seconds, business_seconds
from .policy import LEVELS, Policy

CLOCKS = ("first_response", "resolution")
EVENT_TYPES = (
    "created",
    "agent_replied",
    "awaiting_customer",
    "customer_replied",
    "resolved",
    "reopened",
    "closed",
    "priority_changed",
    "reassigned",
)


class InvalidTransition(Exception):
    pass


class BadEvent(ValueError):
    pass


class Status(StrEnum):
    NEW = "new"
    OPEN = "open"
    PENDING_CUSTOMER = "pending_customer"
    RESOLVED = "resolved"
    CLOSED = "closed"


_S = Status
_LIVE = (_S.NEW, _S.OPEN, _S.PENDING_CUSTOMER, _S.RESOLVED)
TRANSITIONS: dict[str, dict[Status, Status]] = {
    "agent_replied": {_S.NEW: _S.OPEN, _S.OPEN: _S.OPEN, _S.PENDING_CUSTOMER: _S.PENDING_CUSTOMER},
    "awaiting_customer": {_S.NEW: _S.PENDING_CUSTOMER, _S.OPEN: _S.PENDING_CUSTOMER},
    "customer_replied": {_S.NEW: _S.NEW, _S.OPEN: _S.OPEN, _S.PENDING_CUSTOMER: _S.OPEN},
    "resolved": {_S.NEW: _S.RESOLVED, _S.OPEN: _S.RESOLVED, _S.PENDING_CUSTOMER: _S.RESOLVED},
    "reopened": {_S.RESOLVED: _S.OPEN},
    "closed": {_S.RESOLVED: _S.CLOSED},
    "priority_changed": {s: s for s in _LIVE},
    "reassigned": {s: s for s in _LIVE},
}

# Events that count as the first response to the customer.
FIRST_RESPONSE_EVENTS = ("agent_replied", "awaiting_customer", "resolved")


def next_status(current: Status, event_type: str) -> Status:
    if event_type == "created":
        raise InvalidTransition("ticket already exists")
    allowed = TRANSITIONS.get(event_type)
    if allowed is None:
        raise BadEvent(f"unknown event type {event_type!r}")
    if current not in allowed:
        raise InvalidTransition(f"{event_type} is not allowed when the ticket is {current.value}")
    return allowed[current]


@dataclass(frozen=True)
class SlaClock:
    """One SLA clock. Time accumulates only while `running_since` is set."""

    target_s: int
    consumed_s: int = 0
    running_since: datetime | None = None
    met_at: datetime | None = None

    @property
    def running(self) -> bool:
        return self.running_since is not None

    def elapsed(self, cal: Calendar, now: datetime) -> int:
        if self.running_since is None:
            return self.consumed_s
        return self.consumed_s + business_seconds(cal, self.running_since, now)

    def pause(self, cal: Calendar, at: datetime) -> SlaClock:
        if self.running_since is None:
            return self
        return replace(self, consumed_s=self.elapsed(cal, at), running_since=None)

    def resume(self, at: datetime) -> SlaClock:
        if self.running_since is not None or self.met_at is not None:
            return self
        return replace(self, running_since=at)

    def stop(self, cal: Calendar, at: datetime) -> SlaClock:
        if self.met_at is not None:
            return self
        return replace(self.pause(cal, at), met_at=at)

    def crossing(self, cal: Calendar, need_s: int) -> datetime | None:
        """When elapsed time reaches `need_s`, if the clock is running and has not reached it yet."""
        if self.running_since is None or self.met_at is not None or self.consumed_s >= need_s:
            return None
        return add_business_seconds(cal, self.running_since, need_s - self.consumed_s)


@dataclass(frozen=True)
class Event:
    event_id: str
    ticket_id: str
    type: str
    at: datetime
    priority: str | None = None
    tier: str | None = None
    team: str | None = None
    assignee: str | None = None


@dataclass(frozen=True)
class TicketState:
    ticket_id: str
    priority: str
    tier: str
    team: str
    assignee: str | None
    status: Status
    created_at: datetime
    last_event_at: datetime
    first_response: SlaClock
    resolution: SlaClock
    reopen_count: int = 0

    def clock(self, name: str) -> SlaClock:
        return self.first_response if name == "first_response" else self.resolution

    def calendar(self, policy: Policy) -> Calendar:
        return policy.calendar_for(self.priority, self.tier)

    def to_json(self) -> str:
        def enc(v):
            return v.isoformat() if isinstance(v, datetime) else v

        d = asdict(self)
        d["status"] = self.status.value
        for name in CLOCKS:
            d[name] = {k: enc(v) for k, v in d[name].items()}
        d["created_at"], d["last_event_at"] = enc(self.created_at), enc(self.last_event_at)
        return json.dumps(d, sort_keys=True)

    @classmethod
    def from_json(cls, text: str) -> TicketState:
        d = json.loads(text)

        def dec(v):
            return datetime.fromisoformat(v) if isinstance(v, str) else v

        clocks = {
            name: SlaClock(
                target_s=d[name]["target_s"],
                consumed_s=d[name]["consumed_s"],
                running_since=dec(d[name]["running_since"]),
                met_at=dec(d[name]["met_at"]),
            )
            for name in CLOCKS
        }
        return cls(
            ticket_id=d["ticket_id"],
            priority=d["priority"],
            tier=d["tier"],
            team=d["team"],
            assignee=d["assignee"],
            status=Status(d["status"]),
            created_at=dec(d["created_at"]),
            last_event_at=dec(d["last_event_at"]),
            reopen_count=d.get("reopen_count", 0),
            **clocks,
        )


def open_ticket(ev: Event, policy: Policy) -> tuple[TicketState, list[tuple[str, str]]]:
    """Build the initial state from a `created` event.

    Bad reference data does not drop a ticket off SLA tracking: a missing or
    unknown value falls back to the configured default and is reported as an
    exception for someone to fix upstream.
    """
    issues: list[tuple[str, str]] = []
    priority = ev.priority
    if not priority:
        issues.append(("missing_priority", f"no priority; using {policy.default_priority}"))
        priority = policy.default_priority
    elif priority not in policy.targets:
        issues.append(("unknown_priority", f"priority {priority!r} not configured; using {policy.default_priority}"))
        priority = policy.default_priority
    tier = ev.tier
    if tier not in policy.tiers:
        kind = "missing_tier" if not tier else "unknown_tier"
        issues.append((kind, f"tier {tier!r} not configured; using {policy.default_tier}"))
        tier = policy.default_tier
    team = ev.team
    if team not in policy.teams:
        issues.append(("unknown_team", f"team {team!r} not configured; using {policy.default_team}"))
        team = policy.default_team
    target = policy.target(priority, tier)
    state = TicketState(
        ticket_id=ev.ticket_id,
        priority=priority,
        tier=tier,
        team=team,
        assignee=ev.assignee,
        status=Status.NEW,
        created_at=ev.at,
        last_event_at=ev.at,
        first_response=SlaClock(target.first_response_s, running_since=ev.at),
        resolution=SlaClock(target.resolution_s, running_since=ev.at),
    )
    return state, issues


def _retarget(clock: SlaClock, old_cal: Calendar, new_target_s: int, at: datetime, min_remaining: float) -> SlaClock:
    """Priority-change rule (ADR-001): keep elapsed time, apply the new target,
    but never leave less than `min_remaining` of the new target before breach."""
    if clock.met_at is not None:
        return clock
    was_running = clock.running
    paused = clock.pause(old_cal, at)
    floor = paused.consumed_s + math.ceil(min_remaining * new_target_s)
    retargeted = replace(paused, target_s=max(new_target_s, floor))
    return retargeted.resume(at) if was_running else retargeted


def apply_event(state: TicketState, ev: Event, policy: Policy) -> TicketState:
    """Apply one event at `ev.at`. Raises InvalidTransition or BadEvent."""
    new_status = next_status(state.status, ev.type)
    cal = state.calendar(policy)
    fr, res = state.first_response, state.resolution
    changes: dict = {}
    at = ev.at

    if ev.type in FIRST_RESPONSE_EVENTS:
        fr = fr.stop(cal, at)

    if ev.type == "awaiting_customer":
        res = res.pause(cal, at)
    elif ev.type == "customer_replied" and state.status == Status.PENDING_CUSTOMER:
        res = res.resume(at)
    elif ev.type == "resolved":
        res = res.stop(cal, at)
    elif ev.type == "reopened":
        res = replace(res, met_at=None, running_since=at)
        changes["reopen_count"] = state.reopen_count + 1
    elif ev.type == "reassigned":
        if not ev.assignee:
            raise BadEvent("reassigned needs an assignee")
        changes["assignee"] = ev.assignee
    elif ev.type == "priority_changed":
        if ev.priority not in policy.targets:
            raise BadEvent(f"priority_changed needs a configured priority, got {ev.priority!r}")
        new_target = policy.target(ev.priority, state.tier)
        fr = _retarget(fr, cal, new_target.first_response_s, at, policy.reprioritize_min_remaining)
        res = _retarget(res, cal, new_target.resolution_s, at, policy.reprioritize_min_remaining)
        changes["priority"] = ev.priority

    return replace(state, status=new_status, first_response=fr, resolution=res, last_event_at=at, **changes)


# --- escalation ladder -------------------------------------------------------


def need_seconds(policy: Policy, clock: SlaClock, level: str) -> int:
    return math.ceil(policy.thresholds[level] * clock.target_s)


def fraction(state: TicketState, policy: Policy, clock_name: str, now: datetime) -> float:
    c = state.clock(clock_name)
    return c.elapsed(state.calendar(policy), now) / c.target_s


def due_levels(
    state: TicketState, policy: Policy, now: datetime, recorded: set[tuple[str, str]]
) -> list[tuple[str, str, datetime]]:
    """Rungs that have been reached and not yet recorded: (clock, level, crossed_at)."""
    cal = state.calendar(policy)
    out = []
    for name in CLOCKS:
        c = state.clock(name)
        if c.met_at is not None:
            continue
        elapsed = c.elapsed(cal, now)
        for level in LEVELS:
            if (name, level) in recorded:
                continue
            need = need_seconds(policy, c, level)
            if elapsed >= need:
                out.append((name, level, c.crossing(cal, need) or now))
    return out


def next_check(state: TicketState, policy: Policy, recorded: set[tuple[str, str]]) -> datetime | None:
    """The next instant at which a running clock reaches an unrecorded rung."""
    cal = state.calendar(policy)
    times = []
    for name in CLOCKS:
        c = state.clock(name)
        for level in LEVELS:
            if (name, level) in recorded:
                continue
            t = c.crossing(cal, need_seconds(policy, c, level))
            if t is not None:
                times.append(t)
            break  # rungs are ordered; the first unrecorded one is the earliest
    return min(times, default=None)


def deadline(state: TicketState, policy: Policy, clock_name: str) -> datetime | None:
    """When the clock breaches if nothing changes. None if met or paused."""
    c = state.clock(clock_name)
    return c.crossing(state.calendar(policy), need_seconds(policy, c, "breach"))


def recipients(level: str, state: TicketState, policy: Policy) -> list[tuple[str, str]]:
    """(role, address) pairs for one rung."""
    team = policy.teams[state.team]
    if level == "warn":
        return [("assignee", state.assignee)] if state.assignee else [("team_lead", team.team_lead)]
    if level == "escalate":
        return [("team_lead", team.team_lead)]
    out = [("manager", team.manager)]
    if state.tier in policy.top_tiers:
        out.append(("customer_success", policy.customer_success))
    return out
