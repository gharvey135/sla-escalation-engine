"""Notification adapters behind one interface.

An adapter raises TransientSendError for failures worth retrying and
PermanentSendError for failures that will never succeed (bad address, 4xx). Any
other exception is treated as transient. Every notification carries an
idempotency key so the receiving side can drop a repeat if one ever happens.
"""

from __future__ import annotations

import logging
import random
import threading
from dataclasses import asdict, dataclass
from typing import Protocol

import httpx

log = logging.getLogger(__name__)


class TransientSendError(Exception):
    pass


class PermanentSendError(Exception):
    pass


@dataclass(frozen=True)
class Notification:
    idempotency_key: str
    channel: str
    role: str
    recipient: str
    ticket_id: str
    clock: str
    level: str
    priority: str
    tier: str
    crossed_at: str
    subject: str
    body: str


class Notifier(Protocol):
    def send(self, notification: Notification) -> None: ...


class RecordingNotifier:
    """In-memory mock for both the chat and email channels. Thread-safe."""

    def __init__(self) -> None:
        self.outbox: list[Notification] = []
        self._lock = threading.Lock()

    def send(self, notification: Notification) -> None:
        with self._lock:
            self.outbox.append(notification)


class LoggingNotifier(RecordingNotifier):
    """Mock used by the HTTP server: records and logs instead of sending."""

    def send(self, notification: Notification) -> None:
        super().send(notification)
        log.info("[%s -> %s] %s", notification.channel, notification.recipient, notification.subject)


class FlakyNotifier:
    """Wraps another notifier and fails a seeded share of sends. Used by the simulation."""

    def __init__(self, inner: Notifier, rng: random.Random, transient_rate: float, permanent_rate: float):
        self.inner, self.rng = inner, rng
        self.transient_rate, self.permanent_rate = transient_rate, permanent_rate

    def send(self, notification: Notification) -> None:
        roll = self.rng.random()
        if roll < self.permanent_rate:
            raise PermanentSendError("recipient rejected (simulated)")
        if roll < self.permanent_rate + self.transient_rate:
            raise TransientSendError("upstream timeout (simulated)")
        self.inner.send(notification)


class ChatWebhookNotifier:
    """Posts a Slack-style JSON message to an incoming-webhook URL."""

    def __init__(self, url: str, client: httpx.Client | None = None, timeout_s: float = 5.0):
        self.url = url
        self.client = client or httpx.Client(timeout=timeout_s)

    def send(self, notification: Notification) -> None:
        body = {"text": f"*{notification.subject}*\n{notification.body}", "metadata": asdict(notification)}
        try:
            resp = self.client.post(self.url, json=body, headers={"Idempotency-Key": notification.idempotency_key})
        except httpx.TransportError as exc:
            raise TransientSendError(f"transport error: {exc}") from exc
        if resp.status_code < 300:
            return
        if resp.status_code == 429 or resp.status_code >= 500:
            raise TransientSendError(f"HTTP {resp.status_code}")
        raise PermanentSendError(f"HTTP {resp.status_code}: {resp.text[:200]}")
