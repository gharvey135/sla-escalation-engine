from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from sla_engine.clocks import FakeClock
from sla_engine.engine import Engine
from sla_engine.notifiers import RecordingNotifier
from sla_engine.policy import load_policy
from sla_engine.rules import Event

CHI = ZoneInfo("America/Chicago")


def chi(*args) -> datetime:
    """A Chicago wall-clock time as an aware datetime."""
    return datetime(*args, tzinfo=CHI)


def utc(*args) -> datetime:
    return datetime(*args, tzinfo=UTC)


class Harness:
    """An engine on a fake clock with recording notifiers, plus event helpers."""

    def __init__(self, db_path, start: datetime, **engine_kwargs):
        self.policy = load_policy()
        self.clock = FakeClock(start)
        self.chat, self.email = RecordingNotifier(), RecordingNotifier()
        self.engine = Engine(
            str(db_path), self.policy, self.clock, {"chat": self.chat, "email": self.email}, **engine_kwargs
        )
        self._n = 0

    def event(self, ticket_id, type_, at=None, **fields):
        self._n += 1
        ev = Event(f"ev-{self._n}", ticket_id, type_, at or self.clock.now(), **fields)
        return self.engine.ingest(ev)

    def create(self, ticket_id, priority="P1", tier="enterprise", team="platform", assignee="agent-01", at=None):
        return self.event(ticket_id, "created", at, priority=priority, tier=tier, team=team, assignee=assignee)

    def at(self, when: datetime):
        self.clock.set(when)
        return self.engine.tick("test-worker")

    @property
    def sent(self):
        return self.chat.outbox + self.email.outbox


@pytest.fixture
def policy():
    return load_policy()


@pytest.fixture
def harness(tmp_path):
    h = Harness(tmp_path / "sla.db", chi(2026, 11, 2, 9, 0))  # a Monday, after the DST change
    yield h
    h.engine.db.close()
