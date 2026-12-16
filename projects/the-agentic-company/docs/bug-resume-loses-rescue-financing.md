# Bug: resume/replay is not transactionally safe for negotiated cash

**Status:** fixed in `codex/commit-crisis-and-purchasing-code`; the published Ravenstock dataset remains invalid and must not be repaired in place
**Found:** 2026-07-30, investigating the published Ravenstock share (`agentic_company_sim`, sim range 2025-04-12 → 2027-06-02)
**Severity:** high — the published dataset carries $10.4M of cash with no ledger support, which corrupts every downstream number an auditor would trust (runway, liquidity, equity)

## Summary

The game was transactionally safe for an ordinary crash: `run_tick` already wrapped
each day in `BEGIN` / `COMMIT`, advanced `sim.state` inside the same transaction, and
rolled the entire day back on an exception. The unsafe path was an operator or
backfill moving the state clock behind already-committed history. `run_tick` treated
the older dates as replayable and purged one day at a time while newer lifecycle
children remained. That could delete a purchase order on its creation day while
preserving later receipts and cash journals.

Negotiated cash had a second failure mode: funding required the commitment date to
equal the active day. A surviving rescue document whose funding journal was absent
could therefore never heal on a later tick.

In the Ravenstock run: the company hit distress on 2027-05-21 (cash −$19,365), the
bank-rescue endstate fired and funded a ~$10.41M equity rescue, and today the share
shows the money only in `finance.cash_daily`. The GL journal, the `FAC-RESCUE-*`
row in `finance.debt_facilities`, the `finance.equity_events` row, and the financing
event in `workflow.events` are all gone.

## Verified evidence (all queryable in the published share)

1. **Roll-forward break, exactly once.** `cash_daily.opening_cash` on 2027-05-22 is
   $10,395,431 against a prior-day close of −$19,365 — a break of $10,414,796. Every
   other day in the 2+ year series rolls forward cleanly.
2. **The GL never heard of it.** `sum(debit − credit)` on account 1000 for
   `sim_date < 2027-05-22` is −$19,365 — exactly the prior close. Cumulative GL cash
   at end of data is −$93,357 vs $10,321,439 reported.
3. **No document exists.** `equity_events`: 0 rows in the entire share.
   `debt_facilities`: only the two 2023 genesis facilities. `cash_in_financing` on
   05-22: $0. No financing-workflow event in `workflow.events` around the boundary.
4. **But the entry existed at runtime.** `engine/context.py::read_cash_balance`
   derives `opening_cash` by summing GL account 1000 before the day. For the engine
   to print $10,395,431 on 05-22, ~$10.41M of cash debits dated ≤ 05-21 had to be
   present in `gl_entries` at write time. They were deleted afterward.
5. **The share contains two runs.** `workflow.events.run_id` splits at the boundary:
   `RUN-20250411-4C86B92E017A` ends 2027-05-21 (129,110 events);
   `RUN-20250509-CDA3F8E5FEF9` covers 05-22 → 06-02 (192 events). Inventory state was
   not carried across (199,359 units on 05-21 → 1 unit on 05-22). Only
   `workflow.events` carries `run_id`; every other table silently unions both runs.

## Root cause

Three code-level facts combined into the failure:

1. **Replay was allowed below the committed tail.** `run_tick` inferred replay from
   an existing `cash_daily` row but did not reject a replay date older than the
   latest close. `_purge_day` could therefore delete creation-day parents while
   later receipts, shipments, payments, workflow events, and GL rows remained.
   Exact pre-day snapshots protect mutable in-place state, but append-only parents
   such as `ops.purchase_orders` are intentionally regenerated from their creation
   day and cannot be removed underneath later children.
2. **Funding was date-exact rather than due-and-unposted.**
   `engine/financing.py` selected commitments only when their origination or
   effective date equaled `ctx.sim_date`. GL-reference idempotency already prevented
   double funding, but the date predicate prevented a surviving unfunded commitment
   from healing one day late.
3. **Integrity checks were advisory or too narrow.** Day-close used affected-row
   checks for performance, the sanity suite was non-fatal, cash checks did not test
   cross-day roll-forward or cumulative GL cash, and publish did not run the
   exhaustive document-graph and cash audit.

The broader MotherDuck audit proves this was not confined to the May 2027 rescue:
139 PO-creation events have no surviving PO row (2,696,240 units and $15.12M of
cash postings), and 529 receipts totaling 1,688,653 units reference missing POs.
The first missing PO creation is 2025-04-28. The Ravenstock dataset is therefore a
corruption fixture, not a business-performance truth set.

## Impact

- Reported cash $10.32M vs GL-backed −$93K; runway 92.5 weeks reported vs ~11 weeks
  GL-backed (including a full draw of the covenant-breached revolver).
- Every runway-gated decision made by the agents after 05-22 ran on a number ~8x too
  high.
- The auditor-facing dataset is internally inconsistent in a way that looks like
  fraud rather than a bug — the "recapitalization" has the exact signature of an
  unbooked cash injection.
- Secondary: cross-run discontinuities (inventory 199K → 1 unit) mean trend queries
  spanning 2027-05-21/22 mix two incompatible world-states. Only `workflow.events`
  lets a reader detect this.

## Implemented fixes

1. `run_tick` and `_purge_day` now reject non-tail replay before deleting anything.
   Rewriting history requires restoring a checkpoint from before the boundary or
   starting a fresh run.
2. Every tick preflights the exhaustive P2P, O2C, financing, and cash-history audits.
   It will not build another day on an orphaned document graph.
3. Day close now fatally asserts opening cash against the prior close, daily cash
   movement against GL account 1000, and closing cash against cumulative GL cash.
   Because the assertion runs inside the existing daily transaction, a failure
   rolls back the entire day and its state advance.
4. Publish runs the same exhaustive graph and cash-history audit before attaching or
   mutating a target.
5. Agent-created facility, platform-capex, and windfall commitments dated on or
   before today are posted when their GL reference is still absent. Existing GL
   idempotency prevents double funding.
6. Fast regression tests cover failure after physics, non-tail replay refusal,
   orphaned-procurement preflight, cash-roll-forward rollback, publish refusal, and
   one-day-late rescue funding.

`run_id` on all published facts remains useful future hardening, but it is no longer
required to prevent this corruption class.

## How to reproduce / verify after fixing

```sql
-- roll-forward break finder (should return 0 rows when fixed)
SELECT c.sim_date, c.opening_cash, p.closing_cash AS prior_close
FROM finance.cash_daily c
JOIN finance.cash_daily p ON p.sim_date = c.sim_date - INTERVAL 1 DAY
WHERE abs(c.opening_cash - p.closing_cash) > 0.01;

-- reported vs GL cash (should match when fixed)
SELECT (SELECT closing_cash FROM finance.cash_daily ORDER BY sim_date DESC LIMIT 1) AS reported,
       (SELECT sum(debit) - sum(credit) FROM finance.gl_entries WHERE account_code = '1000') AS gl_backed;
```
