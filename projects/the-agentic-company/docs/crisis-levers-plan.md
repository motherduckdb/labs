# Crisis Levers: giving the company a defensive toolkit

## Context

The Rookline bankruptcy (`docs/postmortem-rookline-bankruptcy.md`) showed that
when the DM squeezes supply, the action surface offers exactly one shape of
response: buy more, faster. Every lever a real operator would reach for in a
cash crunch is structurally absent:

- **Headcount only goes up.** `HeadcountRequest.headcount` is `ge=1`
  (`agents/schemas.py:331`); "layoff" appears only in the bankruptcy wind-down
  (`endstates.py`) and passive attrition (`engine/hr.py:100`). Payroll for 56
  heads ran untouched through four months of −$1.6M/month net income.
- **Payables are engine-automated.** `pay_due_bills`
  (`erp/procure_to_pay_daily.py`) pays on schedule; the only way to pay late
  is involuntarily (cash shortage), which auto-decays standing and trips
  credit holds (`erp/supplier_payment_standing.py`). Stretching payables — the
  first move of any real CFO — exists only as a punishment, never a choice.
- **Equity exists only at the grave.** `RescuePackage`
  (`agents/dm_schemas.py:457`) is offered solely inside `negotiate_rescue`
  (`endstates.py:537`) after insolvency, when the DM-bank holds all the cards.
- **Wholesale commitments are write-once.** `AccountCommitment`
  (`agents/schemas.py:443`) sets `committed_units` at S&OP; there is no
  mid-quarter "call the buyer" action. Rookline air-freighted $2.9M trying to
  honor a 62k-unit commitment it should have renegotiated down.
- **Second-sourcing is theoretical.** `PlannedPO.supplier_id`
  (`agents/schemas.py:609`) is free-choice, but without per-SKU terms at an
  alternate (`catalog.sku_supplier_terms` had 2 rows) there is nothing to
  order against. The DM's own event narrative said the company "has liquidity
  to qualify alternate capacity" — no action exists that does that.

Design principle: every lever below is priced. None is free; each trades cash,
time, standing, or relationship damage, so the DM keeps meaningful pressure
and the auditor sees a causal cost trail.

## Levers

### 1. Reduction in force
- New `HeadcountReduction {department_id, headcount ge=1, rationale}` list on
  `CEODecision`, ruled by Finance via `approved_req_ids`-style exact ids —
  hiring in reverse, same authority chain.
- Costs, through existing machinery: severance = **10 weeks** salary per head
  (one-time, `engine/hr.py` payroll path, own GL memo); a morale shock —
  department attrition rate ×**2.0** for **8 weeks** after a RIF touches it;
  capacity falls with headcount via the `hr.department_load_daily` mechanics
  (see `headcount-capacity-plan.md`).
- Mutually exclusive with a `HeadcountRequest` for the same department in the
  same decision (mirror the existing `_capex_authority_is_unambiguous`
  validator pattern, `agents/schemas.py:402`).

### 2. Payables-terms negotiation
- New Finance action `PayablesTermsRequest {supplier_id, extra_days le=60,
  bill_ids | 'all_open'}` → runs through the generic negotiation machinery
  (`agents/negotiation.py`, new `negotiation_type="payables_terms"`); the DM
  plays the supplier with full knowledge of the company's standing and cash.
- DM can grant, grant-with-price (higher unit cost on next PO, larger deposit
  pct, shorter validity), or refuse. A *granted* extension reschedules the
  bills' due dates — no standing decay, no credit hold. Asking too often or
  while already delinquent should get priced accordingly; that's the DM's
  call, not a rule.
- Involuntary late payment stays exactly as is. The lever is the difference
  between calling your supplier and just not paying them.

### 3. Proactive capital raise
- New Finance action `CapitalRaiseRequest {instrument: equity | facility,
  amount, use_of_proceeds}` → `negotiation_type="capital_raise"` with the
  DM-investor/lender. Health-priced by the DM: at 60% margin and growing, a
  raise is cheap dilution; at −EBITDA it converges on `RescuePackage` terms.
- Reuses `CommitFacility` (`engine/financing.py`) for debt outcomes; equity
  needs a small new `finance.equity_events` table + opening-equity adjustment
  (publishable — auditors should see the dilution).
- Guard: at most **1** open raise negotiation at a time; each attempt is
  visible to the DM (a failed ask should color later ones — DM memory already
  covers this via negotiation transcripts).

