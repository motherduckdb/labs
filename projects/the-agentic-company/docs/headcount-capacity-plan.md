# Headcount Capacity: making hiring matter

## Context

Today headcount has a mechanical effect in exactly two departments: Warehouse (crew per shift → throughput, `engine/warehouse.py:36-41`) and CX (tickets/agent/day → resolution time → CSAT → repeat propensity, `engine/support.py:48-49`). Everywhere else a hire is pure payroll: sales, marketing, product, supply chain, and finance headcount drives no capacity, no quality, no decision anywhere in the engine — while the CEO and Finance personas explicitly promise otherwise ("a req you open today is capacity next quarter", "approve headcount that pays for itself in throughput"). The mechanically optimal play is to never hire outside warehouse/CX, no persona knows it, and the published HR data can't support any causal story an auditor might chase.

Design directives (user, 2026-07-29):

- **Supply chain** — capacity tied to # of POs × active SKUs; calibrate from run data.
- **Finance** — capacity = f(open AP + AR items, heads); only X items processed per day. Over capacity, **AP ages first, then AR. Payroll is always paid on time.** Suppliers paid late get mad and eventually **refuse new orders**.
- **Sales** — workload = active SKUs × active retail accounts; **more salespeople increase how often a new account is added** (couples to `docs/account-acquisition-plan.md`).
- **Marketing** — capacity = managed spend; **~$50k/month per head**.
- **Product** — workload = active SKUs + development time; **more people → more new SKUs, more often**.
- **CEO / G&A** — no capacity effect. Warehouse and CX stay as they are.

## Reference-run calibration (data/company.duckdb, 2025-03 → 2026-10)

| Department | Heads | Observed workload | Implied baseline |
|---|---|---|---|
| Finance | 2 | Open AP items 50–215 (median ~110, peak Mar-2026); open wholesale AR 44–80; AP bills due ~5–10/workday; AR invoices ~1.5/day. DTC card receipts (~119/day) are automatic, not clerk work — excluded. | ~5 settlement items/head/day keeps 2 heads adequate normally and **binding at the Mar-2026 AP peak** — which is the point |
| Supply chain | 4 | 15 active SKUs; open POs 4–20 (median ~12); containers in flight 0–2 | workload index calibrated so 4 heads ≈ 75–80% utilized at the 20-PO peak |
| Sales | 4 | 15 SKUs × 2–3 accounts ≈ 30–45 placement cells | ~10 cells/head baseline; spare capacity is what earns acquisition pipeline |
| Marketing | 4 | paid spend flat ~$43–44k/mo | at $50k/head/mo capacity, 4 heads support $200k/mo — currently 22% utilized (genesis overstaffed or growth headroom; see open questions) |
| Product | 3 | 15 active SKUs, all pre-genesis; zero in-run launches in this reference run | portfolio load ~6 SKUs/head + dev pipeline slots |

## Shared mechanic

One pattern for all five departments, so the engine, briefings, and auditor all see the same shape:

1. A **workload index** per department, computed daily from live state (formulas below).
2. A **capacity** = `current_headcount × per_head_rate` from a new `BackofficeParams` block in `engine/params.py` (dotted-path addressable so the DM and genesis profile can shift rates; overlay pattern like `WarehouseParams`).
3. A **utilization** = workload/capacity written daily to a new published table `hr.department_load_daily (sim_date, department_id, headcount, workload, capacity, utilization_pct, binding)` — this is what makes understaffing *discoverable in the data*.
4. **Consequences only when binding** (utilization > 1.0), each department-specific and flowing through existing ERP machinery with reason codes — never silent multipliers.
5. **Visibility**: each department's briefing shows its own utilization line + what got deferred; the CEO briefing shows all eight, next to open reqs — so headcount asks and rulings finally have grounding.

Hires already take ~5 weeks and attrition already erodes headcount daily — no change; those mechanics finally get consequences.

## Per-department models

### Finance — the settlement queue
- Workload = due-and-unpaid AP bills + collectible wholesale AR invoices (due, unpaid, being chased). DTC receipts stay automatic.
- Capacity: `heads × finance_items_per_head_day` (start: **5.0**).
- Daily processing order: **payroll is never queued** (untouched, `engine/hr.py` unchanged) → then due AP bills oldest-first up to capacity → then AR collection attempts with what's left. `_pay_payables`/`pay_due_bills` (`erp/procure_to_pay_daily.py:850`) gains the item budget: bills beyond it are deferred with a new reason (`deferred_capacity`, distinct from the existing cash deferral); `_collect_receivables` (`engine/finance.py:95`) only rolls the payment dice for invoices that got a collection slot.
- Effect: understaffed finance → AP ages (visibly, with reason codes) → supplier standing decays (below) → then AR ages → cash arrives later → the company strangles itself in a fully auditable chain.

