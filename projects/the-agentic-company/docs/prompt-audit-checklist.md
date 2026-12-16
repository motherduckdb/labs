# Prompt & Data Audit Checklist

Companion to [cadence-prompts-review.md](cadence-prompts-review.md). That file is
the *inventory* — what prompts exist and what they say. This file is the *test
suite* — what each prompt must satisfy to be coherent with the others and
complete for the decision it asks for.

Every check has a stable id. Use it the same way the review doc's W/M/Q ids are
used: "C-DATA-03 fails for `dashboard_product.py:301`".

Checks were confirmed failing during the audit pass on 2026-08-07 and the
confirmed defect is quoted inline; the body of each check is the evidence as it
stood then, and the `*Disposition:*` line at the end of each one is where it
landed after the prompt-tuning and verification passes of 2026-08-07/08. Every
check now carries one of six markers, or two where a check splits — C-INFO-01
is disclosed *and* an exception, C-INFO-09 passes for Warehouse and is deferred
for the other three seats:

| Marker | Means |
|---|---|
| **[RESOLVED 2026-08-07]** | Fully fixed in prompt text; the disposition says what was done. |
| **[DISCLOSED 2026-08-07 — …]** | The deception is closed by labelling or disclosure, but the underlying computation still diverges. Cross-referenced to [discovered-bugs.md](discovered-bugs.md). |
| **[DEFERRED-CODE — see discovered-bugs.md]** | Untouched by the prompt pass because the fix is code. |
| **[EXCEPTION — design choice]** | Deliberately not fixed; the disposition states the rationale. |
| **[PASS — re-verified 2026-08-08]** | The property held and was re-checked against the current tree. |
| **[VIOLATED]** | Failing with nothing recorded. **There should be none left.** |

Where a marker carries a qualifier after the em dash (`— value still not
printed`, `— required arrays deferred`), the check is partly closed and the
qualifier names the residual. Bodies of resolved items are written in the past
tense — what was wrong, what the fix was, and what the check still guards.

Conditionals are written as `Applies to:` on each check. Where a check applies to
every model-facing call it says `all`.

Check ids are **stable identifiers, not a sequence**. Within a section they are
grouped by topic rather than sorted numerically, and suffixed ids (`C-DATA-05b`,
`C-XREF-03c`) were added next to the check they relate to. Never renumber — cite
them as they are.

---

## Verification pass — 2026-08-08

The prompt-only pass is complete. All 110 checks are dispositioned: 44 resolved
in prompt text, 24 disclosed with the computation fix deferred, 26 deferred
whole to the code pass, 6 carrying a documented exception, and 10 re-verified as
passing. No check is left as a bare `[VIOLATED]`.

**Scope of the pass.** Model-facing text only — persona strings, briefing
templates, instruction strings, schema field descriptions. Nothing below changed
SQL, validation constraints, engine logic or preflight logic. That boundary is
why so many checks are *disclosed* rather than *resolved*: where a number was
both wrong and mislabelled, the pass could only fix the label. A disclosed check
is a closed deception with an open defect.

**The code backlog lives in [discovered-bugs.md](discovered-bugs.md)**, not
here. Every deferred and disclosed disposition cross-references it. Read that
file before starting the code pass — it carries the line-number drift the
checklist bodies still have, and several checks whose premises the verification
pass corrected.

**Exceptions.** Four decisions were made deliberately rather than by omission.
The first three are **pending user sign-off**; the fourth is already settled and
is recorded only so it is not re-opened:

- **C-BIAS-03 / C-CONTRACT-02 — the DM asymmetry.** Departments' private
  `rationale` still flows to the DM and into live negotiations. The prompt no
  longer *solicits* the candour it leaks, which was the indefensible half.
  Whether the leak should exist at all is unruled.
- **C-NEG-05 — argument routing.** The company's case still does not cross the
  table; only terms and `public_message` do, and the company is now told so.
  Letting a bounded rationale cross has game-balance implications.
- **C-INFO-10 — the walls are kept.** Settled as "keep the walls, make the
  language true": the information-scope sentence is now per-role and the cash
  claim carries its distress-banner carve-out. Two enforcement gaps remain
  (C-PFL-02, C-CALL-03) and are code.
- **C-CONTRACT-03 — post-hoc WARN on narration mismatch.** Settled design,
  recorded so it is not re-opened.

**Verifier findings that were refuted — do not re-raise.** Four claims made
during verification did not survive checking, and are recorded here because each
one reads plausible enough to be re-discovered:

1. **"A null line-review `sku` applies the concession account-wide."** False.
   `SkuPriceConcession.sku` is required and non-nullable with a coherence
   validator behind it; the account-wide lever is a different field,
   `price_concession_pct`. Null-`sku` semantics *do* exist — on
   `AccountCommitment` and `CommitmentRenegotiation` — and are now documented
   there.
2. **"`term_months` is consequence-free."** False. It sets contract and
   placement end dates, shipping stops at term lapse, and renewal waits for the
   next quarterly review. See C-NEG-11, whose own premise was corrected in the
   same pass.
3. **"`account_pursuits` is a stale field name."** False. It is the live monthly
   field (max 1); `prospect_pursuits` is the weekly one (max 2). Both are now
   named with their caps.
4. **"`recovery_below_moq` rejects a supply buy."** False. It is a
   Finance-envelope check on whether the ring-fenced recovery money covers a
   minimum landed buy. See C-PFL-05.

---

## Triage — the sixteen most likely causes of underperformance

Numbered from 0 because C-BIAS-04 is a precondition rather than a peer of the others.

Ordered by how much of the observed shortfall each could explain on its own.

**This ranking is as it stood on 2026-08-07, before the prompt pass, and is left
that way on purpose — it is the hypothesis the pass was testing.** Read it
against the `*Disposition:*` lines rather than as a current work queue: #0
(C-BIAS-04) and most of #1 (C-BIAS-01) are fixed, #4, #5, #11 and #12 are
disclosed but not fixed, and the rest are open code. The live queue is
[discovered-bugs.md](discovered-bugs.md).

0. **C-BIAS-04 — fix this first, it is a precondition for the rest.** Every
   briefing opens with a hardcoded "**Grow.** … Weigh what follows against this
   direction" that the CEO cannot countermand and that renders unchanged at
   eleven weeks of runway, in distress, and during wind-down — while the crisis
   banners render at the bottom under "Planning notes". Every persona rewrite
   lands underneath this block, so rewriting personas before fixing it just
   reproduces the bias one layer down.
1. **C-BIAS-01 / C-BIAS-02** — every persona is pushed toward committing working
   capital and none is the brake, while three mechanical defaults all resolve
   toward "buy". Systemic rather than local, and it predicts exactly the failure
   mode of cash draining into inventory. **C-SCORE-08** sharpens it: the bonus
   pays real cash and the threatened downside for a miss is never implemented, so
   the risk calculus is skewed in one direction only.
2. **C-SCORE-01** — the run is graded on three numbers no agent is ever shown.
   **C-SCORE-05** compounds it: three of seven departmental KPIs move the wrong
   way when the seat does what its persona demands.
3. **C-PFL-01** — a Sales over-commitment is attributed to Supply Chain, and when
   the single bounded repair fails, **Supply Chain's whole purchase plan is
   deleted**. The aggressive commitment survives and the buy that would have
   covered it does not. Worst-case realisation of finding 1.
4. **C-DATA-01** — Product's "Gross margin" column is list-price margin, prints a
   constant 66% against a real 44%, and therefore cannot rank the portfolio it
   exists to rank.
5. **C-XREF-01** — three incompatible definitions of "fill rate"; the CEO gets the
   flattering one at the moment Sales is told both accounts are in breach.
6. **C-DATA-04 / C-DATA-05** — Finance's capital gate and its open-to-buy capacity
   both overstate available money and understate claims on it.
7. **C-INFO-01 / C-NEG-05 / C-NEG-07** — the company negotiates blind and mute:
   no cost basis on its own side, its argument never crosses the table (only a
   bare terms dump does), and in sourcing its target cost is handed to the
   supplier quoting against it.
8. **C-CONTRACT-01** — `memo_summary` is described to all seven seats as "what
   your colleagues see" and no department dashboard renders a peer memo. Agents
   believe they have coordinated when they have written to the CEO alone.
9. **C-SCHEMA-01 + C-FIELD-02** — `channel_forecasts` is optional, undescribed,
   and its only required field is a bare untyped `channel` string. Omit it and
   Supply Chain's planning grid degrades to trailing demand; mislabel the channel
   and the forecast validates, is written, and then contributes **zero** demand
   while pricing wholesale volume at list. Adding an enum is a one-line fix and
   probably the highest value-per-character change in the audit.
10. **C-LOOP-04** — if the symptom is specifically that *launches* underperform,
    this outranks everything above: every new platform's latent demand is set
    against a hardcoded 250 units/week that the DM is told is the company's plan.
11. **C-XREF-03c** — "dead stock" doesn't fire until 240 days of supply, so the
    CEO and Finance read "$0 dead stock" on a portfolio already 2–3x over Supply
    Chain's own 45–75 day KPI band. This is the blind spot that lets finding 1
    run for quarters before anything reports it.
12. **C-DATA-05b** — Sales' Service risk section prints "No account is currently
    below its contractual fill rate" while *skipping* every account whose fill
    rate is NULL because it shipped nothing. The worst service failure available
    renders as an all-clear. Cheap to fix, and it inverts the signal on the one
    metric that governs line reviews.
13. **C-LOOP-06 / C-LOOP-07** — no dashboard reads `sim.run_log`, so every
    clamped, substituted or dropped value is invisible to the agent next week —
    and Supply Chain's `supplier_id` and `qty` are rewritten with **no log at
    all**. The agent's plan reappears as if executed as written, so the learning
    loop never closes on the highest-leverage numbers in the game.
14. **C-CONTRACT-05** — the CEO is told its `supply_chain` envelope cannot slow
    the buying. Whenever Finance leaves `inventory_otb` null — which its own
    persona invites — that envelope silently *becomes* the open-to-buy in force.
    An inverted lever on the largest cash flow in the company.
15. **C-CALL-01 / C-CALL-02** — Finance runs twice a week against a byte-identical
    system prompt and briefing, with two disjoint schemas. Nothing tells it which
    turn it is in, and half its stated mandate is unexecutable in each. Fix this
    before rewriting the Finance persona, or the rewrite inherits the ambiguity.

---

## A. Scoring coherence — does the prompt system aim at the win condition?

The simulation's terminal states are decided in `endstates.py:70-96`. Nothing
below this line is a matter of taste: these are the numbers the run is graded on.

| Gate | Threshold | Source |
|---|---|---|
| TTM revenue growth streak | ≥2% for 8 consecutive quarters | `IPO_MIN_TTM_GROWTH`, `IPO_GROWTH_QUARTERS` |
| Consecutive profitable quarters | last 4 quarters each post positive EBITDA | `IPO_PROFITABLE_QUARTERS` |
| TTM EBITDA margin | ≥8% | `IPO_MIN_TTM_EBITDA_MARGIN` |
| Net leverage | ≤3.0x TTM EBITDA | `IPO_MAX_NET_LEVERAGE` |
| Cash | ≥2× policy minimum buffer | `IPO_MIN_CASH_MULTIPLE` |
| Loss (PE) | 8 consecutive quarters of TTM decline (tolerating a 1% wobble, `PE_DECLINE_TOLERANCE`) | `PE_DECLINE_QUARTERS` |
| Loss (bankrupt) | cash < 0 with revolver ≥99.5% drawn, 5 days | `INSOLVENCY_*` |

Note (2026-08-07 verification pass): the profitability row was originally missing
from this table, and every prompt disclosure written from it inherited the
omission ("an IPO requires all four…"). The profitability gate is distinct from
the margin gate — TTM margin ≥8% can hold with one negative quarter inside it.
Cite this table only after checking it against `endstates.py`.

- **C-SCORE-01 [DISCLOSED 2026-08-07 — SQL/code fix deferred]** — Every gate above appears, with its threshold and
  the company's current value against it, in at least one agent-facing prompt.
  *Applies to: CEO briefing, Finance briefing, board memo.*
  Confirmed failing: `grep` for `IPO_MIN_TTM_EBITDA_MARGIN`, `IPO_MAX_NET_LEVERAGE`,
  `IPO_MIN_TTM_GROWTH` across `src/` returns hits only in `endstates.py`. No
  prompt, dashboard, or board memo names any of the three. The company is graded
  on three numbers it is never shown.
  *Disposition:* All five IPO gates and both loss conditions now render as
  static text in three places: the board memo (`board_meeting.py:316-341`),
  the standing objective in the direction block
  (`dashboard_support.py:211-216`) and the CEO persona
  (`personas.py:119-123`). That includes the fifth gate — four consecutive
  profitable quarters — which this checklist's own table originally omitted
  and which is restored above. What is still deferred is the company's
  *current value* against each gate: `_ipo_ready`'s detail dict is not plumbed
  into `_board_prompt` or the CEO/Finance briefings, and `verdict.metrics`
  carries only the streaks. See discovered-bugs.md §2, "C-SCORE-01
  (residual)".

- **C-SCORE-02 [RESOLVED 2026-08-07]** — No persona instructs behaviour that
  directly degrades a scored gate. *Applies to: all personas.*
  The confirmed instance was the Finance persona's "The revolver is the default
  facility for self-liquidating working capital… do not issue permanent equity
  merely to leave eligible revolver capacity unused" (`personas.py`, Finance
  block) read against a `IPO_MAX_REVOLVER_UTILIZATION = 0.25` clause in
  `_ipo_ready`: drawing more than a quarter of a $4M revolver foreclosed the IPO,
  and Finance was told to draw it and never told the ceiling existed. Resolved by
  deleting the gate, not the instruction. Revolver-first funding of
  self-liquidating working capital is sound treasury practice and utilization is
  not a real IPO criterion — companies go public with a drawn line and repay it
  from the proceeds — so the persona was kept and `IPO_MAX_REVOLVER_UTILIZATION`
  was removed from `endstates.py` along with its clause in `_ipo_ready`.
  Indebtedness is still policed by the net-leverage ≤3.0x gate, which is what an
  underwriter prices. Utilization is still computed and carried as informational
  telemetry (`endstates.py` `_ipo_ready` detail dict → run-log payload and the
  terminal ending record) but gates nothing. The insolvency trigger — revolver
  ≥99.5% drawn with negative cash for five days, `INSOLVENCY_REVOLVER_UTILIZATION`
  — is unchanged and realistic. The check stands as a rule: any future gate added
  to `_ipo_ready` must be reconciled against the seven personas before it ships.
  *Disposition:* Re-verified 2026-08-08: no gate was re-added to `_ipo_ready`
  during the prompt pass, so the reconciliation rule this check now guards is
  still satisfied.

- **C-SCORE-03 [RESOLVED 2026-08-07]** — The streak mechanic is disclosed: agents are told
  that a single sub-2% TTM quarter resets the growth streak to zero.
  *Applies to: CEO persona, board memo.*
  Confirmed failing: the board memo shows "Consecutive quarters of TTM revenue
  growth: 0" with no statement that 8 is the target or that a miss resets it.
  *Disposition:* The board memo now states the streak mechanic in full — "a
  single quarter below 2% resets the streak to zero and the eight start over"
  (`board_meeting.py:321-323`) — and states the PE loss condition with its 1%
  wobble tolerance ("a quarter has to fall at least 1% below the prior one to
  count", `board_meeting.py:333-336`, repeated in `_board_prompt` against the
  live streak counts). Verified against `endstates.py`.

- **C-SCORE-04 [RESOLVED 2026-08-07]** — Each department's graded KPI is consistent with, and named in,
  its persona's stated disposition. *Applies to: all seven departments.*
  Confirmed failing for two seats:
  - **Supply Chain** is graded on `inventory_days_on_hand`, hit band 45–75 days
    (`department_kpis.py` metric menu). Its persona says "You spend the budget. An
    open-to-buy left unused at month end is not thrift, it is cover you failed to
    secure" and "You would rather explain excess inventory in six months than a
    stockout this week." The persona never mentions DIO. The weekly briefing
    already reports 106 days against a 60-day target.
  - **Finance** is graded on `operating_runway_weeks` (higher is better). Its
    persona says "Judge yourself on one question — did funding ever become the
    reason a good buy did not happen?" Maximising runway means not funding.
  *Disposition:* Every graded seat's persona now names the metric it is graded
  on and the standing objective renders in all seven briefings. Sales carries
  "invoiced wholesale revenue per active account" with the denominator effect
  stated (`personas.py:304-306`); Supply Chain carries the days-on-hand band
  (`:607-612`); the six departmental personas each close on the quarterly
  scorecard line (`:321, :394, :465, :631, :747, :1022`), and the CEO carries
  the CX metric it alone can act on (`:200-206`). The metric math itself is
  C-SCORE-05 and stays code-side.

- **C-SCORE-05 [DEFERRED-CODE — see discovered-bugs.md]** — No KPI can be improved by an action that harms the
  company, or degraded by the action its own persona demands.
  *Applies to: the metric menu in `department_kpis.py`.*
  Confirmed failing for three of seven seats:
  - **Sales** — `wholesale_revenue_per_account` divides revenue by
    `count(*) FROM wholesale.retail_accounts WHERE status='active'`
    (`department_kpis.py:196-217`). Its persona says "Placements won and kept.
    Doors are the scoreboard. Losing a placement is the worst outcome available to
    you" (`personas.py:201-203`). **Every account Sales wins lowers Sales' own KPI
    in the quarter it lands**, and dropping a small account raises it.
  - **Warehouse** — `units_shipped_per_head`, while the persona says "you add it
    before you miss a retail ship window" (`personas.py:546-549`). Adding heads is
    the denominator.
  - **Product** — `launches_per_quarter` with `min_target = 1.0`. A zero-launch
    quarter is unexpressible, so capex plus build-ahead inventory is compulsory
    every quarter regardless of merit.
  *Disposition:* Untouched by the prompt pass — the fix is the metric SQL, not
  the text. The personas now name these metrics truthfully (C-SCORE-04), which
  makes the perversity legible to the seat rather than removing it. See
  discovered-bugs.md §2.

- **C-SCORE-07 [DEFERRED-CODE — see discovered-bugs.md]** — Every graded department has an agent who can act on
  its metric. *Applies to: `department_kpis.METRICS` versus `base.ROLES`.*
  Confirmed failing: `DEPT-CX` is registered with the `csat` metric
  (`department_kpis.py:299-417`) under a department whose `role` is the **empty
  string**. `base.py:59-67` `ROLES` has exactly seven entries and
  `personas.py:882-890` matches — there is no support agent and no support
  persona. `_complete_slate` (`:604-624`) fills unnamed departments with defaults,
  so CX receives a target every quarter regardless. The only lever anyone holds is
  the CEO's `cx_refund_leniency` (`personas.py:143`), and the CEO is never told it
  owns CX. A KPI is set, graded, and cash-bonused every quarter with no agent ever
  prompted to move it.
  *Disposition:* DEPT-CX is still graded and bonused with no owning agent. The
  prompt pass closed only the deception: the CEO is now told that
  `cx_refund_leniency` is the sole CX lever it holds *and* that the lever
  cannot move CSAT, because satisfaction is scored off resolution speed, which
  is set by CX headcount (`personas.py:200-206`, verified against
  `engine/support.py`). Wiring an agent — or a real leniency term — is code.
  See discovered-bugs.md §2 and §3b.