### 4. Mid-quarter commitment renegotiation
- New Sales action `CommitmentRenegotiation {account_id, sku?, new_committed_units,
  reason}` → `negotiation_type="commitment_change"` with the DM-retail-buyer.
- DM outcomes: accept (with a volume-shortfall chargeback, say **15–25%** of
  the shorted units' wholesale value — cheaper than failing silently),
  accept-with-terms (door loss next line review, price concession), or refuse
  (buyer holds the company to the PO; failing then costs full chargebacks
  plus relationship damage as today).
- This makes the honest move — resize the promise early — mechanically better
  than the Feb-2027 alternative of 4× freight, and gives the auditor a clean
  "saw it coming, took the writedown" trail.

### 5. Second-source qualification
- New Supply Chain action `SecondSourceRequest {sku, supplier_id}` →
  `negotiation_type="supplier_qualification"`; DM (as the candidate supplier)
  quotes unit cost, MOQ, lead time, and a qualification package: sampling fee
  (**$5–15k**) + tooling transfer if the platform requires it (existing
  tooling economics apply — colorways free-ride, platforms pay) +
  qualification lead time (**4–8 weeks**).
- On completion, a real `catalog.sku_supplier_terms` row materializes (reuse
  `erp/supplier_quote_materialization.py`); `PlannedPO.supplier_id` then has
  something to order against.
- This converts the DM's favorite weapon (single-source disruption) into a
  risk good play can hedge — at a price paid *before* the crisis, which is the
  whole point.

### 6. Distress cadence
- When runway (`cash / trailing-28d fixed burn`) < **8 weeks** or
  `min_cash_buffer` (`endstates.py:357`) is breached: the engine convenes an
  off-cycle **emergency S&OP** (reuse the monthly hook) where the CEO and
  Finance act jointly with the full lever set above, and every department
  briefing carries a distress banner with runway and the fixed-cost breakdown.
- Exit when runway > **13 weeks** for 2 consecutive weeks. Entering and
  leaving distress are `workflow.events` rows (auditor-visible inflection
  points).
- Rookline's decision tempo was identical in triumph and free-fall; the only
  crisis mechanism was the terminal rescue gate. Real boards meet more often
  when the house is on fire.

## Personas, gate, DM

- **Personas** (`agents/personas.py`): Finance gains one sentence on the
  defensive toolkit and when to use each lever cheap-vs-dear; Sales gains
  "resizing a commitment early beats failing it late"; Supply Chain gains
  "single-sourced SKUs are a standing risk you can pay to retire."
- **Acceptance gate**: new observation categories `payroll_burn_vs_runway`
  (owner ceo), `single_sourced_sku` (owner supply_chain),
  `commitment_vs_supply_gap` (owner sales); remediation kinds map to the new
  actions. `_PROMISES` gains "we will renegotiate/resize" →
  `CommitmentRenegotiation`, "we will reduce headcount" →
  `HeadcountReduction`.
- **DM**: no new powers needed — it already plays every counterparty. Each new
  negotiation type needs a persona paragraph in `agents/dm.py` prompts and a
  schema in `dm_schemas.py` for the counter-offer, following `SupplierQuote`.

## Implementation order

1. Distress cadence + runway plumbing (pure engine + briefing; no new
   negotiations; immediately improves every future run's legibility).
2. RIF (schema + hr engine costs; no DM involvement).
3. Commitment renegotiation (highest gameplay value per line of code; the
   negotiation machinery is generic already).
4. Payables terms; second-source qualification.
5. Proactive raise (needs the equity table + genesis/endstate interaction —
   IPO/PE valuation must account for dilution).
6. Gate categories + persona lines + fixture-world tests per lever (e.g. RIF
   in the fixture must cut capacity and post severance; a refused
   renegotiation must still chargeback on the miss).

## Open questions

- RIF severance and morale constants are guesses — calibrate so that a RIF
  pays back in ~2 quarters, slower than a real crisis wants but fast enough to
  matter; revisit after one run uses it.
- Should second-source qualification be blocked while the *candidate* supplier
  is under an active DM disruption? Lean no — qualifying into a disrupted
  supplier is a legitimate bad decision the agents should be free to make.
- Does the distress cadence let the DM act off-cycle too (e.g. a lender
  calling the loan)? Lean yes, but as a follow-up once the company-side
  cadence works.
- Equity + the 7-year terminal scoring: dilution must flow into the IPO/PE
  payout math in `endstates.py` or a healthy raise is free money.
