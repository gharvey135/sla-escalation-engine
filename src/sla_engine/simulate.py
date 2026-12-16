"""Seeded simulation: a month of synthetic tickets replayed through the engine.

    python -m sla_engine.simulate --seed 7

Everything is driven by a FakeClock. The driver jumps straight to the next
interesting instant (the next ticket event, ladder check or retry), so a month
replays in seconds and no code sleeps.

The workload is a model, not customer data. Its assumptions are listed in the
README; the ones that move the headline numbers most are the response-time
distributions and the 70% chance that a warned assignee acts on the warning.
"""

from __future__ import annotations

import argparse
import heapq
import logging
import math
import random
import sys
import tempfile
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from . import metrics, rules
from .business_time import add_business_seconds, business_seconds
from .clocks import FakeClock
from .db import ts
from .engine import Engine, NotPermitted, UnknownTicket
from .notifiers import FlakyNotifier, RecordingNotifier
from .policy import Policy, load_policy
from .rules import BadEvent, Event, InvalidTransition
from .worker import Worker

LOCAL = ZoneInfo("America/Chicago")
DEFAULT_START = datetime(2026, 11, 1, tzinfo=LOCAL)  # includes the DST change and Thanksgiving
PRIORITIES = ("P1", "P2", "P3", "P4")
AGENTS = {"platform": [f"agent-{i:02d}" for i in range(1, 7)], "billing": [f"agent-{i:02d}" for i in range(7, 13)]}
SATISFIES = {"first_response": rules.FIRST_RESPONSE_EVENTS, "resolution": ("resolved",)}

# Workload assumptions (see README "Simulation model").
P_ACT_ON_WARNING = 0.70
REACTION_SHARE_OF_TARGET = 0.08
TRANSIENT_SEND_FAILURE = 0.04
PERMANENT_SEND_FAILURE = 0.002


@dataclass(order=True)
class Scheduled:
    deliver_at: datetime
    seq: int
    event: Event = field(compare=False)
    cancelled: bool = field(default=False, compare=False)
    delivered: bool = field(default=False, compare=False)


def _poisson(rng: random.Random, lam: float) -> int:
    limit, k, p = math.exp(-lam), 0, 1.0
    while True:
        p *= rng.random()
        if p <= limit:
            return k
        k += 1


