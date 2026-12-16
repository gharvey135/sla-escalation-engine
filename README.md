# sla-escalation-engine

A support org with contractual SLAs keeps missing them, and the post-mortems all
read the same way: nobody noticed the ticket was about to breach until it
already had. The helpdesk shows a deadline on each ticket, but nobody is
watching 600 deadlines at once, the clock math is wrong around weekends,
holidays and daylight-saving changes, and the only alert that exists fires
*after* the breach, to a manager who can no longer do anything about it.

This repository is the engine I would deploy into that org: it ingests ticket
events from the helpdesk, keeps business-hours SLA clocks per ticket (paused
while waiting on the customer), and walks an escalation ladder before the
deadline, not after it: warn the assignee at 75%, escalate to the team lead at
90%, and at 100% tell the manager (plus customer success for top-tier
customers). Each rung is recorded exactly once, even with re-runs, crashed
workers or two workers running at the same time.

**Decision records:**
- [ADR-001: When the SLA clock pauses, and how a priority change moves the deadline](docs/adr-001-pausing-and-recomputing-the-sla-clock.md)
- [ADR-002: Record each escalation exactly once; deliver it at least once, with a key](docs/adr-002-escalating-exactly-once.md)

- [How it works](#how-it-works)
- [Architecture](#architecture)
- [Run it](#run-it)
- [Test it](#test-it)
- [Results: a simulated month](#results-a-simulated-month)
- [Limits](#limits)

## How it works

**Policy is configuration.** [`policy.yaml`](src/sla_engine/defaults/policy.yaml)
holds the targets per priority and customer tier (first response and
resolution), the calendars (Mon-Fri 08:00-18:00 America/Chicago with US holidays
for P2-P4; 24x7 for P1), the ladder thresholds, who is notified on which channel,
and the defaults for bad data. It is validated at startup; a missing tier target
or an unknown time zone fails before the first ticket arrives.

**Rules are separate from orchestration.** [`rules.py`](src/sla_engine/rules.py)
and [`business_time.py`](src/sla_engine/business_time.py) are pure functions of
(state, event, policy, time): no database, no wall clock, no network.
[`engine.py`](src/sla_engine/engine.py) does all the I/O and asks the rules what
to do. That split is why the business-hours and ladder tests need no fixtures.

**Ticket state machine.** Anything not drawn here is rejected (HTTP 409) and
recorded:

```mermaid
stateDiagram-v2
    [*] --> new: created
    new --> open: agent_replied
    new --> pending_customer: awaiting_customer
    open --> pending_customer: awaiting_customer
    pending_customer --> open: customer_replied
    new --> resolved: resolved
    open --> resolved: resolved
    pending_customer --> resolved: resolved
    resolved --> open: reopened
    resolved --> closed: closed
    closed --> [*]
```

`reassigned` and `priority_changed` are allowed in any state except `closed`.

**Two clocks per ticket.** First response runs from creation until the first
agent reply (or `awaiting_customer`, or `resolved`). Resolution runs while the
ticket is `new` or `open`, pauses in `pending_customer`, stops at `resolved`, and
resumes with elapsed time kept on `reopened`. A priority change keeps elapsed
time and applies the new target, but always leaves at least 25% of the new
target before a breach, so a late upgrade produces a warning and an escalation
rather than an instant breach. Both rules, and the options rejected, are in
[ADR-001](docs/adr-001-pausing-and-recomputing-the-sla-clock.md).

**Business hours and DST.** Working windows are defined in local wall-clock
time and converted to UTC per date, so the engine counts real elapsed time
inside each window. A ticket opened at 16:00 on the Friday before DST ends with
4 business hours to go breaches at 10:00 CST on Monday (16:00 UTC), not 15:00
UTC. All arithmetic is in whole seconds so a threshold never flickers on float
rounding.

**The ladder.**

| Rung | Fires at | Goes to | Channel |
|---|---|---|---|
| warn | 75% of target | assignee (team lead if unassigned) | chat |
| escalate | 90% | team lead; **suppressed** if the assignee acknowledged the warning | chat |
| breach | 100% | manager, plus customer success for `enterprise` tier | email |

Acknowledging a warning (`POST /escalations/{id}/acknowledge`) means "I have
it": the 90% page to the lead is recorded as `suppressed` and not sent. The
breach rung still fires, because a breach is a contractual fact the manager
needs whether or not someone was working on it. Only a recipient of the rung or
the ticket's current assignee can acknowledge.

**Exactly-once rungs, at-least-once delivery.** A rung is a row with
`UNIQUE (ticket_id, clock, level)`, written with its delivery rows in one
`BEGIN IMMEDIATE` transaction. Deliveries are claimed with a lease, retried with
exponential backoff (30s, 60s, 120s, 240s), and moved to a dead-letter table
after the fifth failure or on any permanent error. Each notification carries an
idempotency key. Why this design, and the one window where a resend is still
possible, is [ADR-002](docs/adr-002-escalating-exactly-once.md).

**Bad input is handled explicitly, never silently.** Every case below is
recorded in the `exceptions` table and has a test:

| Input | What the engine does | Recorded as |
|---|---|---|
| `created` with no priority | Tracks it as P2 (configurable): an untriaged ticket is watched closely, not left on the slowest clock | `missing_priority` |
| Unknown priority, tier or team | Falls back to the configured default | `unknown_priority` / `unknown_tier` / `unknown_team` |
| Event for a ticket never seen | Rejected, HTTP 404 | `unknown_ticket` |
| Same `event_id` delivered twice | Ignored, HTTP 200 with `"outcome": "duplicate"` | (counted) |
| Event stamped earlier than the ticket's latest event | Ticket history is replayed in event-time order; if that history is invalid, the event is applied at the latest event's time so the clock never runs backwards | `out_of_order` |
| Event stamped more than 120s in the future (source clock skew) | Applied at engine time | `future_timestamp` |
| Transition the state machine does not allow | Rejected, HTTP 409 | `invalid_transition` |
| Ticket ingested already past 75% (a lagging sync) | Ingested; the ladder catches up on the next tick with the true crossing times | `arrived_late` |
| Timestamp without a UTC offset | Rejected, HTTP 422 | (not stored) |

## Architecture

```mermaid
flowchart LR
    HD["Helpdesk webhooks<br/>(or the simulator)"] -->|POST /events| API["api.py<br/>FastAPI"]
    API --> ING["Engine.ingest<br/>dedupe, clamp, re-sequence"]
    ING --> RULES["rules.py + business_time.py<br/>state machine, clocks, ladder<br/>(pure, no I/O)"]
    POL[["policy.yaml"]] --> RULES
    ING --> DB[("SQLite (WAL)<br/>tickets, events, escalations,<br/>deliveries, dead_letters, exceptions")]
    subgraph Worker["Worker.tick() on an injectable clock"]
        EV["evaluate<br/>record due rungs<br/>UNIQUE(ticket, clock, level)"]
        DS["dispatch<br/>claim with lease, send,<br/>backoff, dead-letter"]
    end
    EV --> RULES
    EV --> DB
    DS --> DB
    DS --> CHAT["chat adapter<br/>Slack-style webhook or mock"]
    DS --> MAIL["email adapter<br/>mock"]
    API -->|"GET /tickets/at-risk, /metrics<br/>POST /escalations/{id}/acknowledge"| DB
```

The worker does not poll every ticket. After each evaluation it stores the exact
instant the next rung will be reached (`next_check_at`), so a tick only touches
tickets that are due, and the simulator can jump the fake clock straight to the
next interesting moment.

## Run it

Needs Python 3.11 or newer. No accounts, keys or paid services.

```bash
git clone https://github.com/gharvey135/sla-escalation-engine.git sla-escalation-engine
cd sla-escalation-engine
python3 --version                  # must print 3.11 or newer (see note below)
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -e ".[dev]"
```

On macOS, `/usr/bin/python3` is Python 3.9 with an old pip that cannot install
this project. Use a newer interpreter by name (for example `python3.13 -m venv
.venv` after installing it from python.org or Homebrew).

**The simulation** (about a second; prints the tables in [Results](#results-a-simulated-month)):

```bash
python -m sla_engine.simulate --seed 7
python -m sla_engine.simulate --seed 7 --p-act 0    # same workload, nobody acts on warnings
python -m sla_engine.simulate --seed 7 --db sim.db  # keep the database to inspect with sqlite3
```

**The HTTP API**, with a background worker ticking every 15 seconds on the real
clock. Notifications are logged, not sent, unless you pass
`--chat-webhook-url`:

```bash
python -m sla_engine.api --db sla.db --port 8000
```

In another terminal, open a P1 enterprise ticket that was created 12 minutes
ago (80% of its 15-minute first-response target):

```bash
curl -s -X POST localhost:8000/events -H 'content-type: application/json' -d '{
  "event_id": "evt-1", "ticket_id": "T-100", "type": "created",
  "at": "'"$(python3 -c 'import datetime as d; print((d.datetime.now(d.timezone.utc) - d.timedelta(minutes=12)).isoformat())')"'",
  "priority": "P1", "tier": "enterprise", "team": "platform", "assignee": "agent-01"}'

curl -s localhost:8000/tickets/at-risk          # T-100, first_response, fraction about 0.8, breach_at
curl -s -X POST localhost:8000/worker/tick      # or wait for the background worker
curl -s 'localhost:8000/escalations?ticket_id=T-100'
curl -s -X POST localhost:8000/escalations/1/acknowledge \
     -H 'content-type: application/json' -d '{"by": "agent-01"}'
curl -s localhost:8000/metrics
```

The first response lists `"exceptions": ["arrived_late"]`: the ticket was
already past 75% when the engine first heard of it, which is exactly what a
lagging helpdesk sync looks like. The server log shows the warning going to
`agent-01` on the chat channel.
Interactive API docs are at `http://localhost:8000/docs`.

| Endpoint | Purpose |
|---|---|
| `POST /events` | Ingest one ticket event (`created`, `agent_replied`, `awaiting_customer`, `customer_replied`, `resolved`, `reopened`, `closed`, `priority_changed`, `reassigned`) |
| `GET /tickets/at-risk?threshold=0.75` | Open tickets at or past the threshold on either clock, most urgent first, with `breach_at` |
| `GET /tickets/{id}` | Both clocks: target, elapsed, fraction, running/paused/met, breach time |
| `GET /escalations?ticket_id=` | Recorded rungs, including suppressed ones and who acknowledged |
| `POST /escalations/{id}/acknowledge` | Acknowledge a rung (`{"by": "<assignee or recipient>"}`) |
| `GET /metrics` | The same metrics the simulation reports, computed from the live database |
| `POST /worker/tick` | Run one worker tick now (demos and debugging) |

## Test it

```bash
ruff check . && ruff format --check .
pytest
```

116 tests, all passing, in about 1.5 seconds. Nothing sleeps: every test that
involves time moves a `FakeClock`.

| File | Tests | What it pins down |
|---|---:|---|
| `test_business_time.py` | 13 | Weekends, holidays, DST in America/Chicago both directions (including a window that spans the 02:00 jump), 24x7 across DST, add/count inverse over 300 random cases |
| `test_state_machine.py` | 26 | Full lifecycle with reopen; every invalid transition; `closed` is terminal |
| `test_rules.py` | 14 | Pause/resume, reopen keeps elapsed, the priority-change rule (late upgrade, early upgrade, downgrade, calendar switch), ladder thresholds at exactly 75/90/100%, recipients by tier |
| `test_engine.py` | 19 | The ladder end to end, acknowledgement suppressing the lead page, pending-customer holding the ladder, each input exception in the table above, DST inside a live ticket |
| `test_delivery.py` | 13 | Backoff timing, dead letter after 5 attempts, permanent failure, a worker crashing before and after the send, webhook status-code mapping |
| `test_concurrency.py` | 2 | 8 threads and 4 separate processes ticking the same SQLite file at once: every rung recorded once, every key delivered once |
| `test_api.py` | 11 | Status codes and response shapes for every endpoint |
| `test_policy.py` | 9 | The bundled policy loads; seven kinds of bad policy fail at load |
| `test_simulation.py` | 9 | A seeded 10-day run: no duplicate sends, every breach preceded by a warning unless the ticket arrived late, rungs ordered, every delivery sent or dead-lettered, determinism per seed, warnings beat the no-action baseline |

To check the concurrency tests are not passing by luck, I removed the unique key
on `escalations` and made workers forget what was already recorded: both
concurrency tests failed. With the key restored and workers still forgetful,
they pass. The key carries the guarantee.

## Results: a simulated month

These numbers come from synthetic data (see the model below), not a real
support org. Output of `python -m sla_engine.simulate --seed 7`, pasted as
printed:

SLA escalation simulation: seed 7, 2026-11-01 to 2026-11-30 (America/Chicago), 2 workers, P(assignee acts on a warning) 0.70, fake clock

Tickets: 631 | events applied: 3077 | duplicate deliveries ignored: 34 | events rejected: 3 (unknown ticket 3, invalid transition 0)

| Priority | Tickets | First response met | Resolution met |
|---|---:|---:|---:|
| P1 | 32 | 90.6% (29/32) | 96.9% (31/32) |
| P2 | 98 | 96.9% (95/98) | 96.9% (95/98) |
| P3 | 304 | 96.4% (293/304) | 98.4% (299/304) |
| P4 | 197 | 98.0% (193/197) | 98.5% (194/197) |

| Tier | Tickets | First response met | Resolution met |
|---|---:|---:|---:|
| business | 228 | 98.7% (225/228) | 98.7% (225/228) |
| enterprise | 113 | 98.2% (111/113) | 97.3% (110/113) |
| standard | 290 | 94.5% (274/290) | 97.9% (284/290) |

| Metric | Value |
|---|---:|
| Median cycle time, created to resolved | 109.6 h |
| p90 cycle time | 238.2 h |
| Straight-through rate (resolved, no escalation, no exception) | 88.3% (557/631) |
| Exception rate (tickets with at least one exception) | 4.1% (26/631) |
| Notifications sent: warn / escalate / breach | 244 / 49 / 38 |
| 90% escalations suppressed by acknowledgement | 3 |
| Duplicate sends seen by receivers | 0 |
| Dead letters (permanent failure or retries exhausted) | 1 |
| Warnings acted on by simulated assignees | 177 |
| Warnings that prevented a breach (counterfactual) | 84 |

Exceptions by kind: arrived_late 1, future_timestamp 11, missing_priority 6, out_of_order 1, unknown_ticket 3, unknown_tier 8

<details>
<summary>The same seed with nobody acting on warnings (<code>--p-act 0</code>), pasted as printed</summary>

SLA escalation simulation: seed 7, 2026-11-01 to 2026-11-30 (America/Chicago), 2 workers, P(assignee acts on a warning) 0.00, fake clock

Tickets: 631 | events applied: 3077 | duplicate deliveries ignored: 34 | events rejected: 3 (unknown ticket 3, invalid transition 0)

| Priority | Tickets | First response met | Resolution met |
|---|---:|---:|---:|
| P1 | 32 | 81.2% (26/32) | 93.8% (30/32) |
| P2 | 98 | 89.8% (88/98) | 91.8% (90/98) |
| P3 | 304 | 87.5% (266/304) | 92.4% (281/304) |
| P4 | 197 | 90.9% (179/197) | 92.9% (183/197) |

| Tier | Tickets | First response met | Resolution met |
|---|---:|---:|---:|
| business | 228 | 92.1% (210/228) | 92.5% (211/228) |
| enterprise | 113 | 90.3% (102/113) | 92.9% (105/113) |
| standard | 290 | 85.2% (247/290) | 92.4% (268/290) |

| Metric | Value |
|---|---:|
| Median cycle time, created to resolved | 111.5 h |
| p90 cycle time | 259.0 h |
| Straight-through rate (resolved, no escalation, no exception) | 72.9% (460/631) |
| Exception rate (tickets with at least one exception) | 4.3% (27/631) |
| Notifications sent: warn / escalate / breach | 245 / 163 / 138 |
| 90% escalations suppressed by acknowledgement | 0 |
| Duplicate sends seen by receivers | 0 |
| Dead letters (permanent failure or retries exhausted) | 1 |
| Warnings acted on by simulated assignees | 0 |
| Warnings that prevented a breach (counterfactual) | 0 |

Exceptions by kind: arrived_late 1, future_timestamp 12, missing_priority 6, out_of_order 1, unknown_ticket 3, unknown_tier 8

</details>

**How to read it.** The absolute compliance figures mostly reflect the
response-time distributions I chose, so they say little on their own. The
comparison is the useful part: on the same tickets, missed clocks drop from 119
(72 first response, 47 resolution) with nobody acting on warnings to 33 (21 and
12) when 70% of warned assignees act. The counterfactual count of 84 is computed
per clock: the assignee acted on the warning, the work as originally scheduled
would have landed after the breach time predicted at the moment of the warning,
and the clock was met with no breach. It is close to the 86-clock difference
between the two runs, which is a useful cross-check, but both depend on the
assumed 70%.

The one `out_of_order` event is a real interaction the simulator produced: an
agent's "waiting on you" message reached the engine 85 minutes late, after the
customer had already replied to it. Applied in arrival order, it would have
parked the ticket in `pending_customer` with its clock paused for nearly three
days. The engine replays the ticket's history in event-time order instead, and
the ticket stays `open`; the case is now a test.

**Simulation model.** Chosen to be plausible, not fitted to any real org:

| Aspect | Assumption |
|---|---|
| Month | 2026-11-01 to 2026-11-30, America/Chicago: includes the DST change on Nov 1 and the Thanksgiving holidays |
| Arrivals | Poisson per hour: 2.6/h weekdays 09:00-16:00, 1.8/h 08:00-09:00 and 16:00-18:00, 0.3/h other weekday hours, 0.35/h weekends and holidays |
| Mix | P1/P2/P3/P4 = 4/16/50/30%; enterprise/business/standard = 20/35/45%; two teams of six agents |
| First response | Lognormal in the ticket's calendar time, median 45% of the target, sigma 0.6 |
| Customer round-trips | None 55%, one 35%, two 10%; customer replies take lognormal wall-clock time, median 5 h |
| Resolution work | Lognormal, median 45% of the resolution target, sigma 0.55, excluding time waiting on the customer |
| Churn | 5% reopened, 8% reassigned, 3% change priority before first response |
| Dirty data | 1% missing priority, 1% unknown tier, 1.5% of events delivered 2-90 minutes late, 0.5% stamped 10 minutes in the future, 1% delivered twice, 0.5% of tickets synced 6 hours late, one event per 200 tickets for a ticket that does not exist |
| Notifier failures | Each send: 4% transient failure, 0.2% permanent |
| Reaction to a warning | 70% of warned assignees acknowledge it and finish the pending step within 8% of the target (calendar time), if that is sooner than planned |

Definitions: a clock is *met* if it stopped with no breach rung, *missed* if a
breach rung was recorded. *Cycle time* is wall-clock hours from creation to the
final resolution (including nights, weekends and time waiting on the customer,
which is why the median is several days). *Straight-through* means resolved
with no 90% or 100% rung and no data exception; a 75% warning alone does not
disqualify a ticket. *p90* uses the nearest-rank method.

## Limits

- **Synthetic data only.** No real ticket has been through this engine. The
  distributions above are assumptions; a real deployment would start by replaying
  a month of the customer's own helpdesk export and comparing the engine's breach
  list with the one the helpdesk reported.
- **SQLite, single node.** `BEGIN IMMEDIATE` serialises all writers. That is
  fine for hundreds of tickets a day and is what makes the concurrency guarantee
  simple; several nodes need Postgres (`SKIP LOCKED` claims), as ADR-002 describes.
  An in-memory database is not supported because each thread opens its own
  connection.
- **Mock notifiers.** Email is a mock that records messages; there is no SMTP
  adapter. The Slack-style webhook adapter is tested against an HTTP mock
  transport only, never against a real Slack workspace.
- **At-least-once delivery.** A worker that crashes after sending and before
  recording the send causes one resend after its lease expires (5 minutes). The
  resend carries the same idempotency key; the receiver has to honour it.
- **No authentication on the API.** It must sit behind the customer's gateway.
  Acknowledgement trusts the `by` field.
- **Late data has limits.** Events that arrive before their ticket's `created`
  event are rejected, not buffered. A rung recorded before a late event arrives
  is not retracted, so a breach can be recorded for a ticket whose fix was
  delayed in transit. Downgrades never retract pages already sent.
- **Policy changes are not retroactive.** Targets are read at ticket creation
  and on priority change; editing `policy.yaml` needs a restart and does not
  recompute open tickets.
- **Calendars are simple.** One calendar per priority, not per customer or per
  team; working windows cannot span midnight.
- **Metrics are a full scan.** `GET /metrics` recomputes from every row. Fine for
  months of data, not for years.

## Project layout

```
src/sla_engine/
  business_time.py   calendars, holidays, DST-correct business-seconds math (pure)
  rules.py           state machine, SLA clocks, priority-change rule, ladder (pure)
  policy.py          YAML policy loading and validation
  engine.py          ingest, evaluate, dispatch, acknowledge, queries (all I/O)
  db.py              SQLite schema and per-thread connections
  notifiers.py       adapter interface, Slack-style webhook, mocks
  worker.py          tick loop
  metrics.py         compliance, cycle time, straight-through, exceptions
  simulate.py        seeded month generator, replay driver, CLI
  api.py             FastAPI app and server entry point
  defaults/policy.yaml
docs/                decision records
tests/               116 tests
```

## Credit

Project idea #79 from [vivianaranha/Forward-Deployed-Engineer](https://github.com/vivianaranha/Forward-Deployed-Engineer); design and code are original.

## License

MIT. See [LICENSE](LICENSE).