### Supplier standing — the "suppliers get mad" state
- New columns on `catalog.suppliers`: `payment_standing` (1.0 → 0.0) and `credit_hold` (bool), plus a small daily updater in the P2P engine: each bill paid > grace days late (start: **10**) decays standing; on-time payments recover it slowly.
- Below a threshold (start: **0.4**): `credit_hold = true` — new PO requests to that supplier are **rejected** at validation (`_catalog_reason`, `erp/procure_to_pay.py:207`, new reason `supplier_credit_hold`) until overdue AP to them is cleared and a cooldown passes. Hold state and the why appear in the Supply Chain briefing's supplier table and as a gate observation.

### Supply chain — the planning desk
- Workload index = `active_skus × sku_load + open_pos × po_load + containers_in_flight × container_load` (start: sku_load **0.5**, po_load **1.0**, container_load **1.5** → reference peak ≈ 15×0.5 + 20 + 2×1.5 = 30.5 vs. 4 heads × 10 = 40 capacity, ~76% — calibration target).
- When binding: PO requests queue — only `spare_capacity` new requests release per day, FIFO (rest stay `pending` with reason `deferred_capacity`); a queued buy lands later, and with 10-week lead times "later" becomes stockouts with an HR-shaped root cause. Existing-PO expedite and reorder-point attempts are ranked behind that FIFO; work beyond the remaining slots persists an audited `deferred_capacity` outcome and must be re-submitted at a later cadence rather than becoming a hidden automatic queue.

### Sales — coverage earns the pipeline
- Workload = active SKUs × active accounts (placement cells) × cell_load (start: **0.1**/cell/head-day → 45 cells ≈ 4.5 of 4 heads' ~4.0... start **0.08** so the reference book fits 4 heads at ~90%).
- Effect, per the directive: **spare sales capacity controls how often a new account can be added**. Couples directly into `docs/account-acquisition-plan.md`: the DM's opportunity pacing and the ERP's post-win cooldown scale with spare capacity — understaffed sales gets no offers (can't work them); each net-new head above coverage shortens the cooldown (floor: **45 days**) and raises the DM's offer appetite. Overloaded sales (utilization > 1) additionally degrades service: commitment updates for the overflow cells stop landing (deferred, visible), and the DM sees "the vendor team missed the call" in line-review truth.

### Marketing — spend under management
- Capacity = `heads × $50,000`/month managed spend (the directive's anchor).
- Spend above capacity still spends the cash but the **excess is executed badly**: overflow dollars get an effectiveness haircut in the sessions model (`engine/dtc.py` spend→sessions: overflow spend × **0.4** efficiency). Wasted spend is discoverable as decaying marginal ROAS in published ad data.

### Product — the development pipeline
- Portfolio maintenance load = active SKUs / **6** per head; the remainder is development capacity.
- New mechanic, per the directive: platform/variant proposals no longer materialize instantly at quote acceptance — they enter **development** with a lead time (start: platform **~8 weeks**, variant **~3 weeks**), and concurrent development slots = spare product heads. More product heads → more concurrent developments and a shorter tail (each spare head beyond the first shaves lead time, floor ~60%). An overloaded product team (portfolio alone exceeds heads) can't develop at all — proposals queue, visibly.

### CEO / G&A — exempt by design; personas updated to say so.

## Genesis, personas, gate

- **Genesis** (`genesis_scale.py`): seed opening headcounts *from* the opening workload (SKUs, accounts, planned spend, expected AP volume) at ~75–85% utilization, so companies start coherent instead of accidentally over/understaffed.
- **Personas** (`personas.py`): every affected persona gets one truthful sentence about what its headcount does and where its utilization line is in the briefing; CEO and Finance keep their existing hiring language, which is finally true.
- **Acceptance gate**: new observation categories `backoffice_overload` (any dept binding, owner = ceo — the req opener) and `supplier_credit_hold` (owner = finance); remediation kinds map to `headcount_request` / exception rulings; `_PROMISES` gains "we will hire/add heads" → `headcount_requests`.

## Implementation order

1. `BackofficeParams` + `hr.department_load_daily` + daily utilization writer (no consequences yet — observe a replayed reference run to validate the calibration table above).
2. Finance queue + AP aging reasons + supplier standing/credit hold.
3. Supply chain PO release queue.
4. Marketing overflow haircut; Sales coverage + acquisition coupling (with the account-acquisition build); Product dev pipeline.
5. Genesis staffing derivation; personas; briefing lines; gate categories; tests per stage (fixture world: 2 finance heads with a fabricated 300-item AP spike must age AP and trip a credit hold; supply chain at 30 open POs must queue releases; etc.).

## Open questions / analysis still to do

- Marketing at 22% utilization in the reference run: right answer is probably genesis derivation (seed ~1–2 marketers for $44k/mo), not a bigger per-head rate — confirm against a second run with higher spend.
- Product dev lead times interact with launch receptions and the S&OP forecast contract ("forecast the launch month") — the DM's launch-reception hook must fire at materialization, not proposal.
- Whether supplier credit hold should also block the *quote* flow for new platforms (a company that stiffs its CMs shouldn't get eager quotes) — lean yes, cheap to add.
- Re-run the calibration on a longer/heavier run before freezing constants; all constants live in `BackofficeParams` so a recalibration is a params change, not a code change.