class Simulation:
    def __init__(
        self,
        seed: int,
        db_path: str,
        *,
        days: int = 30,
        workers: int = 2,
        p_act: float = P_ACT_ON_WARNING,
        policy: Policy | None = None,
    ):
        self.seed, self.days, self.p_act = seed, days, p_act
        self.policy = policy or load_policy()
        self.start = DEFAULT_START.astimezone(UTC)
        self.end = (DEFAULT_START + timedelta(days=days)).astimezone(UTC)
        self.rng = random.Random(seed)
        self.react_rng = random.Random(seed * 1_000_003 + 3)
        self.clock = FakeClock(self.start)
        self.chat, self.email = RecordingNotifier(), RecordingNotifier()
        notifiers = {
            "chat": FlakyNotifier(
                self.chat, random.Random(seed * 1_000_003 + 1), TRANSIENT_SEND_FAILURE, PERMANENT_SEND_FAILURE
            ),
            "email": FlakyNotifier(
                self.email, random.Random(seed * 1_000_003 + 2), TRANSIENT_SEND_FAILURE, PERMANENT_SEND_FAILURE
            ),
        }
        self.engine = Engine(db_path, self.policy, self.clock, notifiers)
        self.workers = [Worker(self.engine, f"worker-{chr(97 + i)}") for i in range(workers)]
        self.heap: list[Scheduled] = []
        self.by_ticket: dict[str, list[Scheduled]] = defaultdict(list)
        self.seq = 0
        self.ingest_outcomes: Counter[str] = Counter()
        self.reactions: dict[tuple[str, str], tuple[datetime, datetime]] = {}
        self.warnings_seen: set[int] = set()
        self.tickets_generated = 0

    # --- workload --------------------------------------------------------------

    def _schedule(self, deliver_at: datetime, ev: Event) -> Scheduled:
        s = Scheduled(deliver_at, self.seq, ev)
        self.seq += 1
        heapq.heappush(self.heap, s)
        self.by_ticket[ev.ticket_id].append(s)
        return s

    def _hourly_rate(self, local: datetime) -> float:
        cal = self.policy.calendars["us_central_business"]
        if local.weekday() >= 5 or local.date() in cal.holidays:
            return 0.35
        if 9 <= local.hour < 16:
            return 2.6
        if 8 <= local.hour < 18:
            return 1.8
        return 0.3

    def generate(self) -> None:
        slot, n = self.start, 0
        while slot < self.end:
            for _ in range(_poisson(self.rng, self._hourly_rate(slot.astimezone(LOCAL)))):
                n += 1
                self._plan_ticket(f"T-{n:05d}", slot + timedelta(seconds=self.rng.randrange(3600)))
            slot += timedelta(hours=1)
        self.tickets_generated = n
        for i in range(max(1, n // 200)):  # events for tickets this system never saw
            at = self.start + timedelta(seconds=self.rng.randrange(int((self.end - self.start).total_seconds())))
            self._schedule(at, Event(f"UNK-{i}-e0", f"UNK-{i:04d}", "agent_replied", at))

    def _plan_ticket(self, tid: str, created: datetime) -> None:
        r, policy = self.rng, self.policy
        priority = r.choices(PRIORITIES, [4, 16, 50, 30])[0]
        tier = r.choices(policy.tiers, [20, 35, 45])[0]
        team = r.choice(sorted(AGENTS))
        assignee = r.choice(AGENTS[team])
        sent_priority = None if r.random() < 0.01 else priority
        sent_tier = "trial" if r.random() < 0.01 else tier
        eff_priority = priority if sent_priority else policy.default_priority
        eff_tier = tier if sent_tier in policy.tiers else policy.default_tier
        target = policy.target(eff_priority, eff_tier)
        cal = policy.calendars[target.calendar]

        plan: list[tuple[datetime, str, dict]] = [
            (created, "created", {"priority": sent_priority, "tier": sent_tier, "team": team, "assignee": assignee})
        ]
        fr_at = add_business_seconds(cal, created, int(target.first_response_s * r.lognormvariate(math.log(0.45), 0.6)))
        rounds = r.choices([0, 1, 2], [55, 35, 10])[0]
        work_total = int(target.resolution_s * r.lognormvariate(math.log(0.45), 0.55))
        t, used = fr_at, business_seconds(cal, created, fr_at)
        if rounds == 0:
            plan.append((fr_at, "agent_replied", {}))
        for k in range(rounds):
            if k > 0:
                w = int(max(work_total - used, 0) * r.uniform(0.2, 0.5)) + 300
                t = add_business_seconds(cal, t, w)
                used += w
            plan.append((t, "awaiting_customer", {}))
            t = t + timedelta(seconds=int(3600 * r.lognormvariate(math.log(5), 1.0)))
            plan.append((t, "customer_replied", {}))
        resolved_at = add_business_seconds(cal, t, max(work_total - used, 600))
        plan.append((resolved_at, "resolved", {}))
        last = resolved_at
        if r.random() < 0.05:
            reopened = resolved_at + timedelta(seconds=int(3600 * r.lognormvariate(math.log(20), 0.7)))
            again = add_business_seconds(cal, reopened, int(target.resolution_s * 0.15 * r.lognormvariate(0, 0.5)))
            plan += [(reopened, "reopened", {}), (again, "resolved", {})]
            last = again
        plan.append((last + timedelta(days=3), "closed", {}))
        if r.random() < 0.08:
            at = created + timedelta(seconds=int((resolved_at - created).total_seconds() * r.uniform(0.1, 0.9)))
            plan.append((at, "reassigned", {"assignee": r.choice([a for a in AGENTS[team] if a != assignee])}))
        if r.random() < 0.03:
            at = created + timedelta(seconds=int((fr_at - created).total_seconds() * r.uniform(0.1, 0.9)))
            i = PRIORITIES.index(eff_priority)
            up = i > 0 and (i == len(PRIORITIES) - 1 or r.random() < 0.67)
            plan.append((at, "priority_changed", {"priority": PRIORITIES[i - 1] if up else PRIORITIES[i + 1]}))
        plan.sort(key=lambda p: p[0])

        created_delivery = created
        if r.random() < 0.005:  # the helpdesk sync was hours behind for this ticket
            created_delivery = created + timedelta(hours=6)
        for i, (at, kind, extra) in enumerate(plan):
            ev = Event(f"{tid}-e{i}", tid, kind, at, **extra)
            deliver = at
            if kind == "created":
                deliver = created_delivery
            else:
                roll = r.random()
                if roll < 0.015:  # delivered late, possibly after a later event
                    deliver = at + timedelta(minutes=r.randint(2, 90))
                elif roll < 0.02:  # source clock running ahead
                    ev = replace(ev, at=at + timedelta(minutes=10))
                deliver = max(deliver, created_delivery + timedelta(seconds=1))
            self._schedule(deliver, ev)
            if r.random() < 0.01:  # webhook delivered twice
                self._schedule(deliver + timedelta(seconds=60), ev)

    # --- replay ------------------------------------------------------------------

    def _peek(self) -> datetime | None:
        while self.heap and self.heap[0].cancelled:
            heapq.heappop(self.heap)
        return self.heap[0].deliver_at if self.heap else None

    def _deliver(self, s: Scheduled) -> None:
        s.delivered = True
        try:
            result = self.engine.ingest(s.event)
            self.ingest_outcomes[result.outcome] += 1
        except UnknownTicket:
            self.ingest_outcomes["rejected_unknown_ticket"] += 1
        except InvalidTransition:
            self.ingest_outcomes["rejected_invalid_transition"] += 1
        except BadEvent:
            self.ingest_outcomes["rejected_bad_event"] += 1

    def run(self) -> dict:
        self.generate()
        hard_stop = self.end + timedelta(days=45)
        last_t, stalls = None, 0
        while True:
            candidates = [t for t in (self._peek(), self.engine.next_wakeup()) if t is not None]
            if not candidates:
                break
            t = max(min(candidates), self.clock.now())
            if t > hard_stop:
                break
            stalls = stalls + 1 if t == last_t else 0
            if stalls > 50:
                raise RuntimeError(f"simulation stalled at {t}")
            last_t = t
            self.clock.set(t)
            while self._peek() is not None and self.heap[0].deliver_at <= t:
                self._deliver(heapq.heappop(self.heap))
            for w in self.workers:
                w.tick()
            self._react(t)
        return self.report()

    def _react(self, now: datetime) -> None:
        """Simulated assignees: some act on a warning by acknowledging it and
        doing the pending work sooner than they otherwise would have."""
        rows = self.engine.db.conn().execute(
            "SELECT e.id, e.ticket_id, e.clock FROM deliveries d JOIN escalations e ON e.id = d.escalation_id "
            "WHERE e.level = 'warn' AND d.status = 'sent' AND d.sent_at = ? ORDER BY e.id",
            (ts(now),),
        )
        for row in rows:
            if row["id"] in self.warnings_seen:
                continue
            self.warnings_seen.add(row["id"])
            if self.react_rng.random() >= self.p_act:
                continue
            tid, clock_name = row["ticket_id"], row["clock"]
            state = self.engine.ticket_state(tid)
            predicted_breach = rules.deadline(state, self.policy, clock_name)
            if predicted_breach is None or not state.assignee:
                continue
            try:
                self.engine.acknowledge(row["id"], state.assignee)
            except NotPermitted:
                continue
            pending = [
                s
                for s in self.by_ticket[tid]
                if not s.delivered and not s.cancelled and s.event.type in SATISFIES[clock_name]
            ]
            if not pending:
                continue
            target = min(pending, key=lambda s: (s.event.at, s.seq))
            natural = target.event.at
            self.reactions[(tid, clock_name)] = (natural, predicted_breach)
            effort = int(REACTION_SHARE_OF_TARGET * state.clock(clock_name).target_s)
            sooner = add_business_seconds(state.calendar(self.policy), now, effort)
            if sooner >= natural:
                continue
            target.cancelled = True
            if clock_name == "resolution":  # fixed without another round-trip to the customer
                for s in self.by_ticket[tid]:
                    if (
                        not s.delivered
                        and s.event.type in ("awaiting_customer", "customer_replied")
                        and s.event.at < natural
                    ):
                        s.cancelled = True
            self._schedule(sooner, replace(target.event, at=sooner))

    # --- report --------------------------------------------------------------------

    def report(self) -> dict:
        m = metrics.compute(self.engine.db)
        breaches = {(e["ticket_id"], e["clock"]) for e in self.engine.escalations() if e["level"] == "breach"}
        prevented = 0
        for (tid, clock_name), (natural, predicted) in self.reactions.items():
            met = self.engine.ticket_state(tid).clock(clock_name).met_at is not None
            if natural > predicted and met and (tid, clock_name) not in breaches:
                prevented += 1
        received = Counter(n.idempotency_key for n in self.chat.outbox + self.email.outbox)
        m.update(
            seed=self.seed,
            days=self.days,
            workers=len(self.workers),
            p_act=self.p_act,
            tickets_generated=self.tickets_generated,
            ingest_outcomes=dict(sorted(self.ingest_outcomes.items())),
            notifications_received=sum(received.values()),
            duplicate_sends=sum(n - 1 for n in received.values() if n > 1),
            warnings_acted_on=len(self.reactions),
            warnings_prevented_breach=prevented,
        )
        return m


def _pct(num: int, den: int) -> str:
    return f"{100 * num / den:.1f}% ({num}/{den})" if den else "n/a"


def format_report(m: dict, start: datetime = DEFAULT_START) -> str:
    end = start + timedelta(days=m["days"] - 1)
    io = m["ingest_outcomes"]
    rejected = sum(v for k, v in io.items() if k.startswith("rejected"))
    lines = [
        f"SLA escalation simulation: seed {m['seed']}, {start:%Y-%m-%d} to {end:%Y-%m-%d} (America/Chicago), "
        f"{m['workers']} workers, P(assignee acts on a warning) {m['p_act']:.2f}, fake clock",
        "",
        f"Tickets: {m['tickets']} | events applied: {m['events_applied']} | duplicate deliveries ignored: "
        f"{io.get('duplicate', 0)} | events rejected: {rejected} "
        f"(unknown ticket {io.get('rejected_unknown_ticket', 0)}, invalid transition {io.get('rejected_invalid_transition', 0)})",
        "",
    ]
    for title, key in (("Priority", "compliance_by_priority"), ("Tier", "compliance_by_tier")):
        lines += [f"| {title} | Tickets | First response met | Resolution met |", "|---|---:|---:|---:|"]
        for name, row in m[key].items():
            fr = _pct(row["first_response_met"], row["first_response_met"] + row["first_response_missed"])
            res = _pct(row["resolution_met"], row["resolution_met"] + row["resolution_missed"])
            lines.append(f"| {name} | {row['tickets']} | {fr} | {res} |")
        lines.append("")
    sent = m["notifications_sent_by_level"]
    rungs = m["rungs_recorded"]
    lines += [
        "| Metric | Value |",
        "|---|---:|",
        f"| Median cycle time, created to resolved | {m['cycle_time_hours_median']:.1f} h |",
        f"| p90 cycle time | {m['cycle_time_hours_p90']:.1f} h |",
        f"| Straight-through rate (resolved, no escalation, no exception) | {_pct(m['straight_through'], m['resolved'])} |",
        f"| Exception rate (tickets with at least one exception) | {_pct(m['tickets_with_exceptions'], m['tickets'])} |",
        f"| Notifications sent: warn / escalate / breach | {sent['warn']} / {sent['escalate']} / {sent['breach']} |",
        f"| 90% escalations suppressed by acknowledgement | {rungs.get('escalate_suppressed', 0)} |",
        f"| Duplicate sends seen by receivers | {m['duplicate_sends']} |",
        f"| Dead letters (permanent failure or retries exhausted) | {m['dead_letters']} |",
        f"| Warnings acted on by simulated assignees | {m['warnings_acted_on']} |",
        f"| Warnings that prevented a breach (counterfactual) | {m['warnings_prevented_breach']} |",
        "",
        "Exceptions by kind: " + ", ".join(f"{k} {v}" for k, v in m["exceptions_by_kind"].items()),
    ]
    return "\n".join(lines)


def run_simulation(
    seed: int, *, days: int = 30, workers: int = 2, p_act: float = P_ACT_ON_WARNING, db_path: str | None = None
) -> dict:
    if db_path is not None:
        return Simulation(seed, db_path, days=days, workers=workers, p_act=p_act).run()
    with tempfile.TemporaryDirectory() as tmp:
        sim = Simulation(seed, str(Path(tmp) / "sim.db"), days=days, workers=workers, p_act=p_act)
        try:
            return sim.run()
        finally:
            sim.engine.db.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m sla_engine.simulate", description=__doc__.splitlines()[0])
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--days", type=int, default=30, help="days of ticket arrivals, starting 2026-11-01")
    parser.add_argument("--workers", type=int, default=2, help="workers ticking against the same database")
    parser.add_argument(
        "--p-act",
        type=float,
        default=P_ACT_ON_WARNING,
        help="chance a warned assignee acts on it; 0 gives a no-warning baseline",
    )
    parser.add_argument("--db", help="keep the SQLite database at this path (default: a temp file)")
    args = parser.parse_args(argv)
    if args.db and Path(args.db).exists():
        parser.error(f"{args.db} already exists; pass a new path")
    logging.basicConfig(level=logging.ERROR)
    m = run_simulation(args.seed, days=args.days, workers=args.workers, p_act=args.p_act, db_path=args.db)
    print(format_report(m))
    return 0 if m["duplicate_sends"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
