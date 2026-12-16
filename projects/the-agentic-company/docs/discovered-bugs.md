# Discovered bugs — code fixes deferred from the prompt-tuning pass

Companion to [prompt-audit-checklist.md](prompt-audit-checklist.md). The
prompt-tuning pass (2026-08-07) was scoped to model-facing text only: persona
strings, briefing templates, instruction strings, schema field descriptions.
Everything below requires touching SQL, validation constraints, engine logic,
or preflight logic, and was deferred out of that pass.

Entries cite the checklist id where one exists. Items marked **NEW** were
discovered during tuning and are not in the checklist. One caveat on
completeness: the dashboard-labels agent never delivered its report, so its
stream's discovered items are reconstructed from its instructions (§4) rather
than from what it actually found.

## 1. New bugs found during tuning (not in the checklist)

- **NEW — `asset_sale` rescue option is accepted but never executed.**
  `RescuePackage.facility_type` offers it and the DM ruling instruction
  describes it ("forces a disposal"), but `_apply_rescue`
  (`endstates.py:552-560`) has no branch for it — an approved asset sale is
  silently booked as a `bridge_loan`. The company-side ask no longer offers it
  (comment at `endstates.py:523-526`), but the DM can still return it
  unprompted. Either the applier honors the disposal or the enum member goes.
- **NEW — channel relabel double-counts demand.** Forecast de-duplication
  partitions on the raw channel string (`projection_inputs.py:388-397`), so
  `"wholesale_us"` filed this week does not supersede `"wholesale"` filed last
  week — both apportion into the grid. Closed for good by the C-FIELD-02 enum
  (below). Also corrects the checklist: a mislabelled channel does NOT
  contribute zero demand — it falls back to the company-wide mix (`:415-417`)
  priced at list. Omission and mislabel are two different bugs.
- **NEW — "omissions buy" is per-plan, not per-SKU.**
  `supply_completeness.ReplenishmentReview.complete` (`:36-42`) requires every
  candidate answered AND supported; one missing line re-enables the mechanical
  buying policy for ALL candidates (`params.py:849-855`), including ones the
  agent explicitly and correctly deferred. Should be per-SKU.
- **NEW — commitment-resize baseline derived two different ways.** The
  negotiation brief sums `weekly_sellthrough_target` from `wholesale.placements`
  (`crisis_negotiations.py:472-478`); the ERP sums `_Placement.weekly_units`
  with a `doors × weekly_sellthrough_per_door` fallback on NULL targets
  (`commitment_changes.py:349-363`). A placement with a NULL target contributes
  0 to the brief and a positive number to the `new <= previous` gate, so an ask
  the agent believes is a cut can be rejected as an increase. The brief should
  call the same helper.
- **NEW — chargeback base mismatch.** The resize brief prices shorted volume at
  `avg(wholesale_price)`; the ERP chargeback uses a volume-weighted
  `effective_wholesale_price` with a `base_wholesale_price` fallback
  (`commitment_changes.py:228-234`). Brief text is hedged with "about", but the
  brief should quote the number the chargeback is computed on.
- **NEW — crisis banners now render twice per briefing.** After the C-BIAS-04
  fix, distress/runway/wind-down render in the direction block AND still ride
  the nudge channel into "Planning notes" (`cadence_nudges.py:31-37`,
  `agents/__init__.py:93,104,125`). Remove them from the nudge path.
- **NEW — `distress_banner()` cost.** Recomputes `fixed_cost_breakdown()` once
  per briefing (8x per tick after the direction-block change). Wants a cached
  read or a cheap `in_distress` flag.
- **NEW — `memo_summary` is unbounded at the schema.**
  `decision_contract.py:439` has no `max_length`; the renderer's 600-char clip
  is the only bound and it is silent. A schema bound makes fitting the memo the
  CEO's job instead of the renderer's.
- **NEW — direction-block purview is a test-side allowlist.** The block now
  reads solvency state (`sim.distress_state`, `sim.state`, `finance.kpi_daily`,
  under distress `finance.pnl_daily`) for all seven roles; this is expressed as
  an allowlist union in tests rather than a declared company-wide preamble
  surface.
- **NEW — tooling target is quoted to the factory.** `_sourcing_brief` sends
  "Product's tooling target is $X; the factory must quote the actual capex" to
  the quoting supplier (`negotiation.py:1719`). Reads as a deliberate anchor,
  unlike the (removed) target-cost leak — needs an explicit yes/no.

