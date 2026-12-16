"""The orchestrator: stores events, schedules ladder checks and sends notifications.

It owns all I/O (SQLite, the clock, the notifier adapters) and asks rules.py what
should happen. Three guarantees live here:

* An event_id is applied at most once (primary key on events).
* A rung (ticket, clock, level) is recorded at most once (UNIQUE on escalations),
  and its deliveries are inserted in the same transaction as that row.
* A delivery is sent by whichever worker holds its lease; see ADR-002 for what
  that does and does not guarantee.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta

from . import rules
from .clocks import Clock
from .db import Database, parse_ts, ts
from .notifiers import Notification, Notifier, PermanentSendError
from .policy import Policy
from .rules import BadEvent, Event, InvalidTransition, Status, TicketState

log = logging.getLogger(__name__)


class UnknownTicket(LookupError):
    pass


class NotFound(LookupError):
    pass


class NotPermitted(PermissionError):
    pass


@dataclass(frozen=True)
class IngestResult:
    outcome: str  # applied | duplicate
    ticket_id: str
    status: str | None
    exceptions: list[str]


def _truncate(at: datetime) -> datetime:
    if at.tzinfo is None or at.utcoffset() is None:
        raise BadEvent("event timestamp must include a UTC offset")
    return at.astimezone(UTC).replace(microsecond=0)


class Engine:
    def __init__(
        self,
        db_path: str,
        policy: Policy,
        clock: Clock,
        notifiers: dict[str, Notifier],
        *,
        lease_s: int = 300,
        max_attempts: int = 5,
        backoff_base_s: int = 30,
    ):
        missing = set(policy.channels.values()) - set(notifiers)
        if missing:
            raise ValueError(f"no notifier for channels {sorted(missing)}")
        self.db = Database(db_path)
        self.policy, self.clock, self.notifiers = policy, clock, notifiers
        self.lease_s, self.max_attempts, self.backoff_base_s = lease_s, max_attempts, backoff_base_s

    # --- ingest ---------------------------------------------------------------

    def ingest(self, ev: Event) -> IngestResult:
        """Apply one ticket event. Raises UnknownTicket, InvalidTransition or BadEvent
        after recording the rejection; a repeated event_id is a no-op."""
        now = self.clock.now()
        at = _truncate(ev.at)
        error: Exception | None = None
        with self.db.write() as conn:
            if conn.execute("SELECT 1 FROM events WHERE event_id = ?", (ev.event_id,)).fetchone():
                row = conn.execute("SELECT status FROM tickets WHERE id = ?", (ev.ticket_id,)).fetchone()
                return IngestResult("duplicate", ev.ticket_id, row["status"] if row else None, [])

            issues: list[tuple[str, str]] = []
            if at > now + timedelta(seconds=self.policy.clock_skew_tolerance_s):
                issues.append(("future_timestamp", f"event stamped {ts(at)}, engine clock {ts(now)}; clamped"))
                at = now

            row = conn.execute("SELECT state FROM tickets WHERE id = ?", (ev.ticket_id,)).fetchone()
            state: TicketState | None = None
            arrived_late = False
            if ev.type == "created" and row is None:
                state, created_issues = rules.open_ticket(replace(ev, at=at), self.policy)
                issues += created_issues
                if rules.fraction(state, self.policy, "first_response", now) >= self.policy.thresholds["warn"]:
                    arrived_late = True
                    issues.append(("arrived_late", "already past the warn threshold when ingested"))
            elif row is None:
                error = UnknownTicket(f"no ticket {ev.ticket_id!r}")
                issues.append(("unknown_ticket", f"{ev.type} for a ticket we have never seen"))
            else:
                current = TicketState.from_json(row["state"])
                if at < current.last_event_at:
                    state = self._resequence(conn, replace(ev, at=at))
                    if state is not None:
                        issues.append(("out_of_order", f"stamped {ts(at)}; history re-sequenced by event time"))
                    else:
                        issues.append(
                            (
                                "out_of_order",
                                f"stamped {ts(at)}; does not fit the history, applied at {ts(current.last_event_at)}",
                            )
                        )
                        at = current.last_event_at
                if state is None:
                    try:
                        state = rules.apply_event(current, replace(ev, at=at), self.policy)
                    except (InvalidTransition, BadEvent) as exc:
                        error = exc
                        kind = "invalid_transition" if isinstance(exc, InvalidTransition) else "bad_event"
                        issues.append((kind, str(exc)))

            fields = {"priority": ev.priority, "tier": ev.tier, "team": ev.team, "assignee": ev.assignee}
            conn.execute(
                "INSERT INTO events(event_id, ticket_id, type, at, applied_at, received_at, outcome, fields) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (
                    ev.event_id,
                    ev.ticket_id,
                    ev.type,
                    ts(ev.at),
                    ts(at),
                    ts(now),
                    "rejected" if error else "applied",
                    json.dumps(fields),
                ),
            )
            for kind, detail in issues:
                conn.execute(
                    "INSERT INTO exceptions(ticket_id, event_id, kind, detail, at) VALUES (?,?,?,?,?)",
                    (ev.ticket_id, ev.event_id, kind, detail, ts(now)),
                )
            if state is not None and error is None:
                # Evaluate on the next tick; the evaluator works out the real next check.
                if row is None:
                    conn.execute(
                        "INSERT INTO tickets(id, state, status, next_check_at, arrived_late, ingested_at) VALUES (?,?,?,?,?,?)",
                        (state.ticket_id, state.to_json(), state.status.value, ts(now), int(arrived_late), ts(now)),
                    )
                else:
                    conn.execute(
                        "UPDATE tickets SET state = ?, status = ?, next_check_at = ? WHERE id = ?",
                        (state.to_json(), state.status.value, ts(now), state.ticket_id),
                    )
        if error is not None:
            raise error
        return IngestResult("applied", ev.ticket_id, state.status.value, [k for k, _ in issues])

    def _resequence(self, conn, late: Event) -> TicketState | None:
        """Rebuild a ticket's state from its applied events plus a late one, in
        event-time order. None if the re-sequenced history is not a valid one."""
        rows = conn.execute(
            "SELECT event_id, type, applied_at, fields FROM events WHERE ticket_id = ? AND outcome = 'applied' ORDER BY rowid",
            (late.ticket_id,),
        ).fetchall()
        history = [
            Event(r["event_id"], late.ticket_id, r["type"], parse_ts(r["applied_at"]), **json.loads(r["fields"]))
            for r in rows
        ]
        history.append(late)
        history.sort(key=lambda e: e.at)  # stable: arrival order breaks ties
        if history[0].type != "created":
            return None
        state, _ = rules.open_ticket(history[0], self.policy)
        try:
            for e in history[1:]:
                state = rules.apply_event(state, e, self.policy)
        except (InvalidTransition, BadEvent):
            return None
        return state

    # --- worker tick ------------------------------------------------------------

    def tick(self, worker_id: str = "worker") -> dict[str, int]:
        created = self.evaluate(worker_id)
        sent, failed = self.dispatch(worker_id)
        return {"escalations": created, "sent": sent, "failed": failed}

    def evaluate(self, worker_id: str) -> int:
        """Record every rung that is due now. Safe to run from any number of workers."""
        now = self.clock.now()
        ids = [
            r["id"]
            for r in self.db.conn().execute(
                "SELECT id FROM tickets WHERE next_check_at IS NOT NULL AND next_check_at <= ? ORDER BY next_check_at, id",
                (ts(now),),
            )
        ]
        created = 0
        for ticket_id in ids:
            with self.db.write() as conn:
                row = conn.execute("SELECT state, next_check_at FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
                if row["next_check_at"] is None or row["next_check_at"] > ts(now):
                    continue  # another worker got here first
                state = TicketState.from_json(row["state"])
                recorded = {
                    (r["clock"], r["level"]): r["acknowledged_at"]
                    for r in conn.execute(
                        "SELECT clock, level, acknowledged_at FROM escalations WHERE ticket_id = ?", (ticket_id,)
                    )
                }
                for clock_name, level, crossed_at in rules.due_levels(state, self.policy, now, set(recorded)):
                    suppressed = level == "escalate" and recorded.get((clock_name, "warn")) is not None
                    if self._record_escalation(conn, state, clock_name, level, crossed_at, suppressed, worker_id, now):
                        created += 1
                    recorded[(clock_name, level)] = None
                nxt = rules.next_check(state, self.policy, set(recorded))
                conn.execute("UPDATE tickets SET next_check_at = ? WHERE id = ?", (ts(nxt), ticket_id))
        return created

    def _record_escalation(self, conn, state, clock_name, level, crossed_at, suppressed, worker_id, now) -> bool:
        cur = conn.execute(
            "INSERT OR IGNORE INTO escalations(ticket_id, clock, level, status, crossed_at, created_at, created_by) "
            "VALUES (?,?,?,?,?,?,?)",
            (
                state.ticket_id,
                clock_name,
                level,
                "suppressed" if suppressed else "notified",
                ts(crossed_at),
                ts(now),
                worker_id,
            ),
        )
        if cur.rowcount != 1:
            return False
        if suppressed:
            return True
        escalation_id = cur.lastrowid
        for role, address in rules.recipients(level, state, self.policy):
            key = f"{state.ticket_id}:{clock_name}:{level}:{role}"
            payload = Notification(
                idempotency_key=key,
                channel=self.policy.channels[role],
                role=role,
                recipient=address,
                ticket_id=state.ticket_id,
                clock=clock_name,
                level=level,
                priority=state.priority,
                tier=state.tier,
                crossed_at=ts(crossed_at),
                subject=f"[{level.upper()}] {state.ticket_id} {clock_name.replace('_', ' ')} SLA ({state.priority}, {state.tier})",
                body=f"{state.ticket_id} reached the {level} threshold of its {clock_name.replace('_', ' ')} target at {ts(crossed_at)}.",
            )
            conn.execute(
                "INSERT OR IGNORE INTO deliveries(escalation_id, role, recipient, channel, idempotency_key, payload, status, next_attempt_at) "
                "VALUES (?,?,?,?,?,?, 'pending', ?)",
                (escalation_id, role, address, payload.channel, key, json.dumps(asdict(payload)), ts(now)),
            )
        return True

    def dispatch(self, worker_id: str) -> tuple[int, int]:
        """Send every delivery that is ready. Returns (sent, failed attempts)."""
        sent = failed = 0
        while (claim := self._claim(worker_id)) is not None:
            notification = Notification(**json.loads(claim["payload"]))
            try:
                self.notifiers[claim["channel"]].send(notification)
            except PermanentSendError as exc:
                self._fail(claim, worker_id, str(exc), permanent=True)
                failed += 1
            except Exception as exc:  # anything else is worth another try
                self._fail(claim, worker_id, f"{type(exc).__name__}: {exc}", permanent=False)
                failed += 1
            else:
                with self.db.write() as conn:
                    conn.execute(
                        "UPDATE deliveries SET status = 'sent', sent_at = ?, lease_expires_at = NULL, last_error = NULL "
                        "WHERE id = ? AND claimed_by = ? AND status = 'sending'",
                        (ts(self.clock.now()), claim["id"], worker_id),
                    )
                sent += 1
        return sent, failed

    def _claim(self, worker_id: str):
        now = self.clock.now()
        with self.db.write() as conn:
            row = conn.execute(
                "SELECT id, channel, payload, attempts FROM deliveries "
                "WHERE (status = 'pending' AND next_attempt_at <= ?) OR (status = 'sending' AND lease_expires_at <= ?) "
                "ORDER BY next_attempt_at, id LIMIT 1",
                (ts(now), ts(now)),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE deliveries SET status = 'sending', claimed_by = ?, lease_expires_at = ?, attempts = attempts + 1 "
                "WHERE id = ?",
                (worker_id, ts(now + timedelta(seconds=self.lease_s)), row["id"]),
            )
            return {**dict(row), "attempts": row["attempts"] + 1}

    def _fail(self, claim, worker_id: str, error: str, permanent: bool) -> None:
        now = self.clock.now()
        attempts = claim["attempts"]
        with self.db.write() as conn:
            if permanent or attempts >= self.max_attempts:
                cur = conn.execute(
                    "UPDATE deliveries SET status = 'dead', last_error = ?, lease_expires_at = NULL "
                    "WHERE id = ? AND claimed_by = ? AND status = 'sending'",
                    (error, claim["id"], worker_id),
                )
                if cur.rowcount:
                    conn.execute(
                        "INSERT OR IGNORE INTO dead_letters(delivery_id, failed_at, attempts, error) VALUES (?,?,?,?)",
                        (claim["id"], ts(now), attempts, error),
                    )
                    log.warning("delivery %s dead after %s attempts: %s", claim["id"], attempts, error)
            else:
                retry_at = now + timedelta(seconds=self.backoff_base_s * 2 ** (attempts - 1))
                conn.execute(
                    "UPDATE deliveries SET status = 'pending', next_attempt_at = ?, last_error = ?, lease_expires_at = NULL "
                    "WHERE id = ? AND claimed_by = ? AND status = 'sending'",
                    (ts(retry_at), error, claim["id"], worker_id),
                )

    # --- acknowledgement and queries ---------------------------------------------

    def acknowledge(self, escalation_id: int, by: str) -> dict:
        """The assignee (or another recipient of this rung) says "on it". Acknowledging
        a warning suppresses the 90% escalation for that clock; breaches still fire."""
        with self.db.write() as conn:
            esc = conn.execute("SELECT * FROM escalations WHERE id = ?", (escalation_id,)).fetchone()
            if esc is None:
                raise NotFound(f"no escalation {escalation_id}")
            state = TicketState.from_json(
                conn.execute("SELECT state FROM tickets WHERE id = ?", (esc["ticket_id"],)).fetchone()["state"]
            )
            allowed = {
                r["recipient"]
                for r in conn.execute("SELECT recipient FROM deliveries WHERE escalation_id = ?", (escalation_id,))
            }
            if state.assignee:
                allowed.add(state.assignee)
            if by not in allowed:
                raise NotPermitted(f"{by!r} is not the assignee or a recipient of this escalation")
            if esc["acknowledged_at"] is None:
                conn.execute(
                    "UPDATE escalations SET acknowledged_at = ?, acknowledged_by = ? WHERE id = ?",
                    (ts(self.clock.now()), by, escalation_id),
                )
        return self.escalation(escalation_id)

    def escalation(self, escalation_id: int) -> dict:
        row = self.db.conn().execute("SELECT * FROM escalations WHERE id = ?", (escalation_id,)).fetchone()
        if row is None:
            raise NotFound(f"no escalation {escalation_id}")
        return dict(row)

    def escalations(self, ticket_id: str | None = None) -> list[dict]:
        sql, args = "SELECT * FROM escalations", ()
        if ticket_id is not None:
            sql, args = sql + " WHERE ticket_id = ?", (ticket_id,)
        return [dict(r) for r in self.db.conn().execute(sql + " ORDER BY id", args)]

    def ticket_state(self, ticket_id: str) -> TicketState:
        row = self.db.conn().execute("SELECT state FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
        if row is None:
            raise UnknownTicket(f"no ticket {ticket_id!r}")
        return TicketState.from_json(row["state"])

    def ticket_view(self, ticket_id: str) -> dict:
        state = self.ticket_state(ticket_id)
        now = self.clock.now()
        return {
            "ticket_id": state.ticket_id,
            "status": state.status.value,
            "priority": state.priority,
            "tier": state.tier,
            "team": state.team,
            "assignee": state.assignee,
            "created_at": ts(state.created_at),
            "clocks": {name: self._clock_view(state, name, now) for name in rules.CLOCKS},
        }

    def _clock_view(self, state: TicketState, name: str, now: datetime) -> dict:
        c = state.clock(name)
        cal = state.calendar(self.policy)
        return {
            "target_seconds": c.target_s,
            "elapsed_seconds": c.elapsed(cal, now),
            "fraction": round(rules.fraction(state, self.policy, name, now), 4),
            "state": "met" if c.met_at else ("running" if c.running else "paused"),
            "met_at": ts(c.met_at),
            "breach_at": ts(rules.deadline(state, self.policy, name)),
        }

    def at_risk(self, threshold: float = 0.75) -> list[dict]:
        """Open tickets whose running or paused clock is at or past `threshold` of target."""
        now = self.clock.now()
        out = []
        rows = self.db.conn().execute(
            "SELECT state FROM tickets WHERE status IN (?,?,?) ORDER BY id",
            (Status.NEW.value, Status.OPEN.value, Status.PENDING_CUSTOMER.value),
        )
        for row in rows:
            state = TicketState.from_json(row["state"])
            for name in rules.CLOCKS:
                if state.clock(name).met_at is not None:
                    continue
                frac = rules.fraction(state, self.policy, name, now)
                if frac >= threshold:
                    out.append(
                        {
                            "ticket_id": state.ticket_id,
                            "clock": name,
                            "fraction": round(frac, 4),
                            "priority": state.priority,
                            "tier": state.tier,
                            "assignee": state.assignee,
                            "status": state.status.value,
                            "breach_at": ts(rules.deadline(state, self.policy, name)),
                        }
                    )
        out.sort(key=lambda r: (-r["fraction"], r["ticket_id"], r["clock"]))
        return out

    def next_wakeup(self) -> datetime | None:
        """Earliest time any worker has something to do (ladder check, retry or lease expiry)."""
        conn = self.db.conn()
        candidates = [
            conn.execute("SELECT MIN(next_check_at) FROM tickets").fetchone()[0],
            conn.execute("SELECT MIN(next_attempt_at) FROM deliveries WHERE status = 'pending'").fetchone()[0],
            conn.execute("SELECT MIN(lease_expires_at) FROM deliveries WHERE status = 'sending'").fetchone()[0],
        ]
        times = [parse_ts(c) for c in candidates if c]
        return min(times, default=None)
