"""Orchestrator tests on a fake clock: the ladder end to end, acknowledgement and
every input exception the engine handles explicitly."""

from datetime import datetime, timedelta

import pytest

from sla_engine.engine import NotFound, NotPermitted, UnknownTicket
from sla_engine.rules import BadEvent, Event, InvalidTransition

from .conftest import chi


def levels_sent(h):
    return [(n.ticket_id, n.clock, n.level, n.role) for n in h.sent]


def exception_kinds(h):
    return [r["kind"] for r in h.engine.db.conn().execute("SELECT kind FROM exceptions ORDER BY id")]


def test_ladder_end_to_end_for_an_enterprise_p1(harness):
    h, t0 = harness, harness.clock.now()
    h.create("T-1")  # P1 enterprise: first response 15 min, 24x7
    h.at(t0)
    assert h.sent == []
    h.at(t0 + timedelta(minutes=11))  # 73%
    assert h.sent == []
    h.at(t0 + timedelta(minutes=11, seconds=15))  # 75%
    assert levels_sent(h) == [("T-1", "first_response", "warn", "assignee")]
    assert h.chat.outbox[0].recipient == "agent-01"
    h.at(t0 + timedelta(minutes=13, seconds=30))  # 90%
    assert levels_sent(h)[-1] == ("T-1", "first_response", "escalate", "team_lead")
    h.at(t0 + timedelta(minutes=15))  # 100%
    assert levels_sent(h)[-2:] == [
        ("T-1", "first_response", "breach", "manager"),
        ("T-1", "first_response", "breach", "customer_success"),
    ]
    assert {n.channel for n in h.email.outbox} == {"email"} and len(h.email.outbox) == 2
    # Re-running the worker any number of times sends nothing new.
    for _ in range(3):
        h.at(t0 + timedelta(minutes=16))
    assert len(h.sent) == 4


def test_standard_tier_breach_does_not_page_customer_success(harness):
    h, t0 = harness, harness.clock.now()
    h.create("T-1", tier="standard")  # P1 standard: 60 min
    h.at(t0 + timedelta(minutes=61))
    assert [n.role for n in h.sent if n.level == "breach"] == ["manager"]


def test_responding_before_the_warning_means_no_escalation(harness):
    h, t0 = harness, harness.clock.now()
    h.create("T-1")
    h.at(t0 + timedelta(minutes=5))
    h.event("T-1", "agent_replied")
    h.at(t0 + timedelta(minutes=30))
    assert h.sent == []
    assert h.engine.ticket_view("T-1")["clocks"]["first_response"]["state"] == "met"


def test_acknowledged_warning_suppresses_the_team_lead_escalation_but_not_the_breach(harness):
    h, t0 = harness, harness.clock.now()
    h.create("T-1")
    h.at(t0 + timedelta(minutes=12))
    warn = h.engine.escalations("T-1")[0]
    acked = h.engine.acknowledge(warn["id"], "agent-01")
    assert acked["acknowledged_by"] == "agent-01"
    h.at(t0 + timedelta(minutes=14))
    rungs = {(e["level"], e["status"]) for e in h.engine.escalations("T-1")}
    assert ("escalate", "suppressed") in rungs
    assert not any(n.level == "escalate" for n in h.sent)
    h.at(t0 + timedelta(minutes=15))
    assert any(n.level == "breach" for n in h.sent)


def test_acknowledgement_rules(harness):
    h, t0 = harness, harness.clock.now()
    h.create("T-1")
    h.at(t0 + timedelta(minutes=12))
    warn_id = h.engine.escalations("T-1")[0]["id"]
    with pytest.raises(NotPermitted):
        h.engine.acknowledge(warn_id, "agent-02")
    with pytest.raises(NotFound):
        h.engine.acknowledge(999, "agent-01")
    first = h.engine.acknowledge(warn_id, "agent-01")
    h.clock.advance(minutes=1)
    assert h.engine.acknowledge(warn_id, "agent-01") == first  # idempotent