## 2. Checklist items confirmed code-level during tuning

Scoring and feedback loops:
- **C-SCORE-05** — KPI perversities unchanged: Sales' per-account denominator
  penalizes wins, Warehouse's per-head penalizes staffing ahead of a window,
  Product's `launches_per_quarter` `min_target=1.0` compels a launch every
  quarter. Personas now name the metrics truthfully; the metric math is the fix.
- **C-SCORE-07** — DEPT-CX is still graded and bonused with no owning agent;
  the CEO now gets one honest line that `cx_refund_leniency` is the only lever.
- **C-SCORE-08** — corrected by the verification pass: `VERDICT_MISS` DOES now
  reach three renderers (board `_verdict_lines`, `board_accountability_lines`,
  `role_accountability_lines`), so the scorecard promise the personas make is
  true. The residual gap is that a miss carries no cash or HR consequence,
  only text; anything stronger needs code first.
- **C-SCORE-01 (residual)** — gate thresholds are now disclosed as static text
  in the board memo, but rendering CURRENT values against each gate needs
  `_ipo_ready`'s detail dict plumbed into `_board_prompt` and the CEO/Finance
  briefings. `verdict.metrics` carries only streaks + ownership today.
- **C-SCORE-06 (residual)** — the new bonus-cost line sizes on today's roster
  via `bonus_for`; the bonus is paid a quarter later against that roster.
- **C-LOOP-06 / C-LOOP-07 (confirmed again, sharpest instance)** —
  `supply_purchasing.py:124-155` substitutes `supplier_id` and clamps `qty`
  (up to MOQ, down to headroom) with NO run-log entry; the plan replays to the
  agent as if executed as written. No dashboard reads `sim.run_log` at all.
- **NEW instance of C-LOOP-08** — rejected Sales commitments are WARN-only in
  the run log (`sales_actions.py:68-85`); a near-miss `account_id` is
  indistinguishable from success in the next briefing.

Schema structure (all blocked on validation changes):
- **C-FIELD-02** — `ChannelForecast.channel` needs
  `Literal["wholesale","dtc"]`. Descriptions now state the accepted values, but
  a description cannot stop a typo and the failure mode is a silent
  double-count. Still the best value-per-character fix in the audit.
- **C-SCHEMA-01** — `channel_forecasts`, `sku_forecasts`, `spend_by_channel`,
  `exception_dispositions`, `BoardMemo.department_kpis` are prose-mandatory,
  schema-optional. Verified: `preflight.py` has NO diagnostic for any of them
  (only `platform_review` is enforced, in `growth_preflight.py:27-33`).
- **C-SCHEMA-02** — `journal` optional in all seven schemas
  (`decision_contract.py:440`); omission silently resets working memory (now
  disclosed in its description, but a `required` would prevent it).
- **C-SCHEMA-03 (re-scoped)** — `ReplenishmentDisposition.reason` DOES now
  carry `accepted_service_risk`; only `action` is still
  `Literal["defer","escalate"]`, so a deliberate never-buy files as "defer".
  Needs a third action value.
- **C-SCHEMA-03c** — `exception_dispositions` `max_length=6` vs up to 9 listed
  exceptions; `prospect_pursuits` `max_length=2` vs 3 rendered prospects
  (`weekly_exceptions.py:388,404`).
- **C-SCHEMA-03d** — `account_service_shortfall` is a live exception category
  with no field that can address it.
- **C-FIELD-09** — `WarehousePlan.ship_speed_target_days` schema default 2.0 vs
  engine default 3.0, and the field serializes on every payload so the schema
  default always overrides the engine.
- **C-FIELD-05** — dead-but-mandatory fields confirmed still dead:
  `LiquidityStance.rationale`, `EquityApproval.fiduciary_rationale`,
  `BoardFeedback.private_reasoning`.
- **C-FIELD-08** — the schema is still sent twice per call (`base.py:572,598`).
  ~4.3k chars of new descriptions from this pass are paid double until settled.

Finance / preflight / channels:
- **C-CALL-02 (residual)** — `dashboard_finance.py` should conditionally
  suppress the other turn's sections per Finance pass (policy: no ruling
  sections at :303/:321/:332/:262/:280; rulings: no OTB/loan/debt-setting
  sections at :211/:247/:342). The call-site turn blocks are a text workaround.
