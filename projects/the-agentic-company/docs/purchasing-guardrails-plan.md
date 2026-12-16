# Purchasing Guardrails: making the fatal move impossible to make quietly

## Context

Rookline's proximate cause of death was a single month of purchasing
(`docs/postmortem-rookline-bankruptcy.md`): **$19.66M of goods + $2.92M
freight ordered in February 2027** against ~$3M cash and ~$4M monthly revenue.
Three control failures let it happen:

1. **No aggregation.** Finance ruled on exception POs one at a time
   (`FinancePlan.approved_po_ids`, `agents/schemas.py:887`). Each PO was
   individually defensible; the $22.6M monthly total appeared in no briefing,
   no validator, no ERP check. `otb.py:126 committed_this_month` computes
   exactly the needed number — it is only used to size the *remaining* budget,
   never to challenge the *cumulative* commitment.
2. **No arrival-vs-demand test.** 17 air POs paid ~4× freight for goods that
   landed April–May, after the demand window, and became $1.30M of dead
   stock. Neither `SupplyPlan.expedite_purchase_order_ids`
   (`agents/schemas.py:680`) nor the Finance exception ruling ever saw
   "arrives after the window it was bought for."
3. **The whipsaw.** After the binge, Finance clamped `inventory_otb`
   (`agents/schemas.py:886`) to $90–110k/month — below one MOQ — and March's
   supply-chain memos repeat weekly that every compliant recovery buy exceeds
   remaining OTB. Austerity on new bets also strangled the fix.

These are guardrails, not rails: each one converts a silent aggregate into an
explicit, memo-carrying decision. Agents can still do the wrong thing — they
just can't do it by accident, and the auditor sees who chose it.

## Guardrail 1: cumulative-exposure gate on exception approvals

- New ERP check at exception-PO ruling time (where `route()` classifies,
  `otb.py:225`): if approving this PO takes
  `committed_this_month + deposits due within 30d` above
  **min(2.0 × trailing-28d net revenue, projected cash − min_cash_buffer)**,
  the approval is rejected with reason `aggregate_exposure` — unless the
  FinancePlan carries a matching `ExposureOverride {po_ids, acknowledged_total,
  rationale min_length=200}`.
- `acknowledged_total` must be within **5%** of the ERP-computed exposure, so
  the override proves Finance saw the real number (same exact-id philosophy as
  `approved_req_ids`).
- Projected cash: reuse the deposit/balance schedule already on
  `ops.purchase_orders` (deposit_amount, balance_amount, expected dates) plus
  `finance.cash_daily` — a coarse 60-day forward walk is enough; precision is
  not the point, visibility is.
- The Finance briefing exception table gains three columns: month-to-date
  committed, this-PO-would-make-it, ceiling. February 2027 would have read:
  "committed $14.1M, this PO makes $15.3M, ceiling $8.8M" — seventeen times.

## Guardrail 2: arrival-window line on every expedite and exception buy

- For each PO in an expedite request or exception ruling, the briefing row
  gains: projected arrival date (freight transit from
  `otb.py:194 freight_transit_days`), the SKU's forecast weekly demand at
  arrival (existing S&OP forecast rows in `comms.forecasts`), weeks-of-supply
  the order represents at that demand, and the air-vs-ocean freight delta in
  dollars.
- One derived flag: `arrives_after_window` when projected arrival lands where
  forecast weekly demand < **50%** of its trailing peak. Approving a flagged
  PO requires the same `ExposureOverride` rationale treatment as guardrail 1
  (shared machinery, different reason code: `late_arrival`).
- This is deliberately a *labeling* rule, not a ban — sometimes buying into a
  trough is right (pre-season builds). The February air POs were not that, and
  the flag would have said so on all seventeen.

## Guardrail 3: recovery carve-out in open-to-buy

- `FinancePlan` gains `recovery_otb: {amount, sku_allowlist} | None` — a
  second, explicitly-labeled envelope that only POs for the allowlisted SKUs
  (current material stockouts from the briefing) can draw on. `route()`
  checks the recovery envelope first for allowlisted SKUs, then the standard
  OTB.
- Persona guidance (Finance): when clamping the general OTB below typical MOQ
  levels, either fund a recovery envelope for the named stockouts or record an
  explicit `exception_disposition` accepting the lost sales — silence is no
  longer an available shape. The action-surface gate enforces this pairing
  (below).
- Both envelopes and their consumption publish to a small
  `finance.otb_daily` table (currently OTB lives only in decisions/events),
  so the auditor can see austerity strangling recovery as data, not archaeology.

## Gate, personas, tests

- **Acceptance gate** (`action_surface_*`): new observation categories
  `aggregate_exposure_breach` (owner finance), `late_arrival_expedite`
  (owner supply_chain), `otb_below_moq_with_stockouts` (owner finance — fires
  when general OTB < min MOQ of any material-stockout SKU and no recovery
  envelope exists). Remediations: `ExposureOverride`, denial, `recovery_otb`,
  or an explicit accepted-failure disposition.
- **Personas**: Supply Chain gains "an expedite is a bet that arrival beats
  the window — check the arrival line"; Finance gains the pairing rule above.
- **Fixture tests**: a fabricated 3×-revenue PO month must reject the
  (N+1)th exception without an override and accept it with one; an air
  expedite whose transit lands in a demand trough must carry `late_arrival`;
  OTB $50k + two material stockouts with MOQ $80k and no recovery envelope
  must fire `otb_below_moq_with_stockouts`; replay integrity on all three.

## Implementation order

1. Exposure computation + briefing columns (read-only — ship first, observe a
   replayed run, confirm February 2027 lights up as expected).
2. The `aggregate_exposure` rejection + `ExposureOverride` schema.
3. Arrival-window lines + `late_arrival` flag (shares the override machinery).
4. `recovery_otb` + `finance.otb_daily` + gate category.
5. Persona lines last, once the mechanics they describe are real.

## Open questions

- Ceiling constant: 2.0× trailing-28d revenue is a first guess tuned to make
  February 2027 loudly illegal (~5×) without tripping normal pre-holiday
  builds (~1.2–1.5× in the reference run's Oct 2026). Validate against the
  fixture world and one healthy run before freezing.
- Should the cumulative check count *undeposited* balance obligations (due
  60–120d out) or only near-term cash? Start near-term (30d deposits); the
  balance wave is arguably a second check with its own ceiling.
- `arrives_after_window` uses company forecasts, which carry the engine's
  structural bias (under on winners). Acceptable — the flag is advisory and
  the bias errs toward flagging *more* late arrivals, which is the safe
  direction.