def test_pending_customer_holds_the_resolution_ladder(harness):
    h, t0 = harness, harness.clock.now()
    h.create("T-1")  # resolution 240 min, 24x7
    h.event("T-1", "agent_replied")
    h.at(t0 + timedelta(minutes=170))  # 71%
    h.event("T-1", "awaiting_customer")
    h.at(t0 + timedelta(days=3))
    assert h.sent == []
    assert h.engine.ticket_view("T-1")["clocks"]["resolution"]["state"] == "paused"
    h.event("T-1", "customer_replied")
    h.at(t0 + timedelta(days=3, minutes=10))  # 170 + 10 = 180 min = 75%
    assert levels_sent(h) == [("T-1", "resolution", "warn", "assignee")]


def test_reassignment_routes_the_next_warning_to_the_new_assignee(harness):
    h, t0 = harness, harness.clock.now()
    h.create("T-1")
    h.event("T-1", "reassigned", assignee="agent-04")
    h.at(t0 + timedelta(minutes=12))
    assert h.chat.outbox[0].recipient == "agent-04"


# --- input exceptions ---------------------------------------------------------


def test_event_for_unknown_ticket_is_rejected_and_recorded(harness):
    with pytest.raises(UnknownTicket):
        harness.event("NOPE", "agent_replied")
    assert exception_kinds(harness) == ["unknown_ticket"]
    outcome = harness.engine.db.conn().execute("SELECT outcome FROM events").fetchone()[0]
    assert outcome == "rejected"


def test_duplicate_event_id_is_a_no_op(harness):
    ev = Event("dup-1", "T-1", "created", harness.clock.now(), "P1", "enterprise", "platform", "agent-01")
    assert harness.engine.ingest(ev).outcome == "applied"
    assert harness.engine.ingest(ev).outcome == "duplicate"
    assert harness.engine.db.conn().execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1


def test_late_event_is_re_sequenced_into_the_history(harness):
    """Seen in the seed-7 simulation: the agent's 'waiting on you' message reaches
    the engine after the customer's reply to it."""
    h, t0 = harness, harness.clock.now()
    h.create("T-1", priority="P3", tier="standard")
    h.clock.advance(hours=3)
    h.event("T-1", "customer_replied", at=t0 + timedelta(hours=3))
    h.clock.advance(minutes=10)
    result = h.event("T-1", "awaiting_customer", at=t0 + timedelta(hours=2))
    assert result.exceptions == ["out_of_order"]
    state = h.engine.ticket_state("T-1")
    assert state.status.value == "open"  # applied in arrival order it would be stuck in pending_customer
    assert state.first_response.met_at == t0 + timedelta(hours=2)
    h.clock.set(t0 + timedelta(hours=4))
    assert h.engine.ticket_view("T-1")["clocks"]["resolution"]["elapsed_seconds"] == 3 * 3600  # paused 2h-3h


def test_late_event_that_cannot_fit_the_history_is_clamped(harness):
    h, t0 = harness, harness.clock.now()
    h.create("T-1", priority="P3", tier="standard")
    h.clock.advance(hours=2)
    h.event("T-1", "agent_replied", at=t0 + timedelta(hours=2))
    # Stamped before the reply, but awaiting_customer then agent_replied is still valid,
    # so this one re-sequences; the clock pauses at the earlier time.
    assert h.event("T-1", "awaiting_customer", at=t0 + timedelta(hours=1)).exceptions == ["out_of_order"]
    assert h.engine.ticket_view("T-1")["clocks"]["resolution"]["elapsed_seconds"] == 3600
    h.event("T-1", "resolved")
    h.clock.advance(hours=1)
    h.event("T-1", "closed")
    # A reopen stamped before the close cannot fit anywhere: clamped, then rejected as closed is terminal.
    with pytest.raises(InvalidTransition):
        h.event("T-1", "reopened", at=t0 + timedelta(hours=2, minutes=30))
    kinds = exception_kinds(h)
    assert kinds[-2:] == ["out_of_order", "invalid_transition"]
    assert h.engine.ticket_state("T-1").status.value == "closed"


