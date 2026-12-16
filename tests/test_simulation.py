"""A seeded simulation run, checked for invariants that must hold on any seed."""

from collections import Counter

import pytest

from sla_engine.db import parse_ts
from sla_engine.simulate import Simulation, main, run_simulation

DAYS = 10


@pytest.fixture(scope="module")
def sim(tmp_path_factory):
    s = Simulation(7, str(tmp_path_factory.mktemp("sim") / "sim.db"), days=DAYS)
    report = s.run()
    yield s, report
    s.engine.db.close()


def test_no_duplicate_sends(sim):
    s, report = sim
    assert report["duplicate_sends"] == 0
    keys = Counter(n.idempotency_key for n in s.chat.outbox + s.email.outbox)
    assert keys and max(keys.values()) == 1


def test_every_breach_was_preceded_by_a_warning_unless_the_ticket_arrived_late(sim):
    s, _ = sim
    conn = s.engine.db.conn()
    late = {r[0] for r in conn.execute("SELECT id FROM tickets WHERE arrived_late = 1")}
    rungs = {
        (r["ticket_id"], r["clock"], r["level"]): parse_ts(r["created_at"])
        for r in conn.execute("SELECT * FROM escalations")
    }
    breaches = [(t, c) for (t, c, lvl) in rungs if lvl == "breach"]
    assert breaches, "seed should produce at least one breach"
    for ticket, clock in breaches:
        if ticket in late:
            continue
        warned = rungs.get((ticket, clock, "warn"))
        assert warned is not None and warned < rungs[(ticket, clock, "breach")], (ticket, clock)


def test_ladder_rungs_are_ordered(sim):
    s, _ = sim
    rows = s.engine.db.conn().execute("SELECT ticket_id, clock, level, crossed_at FROM escalations").fetchall()
    rungs = {(r["ticket_id"], r["clock"], r["level"]): r["crossed_at"] for r in rows}
    for (ticket, clock, level), crossed in rungs.items():
        if level == "escalate":
            assert rungs[(ticket, clock, "warn")] <= crossed
        if level == "breach":
            assert rungs[(ticket, clock, "warn")] <= crossed


def test_every_delivery_ended_sent_or_dead_lettered(sim):
    s, report = sim
    conn = s.engine.db.conn()
    statuses = Counter(r[0] for r in conn.execute("SELECT status FROM deliveries"))
    assert set(statuses) <= {"sent", "dead"}
    dead_letters = conn.execute("SELECT COUNT(*) FROM dead_letters").fetchone()[0]
    assert dead_letters == statuses["dead"] == report["dead_letters"]
    assert statuses["sent"] == report["notifications_received"]


def test_every_ticket_reached_a_decision(sim):
    _, report = sim
    for row in report["compliance_by_priority"].values():
        assert row["first_response_in_flight"] == 0 and row["resolution_in_flight"] == 0
    assert report["resolved"] == report["tickets"]


def test_exceptions_are_exercised(sim):
    _, report = sim
    assert report["events_rejected"] > 0
    assert report["exceptions_by_kind"]["unknown_ticket"] >= 1
    assert report["ingest_outcomes"]["duplicate"] > 0


def test_same_seed_same_report(sim):
    _, report = sim
    assert run_simulation(7, days=DAYS) == report
    assert run_simulation(8, days=DAYS) != report


def test_warnings_help_compared_with_a_no_action_baseline(sim):
    _, report = sim
    baseline = run_simulation(7, days=DAYS, p_act=0.0)
    assert baseline["warnings_prevented_breach"] == 0

    def missed(r):
        return sum(
            row["first_response_missed"] + row["resolution_missed"] for row in r["compliance_by_priority"].values()
        )

    assert missed(report) < missed(baseline)


def test_cli_prints_the_report(capsys):
    assert main(["--seed", "3", "--days", "2"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("SLA escalation simulation: seed 3")
    assert "| Duplicate sends seen by receivers | 0 |" in out
