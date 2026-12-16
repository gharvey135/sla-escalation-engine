"""Several workers against one SQLite file must never send the same escalation twice."""

import multiprocessing
import threading
from collections import Counter
from datetime import timedelta

from sla_engine.worker import Worker

from ._proc_worker import run_worker
from .conftest import Harness, chi

TICKETS = 40
# Each P1 enterprise ticket past 100% of first response: warn, escalate, breach x2 (manager + customer success).
EXPECTED_RUNGS = TICKETS * 3
EXPECTED_SENDS = TICKETS * 4


def seed_overdue_tickets(h):
    t0 = h.clock.now()
    for i in range(TICKETS):
        h.create(f"T-{i:03d}")
    return t0 + timedelta(minutes=16)


def assert_exactly_once(h, keys):
    conn = h.engine.db.conn()
    assert conn.execute("SELECT COUNT(*) FROM escalations").fetchone()[0] == EXPECTED_RUNGS
    statuses = Counter(r[0] for r in conn.execute("SELECT status FROM deliveries"))
    assert statuses == {"sent": EXPECTED_SENDS}
    counts = Counter(keys)
    assert len(counts) == EXPECTED_SENDS
    assert max(counts.values()) == 1


def test_threads_racing_on_the_same_due_tickets(tmp_path):
    h = Harness(tmp_path / "sla.db", chi(2026, 11, 2, 9))
    h.clock.set(seed_overdue_tickets(h))
    workers = [Worker(h.engine, f"thread-{i}") for i in range(8)]
    barrier = threading.Barrier(len(workers))
    errors = []

    def run(w):
        try:
            barrier.wait()
            for _ in range(3):
                w.tick()
        except Exception as exc:  # surface failures from the thread
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(w,)) for w in workers]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert_exactly_once(h, [n.idempotency_key for n in h.sent])


def test_separate_processes_racing_on_the_same_database(tmp_path):
    h = Harness(tmp_path / "sla.db", chi(2026, 11, 2, 9))
    now = seed_overdue_tickets(h)
    outbox = tmp_path / "outbox.txt"
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(4)
    procs = [
        ctx.Process(
            target=run_worker, args=(str(tmp_path / "sla.db"), str(outbox), f"proc-{i}", now.isoformat(), barrier)
        )
        for i in range(4)
    ]
    for p in procs:
        p.start()
    for p in procs:
        p.join(timeout=60)
        assert p.exitcode == 0
    assert_exactly_once(h, outbox.read_text().split())
