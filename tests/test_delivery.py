"""Retries, backoff, dead letters, crashed workers and the webhook adapter."""

from datetime import timedelta

import httpx
import pytest

from sla_engine.notifiers import (
    ChatWebhookNotifier,
    Notification,
    PermanentSendError,
    RecordingNotifier,
    TransientSendError,
)

from .conftest import Harness, chi


class Scripted(RecordingNotifier):
    """Fails according to a script of exceptions, then succeeds."""

    def __init__(self, failures):
        super().__init__()
        self.failures = list(failures)
        self.attempts = 0

    def send(self, notification):
        self.attempts += 1
        if self.failures:
            raise self.failures.pop(0)
        super().send(notification)


class CrashAfterSend(BaseException):
    """Simulates the process dying between the send and the database update."""


@pytest.fixture
def flaky_harness(tmp_path):
    def build(chat_failures):
        h = Harness(tmp_path / "sla.db", chi(2026, 11, 2, 9))
        h.chat = Scripted(chat_failures)
        h.engine.notifiers["chat"] = h.chat
        return h

    return build


def delivery(h):
    return dict(h.engine.db.conn().execute("SELECT * FROM deliveries ORDER BY id").fetchone())


def test_transient_failures_retry_with_exponential_backoff(flaky_harness):
    h = flaky_harness([TransientSendError("timeout"), TransientSendError("timeout")])
    t0 = h.clock.now()
    h.create("T-1")
    warn_at = t0 + timedelta(seconds=675)
    h.at(warn_at)
    assert h.chat.attempts == 1 and delivery(h)["next_attempt_at"] == (warn_at + timedelta(seconds=30)).isoformat()
    h.at(warn_at + timedelta(seconds=29))
    assert h.chat.attempts == 1  # not before the backoff
    h.at(warn_at + timedelta(seconds=30))
    assert h.chat.attempts == 2 and delivery(h)["next_attempt_at"] == (warn_at + timedelta(seconds=90)).isoformat()
    h.at(warn_at + timedelta(seconds=90))
    assert h.chat.attempts == 3
    d = delivery(h)
    assert (d["status"], d["attempts"]) == ("sent", 3)
    assert len(h.chat.outbox) == 1


def test_retries_exhausted_go_to_dead_letter(flaky_harness):
    h = flaky_harness([TransientSendError("down")] * 10)
    h.create("T-1", priority="P4", tier="standard")  # only the warning falls inside this test's hour
    h.at(h.clock.now())
    h.at(h.engine.next_wakeup())
    for _ in range(6):
        h.at(h.clock.now() + timedelta(minutes=10))
    d = delivery(h)
    assert (d["status"], d["attempts"]) == ("dead", 5)
    dead = h.engine.db.conn().execute("SELECT * FROM dead_letters").fetchall()
    assert len(dead) == 1 and dead[0]["delivery_id"] == d["id"] and "down" in dead[0]["error"]
    assert h.chat.attempts == 5


def test_permanent_failure_is_dead_lettered_immediately(flaky_harness):
    h = flaky_harness([PermanentSendError("no such channel")])
    h.create("T-1")
    h.at(h.clock.now() + timedelta(seconds=675))
    h.at(h.clock.now() + timedelta(seconds=60))
    d = delivery(h)
    assert (d["status"], d["attempts"]) == ("dead", 1)
    assert h.engine.db.conn().execute("SELECT COUNT(*) FROM dead_letters").fetchone()[0] == 1


def test_worker_that_crashed_before_sending_is_taken_over_after_the_lease(tmp_path):
    h = Harness(tmp_path / "sla.db", chi(2026, 11, 2, 9), lease_s=300)
    h.create("T-1")
    h.clock.advance(seconds=675)
    h.engine.evaluate("worker-a")
    claim = h.engine._claim("worker-a")  # worker-a claims, then dies
    assert claim is not None
    assert h.engine.dispatch("worker-b") == (0, 0)  # lease still held
    h.clock.advance(seconds=300)
    assert h.engine.dispatch("worker-b") == (1, 0)
    assert len(h.chat.outbox) == 1
    d = delivery(h)
    assert (d["status"], d["claimed_by"], d["attempts"]) == ("sent", "worker-b", 2)


def test_crash_between_send_and_commit_resends_with_the_same_idempotency_key(tmp_path):
    """The one at-least-once window (ADR-002). The resend carries the same key."""
    h = Harness(tmp_path / "sla.db", chi(2026, 11, 2, 9), lease_s=60)

    class Crashy(RecordingNotifier):
        crashed = False

        def send(self, n):
            super().send(n)
            if not self.crashed:
                self.crashed = True
                raise CrashAfterSend()

    h.chat = Crashy()
    h.engine.notifiers["chat"] = h.chat
    h.create("T-1")
    h.clock.advance(seconds=675)
    with pytest.raises(CrashAfterSend):
        h.engine.tick("worker-a")
    h.clock.advance(seconds=61)  # lease expired, still before the 90% rung
    h.engine.tick("worker-b")
    keys = [n.idempotency_key for n in h.chat.outbox]
    assert keys == ["T-1:first_response:warn:assignee"] * 2
    assert delivery(h)["status"] == "sent"


def test_rung_is_recorded_once_even_if_asked_twice(harness):
    h = harness
    h.create("T-1")
    state = h.engine.ticket_state("T-1")
    now = h.clock.now()
    with h.engine.db.write() as conn:
        first = h.engine._record_escalation(conn, state, "first_response", "warn", now, False, "w1", now)
        second = h.engine._record_escalation(conn, state, "first_response", "warn", now, False, "w2", now)
    assert (first, second) == (True, False)
    assert h.engine.db.conn().execute("SELECT COUNT(*) FROM deliveries").fetchone()[0] == 1


# --- webhook adapter -------------------------------------------------------------

NOTE = Notification(
    idempotency_key="T-1:first_response:warn:assignee",
    channel="chat",
    role="assignee",
    recipient="agent-01",
    ticket_id="T-1",
    clock="first_response",
    level="warn",
    priority="P1",
    tier="enterprise",
    crossed_at="2026-11-02T15:11:15+00:00",
    subject="[WARN] T-1",
    body="body",
)


def webhook(handler):
    return ChatWebhookNotifier(
        "https://hooks.example.com/sla", client=httpx.Client(transport=httpx.MockTransport(handler))
    )


def test_webhook_posts_json_with_idempotency_key():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200)

    webhook(handler).send(NOTE)
    assert seen[0].headers["Idempotency-Key"] == NOTE.idempotency_key
    assert b"[WARN] T-1" in seen[0].content


@pytest.mark.parametrize(
    "status, error",
    [
        (500, TransientSendError),
        (503, TransientSendError),
        (429, TransientSendError),
        (400, PermanentSendError),
        (404, PermanentSendError),
    ],
)
def test_webhook_maps_status_codes(status, error):
    with pytest.raises(error):
        webhook(lambda request: httpx.Response(status)).send(NOTE)


def test_webhook_connection_error_is_transient():
    def handler(request):
        raise httpx.ConnectError("refused")

    with pytest.raises(TransientSendError):
        webhook(handler).send(NOTE)
