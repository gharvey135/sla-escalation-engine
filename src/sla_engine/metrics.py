"""Operational metrics computed from the database. Used by GET /metrics and by
the simulation report, so both always agree on definitions:

* A clock is **met** if it stopped and no breach was recorded for it, **missed**
  if a breach was recorded, and **in flight** otherwise. Compliance = met / (met + missed).
* **Cycle time** is wall-clock hours from creation to the final resolution.
* **Straight-through** = resolved with no 90% or 100% escalation and no data exception.
* **Exception rate** = share of tickets with at least one recorded exception.
* **Warned then met** = clocks that got a 75% warning and were met without a breach.
  This is correlation, not proof the warning helped; the simulation reports a
  counterfactual count separately.
"""

from __future__ import annotations

import math
import statistics
from collections import Counter, defaultdict

from .db import Database
from .rules import CLOCKS, Status, TicketState

TICKET_EXCEPTIONS = (
    "missing_priority",
    "unknown_priority",
    "missing_tier",
    "unknown_tier",
    "unknown_team",
    "arrived_late",
    "out_of_order",
    "future_timestamp",
    "invalid_transition",
    "bad_event",
)


def percentile(values: list[float], p: float) -> float | None:
    """Nearest-rank percentile."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(p / 100 * len(ordered)) - 1)]


def compute(db: Database) -> dict:
    conn = db.conn()
    tickets = [TicketState.from_json(r["state"]) for r in conn.execute("SELECT state FROM tickets ORDER BY id")]
    known = {t.ticket_id for t in tickets}
    esc = defaultdict(set)
    for r in conn.execute("SELECT ticket_id, clock, level FROM escalations"):
        esc[r["ticket_id"]].add((r["clock"], r["level"]))
    exc_by_ticket = defaultdict(set)
    exc_kinds: Counter[str] = Counter()
    for r in conn.execute("SELECT ticket_id, kind FROM exceptions"):
        exc_kinds[r["kind"]] += 1
        if r["ticket_id"] in known and r["kind"] in TICKET_EXCEPTIONS:
            exc_by_ticket[r["ticket_id"]].add(r["kind"])

    compliance: dict[str, dict[str, dict[str, Counter]]] = {
        "priority": defaultdict(lambda: defaultdict(Counter)),
        "tier": defaultdict(lambda: defaultdict(Counter)),
    }
    cycle_hours, warned_then_met = [], 0
    resolved = straight_through = 0
    for t in tickets:
        for name in CLOCKS:
            c = t.clock(name)
            breached = (name, "breach") in esc.get(t.ticket_id, ())
            outcome = "missed" if breached else ("met" if c.met_at else "in_flight")
            compliance["priority"][t.priority][name][outcome] += 1
            compliance["tier"][t.tier][name][outcome] += 1
            if outcome == "met" and (name, "warn") in esc.get(t.ticket_id, ()):
                warned_then_met += 1
        if t.status in (Status.RESOLVED, Status.CLOSED) and t.resolution.met_at:
            resolved += 1
            cycle_hours.append((t.resolution.met_at - t.created_at).total_seconds() / 3600)
            if not exc_by_ticket.get(t.ticket_id) and not any(
                lvl in ("escalate", "breach") for _, lvl in esc.get(t.ticket_id, ())
            ):
                straight_through += 1

    def rate(counter: Counter) -> float | None:
        decided = counter["met"] + counter["missed"]
        return counter["met"] / decided if decided else None

    def table(group: dict) -> dict:
        return {
            key: {
                "tickets": groups["first_response"].total(),
                **{f"{name}_met_rate": rate(groups[name]) for name in CLOCKS},
                **{f"{name}_met": groups[name]["met"] for name in CLOCKS},
                **{f"{name}_missed": groups[name]["missed"] for name in CLOCKS},
                **{f"{name}_in_flight": groups[name]["in_flight"] for name in CLOCKS},
            }
            for key, groups in sorted(group.items())
        }

    sent_by_level = Counter(
        {
            r["level"]: r["n"]
            for r in conn.execute(
                "SELECT e.level, COUNT(*) AS n FROM deliveries d JOIN escalations e ON e.id = d.escalation_id "
                "WHERE d.status = 'sent' GROUP BY e.level"
            )
        }
    )
    rungs = Counter(
        {
            (r["level"], r["status"]): r["n"]
            for r in conn.execute("SELECT level, status, COUNT(*) AS n FROM escalations GROUP BY level, status")
        }
    )
    events = Counter(
        {r["outcome"]: r["n"] for r in conn.execute("SELECT outcome, COUNT(*) AS n FROM events GROUP BY outcome")}
    )
    return {
        "tickets": len(tickets),
        "events_applied": events["applied"],
        "events_rejected": events["rejected"],
        "compliance_by_priority": table(compliance["priority"]),
        "compliance_by_tier": table(compliance["tier"]),
        "resolved": resolved,
        "cycle_time_hours_median": statistics.median(cycle_hours) if cycle_hours else None,
        "cycle_time_hours_p90": percentile(cycle_hours, 90),
        "straight_through": straight_through,
        "straight_through_rate": straight_through / resolved if resolved else None,
        "tickets_with_exceptions": len(exc_by_ticket),
        "exception_rate": len(exc_by_ticket) / len(tickets) if tickets else None,
        "exceptions_by_kind": dict(sorted(exc_kinds.items())),
        "notifications_sent_by_level": {lvl: sent_by_level[lvl] for lvl in ("warn", "escalate", "breach")},
        "rungs_recorded": {f"{lvl}_{status}": n for (lvl, status), n in sorted(rungs.items())},
        "dead_letters": conn.execute("SELECT COUNT(*) FROM dead_letters").fetchone()[0],
        "deliveries_pending": conn.execute(
            "SELECT COUNT(*) FROM deliveries WHERE status IN ('pending','sending')"
        ).fetchone()[0],
        "warned_then_met": warned_then_met,
    }
