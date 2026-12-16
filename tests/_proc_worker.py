"""Runs in a child process for the multi-process concurrency test."""

from __future__ import annotations

import os
from datetime import datetime

from sla_engine.clocks import FakeClock
from sla_engine.engine import Engine
from sla_engine.policy import load_policy


class FileOutbox:
    """Appends each idempotency key as one line; O_APPEND keeps lines whole across processes."""

    def __init__(self, path: str):
        self.path = path

    def send(self, notification) -> None:
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            os.write(fd, (notification.idempotency_key + "\n").encode())
        finally:
            os.close(fd)


def run_worker(db_path: str, outbox_path: str, worker_id: str, now_iso: str, barrier) -> None:
    outbox = FileOutbox(outbox_path)
    engine = Engine(
        db_path, load_policy(), FakeClock(datetime.fromisoformat(now_iso)), {"chat": outbox, "email": outbox}
    )
    barrier.wait()
    for _ in range(3):
        engine.tick(worker_id)
    engine.db.close()
