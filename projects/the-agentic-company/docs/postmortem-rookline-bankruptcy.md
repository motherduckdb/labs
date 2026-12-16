# Post-mortem: the Rookline bankruptcy (reference run, 2025-04 → 2027-05)

Evidence record for the design plans in `crisis-levers-plan.md`,
`purchasing-guardrails-plan.md`, and `briefing-observability-plan.md`. All
figures queried from `data/company.duckdb` (run `RUN-20250411-4C86B92E017A`,
770 sim days) and its MotherDuck publish; DM ground truth from
`ground_truth.dm_events` (never published).

## Timeline

**The company was healthy.** March 2026: $6.03M cash, no revolver drawn. The
2027-Q1 board minute (2027-01-01) records trailing-28d revenue $4.42M, EBITDA
+$1.12M, 60.0% gross margin, $4.60M cash, zero dead stock.

**The DM ran three rolling supplier disruptions** (`ground_truth.dm_events`):

| start | supplier | duration | capacity | lead time |
|---|---|---|---|---|
| 2026-10-12 | SUP-003 Delta Mekong | 56d | ×0.62 | +28d |
| 2026-12-14 | SUP-002 An Phu | 49d | ×0.82 | +12d |
| 2027-02-01 | SUP-002 An Phu | 42d | ×0.78 | +14d |

SUP-001 (Seojin, ~50% of lifetime PO volume) was never disrupted. The DM's
first-event narrative explicitly noted "the company has liquidity to qualify
alternate capacity." Each event carried an `observable_trace` (sourcing
bulletins, pushed ETAs) that no briefing surfaced. The December event was
timed against a 62,000-unit January wholesale commitment.

**The agents' response was a purchasing binge, then austerity:**

- Feb 2027: **$19.66M of goods + $2.92M freight ordered in one month** (~5×
  monthly revenue; company had ~$3M cash). 17 air POs ($8.97M goods, $2.32M
  air freight at ~4× ocean). $4.2M of that air spend went to the *disrupted*
  suppliers SUP-002/SUP-003. Finance approved the exception POs one at a time;
  nothing summed them.
- Deposits drained cash immediately; goods landed April–May after the demand
  window. Q2 board minute: gross margin 60% → **20.6%**, EBITDA −$2.02M,
  **$1.30M of $1.81M inventory dead**. 430 `goods_receipt_blocked` demurrage
  events in May alone.
- Finance then clamped open-to-buy to **$90–110k/month** — below a single MOQ.
  March supply-chain memos, weekly: "every MOQ-compliant buy exceeds the
  remaining open-to-buy." Recovery became impossible while fixed costs ran.

**Cost structure never adjusted:**

- Warehouse ran ~3 shifts at **19% / 14% outbound utilization** (Mar/Apr) for
  $469k/$492k per month — vs. 76% utilization in February when three shifts
  were justified. Its memos cite a wholesale "backlog" that was stock-blocked,
  not labor-blocked.
- Headcount 52 → 56 during the collapse; payroll untouched (no RIF action
  exists — `agents/schemas.py:331`, `headcount ge=1`).
- CEO approved a new product launch + $61.5k tooling on 2027-03-01, ~6 weeks
  of runway.
- Sales protected and re-forecast *up* the wholesale book instead of resizing
  commitments to actual supply.

**Financing was late and undersized:** loan asks 2027-02-08 ($1M → bank gave
$500k), 02-22 ($500k), 03-01 ($500k), 04-19 ($2M → $1M). By 2027-05-21:
cash **−$19,365**, $2M revolver fully drawn — `endstates.is_insolvent`
territory; the terminal `RescuePackage` negotiation is the only remaining
lever.

## Findings

1. **The fatal move was invisible-by-aggregation.** Every February PO was
   individually approvable; the $22.6M monthly total appeared nowhere.
2. **Expedites were evaluated without arrival-vs-demand context.** 4× freight
   paid for goods that arrived after the window and died as dead stock.
3. **The defensive toolkit doesn't exist.** No RIF, no payables-terms
   negotiation, no proactive equity, no mid-quarter commitment renegotiation,
   no second-source qualification. Finance's only levers were budget clamps
   and distressed debt.
4. **Several agents reasoned correctly from bad inputs.** Warehouse had no
   executable-vs-stock-blocked backlog split; Marketing memos say the stockout
   "identifiers are not provided"; nobody saw supplier concentration or the
   DM's observable traces in a briefing.
5. **The DM played fair.** Disruptions were survivable (primary supplier
   untouched, escape route stated in its own narrative). This was agent error
   amplified by missing levers and missing observability — which is the
   correct thing to fix; do not nerf the DM.
