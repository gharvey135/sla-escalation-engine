"""Pure rule tests: SLA clocks, priority changes, defaults and the ladder thresholds."""

from datetime import timedelta

import pytest

from sla_engine.rules import (
    BadEvent,
    Event,
    TicketState,
    apply_event,
    deadline,
    due_levels,
    next_check,
    open_ticket,
    recipients,
)

from .conftest import chi

H = 3600


def make(policy, at, priority="P3", tier="standard", team="platform", assignee="agent-01"):
    state, issues = open_ticket(Event("e0", "T-1", "created", at, priority, tier, team, assignee), policy)
    return state, issues


def step(policy, state, type_, at, **fields):
    return apply_event(state, Event(f"e-{type_}-{at.isoformat()}", state.ticket_id, type_, at, **fields), policy)


def test_pending_customer_pauses_resolution_clock(policy):
    cal = policy.calendars["us_central_business"]
    s, _ = make(policy, chi(2026, 11, 2, 9))
    s = step(policy, s, "awaiting_customer", chi(2026, 11, 2, 10))
    assert s.first_response.met_at == chi(2026, 11, 2, 10)
    assert not s.resolution.running
    # A day passes while waiting on the customer: none of it counts.
    assert s.resolution.elapsed(cal, chi(2026, 11, 3, 10)) == H
    s = step(policy, s, "customer_replied", chi(2026, 11, 3, 10))
    assert s.resolution.elapsed(cal, chi(2026, 11, 3, 11)) == 2 * H


def test_resolve_stops_and_reopen_resumes_with_elapsed_kept(policy):
    cal = policy.calendars["us_central_business"]
    s, _ = make(policy, chi(2026, 11, 2, 9))
    s = step(policy, s, "agent_replied", chi(2026, 11, 2, 10))
    s = step(policy, s, "resolved", chi(2026, 11, 2, 12))
    assert s.resolution.met_at == chi(2026, 11, 2, 12)
    assert s.resolution.elapsed(cal, chi(2026, 11, 4, 12)) == 3 * H
    s = step(policy, s, "reopened", chi(2026, 11, 3, 9))
    assert s.resolution.met_at is None and s.reopen_count == 1
    assert s.resolution.elapsed(cal, chi(2026, 11, 3, 10)) == 4 * H


def test_first_response_satisfied_by_reply_wait_or_resolve(policy):
    for event in ("agent_replied", "awaiting_customer", "resolved"):
        s, _ = make(policy, chi(2026, 11, 2, 9))
        s = step(policy, s, event, chi(2026, 11, 2, 9, 30))
        assert s.first_response.met_at == chi(2026, 11, 2, 9, 30), event
    s, _ = make(policy, chi(2026, 11, 2, 9))
    s = step(policy, s, "customer_replied", chi(2026, 11, 2, 9, 30))
    assert s.first_response.met_at is None


def test_late_upgrade_keeps_elapsed_but_leaves_a_quarter_of_the_new_target(policy):
    # P4 standard has a 30h first-response target; 10 business hours have passed.
    s, _ = make(policy, chi(2026, 11, 2, 8), priority="P4")
    s = step(policy, s, "priority_changed", chi(2026, 11, 2, 18), priority="P2")
    # P2 standard is 4h. Elapsed (10h) already exceeds it, so the floor applies: 10h + 25% of 4h.
    assert s.priority == "P2"
    assert s.first_response.target_s == 10 * H + H
    levels = {lvl for c, lvl, _at in due_levels(s, policy, chi(2026, 11, 2, 18), set()) if c == "first_response"}
    assert levels == {"warn", "escalate"}
    assert deadline(s, policy, "first_response") == chi(2026, 11, 3, 9)  # one more business hour


def test_early_upgrade_uses_the_new_target(policy):
    s, _ = make(policy, chi(2026, 11, 2, 8), priority="P4")
    s = step(policy, s, "priority_changed", chi(2026, 11, 2, 9), priority="P2")
    assert s.first_response.target_s == 4 * H
    assert deadline(s, policy, "first_response") == chi(2026, 11, 2, 12)


def test_downgrade_keeps_elapsed_and_extends_the_deadline(policy):
    s, _ = make(policy, chi(2026, 11, 2, 8), priority="P2")
    s = step(policy, s, "priority_changed", chi(2026, 11, 2, 11), priority="P4")
    assert s.first_response.consumed_s == 3 * H
    assert s.first_response.target_s == 30 * H