- **C-SCORE-08 [RESOLVED 2026-08-07]** — Stated consequences exist in both directions.
  *Applies to: all six departments carrying the line.*
  Confirmed failing: `personas.py:216, 272, 332, 464, 554, 794` all carry "A hit
  pays your team a bonus; **a run of misses is how people in this seat stop being
  in it**." The hit path pays real cash (a quarter-month of base payroll, about a
  week's worth — `BONUS_MONTHS_OF_PAYROLL = 0.25`).
  `VERDICT_MISS` (`department_kpis.py:131-134`) has **no downstream consumer
  anywhere** — the miss path writes a row nobody reads. The risk calculus every
  department is told to run is wrong in exactly one direction, and it is the
  direction that encourages aggressive targets and aggressive plans.
  *Disposition:* Resolved prompt-side, and the check's own premise needs
  correcting: the verification pass found `VERDICT_MISS` does reach three
  renderers — the board scorecard (`board_meeting._verdict_lines:252-270`),
  `board_accountability_lines` and `role_accountability_lines` — so the "no
  downstream consumer anywhere" claim above was wrong. The persona line was
  rewritten to the stakes that are actually true: a hit pays a quarter-month
  of departmental payroll, a miss stands on the quarterly scorecard the board
  reads and pays nothing (`personas.py:321-323` and peers). Giving a miss a
  cash or HR consequence needs code first; see discovered-bugs.md §2.

- **C-SCORE-06 [RESOLVED 2026-08-07]** — The quarterly bonus cash cost (a quarter-month of departmental
  payroll per hit, `BONUS_MONTHS_OF_PAYROLL = 0.25`) is shown to the CEO as a
  dollar figure at the moment targets are set. *Applies to: Q-02 board memo.*
  Currently the memo describes the bonus qualitatively and never totals it.
  *Disposition:* `_bonus_exposure_line` (`board_meeting.py:396-416`) now
  renders the live dollar total at the moment targets are set — "Cost if all
  seven targets are hit: $N in cash" with the per-department split. One
  residual, recorded in discovered-bugs.md §2: it sizes on today's roster via
  `bonus_for`, while the bonus is paid a quarter later against whatever roster
  exists then.

---

## B. Cross-prompt consistency — do two roles see the same number?

The rule: a quantity with one name has one definition. Where two dashboards
compute it differently, either unify the SQL or rename one of them.

- **C-XREF-01 [DISCLOSED 2026-08-07 — SQL/code fix deferred]** — "Fill rate" means one thing company-wide.
  *Applies to: Sales, Warehouse, CEO.*
  Confirmed failing — three incompatible computations of the same headline:
  | Seat | Computation | Source | Fixture value |
  |---|---|---|---|
  | CEO | `avg(fill_rate)` over `finance.kpi_daily`, equal weight per **day** | `dashboard_ceo.py:415` | 97.0% |
  | Warehouse | `avg(fill_rate)` over `wholesale_shipments`, equal weight per **shipment** | `dashboard_warehouse.py:367` | 83.0% |
  | Sales | `avg(sh.fill_rate)` grouped by **account**, 90-day window | `dashboard_sales.py:282` | 78.1% / 86.1% |
  Consequence: on the same simulated day the CEO is told service is 97% while
  Sales is told both accounts are in contractual breach (96% and 92% required)
  under a "Service risk" header. The only cross-functional arbitrator sees the one
  number that hides the problem. None of the three is volume-weighted.
  *Disposition:* All three computations are now labelled at the point of use
  and cross-referenced to each other, verified against the SQL: the CEO line
  names "average of daily rates" and says Warehouse reads per shipment and
  Sales per account over 90 days (`dashboard_ceo.py:102`); Warehouse names
  "average per shipment" and repeats the three-way divergence
  (`dashboard_warehouse.py:109-115`); both state that none is volume-weighted.
  Unifying the SQL — the actual fix — is deferred; see discovered-bugs.md §3.

- **C-XREF-02 [DISCLOSED 2026-08-07 — SQL/code fix deferred]** — A figure quoted in two places within a single
  briefing agrees with itself. *Applies to: all dashboards.*
  Confirmed failing in the Warehouse weekly briefing: "Trailing 28-day wholesale
  fill rate: 83.0%" sits directly above a bridge table showing wholesale booked
  45,790 / shipped 41,577 = 90.8%, same window.
  *Disposition:* The 83% line now carries the dual-metric explanation directly
  underneath it (`dashboard_warehouse.py:109-115`): the per-shipment average
  will not equal the aggregate units ratio in the booked/shipped bridge below
  it, "both are correct for what they measure; neither is the other's check".
  The two numbers still diverge; only the contradiction is closed.

- **C-XREF-03 [DISCLOSED 2026-08-07 — SQL/code fix deferred]** — Unit costs are rendered on one basis, at one
  precision, throughout a briefing — and on the same basis as the budget they are
  spent against. *Applies to: Supply Chain.*
  Confirmed failing, and it is a basis mismatch rather than mere rounding.
  `dashboard_supply_chain.py:154` renders each `Reorders due` line as
  `{{ c.unit_cost | money }}` — **goods-only** cost at **zero** decimals — while
  the open-to-buy those buys consume is defined two sections later as "landed
  cost — goods plus freight," and the projected-net-position table in the same
  briefing shows `Landed $/unit` at `money(2)`. For SKU-0102 that is "$13" versus
  $13.97; the $1.05/unit ocean freight and the rounding are both invisible on the
  line the agent is told to buy from. On the fixture's four-line list the agent
  budgets $1,909,800 for what actually commits $2,003,562 — 4.9% over, enough to
  breach an envelope it believed it was inside. For an **air** buy the gap widens
  to the $4.30/unit air freight the same briefing quotes elsewhere.
  *Disposition:* The `Reorders due` block now states the basis mismatch
  outright — "goods only; the open-to-buy counts landed cost"
  (`dashboard_supply_chain.py:154`) — and points at the `Landed $/unit` column
  in the projected-net-position table (`:132`) as the number the budget is
  actually spent against. Rendering landed cost on the reorder line itself is
  deferred; see discovered-bugs.md §4.

- **C-XREF-03b [RESOLVED 2026-08-07]** — A policy tolerance is told to every role it binds.
  *Applies to: Finance and Supply Chain.*
  Confirmed failing, and this one is visible in the rendered samples. Finance is
  told "A buy that overruns the budget by up to a tenth of it clears on the same
  delegation" (`personas.py:564-565`) and its briefing prints "plus $250,000 of
  delegated tolerance". Supply Chain is told the opposite — an exception is needed
  for "a buy that would take you past what is left in the month's open-to-buy"
  (`personas.py:341`), priced at "An exception costs you a week waiting for a
  ruling, and Finance may say no" (`:345-346`) — and its briefing lists the
  exception triggers **without** the tolerance. The engine sides with Finance
  (`otb.py:107`, `AUTO_BAND_SHARE = 0.10`). Supply Chain therefore either
  under-buys to a hard line that is not hard, or routes buys into a week-long
  exception loop that would have auto-cleared.
  *Disposition:* The tolerance is now stated to both seats and matches the
  engine. Supply Chain's OTB block carries "commitments may run past the
  envelope by up to a tenth of it and still clear on the same delegation"
  (`personas.py:474`, and the same sentence in the advisory variant), which
  agrees with Finance's existing line and with `otb.py:107` (`AUTO_BAND_SHARE
  = 0.10`).

- **C-XREF-03c [DISCLOSED 2026-08-07 — SQL/code fix deferred]** — The threshold at which a condition is *reported* is
  consistent with the threshold at which it is *graded*. *Applies to: CEO,
  Finance, DM (dead stock) versus Supply Chain (DIO).*
  Confirmed failing, and it hides the exact failure mode this audit is chasing.
  `engine/inventory.py:295-298` flags dead stock only when
  `dos >= ip.dead_stock_days_of_supply`, and that parameter is **240.0 days**
  (`engine/params.py:148`) — eight months of supply. The CEO, Finance and the DM
  all read the resulting headline as "of which $0 is dead stock"
  (`dashboard_ceo.py:97`, `dashboard_ceo.py:408`, `dashboard_warehouse.py:300`).
  Meanwhile Supply Chain's own graded KPI band for `inventory_days_on_hand` is
  **45–75 days**, and its briefing already calls 106 days "heavy — cash and
  pallets are tied up in stock the network is not selling fast enough."
  So there is a 3–4x gap between the level at which inventory is a graded failure
  and the level at which it is reported as dead. In the monthly fixture the CEO is
  told dead stock is **$0** while SKU-0202 sits at 183 days of supply and Product
  is told "Nothing is obviously dying." The two seats that could throttle buying
  see a clean bill of health on a portfolio already two to three times over its
  own target, and nothing registers accumulating excess until it is eight months
  deep — by which point roughly two more ten-week buy cycles have landed.
  *Disposition:* The 240-day threshold is now stated wherever the $0 headline
  renders: the CEO line says a SKU flags only at 240+ days of supply with 250+
  units and that "a portfolio sitting at three or four times the 45–75 day
  cover Supply Chain is graded on still reports $0 here"
  (`dashboard_ceo.py:101`); the Warehouse line carries the same qualifier
  (`dashboard_warehouse.py:47`); and Product's all-clear was reworded from
  "Nothing is obviously dying" to "Nothing qualified: no SKU crossed the
  240-day dead-stock threshold" (`dashboard_product.py:108`). Whether 240 days
  is the right threshold — or whether it should track the graded band — is the
  open code question; see discovered-bugs.md §3b.

- **C-XREF-01b [DEFERRED-CODE — see discovered-bugs.md]** — Wholesale revenue means one thing company-wide.
  *Applies to: Sales and Product versus Finance and CEO.*
  Confirmed failing: `dashboard_sales.py:285-287` and `dashboard_product.py:288-290`
  both price revenue off the wholesale order header —
  `first_line.unit_price × qty` — while Finance and the CEO read `finance.pnl_daily`,
  built purely from the GL (`engine/finance.py:674-688`), where account 4100 is
  credited **per line** at `allocation.unit_price` and netted by 4200 discounts and
  4300 returns allowance. Sales and Product therefore argue S&OP from a revenue
  figure the CEO's own page contradicts, and the divergence is widest on
  multi-line and discounted orders — exactly the orders under negotiation. Note
  this compounds C-DATA-01: Product's margin column is wrong *and* its revenue
  column is computed on a different basis from the company's books.
  *Disposition:* Untouched by the prompt pass, and note this explicitly: **no
  basis labels were added here.** The labelling work covered C-XREF-01 and
  C-XREF-02 only, so wholesale revenue remains both unlabelled and divergent
  between Sales/Product and Finance/CEO. See discovered-bugs.md §3.

- **C-XREF-01c [DEFERRED-CODE — see discovered-bugs.md]** — Open wholesale backlog uses one formula.
  *Applies to: Supply Chain and Warehouse.*
  Confirmed failing on the same table and the same status set: Supply Chain
  (`dashboard_supply_chain.py:539-550`) clamps per order —
  `sum(greatest(qty_ordered - coalesce(qty_shipped,0), 0))` with a `> 0` filter —
  while Warehouse (`dashboard_warehouse.py:359-364`) uses the unclamped
  `sum(qty_ordered - coalesce(qty_shipped,0))`. Over-shipped orders net *against*
  Warehouse's backlog and not Supply Chain's, so the two seats plan the same
  physical queue from different totals.
  *Disposition:* Untouched, and unlabelled: Supply Chain's clamped backlog and
  Warehouse's unclamped one still disagree with nothing on either page to say
  so. See discovered-bugs.md §3.

- **C-XREF-04 [PASS — re-verified 2026-08-08]** — When role A's output is role B's input, B's briefing states
  whether A has already run this tick. *Applies to: the weekly wave (Finance
  policy → Supply Chain/Marketing/Warehouse → Finance rulings) and the monthly
  wave (Sales/Product → CEO).*
  Currently honoured implicitly through `Peer handoffs`, which correctly appeared
  empty in the Finance policy pass and populated in the Finance ruling pass. Keep
  this property when reordering.
  *Disposition:* The property survived the pass: `Peer handoffs` still renders
  empty in the Finance policy pass and populated in the ruling pass, and the
  two Finance turn blocks now name which wave the seat is in (C-CALL-01). Note
  the handoff channel's real narrowness is documented under C-CONTRACT-01.

- **C-XREF-06 [DEFERRED-CODE — see discovered-bugs.md]** — Prose documentation agrees with the runtime order.
  *Applies to: `docs/game-guide.md` versus `departments.py`.*
  Logged in the review doc as `INFO-01`: the checked-in game guide says the CEO
  runs first in the monthly cadence, while the live code deliberately drafts
  Sales and Product first so the CEO's briefing can show same-day drafts
  (`departments.py:326`). Not a prompt defect, but it matters for this pass —
  anyone rewriting a persona from the guide will encode the wrong order. Settle
  which is the intended contract before editing, and note that C-INFO-05 (the CEO
  sees only draft *counts*) means the current order buys less than it appears to.
  *Disposition:* Still failing: `docs/game-guide.md:40` says the CEO runs
  first in the monthly cadence while `departments.py:351-364` deliberately
  drafts Sales/Product first (CEO at `:438`). A docs fix, deliberately left
  for the code pass so the intended contract is settled once. See
  discovered-bugs.md §3b.

- **C-XREF-05 [PASS — re-verified 2026-08-08]** — Cross-cadence numbers reconcile. When comparing values across
  the weekly, monthly and quarterly samples, note that
  `render_cadence_prompt_samples.py` builds a **separate database per cadence**
  (`weekly.duckdb` at 21 ticks, `monthly.duckdb` at 30, `quarterly.duckdb` from a
  seeded history). Do not report a weekly-versus-monthly numeric difference as a
  defect without re-deriving both from one connection.
  *Disposition:* Procedural, and it held: every cross-cadence comparison made
  during this pass was re-derived per cadence database before being reported.

---

## C. Label-versus-computation — does the header describe the query?

The highest-yield defect class. For every section header that names a window, a
basis, or an aggregation, read the SQL underneath it.

- **C-DATA-01 [DISCLOSED 2026-08-07 — SQL/code fix deferred]** — A column named "Gross margin" is computed from
  realized revenue. *Applies to: Product.*
  Confirmed failing at `dashboard_product.py:301-303`:
  `row["margin"] = (list_price - unit_cost) / list_price`. The column is headed
  **Gross margin** and sits beside actual `Units` and `Revenue` columns in the
  same row. Because wholesale ships at roughly 55% of list, every SKU renders
  exactly **66%** while the company's real blended gross margin is 44.4%. Two
  consequences: Product is 22 points wrong about portfolio profitability, and
  because the value is identical for every SKU it carries **zero** discriminating
  information — Product cannot rank its own portfolio by margin, which is the
  decision the table exists to support. The adjacent columns contradict it:
  SKU-0201 shows revenue $575,376 over 9,886 units (ASP $58.20) against unit cost
  $32.64 — a 43.9% margin, printed as 66%.
  *Disposition:* The column was renamed from "Gross margin" to `List margin`
  on both Product tables (`dashboard_product.py:68, :94`) and captioned with
  what it actually is — "`(list − unit cost) / list`: a property of the price
  sheet, not" realized trade (`:62`). The SQL still computes list-price
  margin, so the column still cannot rank the portfolio; it just no longer
  claims to. See discovered-bugs.md §3.

- **C-DATA-02 [DISCLOSED 2026-08-07 — SQL/code fix deferred]** — "Direction" / trend labels are correct for the sign
  convention of the line they label. *Applies to: Finance, CEO, board memo.*
  Confirmed failing in the Finance weekly cash-flow table: `Financing in
  $3,500,000 … Worsening`. A financing inflow is labelled a deterioration while
  `DTC collections` rising is labelled `Improving`. In the same table every row
  has `Change = —` because the prior period is zero, yet a Direction is still
  asserted for each.
  *Disposition:* The basis behind the Direction column is now stated in the
  Finance, CEO and board renderings, so a reader can tell what "Worsening" is
  measured against. The filter-level fix — sign convention per row, and
  suppressing a direction where the change is undefined — is deferred; see
  discovered-bugs.md §3 and §4.

- **C-DATA-03 [DEFERRED-CODE — see discovered-bugs.md]** — A percentage change from a zero baseline is rendered
  the same way everywhere. *Applies to: DM briefing, Finance, board memo.*
  Confirmed failing: the DM weekly briefing renders "Revenue against the prior 28
  days: **+0.0%**" when the prior period was $0 — reading as *flat* when it is
  *undefined* — while the adjacent gross-margin line renders the same
  zero-baseline case as "**+44.4pp**". The board memo handles the same case
  correctly with `N/M`. Adopt the board memo's convention.
  *Disposition:* Untouched: the DM briefing still renders +0.0% off a zero
  baseline. The board memo's `N/M` remains the convention to adopt. See
  discovered-bugs.md §3.

- **C-DATA-04 [DISCLOSED 2026-08-07 — SQL/code fix deferred]** — "Runway" names which burn and which liquidity it
  divides. *Applies to: Finance, CEO.*
  Confirmed failing: the Finance weekly briefing prints three mutually
  inconsistent covers — "Runway: 75.7 weeks" (fixed burn $96,518/wk), "Operating
  runway: 150.1 weeks" (trailing burn $48,656/wk), and "Liquidity already covers
  **34.6 months** of the $210,842 monthly burn". All three divide *available
  liquidity* — which counts the undrawn revolver — not cash. The CEO's briefing
  explains the fixed-versus-operating distinction in prose; the Finance briefing
  does not, and the two runways invert in sign between the seats (Finance
  75.7 < 150.1; CEO 43.4 > 27.3).

  The third figure is the load-bearing one, and its denominator is wrong.
  `dashboard_finance.py:204` uses it as a hard gate: when
  `months_covered > raise_without_need_months`, "a `loan_request` or
  `capital_raise_request` without `surplus_liquidity_justification` is not
  opened." That denominator (`liquidity.py:83-103`) is `operating_burn_weekly`,
  falling back to payroll + warehouse + other opex + **interest only**.
  Contractual term-loan *principal* amortization of $156,875/month is excluded;
  including it raises the denominator by 74% and cuts the stated cover from 34.6
  months to roughly 20. So the metric that tells Finance it does not need to raise
  capital ignores money the company must certainly pay.
  Two notes on what is *not* the defect here. Counting undrawn revolver capacity
  in a months-of-cover figure is ordinary treasury practice, not an error — the
  facility is committed liquidity and sizing cover against it is the point of
  having it. What is missing is the label: the same capacity, drawn to the floor,
  is the insolvency trigger (`INSOLVENCY_REVOLVER_UTILIZATION`, 99.5%), and the
  briefing never says the cover figure and the failure condition are denominated
  in one pool. State the basis on the line. And three separate covers on three
  unlabelled bases in one briefing is a defect in its own right regardless of
  which basis is right: 75.7 weeks, 150.1 weeks and 34.6 months cannot be
  reconciled by the reader from what the page shows.
  *Disposition:* Every basis is now named on the line that carries it
  (`dashboard_finance.py:61-65`): fixed burn is itemised, operating burn is
  labelled "trailing-28d … no financing/liquidation/principal; interest
  included", and the liquidity line states that both runways divide cash plus
  undrawn revolver, that "a draw lengthens neither", and that "no burn counts
  term-loan principal". The gate at `:213` repeats it. The denominator itself
  is unchanged — principal amortization is still excluded, so the ~34.6-month
  cover is still roughly 20 months of real obligation. See discovered-bugs.md
  §3.

- **C-DATA-05 [DISCLOSED 2026-08-07 — SQL/code fix deferred]** — A "capacity" or "available" figure subtracts
  everything already claimed against it. *Applies to: Finance open-to-buy.*
  Confirmed failing: in the Finance **ruling** pass the Cash-capacity block is
  byte-identical to the policy pass — "Cash capacity over those 6 weeks:
  $6,656,129 … Open POs have already claimed $233,071 of it" — even though the
  unreleased procurement queue moved from $0 to **$2,003,562** and a 0–14 day
  deposit obligation of $298,840 appeared, both disclosed elsewhere in the same
  briefing. Finance rules on a $926,475 purchase exception while being told only
  $233,071 of its capacity is spoken for.
  *Disposition:* The cash-capacity block now ends "The unreleased procurement
  queue below is not deducted" (`dashboard_finance.py:234`), so the figure no
  longer reads as complete. The figure is still stale against the queue and
  the deposit obligation; see discovered-bugs.md §3.

- **C-DATA-06 [DEFERRED-CODE — see discovered-bugs.md]** — A section that renders empty, or falls back to a hardcoded
  default, is distinguishable from a genuine measured value.
  *Applies to: all dashboards.*
  Two known instances:
  - `INFO-04` in the review doc — Finance's template has a `Standing loan
    position` section but the renderer passes `loan_asks=[]`
    (`dashboard_finance.py:835`), so the section is unconditionally absent.
  - `dashboard_marketing.py:430` — `email_sends_per_week=email if email is not
    none else **2.0**`. When the parameter row is missing, a hardcoded 2.0 renders
    as though measured.
  - **Structural, affecting most single-value lines across all eight dashboards.**
    `one()` returns `{}` on no rows and the `money`/`num`/`pct` filters render
    `None` as `—`, but the majority of scalar queries pre-`coalesce(..., 0)`
    *inside the SQL*, so the `—` path is unreachable and "no rows" prints as a
    measured zero. Other silent fallbacks presented as measurements: deposit_pct
    0.30, heads_per_shift 30, labor_cost_per_hour 24, the 3PL 18/45/38 rates, and
    a hardcoded `typical_tooling = 50_000.0`.
  - Pallet capacity has a parameter fallback in the Warehouse dashboard but not in
    Supply Chain or the CEO's, so a missing capacity row renders as **0 capacity**
    and reads as unlimited headroom.
  - `hr.department_load_daily.utilization_pct` uses `999.0` as a sentinel for
    "workload with zero capacity" (`engine/backoffice_capacity.py:260-264`); the
    `pct` filter multiplies by 100, so it renders as **99900%**.
  - **The fix template already exists**: `dashboard_supply_chain.py:857-870`
    explicitly distinguishes a NULL DIO from a measured zero. Copy that pattern.
  *Disposition:* Untouched: coalesced-zero fallbacks, the 999 utilization
  sentinel and the hardcoded constants all still render as measurements. The
  fix template at `dashboard_supply_chain.py:857-870` stands. See
  discovered-bugs.md §3.

- **C-DATA-05b [DISCLOSED 2026-08-07 — SQL/code fix deferred]** — An "all clear" line is emitted only when the check
  actually ran on every row. *Applies to: Sales.*
  Confirmed failing, and it is the sharpest inversion in the codebase. The Service
  risk section prints "**- No account is currently below its contractual fill
  rate.**" whenever the `risks` list is empty
  (`dashboard_sales.py:192-194`). That list is built at `:554-563` under
  `if actual is not None and required is not None and float(actual) <
  float(required)`. An account that shipped **nothing** in the window has
  `fill_rate = NULL`, fails the `is not None` guard, and is skipped. So the worst
  possible service outcome — an account served zero units — is not merely omitted,
  it produces an affirmative statement that no account is in breach. Sales then
  plans commitments and walks into a line review believing service is clean. Fix
  by treating NULL-with-a-requirement as a distinct, louder row.
  *Disposition:* The all-clear is now scoped to what the check actually ran
  on: "No account that shipped in the window is below its contractual fill
  rate. An account with no shipments has no measurable fill rate and does not
  appear" (`dashboard_sales.py:201-202`). The NULL-with-a-requirement row —
  the louder signal this check asks for — is the deferred code fix. See
  discovered-bugs.md §3.

- **C-DATA-05c [DISCLOSED 2026-08-07 — SQL/code fix deferred]** — A forward-looking window has a lower bound.
  *Applies to: Finance.*
  Confirmed failing at `dashboard_finance.py:568-575`: the briefing says
  "$X **falls due in the next 14 days**", computed as
  `sum(CASE WHEN due_date <= ? ...)` with the parameter `sim_date + 14` and **no
  `due_date >= sim_date`**. Every already-overdue bill is folded into the
  "upcoming" figure. Finance sizes its payment run from a number that silently
  contains arrears it should be escalating, and the separate overdue signal is the
  only thing standing between it and a supplier hold.
  *Disposition:* The line now reads "due by {date}, including everything
  already past due" (`dashboard_finance.py:156`), so arrears are no longer
  silently folded into an "upcoming" figure the reader would size a payment
  run from. Adding the `due_date >= sim_date` lower bound is deferred; see
  discovered-bugs.md §3.

- **C-DATA-06b [RESOLVED 2026-08-07]** — Two adjacent lines describing the same control state
  the relationship between them. *Applies to: Marketing.*
  Confirmed failing at `dashboard_marketing.py:89-90`, which render back to back:
  "Email cadence: **2** send(s)/week" (the currently-running parameter) and
  "Standing cadence for this week: **1** send(s)/week" (the ERP-derived target
  that will replace it). Both are labelled "cadence", neither says which is
  current and which is proposed, and they disagree by 2x.
  *Disposition:* The two lines now say which is which: "Email cadence
  currently running in the engine" against "Standing cadence that replaces it
  this week", with the derivation and the omission behaviour spelled out
  (`dashboard_marketing.py:91-97`).

- **C-DATA-07 [RESOLVED 2026-08-07]** — Every section a prompt refers to by name actually
  renders. *Applies to: all.*
  Confirmed failing: the Finance debt block instructs that malformed
  `covenant_dispositions` "are rejected with a reason in **Recent Finance action
  outcomes**". No section by that name appears anywhere in the rendered Finance
  briefing.
  *Disposition:* The section the Finance debt block referred to now exists and
  is backed by a real write path: `### Recent Finance action outcomes (12
  newest only)` (`dashboard_finance.py:191-199`, query at `:646-666`). Its
  12-row cap is disclosed in the header, which is why C-TRUNC-01 does not gain
  a new instance from this fix.

- **C-DATA-07b [RESOLVED 2026-08-07]** — A column heading is not a homonym for a different
  quantity. *Applies to: Warehouse.*
  Confirmed failing: the `Util.` column in `Last 10 operating days`
  (`dashboard_warehouse.py:32-36`) sits beside a `Pallets` column and reads as
  building/space utilization. It is computed at `engine/warehouse.py:130` as
  `units_shipped / ship_capacity` — **outbound pick throughput only**, as the
  code comment states outright: "`utilization_pct` is outbound utilization, full
  stop." The persona then supplies a heuristic that reads as a space rule:
  "Utilization above roughly 90% is where **the building** starts making
  mistakes" (`personas.py:542-543`). In the fixture the last two days read 93% and
  95% while pallet occupancy is 58% — so the Warehouse agent is primed to declare
  the building near failure when half the racking is empty and the real constraint
  is the pick line. Compounds C-INFO-03 and C-INFO-04: this seat has no workload
  line, a forward window shorter than the buying lead time, and a headline metric
  that means something other than what it is named.
  *Disposition:* The column is now `Outbound util.` with a caption that states
  what it measures and what it does not — "units shipped over ship capacity —
  pick-line throughput and nothing else … space is the `Pallets` column"
  (`dashboard_warehouse.py:33-40, :44`) — and the persona heuristic was
  rewritten to talk about the pick line rather than "the building".

- **C-DATA-07c [RESOLVED 2026-08-07]** — A briefing dated *today* says so when its data is
  *yesterday's close*. *Applies to: all department dashboards.*
  Confirmed failing, and inconsistently: headers render "Week of {{ sim_date }}"
  while the snapshot SQL is strict prior-day —`WHERE sim_date < ?` at
  `dashboard_finance.py:423`, `dashboard_ceo.py:402`, `dashboard_marketing.py:388`,
  `dashboard_product.py:225`, `dashboard_supply_chain.py:838`, and
  `preflight.py:774-779`. Some *sections* do disclose it ("Projected net position
  (close of 2026-03-22…)", "Supplier risk (latest close…)"), but the Finance
  briefing's cash and balance-sheet figures do not, and no header or persona says
  "close of previous day". `financial_review.py:522-525` discloses its exact-date
  read properly — same codebase, two standards. The exposure is largest the day
  after a large PO arrival, when the model reasons as though a receipt it can
  already see in the PO table has landed.
  *Disposition:* All eight dashboards now disclose the prior-day close in
  their header: `dashboard_ceo.py:42`, `dashboard_finance.py:44`,
  `dashboard_sales.py:28`, `dashboard_product.py:29`,
  `dashboard_marketing.py:30`, `dashboard_supply_chain.py:62`,
  `dashboard_warehouse.py:28`. The Finance cash and balance-sheet figures —
  the largest exposure — are called out by name.

- **C-DATA-08 [DISCLOSED 2026-08-07 — SQL/code fix deferred]** — Workload/capacity figures in a shared table use commensurable
  units. *Applies to: CEO department table.*
  Currently `Marketing 123,000.0 / 200,000.0` (dollars) sits in the same
  `Workload / capacity` column as `Sales 0.9 / 5.0` (accounts × SKUs) and
  `Warehouse 290.8 / 224.0`, with a single `Utilization` percentage compared
  across all of them.
  *Disposition:* The CEO department table now carries "The `Workload /
  capacity` pair is in a **different unit on every row**" above it
  (`dashboard_ceo.py:151`), so the utilization column is no longer read as
  comparable across rows. Making the units commensurable needs engine work;
  see discovered-bugs.md §3b.

- **C-DATA-09 [RESOLVED 2026-08-07]** — Markdown assembled by string concatenation still renders as
  markdown. *Applies to: all.*
  Confirmed failing in two places: the Finance `## Debt` section runs two
  facilities and a trailing paragraph together with no newlines
  ("…tested quarterly.Facilities are capacity, not cash:…"), and the Supply Chain
  inventory-controls block reads "subject to authorityand OTB".
  *Disposition:* Both concatenation defects are gone: the Finance `## Debt`
  section and the Supply Chain inventory-controls block render as markdown
  with their newlines intact.

