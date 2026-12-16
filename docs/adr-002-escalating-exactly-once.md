# ADR-002: Record each escalation exactly once; deliver it at least once, with a key

Status: accepted, December 2026. Author: Georgia Harvey.

## Situation

An escalation engine that pages a manager twice for the same breach loses the
manager's trust faster than one that pages late. Repeats come from three places,
and all three happen in normal operation, not just in incidents:

| Source | How it produces a repeat |
|---|---|
| Re-runs | The worker ticks every 15 seconds. The ticket is still past 90% on the next tick, and the one after. |
| A crashed worker resuming | The process dies after deciding to escalate and before recording that it did. On restart it decides again. |
| Two workers | A second worker is started for availability, or a deploy overlaps the old and new process for a minute. Both see the same due ticket. |

The engine stores state in SQLite (see Limits in the README), so whatever we
choose has to work with one database file, several threads and several
processes, and no external coordinator.

The thing being protected has two halves that fail differently: **deciding** to
escalate (a database write we fully control) and **delivering** the message (a
call to Slack or an email relay that we do not control and that can succeed
without telling us).

## Options

**1. Remember what was sent in memory.** Works for re-runs in one process.
Fails on restart and with two workers. Rejected.

**2. Check, then insert.** Read "is there a warn row for this ticket?", and
insert if not. Correct only if the read and the write are in one serialised
transaction; without that, two workers both read "no" and both insert.

**3. A unique key on the rung, enforced by the database.** `UNIQUE (ticket_id,
clock, level)` on `escalations`, written with `INSERT OR IGNORE`, and the
delivery rows for that rung inserted in the same transaction only when the
insert actually created the row. The database refuses the second copy whatever
the workers believe.

**4. Leader election or a lock service.** Only one worker evaluates at a time.
Adds a component (and its failure modes) to solve a problem the database can
solve on its own.

**5. Hand delivery to a broker with deduplication** (an SQS FIFO queue, a Kafka
topic with idempotent producers). The right answer at scale; not available in a
single-node SQLite deployment, and it moves rather than removes the question of
what happens when the consumer crashes mid-send.

## Decision

Option 3 for deciding, plus a lease and an idempotency key for delivering
([`engine.py`](../src/sla_engine/engine.py)):

- **Deciding.** Each ticket is evaluated inside `BEGIN IMMEDIATE`, which takes
  SQLite's write lock up front, so evaluations serialise. Inside the
  transaction the worker re-reads the ticket and the rungs already recorded, and
  inserts new rungs with `INSERT OR IGNORE`. The unique key is the guarantee;
  the re-read is an optimisation that saves wasted work. Removing the re-read
  still passes the concurrency tests; removing the unique key fails them (this
  was checked by mutating the code, not just argued).
- **Delivering.** A delivery row is claimed by setting `status = 'sending'`,
  `claimed_by` and a lease expiry (5 minutes) in one transaction. The send
  happens outside the transaction. The result is written back only if the row
  is still claimed by the same worker (`WHERE claimed_by = ? AND status =
  'sending'`), so a worker whose lease was taken over cannot overwrite the new
  owner's result.
- **Retries.** Transient errors back off at 30s, 60s, 120s, 240s; the fifth
  failure, or any permanent error (4xx other than 429), moves the delivery to
  `dead` and writes a `dead_letters` row. Backoff is measured on the injected
  clock, so tests fast-forward instead of sleeping.
- **Idempotency key.** Every notification carries
  `ticket:clock:level:role` (for example `T-00042:resolution:breach:manager`),
  sent as an `Idempotency-Key` header by the webhook adapter.

## What we gave up

- **Delivery is at-least-once, not exactly-once.** If a worker sends and then
  dies before writing `sent`, the lease expires and another worker sends again.
  No design can close that window without the receiver's help, because the
  receiver may have acted on a message the sender never heard back about. The
  repeat carries the same idempotency key, so a receiver that keeps recent keys
  can drop it. `tests/test_delivery.py::test_crash_between_send_and_commit_resends_with_the_same_idempotency_key`
  pins this behaviour down rather than hiding it. The simulation reports
  duplicates as seen by the receivers; it is 0 there because the simulation does
  not crash workers.
- **Writes are serialised.** `BEGIN IMMEDIATE` means one writer at a time across
  all workers. At the volumes in the simulation (hundreds of tickets a month)
  this is invisible; at thousands of escalations a minute it would be the
  bottleneck.
- **A five-minute lease delays recovery.** A delivery claimed by a worker that
  died waits up to five minutes before another worker retries it. Shorter leases
  risk a slow-but-alive worker being overtaken mid-send, which is a duplicate.
- **Acknowledgement is per rung, not per person.** If a rung goes to two people
  (manager and customer success), either one acknowledging marks the rung acknowledged.

## What would make us revisit this

- **More than one node.** Move to Postgres: the same unique key works, and
  claims become `SELECT ... FOR UPDATE SKIP LOCKED`, which lets workers claim
  different rows concurrently instead of queueing on one lock.
- **A receiver that cannot deduplicate.** Some paging tools do not honour an
  idempotency key. For those, either keep a short-lived sent-keys table in front
  of the adapter, or accept the window and shorten it with a smaller lease.
- **Delivery volume.** If deliveries back up behind the write lock, split
  deciding from delivering: write rungs here, and publish delivery jobs to a
  broker with deduplication (option 5).
