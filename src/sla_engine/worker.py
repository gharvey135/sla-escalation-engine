"""Tick-based worker. A tick is deterministic for a given clock reading, so tests
and the simulation call tick() directly; only run_forever() touches real time."""

from __future__ import annotations

import logging
import threading

from .engine import Engine

log = logging.getLogger(__name__)


class Worker:
    def __init__(self, engine: Engine, worker_id: str):
        self.engine, self.worker_id = engine, worker_id

    def tick(self) -> dict[str, int]:
        return self.engine.tick(self.worker_id)

    def run_forever(self, stop: threading.Event, interval_s: float = 15.0) -> None:
        while not stop.is_set():
            try:
                result = self.tick()
                if any(result.values()):
                    log.info("%s tick: %s", self.worker_id, result)
            except Exception:  # keep the loop alive; the next tick retries
                log.exception("%s tick failed", self.worker_id)
            stop.wait(interval_s)