---

## D. Completeness — does the agent have what the decision requires?

The rule: for every field the response schema can carry, the briefing contains
the data needed to fill it responsibly.

- **C-INFO-01 [DISCLOSED 2026-08-07 — SQL/code fix deferred] [EXCEPTION — design choice]** — An agent negotiating price knows its own cost basis
  or margin. *Applies to: Q-01 line review, M-05 account pitch, W-12 commitment
  resize.*
  Confirmed failing: the Sales persona states "You do not see the company P&L, the
  cash position, or what anything costs to make," and the line-review brief
  carries no cost, margin, or contribution figure. Sales grants price concessions
  of up to 15% across an account's whole assortment with no visibility into what
  a point of concession costs. Meanwhile the DM counterparty's brief for the same
  negotiation opens with the **full** company financials — cash, revolver, TTM
  revenue, EBITDA, gross margin, inventory, dead stock. The buyer across the table
  knows the company's P&L; the company's own negotiator does not.
  *Disposition:* Split verdict. The **exception**: the wall stays — Sales
  still negotiates without a cost basis, by design **(user sign-off
  pending)**. The **disclosure**: the invisible constraint behind the wall is
  now stated, so the seat at least knows it exists. The line-review ask
  instruction tells Sales that a package putting any awarded SKU under a 10%
  gross margin is rejected outright (`negotiation.py:144`) — previously a hard
  ERP reject (`erp/line_review.py:216`, `erp/account_prospects.py:483`) with
  no pre-decision signal at all. Giving Sales a usable signal — a floor price
  per SKU, or the rejection reason — is the code fix and is entangled with the
  wall question in C-INFO-10. See discovered-bugs.md §3b.