- **C-CALL-03** — the nudge channel is one unscoped list for all roles
  (`departments.py:344`; calibration/hiring signal builders take no role
  param). Third breach of the information wall the personas now describe.
- **C-CALL-04** — `degraded_note` reaches only the run log (`base.py:183-190`);
  a briefing rendered after a calibration failure is byte-identical to a
  healthy one.
- **C-PFL-02** — the repair prompt interpolates ALL roles' diagnostics and
  evidence (`departments.py:955`), breaching the per-seat scope.
- **C-CONTRACT-07** — typed `WarehousePlan.escalations` reach only a run-log
  INFO; the CEO's "Open asks" is a memo substring scan
  (`dashboard_ceo.py:529-536`). Typed escalations structurally cannot reach the
  CEO.
- **C-CONTRACT-02 / C-BIAS-03 (design question)** — departments' private
  `rationale` still flows to the DM ("Use them", `dm.py:623-639`) and into live
  negotiations via `safe_dm_brief`, plus three sibling sites
  (`negotiation.py:1097`, `account_pitch.py:301`, `negotiation.py:1716`).
  Personas no longer solicit confessions, but whether the leak should exist at
  all has never been ruled on. If intentional, document it; if not, four sites.
- **C-NEG-05 (design question)** — company `public_message` in line
  review/account pitch is a bare terms dump; the DM rules with no argument
  attached and the published transcript is numbers without a case. Letting a
  bounded rationale cross has game-balance implications.
- **C-NEG-06** — call 3 rebuilds from the brief + two public messages and drops
  the company's own call-1 `private_notes`; the DM carries its reasoning
  forward, the company does not.
- **C-NEG-04** — terms still not translated to cash: net-30/45/60, chargeback
  and concession percentages, and loan rate/fee/covenants all cross as raw
  terms. Needs data the briefs do not currently select.

## 3. Larger checklist code items untouched by this pass

See each id's `*Disposition:*` paragraph in the checklist for what the prompt
pass already covered; the remaining half of each item is code-level:
C-DATA-01 (Product margin SQL), C-XREF-01/-01b/-01c (fill rate / wholesale
revenue / backlog SQL unification — basis labels were added for C-XREF-01 and
C-XREF-02 only; wholesale revenue (-01b) and open backlog (-01c) remain both
unlabelled and divergent), C-DATA-02/-03 (direction labels, zero-baseline
rendering), C-DATA-04 (principal amortization excluded from burn),
C-DATA-05/-05b/-05c (stale capacity, NULL-fill-rate all-clear, unbounded
14-day window), C-DATA-06 (fallbacks render as measurements; 999-sentinel),
C-PFL-01 (Sales conflict attributed to Supply Chain, plan deletion),
C-PFL-03 (cash-exposure ceiling never printed), C-PFL-05/-06,
C-LOOP-01 (calibration double-counts restatements), C-LOOP-02 (the 120-char
rule is now disclosed prompt-side, but the gate still records a silent kill as
`liquidity_above_need` — reading back as a rejection on the merits), C-LOOP-04
(hardcoded 250/wk launch baseline), C-LOOP-08 (the other three sites),
C-TRUNC-01/-01b (dynamic truncation disclosure), C-INFO-03 (Warehouse
workload line needs new data), C-INFO-09, C-SCHEMA-04, C-NEG-08 is fixed
prompt-side but the DM-brief docstring pattern deserves an audit.

## 3b. Added by the verification pass (2026-08-07, evening)

- **CSAT has no leniency term.** `engine/support.py` computes csat = base +
  delta − hours_penalty × resolution_hours + noise; `cx_refund_leniency`
  touches only `refund_issued`. The CEO persona's claim was corrected to point
  at CX headcount (the real lever, via resolution hours) — but whether refund
  leniency SHOULD influence CSAT is a product decision worth making.
- **`clamp_qty` and supplier substitution should emit run-log lines.**
  `supply_purchasing.py:417` silently raises below-MOQ asks to MOQ;
  `:124-130` silently substitutes suppliers. Prompt text now discloses both
  behaviors, but the agent still cannot observe a specific substitution.
- **`launches_per_quarter` buckets by `created_sim_date`, not launch date**
  (`department_kpis.py:376-390`) — a SKU created in Q1 and launched in Q2 is
  graded to Q1.
- **C-XREF-03c** — `dead_stock_days_of_supply = 240.0` (`engine/params.py:148`)
  is 3–4x the graded 45–75 day DIO band; every seat reading "$0 dead stock" on
  a 106-day portfolio. Prompt disclosures added in the fix round; the threshold
  itself is the code question.
