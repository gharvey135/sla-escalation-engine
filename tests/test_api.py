"""HTTP contract tests: status codes and response shapes for each endpoint."""

import pytest
from fastapi.testclient import TestClient

from sla_engine.api import create_app


@pytest.fixture
def api(harness):
    with TestClient(create_app(harness.engine)) as client:
        yield client, harness


def created(ticket_id="T-1", event_id="e1", at="2026-11-02T09:00:00-06:00", **extra):
    body = {
        "event_id": event_id,
        "ticket_id": ticket_id,
        "type": "created",
        "at": at,
        "priority": "P1",
        "tier": "enterprise",
        "team": "platform",
        "assignee": "agent-01",
    }
    return {**body, **extra}


def test_healthz(api):
    client, _ = api
    assert client.get("/healthz").json() == {"ok": True}


def test_ingest_applies_then_ignores_a_resend(api):
    client, _ = api
    first = client.post("/events", json=created())
    assert first.status_code == 200
    assert first.json() == {"outcome": "applied", "ticket_id": "T-1", "status": "new", "exceptions": []}
    again = client.post("/events", json=created())
    assert again.status_code == 200 and again.json()["outcome"] == "duplicate"


def test_ingest_reports_data_exceptions(api):
    client, _ = api
    body = client.post("/events", json=created(priority=None, tier="trial")).json()
    assert body["exceptions"] == ["missing_priority", "unknown_tier"]


@pytest.mark.parametrize(
    "patch",
    [
        {"at": "2026-11-02T09:00:00"},  # no offset
        {"type": "teleported"},
        {"event_id": ""},
        {"at": "not a time"},
    ],
)
def test_ingest_validation_errors_are_422(api, patch):
    client, _ = api
    assert client.post("/events", json=created(**patch)).status_code == 422


def test_ingest_error_codes(api):
    client, _ = api
    client.post("/events", json=created())
    unknown = client.post(
        "/events", json={"event_id": "e2", "ticket_id": "NOPE", "type": "agent_replied", "at": "2026-11-02T15:00:00Z"}
    )
    assert unknown.status_code == 404
    invalid = client.post(
        "/events", json={"event_id": "e3", "ticket_id": "T-1", "type": "closed", "at": "2026-11-02T15:00:00Z"}
    )
    assert invalid.status_code == 409
    bad = client.post(
        "/events",
        json={
            "event_id": "e4",
            "ticket_id": "T-1",
            "type": "priority_changed",
            "at": "2026-11-02T15:00:00Z",
            "priority": "P9",
        },
    )
    assert bad.status_code == 422


def test_ticket_view(api):
    client, h = api
    client.post("/events", json=created())
    h.clock.advance(minutes=6)
    body = client.get("/tickets/T-1").json()
    assert body["status"] == "new" and body["priority"] == "P1"
    fr = body["clocks"]["first_response"]
    assert fr == {
        "target_seconds": 900,
        "elapsed_seconds": 360,
        "fraction": 0.4,
        "state": "running",
        "met_at": None,
        "breach_at": "2026-11-02T15:15:00+00:00",
    }
    assert client.get("/tickets/NOPE").status_code == 404


def test_at_risk_tick_escalations_and_acknowledge(api):
    client, h = api
    client.post("/events", json=created())
    assert client.get("/tickets/at-risk").json() == []
    h.clock.advance(minutes=12)
    risky = client.get("/tickets/at-risk", params={"threshold": 0.75}).json()
    assert [(r["ticket_id"], r["clock"], r["fraction"]) for r in risky] == [("T-1", "first_response", 0.8)]
    assert client.post("/worker/tick").json() == {"escalations": 1, "sent": 1, "failed": 0}
    escalations = client.get("/escalations", params={"ticket_id": "T-1"}).json()
    assert [(e["level"], e["status"]) for e in escalations] == [("warn", "notified")]
    esc_id = escalations[0]["id"]
    assert client.post(f"/escalations/{esc_id}/acknowledge", json={"by": "agent-07"}).status_code == 403
    assert client.post("/escalations/999/acknowledge", json={"by": "agent-01"}).status_code == 404
    ok = client.post(f"/escalations/{esc_id}/acknowledge", json={"by": "agent-01"})
    assert ok.status_code == 200 and ok.json()["acknowledged_by"] == "agent-01"
    h.clock.advance(minutes=2)
    client.post("/worker/tick")
    levels = [(e["level"], e["status"]) for e in client.get("/escalations").json()]
    assert levels == [("warn", "notified"), ("escalate", "suppressed")]


def test_metrics_endpoint(api):
    client, h = api
    client.post("/events", json=created())
    h.clock.advance(minutes=5)
    client.post(
        "/events", json={"event_id": "e2", "ticket_id": "T-1", "type": "resolved", "at": "2026-11-02T15:05:00Z"}
    )
    m = client.get("/metrics").json()
    assert m["tickets"] == 1 and m["resolved"] == 1 and m["straight_through"] == 1
    assert m["compliance_by_priority"]["P1"]["first_response_met_rate"] == 1.0
    assert m["notifications_sent_by_level"] == {"warn": 0, "escalate": 0, "breach": 0}
    assert m["cycle_time_hours_median"] == pytest.approx(5 / 60)