def test_upgrade_to_round_the_clock_switches_calendar(policy):
    # P2 enterprise on Friday after 17:00; upgraded to P1 (24x7, 15 minutes) at 17:30.
    s, _ = make(policy, chi(2026, 11, 6, 17), priority="P2", tier="enterprise")
    s = step(policy, s, "priority_changed", chi(2026, 11, 6, 17, 30), priority="P1")
    assert s.first_response.consumed_s == 30 * 60
    assert s.first_response.target_s == 30 * 60 + 225  # floor: 25% of 15 minutes
    assert deadline(s, policy, "first_response") == chi(2026, 11, 6, 17, 33, 45)  # counts over the weekend now


def test_met_clock_is_untouched_by_priority_change(policy):
    s, _ = make(policy, chi(2026, 11, 2, 8), priority="P4")
    s = step(policy, s, "agent_replied", chi(2026, 11, 2, 9))
    before = s.first_response
    s = step(policy, s, "priority_changed", chi(2026, 11, 2, 10), priority="P1")
    assert s.first_response == before


def test_missing_and_unknown_reference_data_fall_back_and_are_reported(policy):
    s, issues = open_ticket(Event("e", "T", "created", chi(2026, 11, 2, 9), None, "trial", "nobody", None), policy)
    assert (s.priority, s.tier, s.team) == ("P2", "standard", "platform")
    assert [k for k, _ in issues] == ["missing_priority", "unknown_tier", "unknown_team"]
    s, issues = open_ticket(Event("e", "T", "created", chi(2026, 11, 2, 9), "P9", "enterprise", "billing"), policy)
    assert s.priority == "P2" and [k for k, _ in issues] == ["unknown_priority"]


def test_bad_metadata_events(policy):
    s, _ = make(policy, chi(2026, 11, 2, 9))
    with pytest.raises(BadEvent):
        step(policy, s, "priority_changed", chi(2026, 11, 2, 10), priority="P9")
    with pytest.raises(BadEvent):
        step(policy, s, "reassigned", chi(2026, 11, 2, 10))
    assert step(policy, s, "reassigned", chi(2026, 11, 2, 10), assignee="agent-02").assignee == "agent-02"


def test_ladder_thresholds_fire_exactly_at_75_90_100_percent(policy):
    t0 = chi(2026, 11, 2, 9)
    s, _ = make(policy, t0, priority="P1", tier="enterprise")  # first response target 900s, 24x7

    def fr_levels(seconds, recorded=frozenset()):
        return [
            (lvl, at)
            for c, lvl, at in due_levels(s, policy, t0 + timedelta(seconds=seconds), set(recorded))
            if c == "first_response"
        ]

    assert fr_levels(674) == []
    assert fr_levels(675) == [("warn", t0 + timedelta(seconds=675))]
    assert fr_levels(809, {("first_response", "warn")}) == []
    assert fr_levels(810, {("first_response", "warn")}) == [("escalate", t0 + timedelta(seconds=810))]
    # A worker that was down catches up with the true crossing times, not "now".
    assert fr_levels(5000) == [
        ("warn", t0 + timedelta(seconds=675)),
        ("escalate", t0 + timedelta(seconds=810)),
        ("breach", t0 + timedelta(seconds=900)),
    ]


def test_next_check_walks_the_rungs(policy):
    t0 = chi(2026, 11, 2, 9)
    s, _ = make(policy, t0, priority="P1", tier="enterprise")
    assert next_check(s, policy, set()) == t0 + timedelta(seconds=675)
    assert next_check(s, policy, {("first_response", "warn")}) == t0 + timedelta(seconds=810)
    fr_done = {("first_response", lvl) for lvl in ("warn", "escalate", "breach")}
    assert next_check(s, policy, fr_done) == t0 + timedelta(seconds=int(0.75 * 240 * 60))
    paused = step(policy, step(policy, s, "awaiting_customer", t0), "agent_replied", t0)
    assert next_check(paused, policy, set()) is None


def test_recipients_by_level_and_tier(policy):
    ent, _ = make(policy, chi(2026, 11, 2, 9), tier="enterprise")
    std, _ = make(policy, chi(2026, 11, 2, 9), tier="standard", team="billing")
    unassigned, _ = make(policy, chi(2026, 11, 2, 9), assignee=None)
    assert recipients("warn", ent, policy) == [("assignee", "agent-01")]
    assert recipients("warn", unassigned, policy) == [("team_lead", "lead.platform@support.example.com")]
    assert recipients("escalate", std, policy) == [("team_lead", "lead.billing@support.example.com")]
    assert [r for r, _ in recipients("breach", ent, policy)] == ["manager", "customer_success"]
    assert [r for r, _ in recipients("breach", std, policy)] == ["manager"]


def test_state_round_trips_through_json(policy):
    s, _ = make(policy, chi(2026, 11, 2, 9))
    s = step(policy, s, "awaiting_customer", chi(2026, 11, 2, 10))
    assert TicketState.from_json(s.to_json()) == s