def test_future_timestamp_is_clamped_to_engine_time(harness):
    h, t0 = harness, harness.clock.now()
    h.create("T-1", priority="P3", tier="standard")
    result = h.event("T-1", "agent_replied", at=t0 + timedelta(hours=3))
    assert result.exceptions == ["future_timestamp"]
    assert h.engine.ticket_state("T-1").first_response.met_at == t0
    # Small skew inside the tolerance is accepted as sent.
    h.create("T-2", priority="P3", tier="standard")
    assert h.event("T-2", "agent_replied", at=t0 + timedelta(seconds=90)).exceptions == []


def test_invalid_transition_is_rejected_and_recorded(harness):
    h = harness
    h.create("T-1")
    with pytest.raises(InvalidTransition):
        h.event("T-1", "closed")
    with pytest.raises(InvalidTransition):
        h.create("T-1")  # a second "created" for the same ticket
    assert exception_kinds(h) == ["invalid_transition", "invalid_transition"]
    assert h.engine.ticket_state("T-1").status.value == "new"


def test_missing_priority_is_tracked_on_the_default_and_reported(harness):
    h = harness
    result = h.create("T-1", priority=None, tier="trial")
    assert result.exceptions == ["missing_priority", "unknown_tier"]
    state = h.engine.ticket_state("T-1")
    assert (state.priority, state.tier) == ("P2", "standard")


def test_ticket_that_arrives_already_late_is_flagged(harness):
    h, t0 = harness, harness.clock.now()
    h.clock.advance(hours=1)
    result = h.create("T-1", at=t0)  # P1 enterprise, created an hour ago
    assert "arrived_late" in result.exceptions
    h.at(h.clock.now())
    assert [n.level for n in h.sent] == ["warn", "escalate", "breach", "breach"]


def test_naive_timestamp_is_a_bad_event(harness):
    with pytest.raises(BadEvent):
        harness.engine.ingest(Event("e", "T-1", "created", datetime(2026, 11, 2, 9), "P1", "enterprise", "platform"))


def test_at_risk_lists_tickets_past_the_threshold_most_urgent_first(harness):
    h, t0 = harness, harness.clock.now()
    h.create("T-1")  # 15 min target
    h.create("T-2", tier="standard")  # 60 min target
    h.create("T-3", priority="P4", tier="standard")
    h.clock.set(t0 + timedelta(minutes=12))
    risky = h.engine.at_risk(0.75)
    assert [(r["ticket_id"], r["clock"]) for r in risky] == [("T-1", "first_response")]
    assert risky[0]["breach_at"] == "2026-11-02T15:15:00+00:00"
    assert [r["ticket_id"] for r in h.engine.at_risk(0.1)] == ["T-1", "T-2"]


def test_next_wakeup_points_at_the_next_rung(harness):
    h, t0 = harness, harness.clock.now()
    h.create("T-1")
    assert h.engine.next_wakeup() == t0  # evaluate on the next tick
    h.at(t0)
    assert h.engine.next_wakeup() == t0 + timedelta(seconds=675)


def test_dst_change_inside_business_hours_math(tmp_path):
    """A P2 standard ticket (4 business hours) opened late on the Friday before DST ends."""
    from .conftest import Harness

    h = Harness(tmp_path / "dst.db", chi(2026, 10, 30, 16, 0))
    h.create("T-1", priority="P2", tier="standard")
    h.at(chi(2026, 10, 30, 16, 0))
    # 2h on Friday (CDT), then 2h on Monday (CST): breach at 10:00 CST = 16:00 UTC.
    assert h.engine.ticket_view("T-1")["clocks"]["first_response"]["breach_at"] == "2026-11-02T16:00:00+00:00"
    h.at(chi(2026, 11, 2, 9, 59, 59))
    assert [n.level for n in h.sent] == ["warn", "escalate"]
    h.at(chi(2026, 11, 2, 10, 0))
    assert [n.level for n in h.sent] == ["warn", "escalate", "breach"]
    h.engine.db.close()