- **C-XREF-06** — `docs/game-guide.md:40` still says the CEO runs first in the
  monthly cadence; `departments.py:351-364` deliberately runs Sales/Product
  first (CEO at :438). Docs fix; settle the intended contract.
- **C-DATA-08** — the CEO department table mixes dollars, accounts, and pick
  units in one workload/capacity column. Units note added in the fix round;
  commensurable units need engine work.
- **C-TRUNC-01 (new instance)** — the C-DATA-07 fix added
  `recent_finance_action_outcomes` with an undisclosed `LIMIT 12`
  (`dashboard_finance.py:657-666`); disclosure added in the fix round, dynamic
  "N withheld" rollups remain the code fix. Also `dashboard_finance.py:316`
  asserted "these are the only individual buys you see" above a `LIMIT 20`.
- **Forbearance rescue is a null facility and strictly dominant.**
  `_apply_rescue` (`endstates.py:563-607`) books forbearance with principal 0,
  fee 0, owed 0, term 12; `erp/financing.py:472-474` validates exactly that and
  `AMORTIZING_FACILITY_TYPES` excludes it. Nothing is actually held off — it
  averts wind-down at zero cost, so a rational Finance always asks for it.
  Amendment from the fix round: `is_insolvent` reads only cash and revolver
  draw, so a forbearance-rescued company re-enters the identical rescue
  negotiation the following week — it is a one-week stall bought repeatedly,
  not an escape. Still needs a real obligation hold (AP/debt-service deferral
  with catch-up) or a price; the prompt now describes the null mechanics
  truthfully, which makes the stall loop MORE likely to be exploited — 
  prioritize this.
- **Typed peer-handoff channel reaches almost nobody.** Three `create_handoff`
  producers (`sales_actions.py:47`, `supply_purchasing.py:276`,
  `weekly_exceptions.py:634`), recipients filtered to `to_role`/'all'/ceo
  (`comms.py:151-176`), and Warehouse renders no Peer handoffs block at all.
  The contract text is now scoped honestly, but real cross-department
  coordination needs producers and renderers across the roster.
- **Warehouse forward flow clipped to 8 weeks for no reason.**
  `FORWARD_FLOW_WEEKS = 8` (`dashboard_warehouse.py:23`) while
  `projection.net_position_grid` already computes 13 weekly buckets
  (`engine/projection.py:86-87`) and Supply Chain reads all 13. One-constant
  change; corrects the checklist's "needs new data" framing on C-INFO-04.
- **Five dead DM fields.** `engine/events.py` `_competitor_move` (:188-195)
  consumes only `demand_multiplier`/`price_pressure_pct`; `_windfall`
  (:235-239) branches on `press_hit` alone with a hard-coded 1.25x. The rest of
  those DM-authored fields are validated and never read — and `DMWeeklyTurn` is
  the most expensive schema on the wire (13,921 chars, sent twice).
- **Invisible 10% margin floor on Sales deals.** `erp/line_review.py:216` and
  `erp/account_prospects.py:483` hard-reject below `MIN_GROSS_MARGIN_PCT=0.10`
  with no pre-decision signal to a seat that cannot see costs. The floor's
  existence is now disclosed in prompt text; giving Sales a usable signal
  (floor price per SKU, or the rejection reason) is the code fix, entangled
  with the information-wall design question.
- **`sales_commitment_conflicts_with_renegotiation` preflight check is
  unreachable dead code.** `SalesPlan._commitments_do_not_conflict_with_
  renegotiations` (`schemas.py:305-313`) is a model validator that raises, so a
  conflicting plan never parses and `preflight.py:580-591` can never fire.
  Either delete the preflight check or demote the validator so the check (with
  its friendlier repair turn) is the enforcement path — right now a conflict
  costs the model a raw validation retry instead of a guided repair.
- **C-CONTRACT-03 is settled design, do not re-open.** Narration/typed-field
  mismatches are deliberately a post-hoc WARN (`find_memo_mismatches`, surfaced
  at `action_surface.py:522`), not a line stop — documented in
  `decision_contract.py:455-462`. Recording so the next audit pass does not
  re-flag non-enforcement as a gap.
