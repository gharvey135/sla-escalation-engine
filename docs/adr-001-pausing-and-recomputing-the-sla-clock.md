# ADR-001: When the SLA clock pauses, and how a priority change moves the deadline

Status: accepted, December 2026. Author: Georgia Harvey.

## Situation

Every ticket carries two clocks: **first response** (creation until an agent
first replies) and **resolution** (creation until resolved). The ladder fires at
75%, 90% and 100% of each target. Whether those numbers mean anything depends on
two rules that support teams argue about more than any other:

1. **What stops the clock.** If the clock keeps running while the ticket waits
   on the customer, a slow customer turns into a breach the team could not have
   prevented, and the escalation goes to a manager who can do nothing about it.
   If the clock pauses too readily, an agent can park a ticket in "waiting on
   customer" to hide it from the ladder.
2. **What a priority change does.** A ticket opened as P4 turns out to be a
   production outage ten business hours later. P2 has a 4-hour first-response
   target. Under one reading the ticket breached six hours ago; under another it
   has a fresh 4 hours. Neither reading is obviously right, and the choice
   decides whether the upgrade produces an instant manager page or a quiet clock.

The targets live in `policy.yaml`, but these two rules are behaviour, not
configuration, so they are recorded here and implemented in
[`rules.py`](../src/sla_engine/rules.py).

## Options for pausing

**A. Never pause.** Simple and impossible to game. But in the simulation's
workload model 45% of tickets wait on the customer at least once, typically for
hours and often overnight, and those hours would dominate the resolution clock.

**B. Pause resolution while `pending_customer`; never pause first response.**
Moving a ticket to `pending_customer` requires a reply to the customer, so it
also satisfies first response; there is nothing left on that clock to pause.

**C. Pause both clocks on any "on hold" status, including internal holds.**
Matches some helpdesk products, but internal holds ("waiting on engineering")
are exactly the delays an SLA is meant to expose.

## Options for a priority change

**1. Restart from the change.** The new target counts from the moment of the
change. Generous and simple, but a ticket can be bounced P3 → P2 → P3 to reset
its clock indefinitely.

**2. Keep elapsed time, apply the new target.** The ticket is judged as if it had
always had the new priority. Honest to the customer, who has been waiting the
whole time. Harsh to the team: a late upgrade can breach on the spot, and the
first page the team lead gets is a breach, not a warning.

**3. Keep the fraction.** A ticket 40% through its P4 target is 40% through its
P2 target. Smooth, but it means an upgrade *extends* elapsed time in business
terms for no reason anyone can explain to a customer.

**4. Keep elapsed time, apply the new target, but guarantee a minimum runway.**
As option 2, except the effective target is never less than
`elapsed + 25% of the new target`.

## Decision

- **Pausing: option B.** `awaiting_customer` stops first response (if still
  running) and pauses resolution; `customer_replied` from `pending_customer`
  resumes it. Resolving stops both. Reopening resumes resolution **with elapsed
  time kept**: a reopen means the first fix did not work, and the customer's wait
  did not reset. Only the transition into `pending_customer` pauses anything, so
  there is no general "on hold" escape hatch.
- **Priority change: option 4.** Elapsed time is kept (as on the old calendar up
  to the change), the new target applies, and the effective target is
  `max(new_target, elapsed + ceil(0.25 × new_target))`. The 25% is
  `reprioritize_min_remaining` in the policy. Clocks already met are not touched.
  If the new priority uses a different calendar (P2 business hours → P1 24x7),
  elapsed seconds carry over as a number and accrue on the new calendar from the
  change onwards.

Why option 4 over option 2: under option 2, a late upgrade fires warn, escalate
and breach in the same tick, so the ladder's warning, the thing that gives
someone a chance to act, never arrives. Under option 4 the same upgrade fires
warn and escalate at once (the ticket really is late), and the breach comes a
quarter-target later if nobody acts. In the worked example from the situation
above, P4 → P2 after 10 business hours gives an effective target of 11 hours:
the lead hears about it immediately and has one business hour before the
manager does (`tests/test_rules.py::test_late_upgrade_keeps_elapsed_but_leaves_a_quarter_of_the_new_target`).

## What we gave up

- **Option B relies on the status being honest.** An agent who sends a
  throwaway question to move a ticket into `pending_customer` pauses the
  resolution clock. The engine records every event, so the pattern is visible
  in the event table, but nothing here detects it.
- **Option 4 is more lenient than option 2.** A ticket that was mis-prioritised
  for days gets a 25% grace window that the customer did not get. Compliance
  numbers are slightly better than a strict reading would give. We accept that
  to keep the warning rung meaningful.
- **Calendar switches are approximate.** Ten business hours on the old calendar
  become ten hours on the new one, even though they were not ten wall-clock hours.
  Converting precisely would need a rule for what a business hour "is worth" on
  a 24x7 calendar, and no answer to that is obviously better.
- **Downgrades never retract escalations.** If a P1 is downgraded after the
  team lead was paged, the page stands. The rung is recorded once and not
  re-evaluated.

## What would make us revisit this

- **Evidence of status gaming.** If `pending_customer` periods that end with an
  agent reply rather than a customer reply become common, add a rule that only a
  customer reply resumes the clock without penalty, or cap paused time.
- **Contractual SLA language.** If a customer contract defines priority changes
  (many say "from the time of reclassification"), the contract wins: switch the
  rule per tier rather than globally.
- **Frequent priority churn.** If tickets change priority several times, option
  4's floor can be applied repeatedly; at that point limit the floor to the
  first upgrade.
