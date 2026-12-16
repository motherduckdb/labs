# Briefing Observability: agents reasoned correctly from bad inputs

## Context

Several Rookline failures (`docs/postmortem-rookline-bankruptcy.md`) were not
judgment errors but input errors — the briefing showed a number whose correct
interpretation was wrong:

- **Warehouse** justified ~3 shifts for months by pointing at a "44,129-unit
  wholesale backlog" that was mostly *stock-blocked*, not labor-blocked. It
  ran 19% / 14% outbound utilization (Mar/Apr 2027) at $469k/$492k per month.
  The briefing gave it one backlog number with no executable split and no
  cost-of-shift line.
- **Marketing**'s memos say, verbatim, "the affected identifiers are not
  provided" — it wanted to steer spend and promos around stockouts and the
  briefing didn't name the stocked-out SKUs.
- **Supply Chain** never saw supplier concentration or the DM's published
  `observable_trace` breadcrumbs (sourcing bulletins, pushed ETAs — designed
  to be findable) in any structured form. Three rolling disruptions read as
  disconnected schedule slips.
- **Finance/CEO** had no runway number anywhere. Finance wrote "liquidity
  remains above policy minimum" three weeks before drawing the revolver; the
  CEO approved new-product tooling with ~6 weeks of cash left.

Rule for everything below: compute in the engine, show in the briefing, and
publish the same number to a table — the agent, the DM, and the auditor must
see the same world (the `hr.department_load_daily` pattern).

## Changes

### 1. Warehouse: split the backlog, price the shift
- Briefing (`agents/dashboard_warehouse.py`) replaces the single backlog with:
  **executable backlog** (allocated units with on-hand stock) vs.
  **stock-blocked backlog** (allocated, no stock — labor cannot help), from
  `ops.order_allocations` × current inventory.
- Adds a shift economics line: yesterday's outbound and receiving utilization
  (already in `ops.warehouse_shifts` as actual/capacity), and the marginal
  daily cost of each shift from `WarehouseParams` (`engine/params.py:155-165`,
  premium ladder 1.0/1.15/1.30 × heads × hours × rate) — "3rd shift: +$X/day".
- Persona line: "shifts clear executable backlog; they do nothing for
  stock-blocked backlog." March–May 2027 becomes a one-line read: executable
  830, stock-blocked 25,710, outbound 19% — drop to 1 shift.
- Publish: add `backlog_executable_units`, `backlog_stock_blocked_units` to
  `ops.warehouse_shifts`.

### 2. Marketing: name the stockouts
- Briefing (`agents/dashboard_marketing.py`) gains a per-SKU availability
  table: in-stock / stocked-out / weeks-of-supply, from
  `ops.inventory_snapshots` (all columns already exist — this is purely a
  briefing gap).
- Persona line already implied it; now the data exists. Promo deferral
  decisions get SKU-targeted instead of blanket.

### 3. Supply Chain: supplier risk panel
- Briefing (`agents/dashboard_supply_chain.py`) gains a per-supplier table:
  share of trailing-90d PO volume, open PO count and value,
  schedule-slip trend (count and avg days of `supplier_schedule_changed`
  events, trailing 60d, from `workflow.events`), payment standing / credit
  hold (`catalog.suppliers`), and qualified-SKU count
  (`catalog.sku_supplier_terms`).
- A `single_sourced` flag per SKU: no second row in `sku_supplier_terms`.
  In the reference run this panel would have shown SUP-001 at ~50% volume
  share, every SKU single-sourced, and SUP-003 then SUP-002 slipping 4+ weeks
  — the whole DM campaign, visible by November.
- The DM's `observable_trace` strings already flow into the market brief; the
  panel gives them a quantitative spine to land against.
- Publish: new `ops.supplier_risk_daily (sim_date, supplier_id, volume_share,
  open_po_value, slip_events_60d, avg_slip_days, payment_standing,
  credit_hold, qualified_skus)`.

### 4. Everyone: the runway line
- Engine computes daily: `runway_weeks = available_liquidity / trailing-28d
  fixed burn` (payroll + warehouse labor + other_opex + interest — the spend
  that continues when revenue stops), written to `finance.kpi_daily`.
- CEO and Finance briefings show it always, first line of the cash section,
  with the burn decomposition (payroll $X/wk, warehouse $Y/wk, ...) so "cut
  what?" has an answer attached. Other departments see it when < **13
  weeks** (the distress threshold in `crisis-levers-plan.md` — same number,
  same source).
- CEO decision schema: when runway < 13 weeks, a required
  `liquidity_stance: preserve | invest {rationale}` field — approving a
  launch with 6 weeks of runway becomes a conscious, recorded act (the
  2027-03-01 tooling approval would have carried one).
- **Second line, added after a run reported 97–118 weeks of runway through a
  revenue collapse.** A cost-only denominator cannot see collections stop, so
  `runway_weeks` reads the same whether the business is selling to plan or
  selling nothing. Alongside it the engine writes
  `operating_runway_weeks = available_liquidity / (trailing-28d operating cash
  burn / 4)`, where operating cash burn is collections (DTC + wholesale AR) less
  supplier, payroll, marketing, PO-deposit, and capex payments. Financing draws
  and liquidation proceeds are excluded so a rescue or a fire sale cannot buy
  back reported runway; debt service is excluded because revolver principal is a
  wash against available liquidity. A company at or above break-even is not
  burning and the column is NULL rather than a large fictional number.
- `runway_weeks` keeps its cost-only definition on purpose: the distress
  cadence (8-week entry, 13-week warning, `payroll_burn_vs_runway` action) gates
  on it, and changing that denominator would silently move when emergency S&OP
  fires. The operating figure is reported next to it in the CEO and Finance
  briefings; the gates are unchanged.

## Gate and tests

- Gate categories: `idle_shift_capacity` (owner warehouse — fires on ≥3
  consecutive days of 3 shifts with outbound utilization < **30%** and
  stock-blocked > executable backlog), `unhedged_supplier_concentration`
  (owner supply_chain — volume share > **40%** with zero qualified alternates;
  remediation: `SecondSourceRequest` once `crisis-levers-plan.md` lands, or an
  accepted-failure disposition until then).
- Fixture tests: fabricated stock-blocked backlog + 3 shifts must fire
  `idle_shift_capacity`; a briefing render for each dashboard asserting the
  new sections against fixture data; `supplier_risk_daily` replay integrity;
  runway math against a hand-computed fixture month.

## Implementation order

1. Runway line + `kpi_daily` column (smallest, highest leverage, and the
   distress cadence in `crisis-levers-plan.md` depends on it).
2. Warehouse backlog split + shift economics.
3. Marketing availability table (pure briefing change).
4. Supplier risk panel + `supplier_risk_daily`.
5. Gate categories and the CEO `liquidity_stance` field last — they reference
   numbers steps 1–4 create.

## Open questions

- Fixed-burn definition: marketing spend is discretionary — excluded from
  burn (it stops when revenue stops, in theory). If agents in practice never
  cut it, reconsider counting it.
- `idle_shift_capacity` threshold (30%) vs. legitimate receiving-heavy weeks:
  April/May 2027 ran 87–90% *inbound* utilization while outbound idled. The
  gate condition requires stock-blocked > executable specifically so a real
  receiving surge with shippable goods doesn't fire. Verify on the reference
  run's May.
- Whether the supplier panel should surface the DM's `observable_trace` text
  directly (as a "market intelligence" row) or keep traces in the market
  brief only. Lean keep-in-brief: the panel is for facts the company can
  measure; traces are rumor by design.