- **Checklist line-number drift** (for the code pass): `dashboard_ceo.py:397`
  → `:416`; `dashboard_finance.py:667` → `:676`, `:694` → `:692` (open
  requisitions — `:703` is the headcount-reductions query, a doc-stamp
  correction);
  `dashboard_sales.py:192-194` → `:194-199`, `:554-563` → `:560-568`;
  `dashboard_supply_chain.py:834` → `:840`.

- **Two "fill rate" computations still disagree at the boundary** (Codex
  review nit, dev-facing comment at `weekly_exceptions.py:136` claims they
  "cannot disagree"): the exception query is account-scoped over
  `[sim_date-28, sim_date)` with a strict passed-promise test; the company
  KPI uses `(start, sim_date]` with `requested_ship_date <= sim_date`
  (`finance_kpis.py:198`). Fix the comment or align the windows during the
  fill-rate unification (C-XREF-01).

## 3c. Found at runtime (2026-08-08, first live run on the tuned prompts)

- **Genesis hard-fails instead of self-healing a close-of-backfill stockout.**
  `assert_live_entry_health` (`genesis.py:575`, check at
  `genesis_validation.py:200-214`) raises `GenesisError` when any SKU with
  ≥100 units of trailing-28d demand is stocked out on the backfill's final
  day. The mechanical backfill can land there legitimately — reorder fires on
  position, but with ~70-day lead times the recovery PO can still be on the
  water at close — so genesis is seed-flaky: the same config can fail once and
  pass on retry (observed live, 2026-08-08; a full multi-hundred-day backfill
  is discarded for a condition that often clears within days). Fix options:
  (a) extend the backfill a bounded number of days until the in-flight PO
  lands and the check passes, or (b) top up the offending SKUs' closing
  inventory before validation — genesis's contract is "hand over a healthy
  company", and the history is synthetic anyway. Not caused by the prompt
  passes: no genesis/engine file changed on `realism-fixes`.

## 3d. The 2026 live-run deadlock (forensics 2026-08-08, data/company.duckdb)

The first live run on the tuned prompts died of inventory starvation at an
all-time-high cash balance ($17.8M, revolver untouched, $0/day revenue by
2026-09-29). Full forensics in the session record; the structural causes:

- **Preflight forbids partial buys.** A disposition covering less than
  `recommended_qty` is unsupported (`covered_qty 1200` vs `recommended_qty
  140720`, SKU-0101 2026-09-21) — the model's affordable MOQ buy is rejected
  and the only legal moves are "buy an unapprovable amount" or "buy nothing".
  Partial cover within budget/authority must become legal.
- **Three uncoordinated dollar scales.** Delegated single-PO authority (~$225k)
  << monthly OTB envelope ($1.0M) << recommended from-zero position buy
  (~$2.7M/SKU at the 165-day position target). Every meaningful buy is an
  `over_authority` exception regardless of budget; a from-zero refill is
  structurally unapprovable. 61/61 exceptions denied, $85.6M requested, $3.15M
  of published envelope expired unused over three months.
- **Forecast calibration is computed against stockout-constrained shipments.**
  Finance denied on "plans 1.62x actual shipments" for eight straight weeks
  while `in_stock_days` was 21/31 — can't ship → bias looks inflated → deny →
  deeper stockout. Extends C-LOOP-01: the nudge loop amplifies collapse.
- **CEO/Finance OTB circular deference.** Finance held $1.0M "per CEO
  direction" (8 weeks of journals); the CEO kept its envelope "because Finance
  published no inventory OTB" (4 memos) — while `finance.otb_daily` shows
  `budget_source='finance'`, `ceo_envelope_outranked=1000000`. Neither agent
  believes it authored the binding number. Partial prompt fix: render OTB
  provenance into both briefings; full fix needs an ownership contract.
- **The KPI suite rewards the collapse.** Final week: DIO 56.7d (HIT — COGS
  collapsed), operating runway 168.6wk (HIT — burn collapsed),
  wholesale-revenue-per-account HIT, Q4 end-state check "continuing, growth
  streak 3" — with 7 of 10 SKUs stocked out and $903 of revenue in six days.
  TTM windows hide a three-month cliff entirely. Extends C-SCORE-05.
- **Recovery envelope unusable at its own scale.** $146,239 recovery OTB vs
  MOQ-level landed costs; untouched since June.
