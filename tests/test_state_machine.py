import pytest

from sla_engine.rules import EVENT_TYPES, BadEvent, InvalidTransition, Status, next_status

S = Status


def test_full_lifecycle_with_reopen():
    steps = [
        ("agent_replied", S.OPEN),
        ("awaiting_customer", S.PENDING_CUSTOMER),
        ("customer_replied", S.OPEN),
        ("resolved", S.RESOLVED),
        ("reopened", S.OPEN),
        ("awaiting_customer", S.PENDING_CUSTOMER),
        ("resolved", S.RESOLVED),
        ("closed", S.CLOSED),
    ]
    status = S.NEW
    for event, expected in steps:
        status = next_status(status, event)
        assert status == expected, event


@pytest.mark.parametrize(
    "status, event",
    [
        (S.NEW, "reopened"),
        (S.NEW, "closed"),
        (S.OPEN, "reopened"),
        (S.OPEN, "closed"),
        (S.PENDING_CUSTOMER, "awaiting_customer"),
        (S.PENDING_CUSTOMER, "closed"),
        (S.RESOLVED, "resolved"),
        (S.RESOLVED, "awaiting_customer"),
        (S.RESOLVED, "customer_replied"),
        (S.RESOLVED, "agent_replied"),
        (S.OPEN, "created"),
    ],
)
def test_invalid_transitions_are_rejected(status, event):
    with pytest.raises(InvalidTransition):
        next_status(status, event)


@pytest.mark.parametrize("event", EVENT_TYPES)
def test_closed_is_terminal(event):
    with pytest.raises(InvalidTransition):
        next_status(S.CLOSED, event)


@pytest.mark.parametrize("status", [S.NEW, S.OPEN, S.PENDING_CUSTOMER, S.RESOLVED])
def test_metadata_events_keep_status(status):
    assert next_status(status, "reassigned") == status
    assert next_status(status, "priority_changed") == status


def test_unknown_event_type():
    with pytest.raises(BadEvent):
        next_status(S.OPEN, "escalated_by_magic")
