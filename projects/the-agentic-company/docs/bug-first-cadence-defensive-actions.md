# Fix: first-cadence defensive actions and cross-owner preflight deadlocks

**Status:** implemented
**Found:** 2026-07-30
**Severity:** high

## Summary

Two independent faults stopped otherwise recoverable simulation days:

1. On 2026-01-05, one Sales plan created and renegotiated the same
   account/SKU commitment. The monthly writer set a placement target, the
   weekly buyer-negotiation writer immediately replaced it, and the commercial
   close correctly rejected the unexplained last-writer-wins result.
2. On 2026-01-26, Supply preflight treated a depleted Finance recovery-OTB
   envelope as a material Supply contradiction. The repair turn could never
   succeed because Supply did not own the envelope, its allowlist, or the
   decision to accept a stockout.

The first visible supplier qualification was not evidence that the company was
financially distressed. It was ordinary supplier-risk mitigation running from
an unfortunately named unconditional `crisis` batch.

## Evidence

At the 2026-01-04 close, the company had $9.27M cash, $11.77M available
liquidity, and 98.2 weeks of runway. The Ningbo supplier observation was
legitimate resilience work: a weak supplier carried concentrated volume and
single-sourced SKUs.

The failed commitment sequence was:

1. `commercial.apply_sales_commitment()` accepted a 4,000-unit monthly promise
   and set the placement to 920 weekly units.
2. `crisis_actions.apply_commitment_change()` accepted a same-day resize to
   1,000 monthly units and set the same placement to 230 weekly units.
3. `commercial.assert_day_commit_consistent()` found that the live placement
   no longer matched the accepted Sales event.

The January 26 recovery state was:

- standard OTB: $1.2M committed of $1.2M;
- recovery OTB: $170,887.20 committed of $212,728;
- recovery headroom: $41,840.80; and
- SKU-0201 and SKU-0202 minimum buys: $59,658 each.

That is a useful Finance exception, not an invalid empty Supply plan.

## Root causes

### Self-superseding typed plans

`SalesPlan.account_commitments` and
`SalesPlan.commitment_renegotiations` were independently valid. No schema,
preflight, orchestration, or ERP-boundary rule prevented overlapping scopes.
An account-wide action also needed to behave as a wildcard over its SKU-level
actions.

### Renegotiation without evidence

The buyer negotiation did not establish that the promise predated the current
cadence or that current allocable supply was below the promise. A newly created
same-day target was therefore accepted as something that could immediately be
renegotiated.

### Cross-owner fatal diagnostics

Supply preflight iterated every SKU in Finance's standing recovery allowlist.
Once normal purchases depleted that envelope below a minimum buy, it emitted a
material Finance diagnostic inside Supply's repair result. Removing purchases
from the Supply draft did not change the result.

### Healthy genesis had no live-entry contract

Genesis could label a backfill `live` despite service levels inconsistent with
the standard healthy company premise. It also seeded no qualified alternate
coverage, making the first playable day inherit an entirely unhedged material
assortment.

## Implemented behavior

### Sales plan and buyer authorization

- `SalesPlan` rejects overlapping commitment and renegotiation scopes,
  including account-wide wildcards.
- Deterministic Sales preflight repeats the check for legacy or directly
  constructed payloads.
- Buyer orchestration rejects a request before any DM call when it has:
  - a same-day commitment writer;
  - no positive prior commitment; or
  - no current commitment-versus-allocable-supply gap.
- Rejections are visible as reason-coded workflow events.
- The ERP write boundary independently rejects same-day commitment changes.

The commercial invariant remains strict. It was detecting real drift and was
not the cause of the bug.

### Exact lifecycle audit and replay

Accepted commitment changes now record a before/after image for every affected
placement:

- weekly target;
- wholesale price; and
- doors.

Day close verifies accepted documents against their live placements and
verifies that refused or rejected outcomes describe no mutation. Rewind
restores the exact before image. A second accepted writer over the same scope
on the same day is rejected.

### Preflight ownership and recovery OTB

- Supply preflight validates only purchases in the current Supply plan.
- A purchase beyond combined usable headroom remains the routable
  `purchase_unfunded` warning handled by the Finance ruling pass.
- Finance preflight still rejects a newly proposed recovery envelope that
  cannot fund one allowlisted MOQ.
- Role-local preflight now fails configuration if a material diagnostic names
  a different owner.
- The non-blocking `otb_below_moq_with_stockouts` observation uses
  `recovery_funding_rows()` so the dashboard and purchase router share exact
  standard-plus-recovery arithmetic.

The fix does not silently top up the January envelope.

### Defensive versus emergency cadence

The unconditional weekly batch is now named
`run_pending_defensive_negotiations()`. Supplier qualification remains
available to a solvent company. `crisis_cadence` remains the owner of actual
distress state and emergency S&OP.

### Healthy live entry

Generated companies seed qualified alternate terms for the highest-demand
third of the assortment. After a non-empty backfill, Genesis refuses to switch
from `warmup` to `live` when:

- trailing wholesale fill is below 90%;
- trailing DTC fill is below 90%;
- the latest close has material stockouts;
- fewer than one third of the highest-demand third of active SKUs have a
  qualified alternate; or
- a low-reliability supplier carries over 40% of trailing PO volume with
  single-sourced SKUs and no alternate coverage.

This is intentionally fatal. A bad backfill must not become a published
healthy dataset.

## Regression coverage

Fast tests cover:

- exact and wildcard Sales scope conflicts;
- legacy/direct payload preflight;
- same-day ERP rejection without placement drift;
- no DM call for same-day, no-prior, and no-gap requests;
- later evidence-backed renegotiation;
- refused, accepted, account-wide, drift-detection, and exact-rewind cases;
- foreign-owner material preflight configuration;
- depleted recovery headroom with an empty Supply plan;
- routable unfunded purchases;
- canonical Finance stockout observation amounts;
- Finance-owned underfunded recovery policies;
- sub-90% Genesis service rejection;
- alternate coverage; and
- health validation before `phase = 'live'`.

## Non-goals

- Do not disable defensive supplier work for healthy companies.
- Do not relax commercial lifecycle integrity.
- Do not mutate standing Finance policy merely to make Supply pass.
- Do not hide inherited history behind a warm-up grace period.