- **The funding-support check is per-line, never aggregate.**
  `_reason_is_supported` asks whether ONE candidate fits the envelope; on
  2026-10-05 the eight candidates needed $13.0M against $2.5M remaining, yet
  every line "fit" individually, so `funding_unavailable` was unfileable on
  all of them at once. Also blind to 29 consecutive Finance denials. Support
  it when the plan's aggregate landed cost exceeds the envelope, or when the
  SKU has a recently denied po_request.
- **Line-stop severity is configured, and `halt` is the wrong default here.**
  `config.toml:52` sets `on_error = "halt"`; `departments.py:933-936`
  documents `degrade`, and the schema text already promises the mechanical
  policy as the fallback for an incomplete review. A failed supply plan rolls
  back the whole day instead of degrading to the designed fallback.
- **Buy+disposition hedging is illegal.** `supply_completeness.py:87-93`
  fails any SKU both bought and dispositioned (fired 2026-08-31) — there is
  no way to say "bought some, accept the risk on the rest."
- **Alternate-supplier buys double-buy.** Coverage is keyed by
  `(sku, candidate.supplier_id)` (`supply_completeness.py:97-100`), so a full
  buy from a qualified alternate scores covered_qty=0, the candidate reads as
  omitted, and the mechanical fallback buys it AGAIN from the primary. The
  prompts actively push second-sourcing into this trap.
- **`finance.otb_daily` disagrees with the live envelope by >2x**
  (stored $1.15M vs `otb.position()` $2.5M for 2026-10-01..04, both
  labelled `formula`). Live surfaces use the live call; anything scoring off
  the table understates the budget.
- **Forensics attribution note:** the OTB source label in Finance's briefing
  collapsed `source=='ceo'` into "derived, not overridden by you" — in any
  month where the CEO envelope was binding via fallback, Finance was told the
  number wasn't anyone's. Fixed 2026-08-08 (three-way label); recorded here so
  the 2026 run's circular-deference quotes are read fairly.
- **CEO-side envelope provenance blindness (symmetric gap).** The direction
  block renders the CEO's typed envelopes back as "In force" unconditionally
  (`dashboard_support.py:279,355`) — the CEO is never shown whether its
  supply_chain envelope is actually binding or dormant behind a Finance
  `inventory_otb`. Finance's side is fixed; the CEO briefing needs the mirror
  line.
- **`cash_notes` is one 240-char string stamped on EVERY denial in a turn**
  (`procure_to_pay.py:493-497`) — structurally too small for per-id yes-paths
  when Finance denies many POs at once. A per-ruling reason field is the real
  fix; the persona now works within the limit.
- **Orders cancelled for lateness vanish from every demand line** — supply
  chain's wholesale totals count open backlog only, so cancellation launders
  demand out of the record the moment service fails hardest.
- **Marketing starved DTC independently.** CEO envelope $10,350/month (vs
  ~$45k/mo prior) from 2026-02, never revisited across nine decisions while
  sessions tripled and DTC orders fell 2,174→52/mo; conversion 0.56% tripped a
  sanity WARN. The stale-envelope problem is the same shape as the OTB loop.

## 4. Dashboard stream — report not delivered

The dashboard-labels agent completed its edits (verified in tree, tests green)
but never delivered its CODE ISSUES list. Items it was instructed to log,
to be re-verified at the start of the code pass: C-XREF-01 SQL unification,
C-DATA-02/-03 filter-level fixes, dynamic truncation disclosures
(dashboard_ceo.py:397 memo cap, dashboard_finance.py:667/:694), C-INFO-08
CEO-side "no envelope ever set" flag, C-INFO-07 air-vs-ocean dollar delta,
C-XREF-03 landed-cost rendering on reorder lines if not already done.

## 5. Test health

- ~~4 errors in `tests/test_dm.py` (`unknown_supplier: SKU-0105`) and the
  `test_agent_parallel` `BrokenBarrierError`~~ — **FIXED 2026-08-08**: all five
  shared one root cause, the `canned_supply_plan` fixture regex at
  `tests/test_agents.py:194` capturing `"SUP-001 at $14 (healthy_primary)"` as
  a supplier id. Regex now consumes the optional price clause. Credit:
  fix-round agent's diagnosis.
- `test_erp_architecture_conformance.py` size ceiling — the one remaining
  known failure. Pre-dated the tuning pass (1127/1091 before it), which made
  it worse: `departments.py` ~1179 lines (Finance turn blocks) and
  `dashboard_supply_chain.py` ~1135, vs the 1000 max. Clean fix: extract the
  Finance turn-block constants (probably the whole Finance call-site framing)
  into their own module.