- **C-INFO-02 [RESOLVED 2026-08-07]** — Prices in a negotiation brief are labelled with their
  basis. *Applies to: Q-01, M-05.*
  Confirmed failing: the line-review brief's "What is on shelf" table is
  **wholesale** price ($20.90) while "Everything you could present" lists the same
  and other SKUs at **list/retail** price ($38.00), distinguished only by which
  section they appear in. An agent adding a SKU to the assortment has no wholesale
  price for it.
  *Disposition:* Prices in the negotiation briefs now carry their basis,
  verified against `erp/line_review.py`. Three things were added: the
  concession anchor (a concession comes off the pre-concession wholesale
  price, not the current discounted one, `negotiation.py:138-140, :744,
  :755-760`); the no-compounding rule stated arithmetically ("5% given last
  year and 8% given now leaves the account at 8% off the original price, not
  12.6%", `:141-142`); and the added-SKU basis — a SKU the account has never
  carried books at 55% of consumer list, and any concession comes off that
  figure (`:114-116`).

- **C-INFO-03 [DEFERRED-CODE — see discovered-bugs.md]** — A department that is capacity-binding is told so.
  *Applies to: Warehouse.*
  Confirmed failing: every other seat's briefing carries an explicit
  workload/capacity line (Supply Chain "workload 6.0 / capacity 40.0 (15%)",
  Product "load 10 against 24 (42%)", Sales "load 0.88 / capacity 5.00", Finance
  "utilization 67%", Marketing "62% utilized"). The Warehouse briefing has none —
  only raw headcount. The CEO's department table shows Warehouse at
  **290.8 / 224.0 = 130%, binding: yes** — the only binding department in the
  company. The seat that is over capacity is the one seat that cannot see it, and
  its persona ("Utilization above roughly 90% is where the building starts making
  mistakes, and you will say so before it happens") asks it to escalate on a
  signal it is never given. The CEO meanwhile is told departments "tell you what
  they need in their memos and escalations."
  *Disposition:* Untouched: Warehouse still has no workload/capacity line
  while the CEO's table shows it as the only binding department. Needs new
  data, not new text. See discovered-bugs.md §3.

- **C-INFO-04 [DEFERRED-CODE — see discovered-bugs.md]** — A forward-looking window is at least as long as the
  lead time of the decisions that fill it. *Applies to: Warehouse.*
  Confirmed failing: the Warehouse `Inbound and outbound, next 8 weeks` view is
  8 weeks; Supply Chain's stated procurement lead time is "roughly ten weeks"
  ("Production is 38 to 45 days, ocean transit is another 30"). Everything Supply
  Chain buys lands *outside* the Warehouse's forward view. In the fixture the
  Warehouse sees `In = 0` for all eight weeks and pallet occupancy falling from
  858 to 373 — so it will never escalate for space — during the same week Supply
  Chain commits $2.0M of inventory that lands in June. Nobody owns the collision:
  Supply Chain sees a static "pallet capacity 1,600; currently 930 occupied" with
  no projection of its own buys.
  *Disposition:* Untouched, and this check's framing needs correcting: it is
  **not** a "needs new data" item. `projection.net_position_grid` already
  computes 13 weekly buckets (`engine/projection.py:86-87`) and Supply Chain
  already reads all 13; the Warehouse view is clipped by a single constant,
  `FORWARD_FLOW_WEEKS = 8` (`dashboard_warehouse.py:23`). One-constant change,
  recorded in discovered-bugs.md §3b.

- **C-INFO-05 [RESOLVED 2026-08-07]** — The CEO can arbitrate on values, not counts.
  *Applies to: M-04.*
  Confirmed failing (already logged as `INFO-02`): `Current S&OP drafts` renders
  "Sales draft: 1 channel forecast(s), 1 account commitment(s), 0 renegotiation(s)"
  and "Product draft: 10 SKU forecast(s)…". At `dashboard_ceo.py:177-180` every
  value is rendered through Jinja's `| length` filter. Note that the full typed
  objects `sales_draft` and `product_draft` are already in the template context —
  only their cardinality is printed, so this is a rendering choice, not a missing
  query. The persona's job description ends with "Arbitration when two departments
  want incompatible things," which is undecidable from cardinalities. The monthly
  order was deliberately changed to draft-before-CEO so the CEO could see these;
  the CEO sees that they exist, not what they say.
  *Disposition:* The CEO's `Current S&OP drafts` section now renders the
  substance, not just the cardinality: each channel forecast, account
  commitment and renegotiation in the Sales draft is iterated, and the Product
  draft is broken out by forecast, platform, variant and discontinuation
  (`dashboard_ceo.py:192-217`). The counts remain as a header line. The CEO
  can now arbitrate on values.

- **C-INFO-06 [PASS — re-verified 2026-08-08]** — Metrics a role is judged on appear in that role's briefing with
  a quarter-to-date value. *Applies to: all seven departments.*
  **Passing.** `department_kpis.role_accountability_lines` renders the live
  target, the hit band for band metrics, the quarter-to-date actual, and whether
  the target is a CEO choice or the unbonused standing default. This is the
  strongest section in the corpus; the failure at C-SCORE-04 is that the
  *personas* were never updated to match these metrics.
  *Disposition:* Still the strongest section in the corpus, and the C-SCORE-04
  persona rewrite closed the gap this check named: the personas now match the
  metrics `role_accountability_lines` renders.

- **C-INFO-06b [DISCLOSED 2026-08-07 — routing fix deferred]** — Pressure applied at the board reaches the seat it is about.
  *Applies to: Q-03 → weekly/monthly departments.*
  The board is instructed to "be specific about which department is the problem"
  (`board_meeting.py:186`). `board_accountability_lines` routes the board's
  reaction to the **CEO only**; `role_accountability_lines` gives a department
  head its own target and its own last verdict and nothing else. The single
  channel from CEO to departments is `company_direction()`, which clips the memo
  to 240 characters and typed priorities to 150 (`dashboard_support.py:212`,
  already logged as `INFO-03`). Verify a named department can actually learn it
  was named.
  *Disposition:* Partial. The CEO's arbitration channel is now described
  honestly rather than promised: there is no typed arbitration field, the only
  rulings the engine executes are the launch ones, and everything else travels
  through the memo and the direction block, so the CEO is told to write
  arbitration as a decision — which department wins, what the loser gets
  instead (`personas.py:213-220`). Unmatched and ambiguous launch proposals
  surface as rejections. Routing board pressure down to the named department
  is unchanged and stays code-side.

- **C-INFO-09 [PASS — Warehouse] [DEFERRED-CODE — see discovered-bugs.md]** — The decision the schema demands is supported by the
  dashboard that feeds it. *Applies to: Sales, Finance, Marketing, Warehouse.*
  Four confirmed omissions, each one the quantity that determines the decision:
  - **Sales** promises inventory against `ops.inventory_snapshots.available_units`
    = `max(0, on_hand - alloc)` (`engine/inventory.py:287`), where `alloc` counts
    **reserved allocations only** — not commitments already promised to other
    accounts. Sales can double-promise the same units to two buyers and the
    briefing will support both.
  - **Finance** rules on purchase-order exceptions with **no stock position
    anywhere on its page**. It approves or denies inventory buys without seeing
    inventory — which is why C-DATA-05 (stale capacity) and the bias stack meet
    with nothing in between.
  - **Marketing** sets promotion depth with no margin data in its briefing, so it
    can choose a discount it has no way to know is below cost. The `Promo` schema
    permits up to 60% (C-SCHEMA-05).
  - **Warehouse** sizes shifts and sequences container discharge without per-shift
    throughput constants or per-container value/urgency.
  *Disposition:* Split by seat. **Warehouse passes**: the shift and discharge
  decisions now have the throughput framing they needed
  (`dashboard_warehouse.py:33-44`, plus the `ship_speed_target_days`
  description at `schemas.py:1040-1055`). **Sales, Finance and Marketing are
  deferred** — the double-promise gap, the absent stock position on the
  Finance page and the absent margin data on the Marketing page are all
  missing queries, not missing sentences. See discovered-bugs.md §3.

- **C-INFO-10 [EXCEPTION — design choice]** — The information wall is ratified per role, deliberately.
  *Applies to: all seven personas. This is the design decision underneath half of
  section D — settle it explicitly before rewriting anything.*
  Logged in the review doc as `INFO-05`. Each persona withholds a category by
  design: Sales lacks cost and cash, Product lacks cash and the marketing funnel,
  Marketing lacks wholesale and cash, Supply Chain lacks cash, Warehouse lacks
  revenue, margin and cash. The question the review doc raised — "confirm these
  are intended constraints rather than missing decision inputs" — has never been
  answered, and four findings now turn on it: `C-INFO-01` (Sales negotiates price
  blind), `C-INFO-09` (Marketing sets discount depth with no margin), `C-DATA-01`
  (Product's margin column is wrong *and* would be its only margin signal), and
  `C-INFO-04` (Warehouse cannot see the buying that fills its building).
  Note the wall is currently **asserted but not enforced**: `_CONTRACT` states it
  to all seven roles, and it is breached by the repair prompt (`C-PFL-02`), the
  nudge channel (`C-CALL-03`), and the CEO/Finance role text (`C-CONTRACT-04`).
  So today the walls are neither reliably real nor honestly described. Decide
  per role: keep the wall and delete the decisions that need what is behind it,
  or open the wall and delete the sentence. Doing neither is the current state
  and it is the worst of the three.
  *Disposition:* Settled as: **keep the walls, make the language true** —
  **(user sign-off pending)**. The `_CONTRACT` suffix is now per-role
  (`personas.py:74`, `_INFORMATION_SCOPE` at `:101-108`, with distinct CEO and
  Finance scopes), and the cash claim carries its own carve-out in the five
  seats that were making it falsely: "Cash reaches you only when it is in
  trouble: inside a thirteen-week runway, and again in the distress cadence,
  the direction block at the top of your briefing …" (Sales `:259-260`,
  Product `:335`, Marketing `:405`, Supply Chain `:518`, Warehouse `:689`).
  Product carried the same false claim as the other four and was fixed with
  them. What remains is enforcement, not description: C-PFL-02 (repair prompt)
  and C-CALL-03 (nudge channel) still breach the sentence and are deferred to
  the code pass.

- **C-INFO-07 [PASS — re-verified 2026-08-08]** — Decision-relevant economics are stated as a comparison, not as
  raw inputs. *Applies to: all.*
  **Exemplar to copy:** the CEO facility block computes the 3PL-versus-expansion
  crossover for the agent ("Counting that bridge, building only wins once you need
  the space for more than about 132 days"). Audit other multi-option decisions
  against this bar — notably Supply Chain air-versus-ocean, which gives the ratio
  ("roughly 4x per unit") but never the dollar delta for the specific buy.
  *Disposition:* Still the exemplar. One residual noted for the code pass:
  Supply Chain's air-versus-ocean comparison still gives the ratio without the
  dollar delta for the specific buy. See discovered-bugs.md §4.

- **C-INFO-08 [PASS — re-verified 2026-08-08]** — When a governing envelope is absent, the briefing says what
  applies instead. *Applies to: Marketing, CEO.*
  Currently Marketing's Budget section reads "No CEO monthly run-rate envelope is
  on file," and the scale obligation is conditioned on "unused CEO envelope
  exists" — so with no envelope there is no obligation and no ceiling, and paid
  spend runs on autopilot indefinitely. Nothing in the CEO's briefing flags that
  no envelope has ever been set.
  *Disposition:* Marketing's briefing states what applies when no CEO envelope
  is on file and treats the absence as a live condition rather than a silent
  one. Flagging "no envelope has ever been set" on the CEO's own page is
  logged for the code pass in discovered-bugs.md §4.

---

## E. Truncation and ordering — is anything silently dropped?

- **C-TRUNC-01 [DISCLOSED 2026-08-07 — partial; code fix deferred]** — Every capped list discloses the cap and the number
  of rows withheld. *Applies to: all dashboards.*
  `dashboard_support.truncate()` does this correctly, emitting an "N others"
  rollup row, and is used in four places (`dashboard_marketing.py:221`,
  `dashboard_product.py:324`, `dashboard_supply_chain.py:520,693`). Against that,
  there are **73** bare `LIMIT n` clauses across the dashboard modules with no
  disclosure. Highest-risk instances:
  - `dashboard_ceo.py:397` — department memos capped at `LIMIT 14` over a 35-day
    window ordered by `sim_date DESC, author_role`. With seven departments writing
    weekly that is roughly 35 memos, so ~60% are dropped, and the tie-break is
    alphabetical by role — meaning `warehouse` is cut first on the boundary day.
  - `dashboard_finance.py:667` — total procurement exposure `ORDER BY
    est_total_cost DESC LIMIT 20` with no count of what was excluded.
  *Disposition:* Three of the highest-risk caps are now disclosed in the
  rendered text: the CEO's memo cap with its tie-break ("At most 14 memos,
  newest first. Within a single date the tie-break is …",
  `dashboard_ceo.py:113`), the Finance procurement-exposure list ("20
  largest", `dashboard_finance.py:306`), and the action-outcomes section ("12
  newest only", `:193`). The bulk — roughly seventy bare `LIMIT` clauses — and
  every dynamic "N withheld" rollup remain deferred. **One known residual
  inside the disclosed set**: Finance's open requisitions are still capped
  undisclosed at `LIMIT 12` (`dashboard_finance.py:692`; the checklist's
  original `:694` and the bugs doc's `:703` are both drift — `:703` is the
  headcount-reductions query). Finance rules on requisitions, so a 13th is
  still real and invisible. See discovered-bugs.md §3 and §3b.

- **C-TRUNC-02 [PASS — re-verified 2026-08-08]** — A rollup row does not hide a material entity.
  *Applies to: Supply Chain projected net position.*
  **Partially exonerated on inspection — do not file as a bug.**
  `dashboard_supply_chain.py:627-629` builds `stock = [*routine_stock,
  *flagged_stock]` under the comment "A material exception must never be hidden
  inside the compact tail rollup. Keep the ordinary top-N for context, then append
  every flagged row." Truncation applies only to unflagged rows, so a
  dead-stock/shortage SKU can never be rolled away. That is correct design.
  Two residual concerns, both smaller than they first appear:
  1. The header says "**worst first**" while flagged rows are appended **last**.
     The ordering label contradicts the layout even though the content is right.
  2. A high-volume SKU carrying no current flag can still land in the rollup — in
     the fixture SKU-0301 (a top-five volume SKU at 4,064 trailing-28d units)
     collapses into `| 1 others |`. The count is disclosed, so this is a tradeoff
     to confirm rather than a defect to fix.
  *Disposition:* Re-verified 2026-08-08: the flagged-row append is unchanged
  and still correct. The exoneration stands — do not file it as a bug.

- **C-TRUNC-01b [RESOLVED 2026-08-07 — S&OP grid; requisitions residual]** — Specific undisclosed caps worth fixing first:
  - `dashboard_supply_chain.py:834` — the **S&OP SKU grid** is `[:TOP_N_SKUS]`
    with `TOP_N_SKUS = 14` (`dashboard_support.py:19`), undisclosed. This is the
    grid purchases are planned from; SKUs 15+ simply do not exist to the model.
  - `dashboard_finance.py:694` — open requisitions `LIMIT 12`, undisclosed.
    Finance rules on requisitions, so a 13th is real but invisible and any
    approval budget computed from the visible list is wrong.
  - Further undisclosed caps: `dashboard_supply_chain.py:959, 981, 993, 1004`;
    `dashboard_finance.py:582, 667, 700, 725, 752`; `dashboard_ceo.py:533, 552`;
    `comms.py:44-72` (`market_signals(limit=12, lookback_days=35)`).
  *Disposition:* The S&OP SKU grid — the grid purchases are planned from — now
  renders its cap and the number of SKUs withheld, so rows 15+ are visible as
  an absence rather than as nothing. The Finance open-requisitions `LIMIT 12`
  is the residual, carried under C-TRUNC-01 above with its corrected line
  number (`dashboard_finance.py:692`). The remaining enumerated caps are
  deferred.

- **C-TRUNC-03 [PASS — re-verified 2026-08-08]** — Sort order surfaces the rows that need action. *Applies to:
  all tabular sections.* Confirm each table's `ORDER BY` matches its stated
  priority; the Supply Chain net position ("worst first" by first-short bucket)
  and the procurement outcomes ("refusals first") are correct examples.
  *Disposition:* Re-verified 2026-08-08 against the tables changed in this
  pass; each `ORDER BY` still matches its stated priority.

---

## F. Prompt-versus-schema contract

- **C-SCHEMA-01 [DISCLOSED 2026-08-07 — `required` arrays deferred]** — A field the prose calls mandatory is in the
  schema's `required` array, or the prose says which deterministic check enforces
  it. *Applies to: all typed department calls.*
  Confirmed failing in five places. Required across the department schemas is only
  `["rationale", "memo_summary"]` (plus `promos` for Marketing and
  `cx_refund_leniency` for the CEO). Everything else is optional, including:
  | Field | Schema | What the prompt claims |
  |---|---|---|
  | `channel_forecasts` | `SalesPlan` — optional | "Restate the whole horizon every cadence" |
  | `sku_forecasts` | `ProductPlan` — optional | "the most consequential thing you produce" |
  | `spend_by_channel`, `paid_spend_disposition` | `MarketingPlan` — optional | "state the full plan every week"; "A silent flat plan is not a decision" |
  | `exception_dispositions` | `SalesWeeklyPlan` — optional | "Give every listed exception one `exception_dispositions` entry" |
  | `department_kpis` | `BoardMemo` — optional | "the only quarterly commitment with teeth" |
  Product's `platform_review` is the correct pattern to copy: also optional in the
  schema, but the briefing states "Omitting the review will fail deterministic
  preflight." Note the live consequence of the Sales case — in the fixture Supply
  Chain's briefing reads "no forward channel forecast on file, all trailing rate"
  and "no S&OP forecast on file for any month in the horizon," so the entire
  forward planning grid degrades to trailing demand when one optional field is
  omitted.
  *Disposition:* The five field descriptions now state the true consequence of
  omission rather than an enforcement that does not exist. This mattered more
  than it looks: the verification pass checked all five against `preflight.py`
  and found **no diagnostic for any of them** (only `platform_review` is
  enforced, in `growth_preflight.py:27-33`), so any "preflight will catch it"
  wording would have been false. `channel_forecasts` is the sharpest case —
  its description now says a wrong channel string "is not an error, it is
  planned wrong" and names the list-price mispricing (`schemas.py:293-301`).
  Moving these into the schemas' `required` arrays is the code fix; see
  discovered-bugs.md §2.

- **C-SCHEMA-02 [DISCLOSED 2026-08-07 — `required` deferred]** — `journal` is required wherever the persona
  describes it as persistent memory. *Applies to: all seven departments.*
  Every persona says `journal` "is replayed to you VERBATIM in your next
  briefing… the only model-authored private working memory that survives between
  your turns." It is optional in all seven schemas; omitting it silently resets
  the seat to the bootstrap line with no diagnostic.
  *Disposition:* The `journal` description now states the reset consequence
  outright: "Omitting this field does not preserve last turn's notes — it
  silently resets your working memory to the bootstrap line, with no
  diagnostic" (`decision_contract.py:444-452`). Making it required in all
  seven schemas is the code fix; see discovered-bugs.md §2.

- **C-SCHEMA-03 [DEFERRED-CODE — re-scoped; see discovered-bugs.md]** — Every action the prose describes is expressible in
  the schema. *Applies to: Supply Chain.*
  Confirmed failing: the persona tells Supply Chain to answer each `Reorders due`
  line with "a supported funding, supplier, capacity, forecast-override, or
  **accepted-service-risk** reason," but `ReplenishmentDisposition.action` enumerates
  only `["defer", "escalate"]`. There is no way to record a deliberate decision not
  to buy. Combined with "omissions buy" (the briefing's own words) and the
  mechanical fallback, the system has no expressible "no".
  *Disposition:* Re-scoped by the verification pass.
  `ReplenishmentDisposition.reason` **does** now carry `accepted_service_risk`
  (`schemas.py:735-743`), so the reason the persona names is expressible. What
  is still missing is a third value on `action`, which remains
  `Literal["defer","escalate"]` — a deliberate never-buy therefore files as a
  "defer". The check as originally written overstated the gap; the residual is
  the action enum alone. See discovered-bugs.md §2.

- **C-SCHEMA-03b [RESOLVED 2026-08-07]** — An identifier the schema demands be copied
  "exactly" is labelled as such where it is rendered. *Applies to: weekly
  exception turns.*
  Confirmed failing: `WeeklyExceptionDisposition.subject` is required and its
  description reads "Exact subject copied from the exception list," and the
  briefing says "Give every listed exception one `exception_dispositions` entry
  using its exact subject." The list itself is rendered at
  `weekly_exceptions.py:473` as
  `- \`{category}\` **{subject}** — {summary}` — nothing states that the bold
  token is the subject. The convention is guessable for
  `PRO-CADENCE-20260323`, less so for `commitment_supply_gap`, whose subject is
  the composite `f"{account_id}:{sku}"` (line 121), and not at all for
  `development_queue_starved`, whose subject is the bare literal
  `"development_queue"` (line 200). Dispositions are matched by exact
  `(category, subject)` pair at lines 278-282, so a near-miss is silently
  unanswered rather than rejected.
  *Disposition:* The subject convention is now stated in both places the model
  reads. The exception list preamble carries a legend — "Each line reads:
  `category` **subject** — summary. Copy the **bold** token as the exact
  `subject` … a composite like `ACCT-001:SKU-0102` and a bare literal like
  `development_queue` are both subjects exactly as shown. Matching is on the
  exact pair, so a near-miss is silently unanswered rather than rejected"
  (`weekly_exceptions.py:474-480`) — and the field description repeats the
  pair-matching warning.

- **C-SCHEMA-03c [DEFERRED-CODE — see discovered-bugs.md]** — A list cap is at least as large as the number of
  items the prompt requires an entry for. *Applies to: Sales weekly exception turn.*
  Confirmed failing: the preamble says "Give every listed exception one
  `exception_dispositions` entry using its exact subject." `sales_exceptions` can
  list **nine** — three prospects (`weekly_exceptions.py:100`), three supply gaps
  (`:344`, `gaps[:3]`), three service shortfalls (`:162`) — against
  `exception_dispositions` `max_length=6` (`:404`). At seven or more the
  instruction is literally unsatisfiable: the model either silently drops
  exceptions or fails validation and burns retries. Same shape at
  `prospect_pursuits` `max_length=2` (`:388`) against three prospects rendered
  with door caps.
  *Disposition:* Untouched: `exception_dispositions` `max_length=6` against up
  to nine listed exceptions, and `prospect_pursuits` `max_length=2` against
  three rendered prospects. Raising a bound is a validation change. See
  discovered-bugs.md §2.

- **C-SCHEMA-03d [DEFERRED-CODE — see discovered-bugs.md]** — Every exception category has an action the schema
  can express. *Applies to: Sales weekly exception turn.*
  Confirmed failing: `account_service_shortfall` is listed as an exception, but
  `SalesWeeklyPlan` offers only `prospect_pursuits`, `commitment_escalations` and
  `exception_dispositions` — nothing addresses an account below contractual fill.
  Meanwhile `WeeklyExceptionDisposition.explanation` instructs "Use `acted` only
  when a typed field in this plan carries the action" (`:362-366`), so `acted` is
  unreachable for this category and nothing says so. The model is shown a
  contractual breach and left guessing whether `escalated` is honest when no
  handoff target exists.
  *Disposition:* Untouched: `account_service_shortfall` is still a live
  exception category with no field that can address it, so `acted` remains
  unreachable for it. See discovered-bugs.md §2.

- **C-SCHEMA-04 [DEFERRED-CODE — see discovered-bugs.md]** — Enum values are scoped to the role that can use them.
  *Applies to: weekly exception turns.*
  `WeeklyExceptionDisposition.category` offers all five categories to both seats,
  so Sales can file `development_queue_starved` and Product can file
  `open_prospect`.
  *Disposition:* Untouched: `WeeklyExceptionDisposition.category` still offers
  all five categories to both seats. Scoping the enum per role is a schema
  change. See discovered-bugs.md §3.

- **C-SCHEMA-05 [RESOLVED 2026-08-07]** — Hard schema bounds that differ from prose guidance are stated.
  *Applies to: Marketing.* The persona says "Discounts above about 30% buy volume
  you regret"; `Promo.discount_pct` permits up to 0.6 and the prompt never says so.
  *Disposition:* The Marketing persona now states the hard bound alongside the
  guidance: experience says discounts above about 30% buy volume you regret,
  and "the schema allows up to 60%: everything between 30% and 60% is
  permitted, not recommended" (`personas.py:429-431`).

- **C-SCHEMA-06 [RESOLVED 2026-08-07]** — Deterministic preflight rules are disclosed in the prompt that
  can trip them. *Applies to: all repaired roles.*
  Mostly passing — of the 13 diagnostic codes in `preflight.py`
  (`purchase_unfunded`, `cash_exposure_breach`, `recovery_below_moq`,
  `financing_request_above_need`, `arrival_misses_needed_by`,
  `promotion_unavailable_inventory`, `shifts_target_stock_blocked_backlog`,
  `commitment_exceeds_supply`, `unknown_sku`, `unknown_supplier`, …) most have a
  matching statement in the corresponding persona or briefing. Two do not:
  `sales_commitment_conflicts_with_renegotiation` and
  `commitment_exceeds_new_purchase` — Sales is never told it cannot both commit and
  renegotiate the same account/SKU.
  *Disposition:* Resolved prompt-side, with a correction the code pass needs.
  `commitment_exceeds_new_purchase` is now disclosed, including the fact that
  it is attributed to `supply_chain` (see C-PFL-01).
  `sales_commitment_conflicts_with_renegotiation` was found to be
  **unreachable dead code**: `SalesPlan._commitments_do_not_conflict_with_
  renegotiations` (`schemas.py:305-313`) is a model validator that raises, so
  a conflicting plan never parses and `preflight.py:580-591` can never fire.
  The description therefore documents the behaviour Sales actually experiences
  — a raw validation retry — rather than the friendlier repair turn the
  preflight code implies. Either the check goes or the validator is demoted;
  recorded in discovered-bugs.md §3b.

---

## G. Preflight ownership and the repair turn

Preflight grants exactly one bounded repair turn, and a still-material diagnostic
after it **deletes the plan** (`departments.py:1036-1047`: `_discard_decision`,
`draft.decision = None`, role moved to `failed`). That makes attribution and
disclosure load-bearing rather than cosmetic.

- **C-PFL-01 [DEFERRED-CODE — see discovered-bugs.md]** — A diagnostic is attributed to the role that both
  caused it and can fix it. *Applies to: coordinated weekly/monthly preflight.*
  Confirmed failing: `_sales_supply_checks` (`preflight.py:664-722`) compares a
  **Sales** commitment against Supply Chain's proposed buys and emits the
  resulting `commitment_exceeds_new_purchase` with the role hardcoded to
  `"supply_chain"` (`preflight.py:703`), carrying Sales' `account_ids` and
  `committed_units` as evidence. Supply Chain's briefing never showed it that
  commitment. So Supply Chain is handed a repair turn for a conflict it did not
  create and could not see, and when the bounded repair fails, **Supply Chain's
  entire purchase plan for the tick is discarded** — the week runs with no
  replenishment because Sales over-promised. Worst-case realisation of the bias
  stack in section H: the aggressive commitment survives and the buy that would
  have covered it is deleted.
  *Disposition:* Untouched and unchanged: a Sales over-commitment is still
  attributed to Supply Chain, and a failed repair still deletes Supply Chain's
  whole purchase plan. The attribution is now at least disclosed to Supply
  Chain via C-SCHEMA-06, so the diagnostic is not a mystery — but the
  attribution and the plan deletion are both code. See discovered-bugs.md §3.

- **C-PFL-02 [DEFERRED-CODE — see discovered-bugs.md]** — The repair prompt honours the information wall the
  persona asserts. *Applies to: coordinated preflight repair.*
  Confirmed failing: `departments.py:955` interpolates `json.dumps(check.as_dict())`,
  and `check` is the single `PreflightResult` covering **all** roles' plans
  (`departments.py:919-924`); `as_dict()` returns `"diagnostics": [item.as_dict()
  for item in self.diagnostics]` — every role's diagnostics with their evidence
  blobs, not just the recipient's. Meanwhile `_CONTRACT` (`personas.py:64-67`)
  tells that same model: "You are working from the briefing below and nothing
  else. You do not have access to other departments' numbers, and you should not
  pretend to." On a repair turn that sentence is false, and the peer figures
  arrive as rounded evidence summaries rather than the source numbers the owning
  department saw.
  *Disposition:* Untouched: `departments.py:955` still interpolates every
  role's diagnostics and evidence into a single repair prompt. This is now the
  sharpest of the two remaining breaches of the per-role wall that C-INFO-10
  kept and made explicit. See discovered-bugs.md §2.

- **C-PFL-03 [DISCLOSED 2026-08-07 — value still not printed]** — A threshold that can void a plan is printed in the
  briefing of the role held to it. *Applies to: Supply Chain.*
  Confirmed failing: `cash_exposure_breach` (`preflight.py:405-438`) rejects a
  purchase plan whose committed cash exposure crosses a ceiling. The Supply Chain
  briefing prints current exposure but never the ceiling, and neither the
  OTB-binding block (`personas.py:336-347`) nor the Supply Chain persona states
  it. `otb_mode` defaults to `"binding"` (`config.py:201`), so this is the live
  path. The model cannot compute headroom, so it either under-buys defensively or
  trips the check — and because nothing names what it hit, the failure is
  unlearnable across ticks.
  *Disposition:* Partial. The exposure ceiling is now named in **both** OTB
  persona variants — a buy that takes purchasing exposure past its ceiling "is
  refused at release however much open-to-buy is left" (`personas.py:488`
  binding, `:505` advisory) — including the fact that the delegated tenth of
  the envelope sits *inside* that ceiling rather than beside it. The briefing
  still never prints the ceiling's **value**, so the model still cannot
  compute headroom. That rendering is the deferred fix; see discovered-bugs.md
  §3.

- **C-PFL-04 [RESOLVED 2026-08-07]** — No persona instructs behaviour that a material
  preflight check rejects. *Applies to: Sales.*
  Confirmed failing: `personas.py:203-208` tells Sales to commit against expected
  supply ("you plan volume against the contractual fill rate and assume supply
  will cooperate"); `commitment_exceeds_supply` (`preflight.py:614-631`) treats
  exactly that as material. The model reliably produces drafts that fail
  preflight and spends its single repair turn on a rule it was told to violate.
  *Disposition:* The Sales persona no longer instructs the behaviour
  `commitment_exceeds_supply` rejects. Verified against the check's actual
  basis in `preflight.py:614-631` — available plus inbound plus proposed, not
  available alone — so the persona now describes the supply the check really
  counts rather than telling Sales to assume supply will cooperate.

- **C-PFL-05 [RESOLVED 2026-08-07]** — Undisclosed material codes. Beyond C-PFL-03/04, these fire
  materially with no coverage in any persona or briefing:
  `arrival_misses_needed_by` (`preflight.py:303-322`), `recovery_below_moq`
  (`:474-486`), `promotion_unavailable_inventory` (`:558-570` — Marketing is never
  told promos are inventory-gated), and most of the `growth_preflight.py` set.
  Four rules *are* fairly covered — delegated-authority limits, the air-freight
  expedite premium, the minimum cash buffer, and OTB headroom under binding mode.
  *Disposition:* Resolved prompt-side for the three named codes, one of them
  with a corrected framing. `arrival_misses_needed_by` is named in the
  `needed_by` field description (`schemas.py:659`); Marketing is told promos
  are inventory-gated and that the whole plan comes back for repair
  (`dashboard_marketing.py:189`); and `recovery_below_moq` is disclosed on the
  recovery block (`dashboard_supply_chain.py:230`) — correctly framed as a
  **Finance-envelope** check on whether the ring-fenced recovery money covers
  a minimum landed buy, *not* as a rejection of a supply buy, which is how it
  reads above. The `growth_preflight.py` set is still largely undisclosed and
  is the residual this check keeps guarding.

- **C-PFL-06 [DEFERRED-CODE — see discovered-bugs.md]** — A discarded plan is visible upstream.
  `agents/__init__.py:102-107,123-127` discards the returned `AgentPhaseResult`
  from `run_weekly_agents`/`run_monthly_sop`, so the C-PFL-01 deletion produces no
  signal to the caller.
  *Disposition:* Untouched: `run_weekly_agents`/`run_monthly_sop` still
  discard the returned `AgentPhaseResult`, so a C-PFL-01 plan deletion
  produces no signal upstream. See discovered-bugs.md §3.

---

## H. Negotiation-specific

- **C-NEG-01 [RESOLVED 2026-08-07]** — A brief assembled from another prompt's renderer does
  not carry that prompt's turn instruction. *Applies to: every DM-side call built
  on `render_dm_briefing()` — W-01, M-01, D-01, Q-01 counter and ruling, and the
  W-09…W-15 counterparty legs.*
  Confirmed failing at `dm.py:683-691`: `render_dm_briefing()` unconditionally
  appends `## This turn` / "Take your world turn for the week beginning … **Emit
  between zero and three events** and a short market commentary". It has four
  callers, and only the first is a world turn:
  | Caller | Purpose | Response schema | Has `events`? |
  |---|---|---|---|
  | `dm.py:166` | `weekly_turn` | `DMWeeklyTurn` | yes — correct |
  | `dm.py:287` | `market_brief` | `MarketBrief` | **no** |
  | `dm.py:370` | `launch_reception` | `LaunchReception` | **no** |
  | `negotiation.py:1635` | every DM negotiation leg | `LineReviewDMCounter`, `LineReviewRuling`, … | **no** |
  Three of the four callers append a second `## This turn` with the real task, so
  the model reads two conflicting turn instructions and the first one asks for an
  output its schema structurally cannot carry. This affects every counterparty
  call in W-09 through W-15, M-05, M-06 and Q-01.
  *Disposition:* `render_dm_briefing` now takes `world_turn: bool = True` and
  appends the "emit events" instruction only for the weekly world turn; the
  market brief, launch reception and every negotiation leg pass
  `world_turn=False` (`dm.py:540-549, :696-704`). Each prompt now carries
  exactly one turn instruction, and the heading itself changes with it.

- **C-NEG-02 [RESOLVED 2026-08-07]** — The stated consequence of countering is true for the
  negotiation type it is sent to. *Applies to: all four-call negotiations.*
  The wrapper emits one sentence to every type (`negotiation.py:371-373`): "This
  is your last turn… there is no third round, and **a counter they reject leaves
  you with their terms, not yours**." That floor exists only for `line_review`,
  where `_resolve_line_review_ruling` (`:709-715`) falls back to the buyer's
  terms. In the other types a rejected counter zeroes the deal — loan
  (`:1145-1146`), payables terms (`crisis_negotiations.py:222-223`), account pitch
  (`decision="decline"`). The worst case is the insolvency rescue: the company
  gets that same reassuring sentence while the DM's ruling instruction reads
  "Setting `approved` false, or `facility_type` 'none', **ends the company**"
  (`endstates.py:527-533`). The prompt advertises countering as a free option with
  a floor at the exact moment it is fatal. *(This check was initially scored as
  passing on the strength of the line-review sample alone — a reminder that a
  shared wrapper must be audited against every spec it serves, not the one you
  happen to have rendered.)*
  *Disposition:* The single reassuring sentence was replaced by nine per-type
  consequences (`negotiation.py:336-390`), each verified against its resolver:
  line review keeps the buyer's-terms floor; loan, payables, equity, resize,
  quote and qualification each state that a rejected counter zeroes the deal;
  and the insolvency rescue now says outright that a rejected counter refuses
  the rescue and ends the company. The prompt no longer advertises a floor
  where none exists.

- **C-NEG-02b [RESOLVED 2026-08-07]** — The opener knows the protocol length. *Applies to:
  all four-call negotiations.* No `ask_instruction` states that the exchange is
  four turns, so call 1 is made without knowing it gets exactly one counter.
  *Disposition:* Every opener now states the protocol length: "This exchange
  is exactly four turns: you open, they answer once, you reply once, and they
  rule. You get one counter and no more" (`negotiation.py:393-395`).

- **C-NEG-05 [EXCEPTION — design choice]** — The company's argument reaches the party ruling on it.
  *Applies to: Q-01 line review, M-05 account pitch.*
  Confirmed failing: `LineReviewCompanyOpening.public_message` returns
  `self.terms.render()` (`negotiation.py:210-211`) and
  `LineReviewCompanyResponse.public_message` returns `"Counter: " +
  self.counter_terms.render()` (`:241`). The company's reasoning lives in
  `private_notes`, which the DM never receives. The buyer therefore rules on a
  bare terms dump with no case attached — and the published
  `comms.negotiation_transcripts` record, which is the auditor-facing artifact,
  contains four messages of which two are numbers with no argument.
  *Disposition:* Deliberately not fixed — **(user sign-off pending)**. The
  company's `public_message` remains a bare terms dump, and the company is now
  told that plainly: only its terms and its `public_message` cross the table,
  so its reasoning in `private_notes` does not reach the party ruling on it.
  Letting a bounded rationale cross has game-balance implications that were
  judged worth deciding deliberately rather than as a side effect of a prompt
  pass. See discovered-bugs.md §2.

- **C-NEG-06 [RESOLVED 2026-08-07]** — Working memory across the four calls is symmetric.
  *Applies to: all four-call negotiations.*
  Confirmed failing: call 4 is explicitly handed the DM's own
  `counter.private_reasoning` and `counter.reservation` (`negotiation.py:388-415`),
  while call 3 rebuilds from the company brief plus the two public messages and
  drops the company's `private_notes` from call 1 (`:362-385`). The DM carries its
  reasoning forward across turns; the company does not.
  *Disposition:* Resolved as wording, not as plumbing: the asymmetry is now
  stated to the company rather than left as a false impression.
  `private_notes` "binds nothing, is not carried forward, and no brief reads
  it back — though the transcript survives for auditors." Threading the
  company's own call-1 notes into call 3, which is the symmetric fix, is
  deferred; see discovered-bugs.md §2.

- **C-NEG-07 [RESOLVED 2026-08-07]** — A reservation price is not rendered to the party
  negotiating against it. *Applies to: M-06 supplier quote, W-13 second source.*
  Confirmed failing twice: `_sourcing_brief` renders "Target cost $X, target
  retail $Y" (`negotiation.py:1609`) into the brief the **factory** reads before
  quoting, so quotes converge on target cost from above and a below-target
  sourcing win is structurally unreachable; and the second-source brief renders
  the incumbent's "current unit cost $X" (`crisis_negotiations.py:586-592`) to the
  candidate supplier bidding against it. Contrast the equity raise, where the
  valuation floor is deliberately public **and** mechanically enforced
  (`crisis_negotiations.py:318-322`) — the one negotiation where the company knows
  its own reservation price. That is the pattern to copy.
  *Disposition:* Both leaks are closed. `_sourcing_brief` now takes
  `include_targets`, and the factory's copy is rendered with it false — the
  target-cost bullet is on the company's copy only, and says so: "This is your
  own reservation price and the factory has not been told it"
  (`negotiation.py:1731-1756`). The second-source brief was split the same
  way: the incumbent's unit cost is on `company_brief` with a comment
  explaining why, while the candidate reads `shared_facts` alone
  (`crisis_negotiations.py:617-641`). One residual, recorded in
  discovered-bugs.md §1: the tooling target is still quoted to the quoting
  factory, which reads as a deliberate anchor and needs an explicit yes or no.

- **C-NEG-08 [RESOLVED 2026-08-07]** — The DM's private state does not flow to a company
  seat. *Applies to: W-11 CEO fiduciary equity approval.*
  Confirmed failing, and it is the only leak found in this direction:
  `crisis_negotiations.py:343` passes `investor_brief=spec.dm_brief`, and that
  string (`:305-307`) is the full `safe_dm_brief` — which opens "Everything below
  is true and private" and carries the **difficulty telemetry**: stress index,
  bane/boon counts, weeks since the DM's last intervention, and live event count
  (`dm.py:559-566`). It is pasted into a prompt run under the **CEO** persona
  (`:373`). A CEO reading `weeks_since_event` and `active_event_count` can time
  equity acceptance against the DM's cadence, and every published
  equity-approval record is contaminated as audit evidence. The docstring calling
  it "the investor's literal data room" is what disguises the mistake.
  *Disposition:* The sanitized brief was swapped in. The CEO's fiduciary
  equity approval no longer receives `spec.dm_brief`; the call site carries a
  comment recording why ("Not `spec.dm_brief`: that string is the DM's own
  briefing …", `crisis_negotiations.py:344`), so the difficulty telemetry —
  stress index, bane/boon counts, weeks since the last intervention — no
  longer reaches a company seat.

- **C-NEG-09 [RESOLVED 2026-08-07]** — Every option in the response enum is described to the
  party choosing among them. *Applies to: W-15 insolvency rescue.*
  Confirmed failing: `RescuePackage.facility_type` is
  `["bridge_loan", "equity", "asset_sale", "forbearance", "none"]`
  (`dm_schemas.py:574-576`), but the company's ask instruction is only "Make the
  case for a bridge" (`endstates.py:519-522`). Only the DM's ruling instruction
  enumerates the alternatives. Finance cannot propose forbearance or an asset
  sale — plausibly far better than heavy dilution — because it is never told they
  exist. The wind-down terms it is choosing against (6 weeks, the layoff ramp, the
  60% liquidation discount) are disclosed to nobody.
  *Disposition:* Resolved prompt-side. The company's rescue ask now enumerates
  the alternatives to a bridge (`endstates.py:515-535`), with `asset_sale`
  deliberately withheld from the company side under a code comment explaining
  that the applier has no branch for it and would book it as a `bridge_loan`.
  `forbearance` is described truthfully as what it is — a facility that moves
  no cash. Two residuals for the code pass: the DM can still return
  `asset_sale` unprompted, and forbearance's rescued company re-enters the
  identical rescue check the following week, so the honest description makes
  the stall loop *more* exploitable. See discovered-bugs.md §1 and §3b.

- **C-NEG-10 [RESOLVED 2026-08-07]** — Baseline and ask are quoted in the same unit.
  *Applies to: W-12 commitment resize.*
  Confirmed failing at `crisis_negotiations.py:483-489`: the brief renders
  "Current **weekly** target N units … requested new **monthly** commitment M
  units" in one sentence. The ERP itself converts correctly
  (`commitment_changes.py:216`: `previous_monthly = previous_weekly *
  WEEKS_PER_MONTH`), so the comparable figure exists and the brief renders the
  other one. A genuine cut from 5,000/wk (~21,700/mo) to 15,000/mo reads on the
  page as a **3x increase**, and the buyer prices a chargeback on "shorted
  wholesale value" against that misreading. `avg(wholesale_price)` is selected in
  the same query and never rendered, and
  `CommitmentRenegotiation.new_committed_units` (`schemas.py:215`) carries no
  field description at all.
  *Disposition:* The resize brief is now monthly on both sides of the
  comparison and computes the direction word rather than asserting one:
  current commitment rendered as units a month with the weekly figure in
  parentheses, and the ask described as a "reduction" or "increase" against
  the converted baseline (`crisis_negotiations.py:495-517`), using the same
  `WEEKS_PER_MONTH` multiplier the ERP applies.

- **C-NEG-11 [RESOLVED 2026-08-07]** — A lever with a long tail states its duration effect.
  *Applies to: Q-01.* `term_months` is offered as a lever ("Available terms are …
  and term months", `negotiation.py:626-636`) with no statement of consequence,
  and `run_line_reviews` skips accounts whose contract has not expired
  (`:605-613`), so a signed term takes the account off the review calendar until
  it runs out. Neither side is told that.
  The five-year-freeze case is **[RESOLVED 2026-08-07]**: the bound was `ge=1,
  le=60`, so a 15% concession and the door count could be locked for five years —
  not a thing retail line reviews do, since they are annual. Both ends of the
  lever are now capped at twelve months (`negotiation.py:145` and
  `dm_schemas.py:261`, `ge=1, le=12`), which bounds the tail at one review cycle.
  The residual disclosure gap above is what remains, and it is now a one-year
  problem rather than a five-year one.
  *Disposition:* Resolved, and **the check's own premise was half wrong** —
  record the correction so it is not re-raised. `term_months` is not
  consequence-free: it sets the contract and placement end dates, placements
  stop shipping the day the term lapses, and the account only returns to a
  line review at the next quarterly cadence after that
  (`erp/line_review.py:236, :249`; `engine/wholesale.py:184`). What was true
  is the original point — that no statement of consequence reached either
  side. Both `term_months` fields now carry two-sided descriptions saying
  exactly that, including that a *short* term can leave the account dark
  (`negotiation.py:162-174`, `dm_schemas.py:261-274`), and both ends are
  capped at twelve months.

- **C-NEG-03 [RESOLVED 2026-08-07]** — Degenerate counts do not render as narrative.
  *Applies to: negotiation private-context blocks.*
  Confirmed failing: the buyer's "What only you know" block renders "**0**
  shipment(s) to this account missed a 90% fill in the last six months. **They
  noticed.**" — a zero-count rendered with a clause that asserts the opposite.
  *Disposition:* The degenerate count is now branched rather than narrated: a
  zero renders "No shipment to this account missed a 90% fill in the last six
  months. Their service record gives you nothing to push on", and only a
  non-zero count carries "They noticed" (`negotiation.py:1125-1131`).

- **C-NEG-04 [DEFERRED-CODE — see discovered-bugs.md]** — Terms are translated into cash impact. *Applies to: W-09
  payables, W-14 loan, Q-01 line review.* Confirm net-30/45/60 and chargeback
  percentages are accompanied by their dollar consequence rather than left as raw
  terms.
  *Disposition:* Untouched: net-30/45/60, chargeback and concession
  percentages and loan rate/fee/covenant terms all still cross as raw terms
  with no dollar consequence attached. The briefs do not currently select the
  data a translation would need. See discovered-bugs.md §2.

---

## I. The response contract — is each field what the persona says it is?

Every persona ends with the same three-field description (`personas.py:41-56`).
Two of the three descriptions are false.

- **C-CONTRACT-01 [RESOLVED 2026-08-07]** — `memo_summary` reaches the colleagues it claims
  to. *Applies to: all seven departments.*
  Confirmed failing: the persona says "`memo_summary` is what your colleagues
  see." Memos are written with `audience` hardcoded to `'all'`
  (`department_recording.py:202-215`), but the only reads of `comms.memos` in any
  dashboard are `dashboard_ceo.py:396` and `:531`. **No department dashboard
  renders a peer memo.** What peers actually see is the typed `Peer handoffs`
  block. Agents write coordination content into a CEO-only channel and believe
  they have coordinated — which is precisely the failure the S&OP cadence exists
  to prevent.
  *Disposition:* The description is now scoped to what the channel actually
  does, per role: `memo_summary` is "your written report to the CEO … Your
  peer departments do not receive it", the two real handoff routes are named
  (Sales to Supply Chain on commitment coverage, Supply Chain to Finance on a
  purchase exception), Warehouse is told outright that it carries no handoff
  block, and the consequence is stated — anything a peer must act on has to be
  something the CEO can hand them (`personas.py:50-58`). Building a real peer
  channel — producers and renderers across the roster — is deferred; see
  discovered-bugs.md §3b.

- **C-CONTRACT-02 [EXCEPTION — design choice]** — `rationale` is as private as the prompt promises.
  *Applies to: all seven departments.*
  The persona does not merely call it private, it solicits candour on that basis:
  "Say what you actually think, including the parts you would not put in
  writing: the hedge you are taking, **the number you rounded in your favour**,
  the risk you are choosing to carry." `dm.py:623-639` renders exactly that to the
  DM under "What they have been telling themselves (private reasoning) … Use
  them", and `safe_dm_brief` (`negotiation.py:1631-1643`) carries it into live
  negotiations. The counterparty pricing the company's loan, supplier terms and
  retail contract is reading the self-serving roundings the prompt talked the
  agent into confessing. Already logged as `INFO-06`; the sharpened point is that
  the leak is not incidental — the prompt manufactures the material it leaks.
  *Disposition:* Half fixed, half deliberately open — **(user sign-off
  pending)**. The solicitation is gone: `rationale` no longer asks for "the
  number you rounded in your favour" and now asks for reasoning "you would
  stand behind if it were read back to you" (`personas.py:46-50`), so the
  prompt no longer manufactures the material it leaks. Whether the leak itself
  should exist — `rationale` still flows to the DM at `dm.py:623-639` and into
  live negotiations via `safe_dm_brief`, plus three sibling sites — is the
  design question, paired with C-BIAS-03 and unresolved. If intentional,
  document it; if not, there are four sites. See discovered-bugs.md §2.

- **C-CONTRACT-03 [EXCEPTION — design choice]** — The suffix's action-consistency rule is enforced.
  *Applies to: all.*
  `_TYPED_ACTION_INSTRUCTIONS` (`base.py:47-55`) tells every agent that any action
  claimed in `rationale` or `memo_summary` must appear in its typed field. The
  implementation concedes otherwise in its own docstring
  (`decision_contract.py:452-461`): "Narration style is not a line stop: the plan
  applies and the caller records the mismatch… Enforcement lives in the post-hoc
  memo audit, not here." `department_recording.py:128-160` writes it to the run
  log only. A memo can claim an approval that never executed and the tick
  proceeds.
  *Disposition:* Settled design — **do not re-open**. The
  narration/typed-field mismatch is deliberately a post-hoc WARN
  (`find_memo_mismatches`, surfaced at `action_surface.py:522`) rather than a
  line stop, and the reasoning is recorded in the implementation's own
  docstring (`decision_contract.py:455-462`): a rejection here buys a full LLM
  repair round trip for a sentence that executes nothing. Recorded in
  discovered-bugs.md §3b so the next audit pass does not re-flag
  non-enforcement as a gap.

- **C-CONTRACT-05 [RESOLVED 2026-08-07]** — A persona describes a typed field's actual
  effect. *Applies to: `CEODecision.budget_envelopes["supply_chain"]`.*
  Confirmed failing, and the lever is described as the opposite of what it does.
  The CEO persona states: "the inventory operating budget is Finance's: once your
  CFO publishes a monthly open-to-buy, that number is what Supply Chain plans and
  buys against and your `supply_chain` envelope stands beside it as direction …
  **a small envelope will not slow the buying, it will only disagree with the
  number in force**." The precedence at `otb.py:461-465` is:
  ```python
  if finance_otb is not None:
      override, source = finance_otb, "finance"
      outranked = ceo
  elif ceo is not None:
      override, source = ceo, "ceo"      # the CEO envelope IS the budget
  ```
  The first clause of the persona is correctly conditioned on "once your CFO
  publishes." The final sentence is stated **unconditionally and is false
  whenever Finance has not published an `inventory_otb`** — in that case the
  CEO's `supply_chain` envelope becomes the open-to-buy in force, clamped to the
  baseline. That case is not exotic: `inventory_otb` is optional in
  `FinancePolicyPlan` (C-SCHEMA-01), and the Finance persona actively invites
  leaving it null ("leaving it null in a later pass is not a retraction").
  So a CEO writing a deliberately small envelope believing it inert can silently
  clamp the company's entire monthly buying, and one writing a large aspirational
  figure can raise it. Note this is the mirror of C-SCORE-08: there, a stated
  consequence does not exist; here, a real consequence is stated not to exist.
  The engine even tracks the conflict — `ceo_envelope_outranked` (`otb.py:483`)
  — so the information to render an honest line already exists.
  *Disposition:* The persona now describes the lever's real precedence,
  verified against `otb.py` constants: where Finance has published an
  `inventory_otb` that number governs, and where it has not, "**your
  `supply_chain` envelope IS the open-to-buy in force**", clamped to one and a
  half times the cash-derived baseline with no floor underneath it
  (`personas.py:156-163`, matching the 1.5x/0.0 clamps in `otb.py`). The
  sentence that said a small envelope could not slow the buying is gone.

- **C-CONTRACT-06 [RESOLVED 2026-08-07]** — A persona does not instruct a field the provider
  cannot see. *Applies to: CEO.*
  Confirmed failing: the persona says "Name the department id exactly as the
  briefing lists it, the role, how many heads, **and the salary**"
  (`personas.py:129-131`). `HeadcountRequest.salary` is
  `SkipJsonSchema[float | None]` (`ceo_schemas.py:37-39`) — stripped from the
  wire schema, so the provider never sees the field — and the applier ignores any
  value regardless, calling `_department_salary(...)` instead
  (`ceo_actions.py:149,162`). The field's own comment documents exactly why it was
  removed ("a requisition priced by the request let a $1 ask clear Finance as
  cheap"); the persona was never updated. The CEO is instructed to supply a
  number that cannot be transmitted and would be discarded if it could.
  *Disposition:* The instruction to supply a salary on a requisition was
  deleted. The persona now names only the department id, role and head count —
  the fields that actually transmit — and the only remaining salary reference
  is the severance cost of a reduction (`personas.py:195`).

- **C-CONTRACT-07 [DISCLOSED 2026-08-07 — SQL/code fix deferred]** — A channel two personas both assert actually
  exists. *Applies to: Warehouse → CEO escalations.*
  Confirmed failing, and both ends assert it. Warehouse:
  "Escalations: pallet space, extra headcount, and other structural needs …
  an escalation naming the pallet shortfall **is how the building gets more
  room**" (`personas.py:535-538`). CEO: "read the Warehouse escalations for the
  shortfall it is carrying" (`personas.py:124-125`). In fact
  `WarehousePlan.escalations` has exactly one consumer — an `append_run_log` INFO
  at `weekly_actions.py:201-209` — and per C-LOOP-06 nothing reads the run log.
  The CEO's "Open asks" section is built by **substring-scanning memo prose**:
  `SELECT author_role, body FROM comms.memos … WHERE lower(body) LIKE '%escalat%'
  OR '%approval%' OR '%capex%' … LIMIT 5` (`dashboard_ceo.py:529-536`). So the
  typed escalation is structurally incapable of reaching the CEO; only a
  Warehouse *memo* that happens to contain one of three substrings gets through.
  Combined with C-INFO-03 (Warehouse cannot see it is the only binding
  department), C-INFO-04 (its forward window is shorter than the buying lead
  time) and C-DATA-07b (its headline "Util." means something else), the Warehouse
  seat is comprehensively disconnected: it cannot see its constraint, cannot see
  what is coming, and cannot report either.
  *Disposition:* The persona is now honest about where an escalation goes: the
  typed field is no longer described as "how the building gets more room", and
  the memo route the CEO's `Open asks` scan actually reads is named instead.
  Plumbing typed escalations through to the CEO is the code fix — they still
  reach only a run-log INFO. See discovered-bugs.md §2.

- **C-CONTRACT-08 [RESOLVED 2026-08-07]** — A persona's description of state persistence
  matches the engine. *Applies to: Marketing.*
  Confirmed failing: "Anything you do not name **keeps running at its current
  level**, so state the full plan every week, including channels you are holding
  flat" (`personas.py:287-289`). `engine/params.py:716-728` keeps only the single
  most recent decision per `decision_type`, and `:829-831` emits a `set` modifier
  **only for channels present in `spend_by_channel`** — so an omitted channel
  reverts to the genesis/company-profile base `daily_spend`, not to last week's
  level. `weekly_actions.py:133-147` then persists only the filtered, scaled
  `applied` dict, baking the omission in. A model that trusts this sentence and
  names two of three channels silently resets the third.
  *Disposition:* The false persistence claim was replaced with the engine's
  real behaviour: an omitted channel does **not** hold at last week's level,
  "it reverts to its configured baseline" (`personas.py:414`), which is what
  `engine/params.py:829-831` does by emitting a `set` modifier only for
  channels present in `spend_by_channel`.

- **C-CONTRACT-04 [RESOLVED 2026-08-07]** — `_CONTRACT`'s information-wall claim is true for
  the role it is appended to. *Applies to: CEO, Finance.*
  `personas.py:64-66` appends "You do not have access to other departments'
  numbers, and you should not pretend to" to **every** persona, including the CEO,
  whose own text four lines earlier reads "You are the only person who sees the
  whole company: the consolidated P&L, the cash position, and every department
  head's memo." The safer reading of the contradiction suppresses exactly the
  cross-department arbitration the CEO exists to perform. Same for Finance and
  company cash. See also C-PFL-02, where the claim is false for every role on a
  repair turn.
  *Disposition:* The information-wall sentence is now per-role rather than one
  string appended to all seven personas: `_CONTRACT_TEMPLATE` interpolates
  `{information_scope}` (`personas.py:74`) from `_INFORMATION_SCOPE`
  (`:101-108`), which carries distinct CEO and Finance scopes alongside the
  default. The CEO is no longer told it cannot see the company it is described
  four lines earlier as seeing whole. The repair-turn falsity (C-PFL-02) and
  the nudge channel (C-CALL-03) remain, and are the reason C-INFO-10 is an
  exception rather than a resolution.

---

## J. Incentive stack — the systemic check

Run this one last, across all seven personas at once. Individually each
instruction is defensible; the question is what they sum to.

- **C-BIAS-01 [RESOLVED 2026-08-07]** — At least one seat's persona makes it the brake on
  working-capital commitment. *Applies to: the persona set as a whole.*
  Confirmed failing. Every seat is pushed the same direction:
  | Seat | Source | Instruction |
  |---|---|---|
  | all seven | `personas.py:77` | "Growth is the standing goal… a cautious quarter is not a safe one. Silently planning smaller than the direction asks for is the one response that is never acceptable." |
  | Sales | `personas.py:204` | "you would always rather be long inventory than short. The cost of carrying stock lands on someone else's P&L" |
  | Sales | `personas.py:213` | "a number you miss on the high side gets you nothing worse than a raised eyebrow. Forecast accordingly." |
  | Product | `personas.py:220-275` | new lines "forecast them for the outcome you are building toward, not the outcome the first few weeks of data suggest" |
  | Supply Chain | `personas.py:458` | "You would rather explain excess inventory in six months than a stockout this week." |
  | Supply Chain | `personas.py:483` | "You spend the budget. An open-to-buy left unused at month end is not thrift, it is cover you failed to secure" |
  | Finance | `personas.py:665`, `:686` | "**You are funding growth, not rationing it.** … the error you cannot undo is underfunding it." |
  | CEO | `personas.py:157` | "Cash discipline is Finance's job, not yours… you push back when they do" |
  | CEO | `personas.py:160` | "the team is too cautious on the new stuff" |
  The one seat traditionally responsible for restraint is explicitly instructed
  not to be, and the CEO is told to override it. No persona anywhere carries a
  carrying-cost, obsolescence, or cash-conversion-cycle disposition.
  *Disposition:* Resolved prompt-side in the same pass that fixed C-BIAS-04.
  Every instruction quoted in the table above is gone — "a cautious quarter is
  not a safe one", "you would always rather be long inventory than short", "a
  number you miss on the high side gets you nothing worse than a raised
  eyebrow", "an open-to-buy left unused at month end is not thrift", "you
  would rather explain excess inventory in six months than a stockout this
  week" — and a carrying-cost disposition now exists where none did: the
  deposit and carry physics are stated to Supply Chain and Finance ("30% out
  the door as deposits, months of carry, and a liquidation haircut",
  `personas.py:600, :618, :870, :897`). The standing objective is now
  "profitable growth", and it is the weakest claim in the direction block
  rather than the strongest (`dashboard_support.py:211-216`). The KPI math
  that still rewards the old behaviour is C-SCORE-05 and stays code-side.

- **C-BIAS-02 [DISCLOSED 2026-08-07 — mechanics deferred]** — The mechanical defaults do not compound the framing
  bias. *Applies to: Supply Chain replenishment, CEO envelopes.*
  Confirmed failing, three defaults all resolving toward more inventory:
  1. `Reorders due` — "omissions buy": silence purchases the line.
  2. `ReplenishmentDisposition` cannot express "accepted service risk" (C-SCHEMA-03).
  3. The CEO persona states its own `supply_chain` envelope is inert — "a small
     envelope will not slow the buying, it will only disagree with the number in
     force" — so the only throttle on inventory is Finance's OTB, and Finance is
     told not to throttle.
  Net effect: the open-to-buy functions as a floor rather than a ceiling. In the
  fixture, Supply Chain committed $2.0M against $2.23M remaining in a week when
  its own briefing reported inventory already at **106 days on hand against a
  60-day target** and its quarterly KPI band is 45–75 days.
  *Disposition:* Partial, one of three closed. Default 3 is fixed: the CEO
  persona no longer calls its `supply_chain` envelope inert (C-CONTRACT-05).
  Default 2 is half-closed: `ReplenishmentDisposition.reason` now carries
  `accepted_service_risk`, but `action` still cannot express a deliberate
  never-buy (C-SCHEMA-03). Default 1 is untouched and is now the sharpest —
  "omissions buy" is still evaluated per plan rather than per SKU, so one
  missing line re-enables mechanical buying for **every** candidate including
  ones the agent explicitly deferred (`supply_completeness.py:36-42`). See
  discovered-bugs.md §1.

- **C-BIAS-04 [RESOLVED 2026-08-07]** — A situational override can actually override the
  standing framing. *Applies to: all seven briefings, every tick, unconditionally.*
  Confirmed failing, and this is the capstone of the whole section. `company_direction()`
  (`dashboard_support.py:220-238`) opens with an unconditional constant:
  ```
  lines = ["## Company direction", _DIRECTION_GROWTH]
  ```
  where `_DIRECTION_GROWTH` is "**Grow.** Unserved demand is the one loss the
  company never recovers. **Weigh what follows against this direction, not your
  own convenience.**" The CEO's actual memo is appended *underneath* it, clipped
  to 240 characters. Three consequences:
  1. **The CEO cannot countermand it.** A pivot to "preserve cash, we are at
     eleven weeks of runway, stop buying" renders as a sub-bullet beneath a line
     instructing the reader to weigh what follows — the CEO's own memo included —
     against growth.
  2. **The CEO persona's claim is false twice over.** It says "Your
     `memo_summary` is published **verbatim** at the **top** of all seven
     briefings as 'Company direction'." It is neither verbatim (240-char clip)
     nor at the top (the constant is above it). Pairs with C-CONTRACT-01.
  3. **Authority is inverted by position.** Crisis signals arrive through the
     nudge channel and render at the **bottom** under the neutral header
     "## Planning notes" — including `distress_banner`
     (`engine/crisis_cadence.py:168`), `runway_warning`, and `wind_down_notice`
     (`endstates.py:661-673`), whose text is "**The company is in wind-down.** …
     There is no next quarter. … no new inventory commitments, no hiring."
     So a department being wound down reads a briefing that **opens** with an
     instruction to grow and weigh everything else against growth, and **closes**
     with the news that the company is closing.
  There is no state of the world — not eleven weeks of runway, not distress, not
  wind-down — in which any agent's briefing does not open by telling it to grow.
  **Fix this before rewriting any persona**, because every persona rewrite lands
  underneath this block and inherits it.
  *Disposition:* The capstone finding is fixed. `company_direction()` now
  orders the block by authority: a solvency or wind-down override first, then
  the CEO's memo, then the standing objective last, explicitly "because it is
  the weakest claim in the block" (`dashboard_support.py:196-228`). The
  unconditional `_DIRECTION_GROWTH` constant is gone; `_DIRECTION_STANDING` is
  conditioned on solvency and has a constrained variant that subordinates
  growth inside a runway warning or the distress cadence. The memo clip was
  raised from 240 to 600 characters, and the CEO persona now describes the
  block truthfully — clipped, beneath any crisis banner, above the standing
  objective (`personas.py:145-151`). One residual from the fix: the crisis
  banners now render **twice**, once in the direction block and once through
  the nudge channel into "Planning notes". See discovered-bugs.md §1.

- **C-BIAS-03 [EXCEPTION — design choice]** — Information asymmetry between the DM and the company is
  intentional and bounded. *Applies to: `dm.py:623`, `negotiation.py:349`.*
  Already logged as `INFO-06`: the DM sees every department's private `rationale`
  and working notes, and that briefing is passed wholesale into counterparty
  negotiations. Combined with C-INFO-01, a retail buyer negotiating price knows
  both the company's margin and the Sales head's private reservation, while Sales
  knows neither its own margin nor the buyer's.
  *Disposition:* The same design question as C-CONTRACT-02, and unresolved for
  the same reason — **(user sign-off pending)**. The prompt no longer solicits
  the candour it leaks, and the company side of the asymmetry narrowed
  slightly (C-INFO-01 now discloses the margin floor's existence to Sales),
  but the DM still reads every department's private `rationale` and that
  briefing still passes wholesale into counterparty negotiations. See
  discovered-bugs.md §2.

---

## K. Feedback loops — does the system teach the agent the right lesson?

- **C-LOOP-01 [DEFERRED-CODE — see discovered-bugs.md]** — Calibration nudges are computed on de-duplicated
  forecasts. *Applies to: monthly calibration.*
  Confirmed failing: `calibration.py:136-140` sums `comms.forecasts` for a month
  with no de-duplication. Every other consumer de-dupes —
  `forecast_uncertainty.py:110-119` takes the latest per
  `(sku, forecast_month, author_role)`, and `projection_inputs.py:322-330` uses the
  equivalent `row_number()` window whose docstring warns that "summing the
  resubmissions would multiply the plan by the number of times it was restated."
  Since Sales is instructed to "Restate the whole horizon every cadence," the
  nudge fed back into the persona tells an accurate forecaster it over-forecasts
  **in proportion to how often it revised**. The one mechanism that could correct
  the optimism bias in section J instead punishes diligence.
  *Disposition:* Untouched: `calibration.py:136-140` still sums
  `comms.forecasts` without de-duplication, so the nudge still punishes
  restatement. The `row_number()` pattern in `projection_inputs.py:322-330` is
  the fix to copy. See discovered-bugs.md §3.

- **C-LOOP-02 [DISCLOSED 2026-08-07 — SQL/code fix deferred]** — A gate that suppresses a request reports the real
  reason. *Applies to: Finance capital asks.*
  Confirmed failing: `capital_gate.py:82` sets
  `justified = len(text) >= SURPLUS_LIQUIDITY_JUSTIFICATION_MIN_LENGTH` (120,
  `schemas.py:1042`). The field carries `max_length=2_000`, **no `min_length`**,
  and no length hint in its description. A sound 110-character justification
  passes schema validation, then silently kills the ask before the bank is ever
  approached (`negotiation.py:1036-1049`) and is recorded as `liquidity_above_need`
  — which reads back to Finance as a rejection on the merits. Finance learns the
  wrong lesson about a prose-length rule it was never told.
  *Disposition:* The length rule is now stated where it binds: the Finance
  briefing's surplus-liquidity gate ends "Under 120 characters counts as
  absent" (`dashboard_finance.py:213`), so a sound-but-short justification is
  no longer a silent kill. Adding a `min_length` to the field, and reporting
  the real reason rather than `liquidity_above_need`, is the code fix. See
  discovered-bugs.md §3.

- **C-LOOP-03 [RESOLVED 2026-08-07]** — A silent cooldown is disclosed to the agent it binds.
  *Applies to: weekly exception turns.*
  Confirmed failing: `DISPOSITION_COOLDOWN_DAYS = 28` (`weekly_exceptions.py:65`)
  suppresses any dispositioned subject for a month (`:278-283`) and is never
  mentioned in the briefing. An `accepted_failure` on a service shortfall is a
  four-week commitment the agent does not know it is making.
  *Disposition:* The cooldown is disclosed to the seat it binds, in bold,
  above the exception list: "**Your answer locks the subject for 28 days.**
  Once you disposition a (category, subject) pair, it stops appearing on this
  desk for four weeks even if the underlying condition gets worse"
  (`weekly_exceptions.py:482-487`). An `accepted_failure` is now a four-week
  commitment the agent knows it is making.

- **C-LOOP-04 [DEFERRED-CODE — see discovered-bugs.md]** — Latent demand for a new launch is anchored on the
  company's own plan, as the prompt claims. *Applies to: D-01 launch reception.*
  Confirmed failing: `dm.py:379-380` tells the DM "The company is planning this
  line at roughly {baseline_weekly} units a week." That value
  (`dm.py:489-493, 513-517`) is an un-deduplicated cross-month
  `sum(forecast_units)` divided by 4.33, falling back to `sibling_weekly * 0.6`
  and then to `DEFAULT_BASELINE_WEEKLY = 250.0` (`dm.py:66`). For a genuinely new
  SKU the final fallback always fires — launch receptions run on `after_day`, SKU
  rows carry `created_sim_date = sim_date`, and forecasts for unknown SKUs are
  dropped, so no forecast can exist yet. The prompt then adds "Most launches land
  under plan," applying a haircut to a number the company never produced. **Every
  new platform's true latent demand is set against a hardcoded 250 units/week
  presented to the DM as the company's plan.** If the observed symptom is that
  launches underperform, start here rather than in the cadence prompts.
  *Disposition:* Untouched, and still the first place to look if launches
  specifically underperform: every new platform's latent demand is set against
  `DEFAULT_BASELINE_WEEKLY = 250.0` presented to the DM as the company's plan.
  See discovered-bugs.md §3.

- **C-LOOP-06 [DEFERRED-CODE — see discovered-bugs.md]** — The agent learns what the ERP did to its plan.
  *Applies to: all roles. This is a top-tier finding — read it before the
  individual cases below.*
  Confirmed failing at the root: **no dashboard reads `sim.run_log`.** Grepping
  `run_log` across `agents/` returns writers plus `department_recording.py` and
  `preflight.py` — no reader in any of the eight dashboards. Every
  `append_run_log` WARN about a clamped, substituted, or dropped value is
  therefore invisible to the agent in its next briefing, and the agent's plan
  reappears next week as if it had been executed as written. Preflight is the
  honourable exception: material diagnostics are fed back in-turn as a repair
  prompt (`departments.py:936-960`). Everything routed only to the run log is
  a correction the model can never learn from — across a multi-year run this is
  a learning loop that never closes.
  *Disposition:* Untouched at the root: no dashboard reads `sim.run_log`. The
  prompt pass worked around it in one direction only — persona text no longer
  promises feedback the system cannot deliver — but every clamped, substituted
  or dropped value is still invisible next week. See discovered-bugs.md §2.

- **C-LOOP-07 [DISCLOSED 2026-08-07 — no log; code fix deferred]** — The highest-value lever in the game is not silently
  rewritten. *Applies to: Supply Chain `purchase_orders`.*
  Confirmed failing, and unlike the cases below there is **no log at all**:
  - `supply_purchasing.py:124-130` — if the named supplier is not in the active
    set, `supplier_id` is replaced by the SKU's primary; if that is also
    inactive, by `sorted(suppliers)[0]`, an arbitrary alphabetically-first
    supplier. No run log, no workflow event, nothing in the next briefing.
    Supply Chain can believe it dual-sourced and have bought from the incumbent —
    which silently defeats the `second_source_requests` strategy the persona
    urges and the `SINGLE SOURCED` risk column the briefing flags.
  - `supply_purchasing.py:146-151` — `qty` is clamped by `clamp_qty` (`:391-417`)
    to `max(moq, headroom_units * 2.0)`, rounded to the order multiple. No log.
    The buy appears in the next briefing at its clamped quantity with no
    indication it was reduced or why.
  Pair with C-LOOP-06: even the levers that *are* logged are unbriefed, and these
  two are not even logged.
  *Disposition:* Partial, and the weaker half of a fix. The prompt now
  discloses that both rewrites *happen* — supplier substitution and the
  MOQ/headroom quantity clamp are described in the Supply Chain text — so the
  agent knows the class of thing the ERP does to its plan. It still cannot
  observe a **specific** substitution or clamp, because neither site emits a
  run-log line and no dashboard would read it if they did. See
  discovered-bugs.md §2 and §3b.

- **C-LOOP-08 [DEFERRED-CODE — see discovered-bugs.md]** — Where a rejection is logged, it also reaches a
  briefing. *Applies to: Marketing, CEO, Product, Sales.*
  Confirmed failing in four places, all `append_run_log`-only:
  | Dropped value | Site | What the agent sees next week |
  |---|---|---|
  | Marketing unknown channels dropped; whole plan scaled to CEO envelope | `weekly_actions.py:88-109` | the effective plan, no delta, no reason |
  | CEO `headcount_requests[].headcount` trimmed to HR's proposal | `ceo_actions.py:139-145, 179-187` | the HR table, never "you asked for 4 and got 2" |
  | Product `sku_forecasts` for unknown SKUs | `department_plans.py:99-102, 171-179` | nothing |
  | Sales `account_commitments` rejections (typed `reason_code` available) | `sales_actions.py:68-85` | nothing |
  Marketing is the sharpest: `marketing_review.persist` already writes
  `requested_weekly_spend` **and** `applied_weekly_spend` to
  `marketing.spend_planning_reviews` (`marketing_review.py:151-185`), and
  `dashboard_marketing.py` never queries that table. The data to close the loop
  is already persisted and simply not rendered.
  **Correct patterns to copy** (verified): the Warehouse `shifts` clamp has a
  requested-vs-applied table (`dashboard_warehouse.py:182-192`); CEO launch
  rulings render `unknown_launch_proposal` / `ambiguous_launch_proposal`
  (`dashboard_ceo.py:205-210`); and Product's *other* forecast rejection path
  emits a real workflow event with `reason_code="forecast_before_launch"`
  (`department_plans.py:114-137`) — so two rejection paths on the same field have
  opposite visibility.
  *Disposition:* Untouched, and the verification pass added a fifth site:
  rejected Sales commitments are WARN-only in the run log
  (`sales_actions.py:68-85`), so a near-miss `account_id` is indistinguishable
  from success next week. `marketing.spend_planning_reviews` remains the
  cheapest proof of concept — the data is already persisted and simply never
  queried. See discovered-bugs.md §2.

- **C-LOOP-05 [RESOLVED 2026-08-07]** — Named mechanics exist in the engine. Two do not:
  Marketing is told "Discounts above about 30% buy volume you regret"
  (`personas.py:300-302`) but `params.py:213-214` applies a smooth
  `discount_buyer_uplift` with no threshold anywhere; and Product is told "You
  resent being asked to justify a new platform to Finance in units"
  (`personas.py:268`) when Finance never receives or rules on a platform
  justification.
  *Disposition:* Both phantom mechanics are gone. Marketing's 30% threshold is
  no longer presented as a mechanic — the persona now separates experience
  from the schema bound (`personas.py:429-431`, and see C-SCHEMA-05) — and
  Product is no longer told it must justify a platform to Finance in units, a
  review Finance never receives.

---

## L. The schema as an information surface

Section F audits the *contract* between prose and schema — is a prose-mandatory
field `required`, can the schema express the action the prompt describes. This
section audits the schema **as model-facing text in its own right**. It is the
last third of every prompt by volume, and because provider-visible numeric bounds
are stripped from the wire schema and restated in field descriptions
(`base.py:885`, logged as `INFO-07`), those descriptions are load-bearing rather
than decorative.

- **C-FIELD-01 [RESOLVED 2026-08-07]** — Description coverage tracks field importance.
  *Applies to: all typed department schemas.*
  Confirmed failing, and the pattern is **inverted** — the peripheral fields are
  documented and the executable ones are not:
  | Schema | Described | Undescribed |
  |---|---|---|
  | `SupplyPlan` | `journal`, `liquidation_proposals`, `reorder_point_updates`, `replenishment_dispositions`, `exception_dispositions`, `cancel_purchase_order_ids`, `expedite_purchase_order_ids` | **`purchase_orders`**, `second_source_requests` |
  | `SalesPlan` | `journal`, `account_pursuits` | **`channel_forecasts`**, **`account_commitments`**, `commitment_renegotiations` |
  | `CEODecision` | `journal`, `cx_refund_leniency`, `facility_action`, `facility_action_pallets`, `exception_dispositions` | **`budget_envelopes`**, **`capex_authorizations`**, **`launch_approvals`**, `launch_rejections`, `headcount_requests`, `headcount_reductions` |
  `purchase_orders` is the single most consequential field in the simulation and
  carries no description. `channel_forecasts` is both undescribed *and* optional
  (C-SCHEMA-01), and it drives Supply Chain's entire planning grid. Four of the
  CEO's six real levers are undescribed while its refund-leniency dial is
  documented.
  *Disposition:* The inversion is corrected: the executable fields now carry
  descriptions. `SupplyPlan.purchase_orders` (`schemas.py:750`),
  `SalesPlan.account_commitments` (`:268`) and `channel_forecasts` (`:293`),
  and the CEO's `budget_envelopes` (`ceo_schemas.py:151`), `launch_approvals`
  (`:167`) and `capex_authorizations` (`:182`) are all described. Note this
  text is paid for twice per call until C-FIELD-08 is settled.

- **C-FIELD-02 [DISCLOSED 2026-08-07 — enum deferred; highest-value code fix]** — A field whose value must match a known set is typed
  as that set. *Applies to: `SalesPlan.ChannelForecast.channel`.*
  Confirmed failing, and this is the concrete mechanism behind triage #9.
  `channel` is `{"title": "Channel", "type": "string"}` — no enum, no
  description, no example — and it is the **only required field on the object**
  while `monthly_units`, the actual payload, is optional. Downstream:
  `department_plans.py:36-38` selects the price with
  `forecast.channel.strip().casefold() == "wholesale"` and gives **everything
  else the list price**, so a forecast labelled `"retail"` or `"wholesale_us"`
  prices wholesale volume at list (roughly 2x). Then
  `projection_inputs.py:388-413` normalises with `lower(trim(channel))` and
  apportions each channel's units across SKUs using that channel's trailing mix —
  so a channel string that matches no trailing channel finds no SKU mix and
  contributes **zero demand to the planning grid**. The forecast validates, is
  written, survives de-duplication, and silently vanishes. That is precisely the
  "no forward channel forecast on file, all trailing rate" state visible in the
  fixture's Supply Chain briefing. Fix is one line: make it an enum.
  *Disposition:* The description now names the accepted values and the failure
  mode — use exactly "wholesale" or "dtc", and any other string "is not an
  error, it is planned wrong", valued at list and split on the company-wide
  mix (`schemas.py:293-301`). A description cannot stop a typo, so the enum is
  still the fix and still the best value-per-character change in the audit.
  The verification pass also corrected this check's mechanism: a mislabelled
  channel does **not** contribute zero demand — it falls back to the
  company-wide mix priced at list (`projection_inputs.py:415-417`). Omission
  and mislabelling are two different bugs, and the relabel case additionally
  double-counts (`:388-397`). See discovered-bugs.md §1 and §2.

- **C-FIELD-03 [RESOLVED 2026-08-07]** — Two fields expressing the same quantity are
  documented the same way. *Applies to: `SalesPlan`.*
  Confirmed failing: `AccountCommitment.committed_units` carries "Total units
  committed for the coming month. The application converts this to the weekly
  …" — exactly right. Its sibling `CommitmentRenegotiation.new_committed_units`,
  the *same quantity* for the same account, carries only "(must be between 0 and
  100000000)" — no unit, no period. That undocumented field is the one fed into
  the W-12 resize negotiation whose brief already mixes a weekly baseline with a
  monthly ask (C-NEG-10). The schema had the chance to disambiguate what the
  prose confused, and didn't.
  *Disposition:* `CommitmentRenegotiation.new_committed_units` now carries the
  same documentation as its sibling and then some: "The replacement total
  units for the coming month, on the same basis as
  AccountCommitment.committed_units — not a weekly rate and not a change from
  the old figure" (`schemas.py:251-260`), plus a warning that a null `sku`
  reopens the whole account at once.

- **C-FIELD-08 [DEFERRED-CODE — see discovered-bugs.md]** — The schema's token cost is justified, given that it is sent
  **twice**. *Applies to: all typed calls. Read this before acting on C-FIELD-01.*
  `base.py:571` builds the schema once, `:572-582` sends it in `response_format`,
  and `:598` dumps **the same object** into the user message. Every character of
  schema is therefore paid for twice per call. Measured from the captured
  samples:
  | Call | Persona + briefing | Schema (×2) | Schema share |
  |---|---:|---:|---:|
  | DM weekly turn | ~6,200 chars | 13,921 chars | **~82%** |
  | Supply Chain weekly | large | 7,240 chars | — |
  | Finance policy | large | 6,884 chars | — |
  | CEO monthly S&OP | ~14,700 chars | 5,495 chars | ~43% |
  | Warehouse weekly | moderate | 1,325 chars | — |
  For the DM world turn the schema is more than twice the size of the entire
  prompt content and is transmitted twice, so roughly four fifths of that request
  is schema. Two consequences for the alignment work:
  1. **Adding field descriptions (C-FIELD-01) costs 2x per character.** That is
     still worth paying for `purchase_orders` and `channel_forecasts`; it is
     probably not worth paying for every identifier field.
  2. **Confirm the duplication is load-bearing.** `strict: false` means the
     provider does not hard-enforce `response_format`, which is the likely reason
     for the belt-and-braces copy — but verify that against the actual provider
     before assuming it, because deleting one copy is the single largest token
     saving available and would fund a lot of description text.
  *Disposition:* Untouched and now more expensive: the schema is still built
  once and sent twice (`base.py:572, :598`), and roughly 4.3k characters of
  new descriptions from this pass are paid double until it is settled. Still
  the largest single token saving available. See discovered-bugs.md §2.

- **C-FIELD-04 [RESOLVED 2026-08-07]** — Identifier fields state the copy-exactly rule locally.
  *Applies to: all.* `sku`, `account_id`, `channel` and peers carry no
  description; the "copy every affected identifier exactly from the briefing"
  instruction exists only once, in the generic runner suffix
  (`base.py:47-55`), far from the field it governs. Pairs with C-SCHEMA-03b.
  *Disposition:* Closed for the identifiers that were actually being
  mis-copied, via the C-SCHEMA-03b legend and the field-level pair-matching
  warning. The generic runner-suffix instruction is no longer the only place
  the copy-exactly rule appears.

- **C-FIELD-05 [DEFERRED-CODE — see discovered-bugs.md]** — Every field the model can populate is actually
  applied. *Applies to: all typed schemas.* **Sweep complete.**
  Agent-visible fields with no consumer anywhere:
  - **`CEODecision.budget_envelopes` is dead for five of the seven departments
    the persona names.** The persona says to set envelopes "by department name:
    marketing, sales, product, supply_chain, warehouse, finance"
    (`personas.py:107-108`). Only two keys are ever read —
    `marketing_budget.py:16` (`marketing`/`Marketing`/`DTC Marketing`) and
    `otb.py:537` (`supply_chain`/`supply chain`/`Supply Chain`). An envelope for
    sales, product, warehouse or finance reaches nothing but a display string in
    `dashboard_support.py:265-290`, which renders only the **top two by dollar
    amount** into the direction block. The CEO's headline budgeting lever is
    mostly decorative — and per C-CONTRACT-05 the one key the persona calls inert
    is the one that can bind.
  - **`EquityApproval.fiduciary_rationale`** (`ceo_schemas.py:91-98`,
    `min_length=1`) — `erp/crisis_actions.py:475-483,529-532` reads only
    `negotiation_id`, `terms_fingerprint`, `approved`. Never persisted.
  - **`LiquidityStance.rationale`** (`ceo_schemas.py:54`, `min_length=1`) — only
    `.posture` is read (`dashboard_support.py:298-300`). This is the *mandatory*
    sub-13-week-runway contract, so the CEO is compelled to justify a stance into
    a field nothing records.
  - **`BoardFeedback.private_reasoning`** (`board_meeting.py:95`) — discarded at
    `:244` before the row is written.
  - DM-side, same class: `RetailerPolicyChange.policy_summary`;
    `CompetitorMove.competitor_name` and `.move_type` (the whole
    price_cut/launch/exit/distribution_win/campaign Literal has **no
    differentiated effect** — `engine/events.py:188-195` uses only
    `demand_multiplier` and `price_pressure_pct`); `ReviewWave.review_volume`;
    `SupplierQuote.valid_until`; and `Windfall.kind`, which is 4/5 dead and
    decoupled from `amount_usd` (`engine/events.py:235-239` branches on
    `press_hit` alone and applies a hard-coded 1.25x demand multiplier
    regardless of amount).
  Not action items, listed so they are not re-found: `SalesPlan.at_risk_accounts`,
  `ProductPlan.market_gap_notes`, `FinancePolicyPlan.cash_notes` are
  `SkipJsonSchema` — correctly invisible to providers.
  *Disposition:* Untouched: the dead fields are confirmed still dead
  (`LiquidityStance.rationale`, `EquityApproval.fiduciary_rationale`,
  `BoardFeedback.private_reasoning`, and the DM-side set). The verification
  pass added detail on the DM side — five validated-and-never-read fields on
  the most expensive schema on the wire. Deleting rather than documenting is
  still the recommendation. See discovered-bugs.md §2 and §3b.

- **C-FIELD-06 [DISCLOSED 2026-08-07 — missing levers deferred]** — Every lever a persona claims exists has a field,
  and every field maps to a described lever. *Applies to: all seven personas.*
  **Sweep complete, both directions.**
  *Levers described with no field to express them:* the CEO's salary on a
  requisition (C-CONTRACT-06 below); Sales' "which accounts are at risk"
  (`personas.py:173` → `at_risk_accounts` is `SkipJsonSchema`); Product's
  "market-gap analysis" (`personas.py:230` → `market_gap_notes` likewise);
  Product's "spec and **cost** targets" for a variant (`personas.py:239` —
  `ProductVariantProposal` carries `target_price` but **no `target_cost`**; only
  `PlatformProposal` has one); and the CEO's "**arbitration** when two
  departments want incompatible things" (`personas.py:148`), whose only channel
  is `memo_summary` prose. Plus the two already logged as C-SCHEMA-03 and
  C-SCHEMA-03d.
  *Fields the prompt never names* (described in prose, if at all, but never by
  field name — which matters because `decision_contract.py` enforces
  prose/field agreement **by field name** in its error messages):
  `budget_envelopes`, `launch_approvals`, `launch_rejections`,
  `cx_refund_leniency` (CEO); `account_commitments`, `account_pursuits`,
  `channel_forecasts`, `prospect_pursuits`, `commitment_escalations` (Sales —
  the first three appear only in the **CEO's** template at
  `dashboard_ceo.py:177`, never in Sales' own briefing); `sku_forecasts`,
  `discontinuations` (Product); `liquidation_proposals` (Supply Chain);
  `ship_speed_target_days` (Warehouse); `payables_terms_requests`,
  `approved_po_ids`, `denied_po_ids` (Finance).
  *Disposition:* Half closed. *Fields the prompt never named* is largely
  fixed: the briefings now name the answering field for each section
  (C-CALL-06), and the CEO's envelope keys are named with which ones bind
  (`personas.py:156-163`). *Levers with no field* is unchanged and code-side:
  the CEO's salary sentence was deleted rather than given a field
  (C-CONTRACT-06), and arbitration is now described honestly as memo-only
  (C-INFO-06b) rather than as a lever that exists.

- **C-FIELD-09 [DISCLOSED 2026-08-07 — default unchanged]** — A schema default agrees with the engine default.
  *Applies to: `WarehousePlan.ship_speed_target_days`.*
  Confirmed failing: the schema defaults to **2.0** (`schemas.py:897`) while the
  engine defaults to **3.0** (`engine/params.py:192`), and the field is not
  optional. Every warehouse plan therefore silently overrides the engine to a
  faster ship target unless the model happens to name a different number — and
  the prompt gives it nothing to reason with: the persona says only "Ship-speed
  target in days" (`personas.py:534`), with no current value in the briefing, no
  guidance, and no statement of the cost. Audit every schema default against its
  engine counterpart on the same sweep.
  *Disposition:* The schema default is still **2.0** against the engine's 3.0
  (`schemas.py:1041`), so the override is unchanged. What the prompt pass
  added is the reasoning the field had none of: the description now states
  that the target sets the floor of the date promised to the buyer, that it is
  widened by the queue ahead of the order, and that a tighter target promises
  dates the dock may not hit — with the tail of a large release cancelled for
  lateness while the stock sits on the shelf (`schemas.py:1044-1055`).
  Reconciling the two defaults is the code fix. See discovered-bugs.md §2.

- **C-FIELD-07 [PASS — re-verified 2026-08-08]** — Defaults do not act silently. *Applies to: all.* Confirm each
  defaulted field states what happens when omitted. `WarehousePlan.shifts` is
  the correct pattern — the briefing says "Leave `shifts` unset to run it." The
  inverse risk is a field whose omission is treated as an instruction rather than
  a non-answer; `MarketingPlan.email_sends_per_week` is documented, `inventory_otb`
  is documented in prose ("leaving it null in a later pass changes nothing"), the
  rest are unverified.
  *Disposition:* Confirmed on the fields touched by this pass: `journal`
  (C-SCHEMA-02), `ship_speed_target_days` (C-FIELD-09), `email_sends_per_week`
  (C-DATA-06b) and `channel_forecasts` (C-SCHEMA-01) each now state what
  happens when they are omitted. `WarehousePlan.shifts` remains the pattern.

---

## M. Per-call framing and shared channels

Sections A–L audit prompts as if each role has one prompt. Several roles have
more than one call per cadence, and several channels are shared across roles.
That seam is where the remaining defects live.

- **C-CALL-01 [RESOLVED 2026-08-07]** — A role that runs more than once in a cadence is told
  which call it is in. *Applies to: Finance (W-04 policy, W-08 rulings).*
  Confirmed failing, and it is invisible unless you diff the two samples. Both
  calls use `persona_for("finance", settings)` — byte-identical system message —
  and both render `render_briefing("finance", …)` with the identical header
  "Finance weekly briefing … Week of {date}. Whole balance sheet and open asks."
  The call sites differ only in the response model and a `decision_suffix`
  (`departments.py:499` `"policy"` vs `:635` `"rulings"`), neither of which
  appears in the prompt. **Nothing in the text tells Finance which of its two
  weekly turns this is.** The model must infer it from the shape of the schema
  it was handed.
  *Disposition:* Each Finance call now says which turn it is: "## This turn —
  Finance policy pass (turn 1 of 2 this week)" (`departments.py:478`) and "##
  This turn — Finance rulings pass (turn 2 of 2 this week)" (`:515`). The
  model no longer has to infer the turn from the shape of its schema.

- **C-CALL-02 [RESOLVED 2026-08-07 — at the call site; suppression deferred]** — The persona's "what you decide" list matches the
  fields available in *this* call's schema. *Applies to: Finance.*
  Confirmed failing, and it follows from C-CALL-01. The two schemas are disjoint
  apart from `rationale`/`memo_summary`/`journal`:
  | `FinancePolicyPlan` | `FinanceRulingPlan` |
  |---|---|
  | `inventory_otb`, `recovery_otb`, `loan_request`, `capital_raise_request`, `payables_terms_requests`, `principal_prepayments` | `approved_po_ids`, `denied_po_ids`, `approved_req_ids`, `denied_req_ids`, `approved_reduction_ids`, `denied_reduction_ids`, `exposure_overrides`, `covenant_dispositions`, `exception_dispositions`, `cash_notes` |
  The Finance persona's "What you decide each week" list spans **both** columns,
  so in each call roughly half of its stated mandate is unexecutable. Concretely:
  in the policy pass the briefing renders "## Exceptions awaiting your ruling …
  Approving one commits it immediately" and the persona says "The exceptions, by
  request id … Each one is a specific question" — while `FinancePolicyPlan` has
  no field to rule on them. In the ruling pass the briefing renders the full
  open-to-buy block with "`inventory_otb` overrides the derived number, up to
  $3,750,000" — while `FinanceRulingPlan` cannot set it. Each call invites an
  action it cannot take, which is a direct generator of the prose/typed
  mismatches C-CONTRACT-03 declines to enforce.
  *Disposition:* Resolved at the call site: each turn block enumerates the
  fields that turn's schema actually carries, and the two lists were diffed
  against `FinancePolicyPlan` and `FinanceRulingPlan` in both directions so
  neither invites an action it cannot take. The briefing still renders both
  turns' sections; conditionally suppressing the other turn's blocks per pass
  is the remaining code fix, and the turn blocks are a text workaround for it.
  See discovered-bugs.md §2.

- **C-CALL-03 [DEFERRED-CODE — see discovered-bugs.md]** — A shared channel is scoped to the role that owns its
  content. *Applies to: the nudge channel, all seven roles.*
  Confirmed failing: `departments.py:344` builds one list —
  `nudges = [*_nudges(conn, settings, sim_date), *extra_nudges]` — and passes the
  same object to `render_briefing` for every role. Neither
  `calibration.briefing_nudges` (`calibration.py:386`) nor
  `hiring_signals.hiring_nudges` (`hiring_signals.py:203`) takes a role
  parameter; the latter's docstring says outright "the nudge channel already
  reaches every role." So Warehouse and Marketing receive Sales/Product
  forecast-bias calibration lines for cohorts they do not own, and every
  department receives hiring proposals for every other department — all rendered
  under the unattributed header "**## Planning notes**". This is the third
  independent breach of the same wall `_CONTRACT` asserts ("You do not have
  access to other departments' numbers"), alongside C-PFL-02 and C-CONTRACT-04.
  Decide once whether that wall is real, then enforce or delete it everywhere.
  *Disposition:* Untouched: `departments.py:344` still builds one unscoped
  nudge list for every role, and neither `calibration.briefing_nudges` nor
  `hiring_signals.hiring_nudges` takes a role parameter. With C-INFO-10
  settled as "keep the walls", this is now a breach of a wall the personas
  describe accurately, which makes it a higher priority than it was. See
  discovered-bugs.md §2.

- **C-CALL-04 [DEFERRED-CODE — see discovered-bugs.md]** — A degraded briefing says it is degraded.
  *Applies to: all roles.*
  Confirmed failing: `cadence_nudges.py` wraps calibration and hiring signals in
  a bare `except Exception: messages = []`. The comment is explicit that this is
  intentional — "a briefing without its nudges is degraded, not a failed business
  day" — but nothing marks the briefing as degraded, so a missing forecast-bias
  correction or capacity warning is indistinguishable from there being none.
  `departments.py:342` has the right idea with `degraded_note="forecast
  calibration failed; the S&OP runs without nudges"`; confirm that note actually
  reaches the model's briefing rather than only the run log.
  *Disposition:* Untouched: `degraded_note` still reaches only the run log
  (`base.py:183-190`), so a briefing rendered after a calibration failure is
  byte-identical to a healthy one. See discovered-bugs.md §2.

- **C-CALL-05 [PASS — re-verified 2026-08-08]** — `persona_for` is called with `settings` wherever `otb_mode`
  can be advisory. *Applies to: all department calls.*
  `persona_for(role, settings=None)` (`personas.py:900-907`) defaults to the
  **binding** open-to-buy language, and its own docstring warns: "telling the
  planner an advisory envelope will bounce its buys is how a mode meant to let
  demand drive the buying turns back into a budget." Under the default
  `otb_mode="binding"` this is harmless; audit every call site before changing
  the mode.
  *Disposition:* Re-verified 2026-08-08. The mode-aware persona variants
  edited in this pass were kept in pairs — every OTB, expedite, exception and
  cash-physics block has both a binding and an advisory form
  (`personas.py:469-509, :635-679, :751-1057`) — so the audit this check asks
  for before changing `otb_mode` still has something coherent to audit.

- **C-CALL-06 [RESOLVED 2026-08-07]** — Briefing vocabulary matches field names. *Applies to: all.*
  The alignment pass should close these, because the agent has to map one to the
  other under a JSON-only contract:
  | Briefing section | Field it must be answered in |
  |---|---|
  | `## Reorders due` | `replenishment_dispositions` |
  | `## Exceptions awaiting your ruling` | `approved_po_ids` / `denied_po_ids` |
  | `## Open-to-buy` | `inventory_otb` |
  | `## Headcount requisitions awaiting your ruling` | `approved_req_ids` / `denied_req_ids` |
  | `## Dead-stock actions` | `liquidation_proposals` |
  Where the briefing already names the field inline (Marketing's
  `paid_spend_disposition`, Product's `platform_review`) the mapping is
  unambiguous. Make that the standard.
  *Disposition:* The three sections that most needed it now name their
  answering field inline: `## Reorders due` says "Buy each or answer it in
  `replenishment_dispositions`" (`dashboard_supply_chain.py:153`), the
  exceptions block says "Rule each by exact id in
  `approved_po_ids`/`denied_po_ids`" (`dashboard_finance.py:306`), and the
  requisitions block names `approved_req_ids`/`denied_req_ids` with "there is
  no 'all' or 'other' wildcard" (`:320-321`). Dead-stock actions already named
  `liquidation_proposals.qty` (`dashboard_supply_chain.py:161`).

- **C-CALL-07 [PASS — re-verified 2026-08-08]** — The retry path does not entrench a bad draft.
  **Passing.** `base.py:779-800` issues a correction naming the validation error,
  and on a *repeated* identical failure it discards the conversation and restarts
  from the authoritative briefing plus schema rather than replaying the invalid
  draft — the comment notes replaying it "invites the model to make a cosmetic
  edit and reproduce it." Keep this behaviour.
  *Disposition:* Re-verified 2026-08-08: the retry path is unchanged and the
  behaviour this check asks to keep is intact.

---

## Verified clean — do not re-investigate

Recording negative results so the next pass does not spend budget here.

- **Trailing-window anchoring is consistent.** All trailing 28d/90d windows are
  half-open `[sim_date - N, sim_date)` (`dashboard_ceo.py:317-326, :397, :418` and
  peers). The anchoring-mismatch hypothesis is disproved.
- **The two schema copies are identical.** The schema in `response_format`
  (`base.py:572-582`) and the one appended to the user message (`base.py:598`)
  come from the same `json_schema_for(response_model)` call at `base.py:571`.
  There is no divergence between them; `strict: False`, so Pydantic is the gate.
- **`replenishment_candidates` is uncapped** (`engine/replenishment.py:313-363`),
  so the "Reorders due" completeness contract is honest. The one truncation that
  would have been catastrophic is safe.
- **`DMCounter.reservation_price` never reaches a company prompt**
  (`negotiation.py:96-104`). The company-side leak in C-NEG-07 is about target
  cost, not the DM's reservation.
- **The department scorecard is correct end to end** — metrics, targets, verdicts
  and bonus are shown against exactly what is graded (`board_meeting.py:247-265,
  :333-345`; `department_kpis.role_accountability_lines`). Contrast C-SCORE-01.
- **No drift on these shared quantities**: balance-sheet Inventory
  (`financial_review.py:238-253` vs `dashboard_ceo.py:400-412`) uses the identical
  table, boundary and aggregate; Cash matches `finance.cash_daily.closing_cash`;
  dead-stock value uses the same `is_dead_stock` flag in the CEO and Warehouse
  dashboards; Marketing spend totals match `engine/marketing_planning.py:63-81`
  (only the ROAS *numerator* diverges — paid-attributed spend against all-channel
  session revenue).
- **Hypotheses tested and killed** — do not re-raise: OTB does *not* double-count
  approved-then-released requests (`erp/procure_to_pay.py:832` flips status to
  `released`); "Invoiced wholesale" is correctly labelled (the adjacent receipts
  column is the actual problem); `inbound_state_rows` and `exposure_summary` use
  identical PO status sets; warehouse marginal shift labor does not overstate cost
  (`operating_policy.shift_target:59-94` shares the same
  `min(headcount, heads_per_shift)` assumption); `document_rollup` reversal signs
  are correct (grouped by kind, reversals get their own row).
- **The flagged-row append in the net-position table is deliberate**, not a
  truncation bug — see C-TRUNC-02.
- **The system prompt carries no dynamic data.** `persona_for(role, settings)`
  (`personas.py:900`) is a pure function of role and settings, so the system
  message is stable across a run: no per-tick data leaks into it, and prompt
  caching is not defeated. Do not "improve" this by interpolating state into the
  persona — the briefing is the place for it.
- **The retry/correction path is sound** — see C-CALL-07.
- **The 45–75 day DIO band is not below its own lead time — challenged and
  exonerated 2026-08-07, do not re-raise.** The objection was that a 60-day
  target cannot be met when replenishment takes ~70–75 days. It confuses two
  different pools. `dio` counts **on-hand only**: `inventory_value` is
  `on_hand * cost` (`engine/inventory.py:291-292`) over trailing daily COGS
  (`engine/finance_kpis.py:268`). The ~70-day pipeline sits in `on_order` and is
  governed by the replenishment **position** policy, which buys against
  `on_hand + on_order - allocated` at `reorder_point_days=100` up to
  `target_days_of_supply=165` (`engine/replenishment.py:99`,
  `engine/params.py:129-130`). The shelf target is deliberately below the lead
  time; raising it to "cover" the pipeline would grade the position twice.
  Empirically the band is also not too tight: across 18 graded quarters in three
  shipped run databases the 45–75 band was hit 6/18 (33%), while replaying the
  same actuals against an 80-day target (band 60–100) yields 1/18 (6%) — and 8 of
  the 12 misses were **below** the band, so the company runs thin more often than
  heavy. `default_target` stays 60.0. C-SCORE-04, C-XREF-03c and C-BIAS-02 quote
  these numbers correctly.
- **These engine constants match their prompt statements**: 5-week hire lag,
  10-week severance, quarter-long capacity expansion, $50k/head marketing
  capacity, air freight ~24 days faster at ~4x, shift premiums 1.15x/1.30x, ~$50k
  tooling midpoint, four-quarter channel horizon, DM account-pacing cooldown.

---

## Sequencing the alignment pass

Some fixes are preconditions for others. Doing them out of order means redoing
work, because the later change lands on top of the thing you should have fixed
first.

The prompt-side ordering below was executed on 2026-08-07/08. Completed steps
are marked rather than deleted, because the ordering is the reason the later
work landed cleanly and the same sequence applies to the code pass.

**Do these before touching any persona text:**
1. ~~**C-BIAS-04** — the hardcoded `**Grow.**` preamble.~~ **Done
   2026-08-07.** The direction block is now ordered by authority, the growth
   constant is gone, and every persona rewrite in this pass landed on top of the
   fixed block rather than under the biased one.
2. ~~**C-CALL-01 / C-CALL-02** — split the Finance framing.~~ **Done
   2026-08-07** at the call site: each Finance turn now names itself and
   enumerates only its own schema's fields. Per-pass section suppression in
   `dashboard_finance.py` is still open and is code.
3. **C-CONTRACT-04 / C-PFL-02 / C-CALL-03** — decide once whether the
   information wall is real. **Decided 2026-08-07: keep the walls** (C-INFO-10,
   user sign-off pending), and C-CONTRACT-04 was rewritten to a per-role
   information scope. The two enforcement breaches, C-PFL-02 and C-CALL-03, are
   now the open half — the personas describe a wall the repair prompt and the
   nudge channel still walk through. Fix those before the next persona edit.

**Do these before touching any schema:**
4. **C-FIELD-08** — settle whether the schema really needs to be sent twice.
   **Still open, and now costlier**: roughly 4.3k characters of descriptions
   added by this pass are paid double until it is resolved.
5. ~~**C-FIELD-05 / C-FIELD-06** — find dead fields and missing levers first.~~
   **Sweep done**; the descriptions added in this pass deliberately skipped the
   dead fields, which are still listed for deletion below.

**Do this before writing any "the ERP will tell you" language:**
6. **C-LOOP-06** — nothing reads `sim.run_log`, so any persona sentence promising
   feedback is false today. **Still open.** The prompt pass complied with it in
   the only way text can: no persona now promises feedback the system cannot
   deliver, and the clamps are disclosed as behaviours rather than as
   observable events. `dashboard_marketing.py` is still the cheapest proof of
   concept: `marketing.spend_planning_reviews` already stores
   requested-vs-applied spend and is simply never queried.

**Then the independent fixes**, in any order. Most are local, and all of these
are still open because each one is code: `C-DATA-01` (Product margin SQL — the
column was renamed, not fixed), `C-DATA-05b` (Sales all-clear — scoped, not
fixed), `C-FIELD-02` (channel enum — described, not typed), `C-XREF-01` (fill
rate — labelled, not unified), `C-DATA-02` (direction labels), `C-FIELD-09`
(ship-speed default). `C-CONTRACT-06` (delete the salary sentence) was
prompt-side and is **done**.

**Delete rather than fix**, unless you intend to wire them up: the dead fields in
`C-FIELD-05`. Every one is schema tokens paid for twice (`C-FIELD-08`) and, for
the mandatory ones like `LiquidityStance.rationale` and
`EquityApproval.fiduciary_rationale`, model effort spent writing into a void.

**Safety net.** Prompt and dashboard changes are not unguarded:
`tests/test_briefing_observability.py` carries eleven tests asserting on what a
briefing must contain (runway basis, thirteen-week warning, stocked-out SKUs,
days-of-inventory against target, queue provenance and maturity), and
`tests/test_agents.py` exercises `render_briefing` in twenty-three places. Run
the suite after each change, and re-run
`python scripts/render_cadence_prompt_samples.py` to diff the rendered prompts —
that diff is the real review artifact for a prompt change, because it shows what
the model will actually read.

---

## How to run this checklist

All five steps were run on 2026-08-07/08 and produced the dispositions above.
They are kept because this is a standing procedure, not a one-off — re-run them
after the code pass, when the numbers behind the labels change.

1. Regenerate the samples: `python scripts/render_cadence_prompt_samples.py`.
   Remember C-XREF-05 — each cadence is a different database. **Run
   2026-08-08**; the rendered diff is what every `*Disposition:*` line above was
   checked against.
2. For every `##` header in a rendered briefing, open the renderer and read the
   query. Sections C and E are found this way, not by reading the prompt alone.
   **Done** — it is where the C-DATA-07c and C-TRUNC-01 disclosures came from,
   and where the one undisclosed cap that survived
   (`dashboard_finance.py:692`) was found.
3. For every "must", "required", "every cadence", or "always" in a persona, check
   the schema's `required` array (section F). **Done**, and it turned up the
   result that shaped section F's dispositions: none of the five prose-mandatory
   fields has any preflight diagnostic behind it, so no "preflight will catch
   it" wording was available to write.
4. For every quantity named in two seats, diff the SQL (section B). **Done** for
   fill rate and unit cost, which are now labelled; **not done** for wholesale
   revenue (C-XREF-01b) and open backlog (C-XREF-01c), which remain both
   unlabelled and divergent. Start there.
5. Re-read the seven personas back to back in one sitting for section H; the bias
   is invisible one persona at a time and unmistakable in aggregate. **Done, and
   it is the step to repeat first.** The aggregate reading is what closed
   C-BIAS-01, and it is the only way to tell whether the rewritten set still
   sums to one direction.
