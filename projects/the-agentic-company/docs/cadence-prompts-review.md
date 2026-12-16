# Weekly / Monthly / Quarterly Prompt Review

This is the prompt-review index for the live simulation path. It groups every
LLM prompt that can run in the weekly, monthly, or quarterly cadences and gives
each one a stable review id. Use those ids when requesting changes, for example
“change W-05 so Supply Chain sees …” or “replace the Q-02 target instruction.”

The first part is a source-oriented review index; the [high-fidelity captured
requests](#high-fidelity-model-request-samples) near the end show actual
model-facing system and user messages rendered from the deterministic fixture.
Values such as cash, SKUs, dates, SQL results, and JSON schemas are rendered at
runtime in the live run. The source links below are the authoritative
implementation locations.

## How a prompt is assembled

### Standard company role call

The seven department prompts are assembled as:

1. **System message:** the role persona, plus the shared company-direction block
   and shared response contract.
2. **User message:** the role dashboard/briefing, plus board accountability and
   the role's replayed working notes.
3. **Runner footer:** a JSON-only instruction, the typed-action consistency
   rule, and the sanitized JSON schema for the response model.
4. **Optional repair round:** if deterministic preflight finds a material
   contradiction, the same briefing is followed by the typed draft and the
   preflight diagnostics.

The runtime assembly is in [dashboard_registry.py:61](../src/agentic_company/agents/dashboard_registry.py#L61), the role system prompt is built in [personas.py:900](../src/agentic_company/agents/personas.py#L900), and the runner appends the schema/footer in [base.py:558](../src/agentic_company/agents/base.py#L558).

The runner footer is effectively:

```text
Reply with a single JSON object and nothing else — no prose, no code fence, no
commentary. It must validate against this JSON Schema, including every numeric
bound stated in a field's description. Where a schema branch fixes a field to a
const value, include that field and set it to exactly that value.

Every action claimed in rationale or memo_summary must also appear in its typed
executable field. For list-backed actions, copy every affected identifier exactly
from the briefing. “all”, “other”, “remaining”, and “the rest” are not executable
wildcards.

<sanitized JSON schema for the response model>
```

The exact implementation is [base.py:583](../src/agentic_company/agents/base.py#L583) through line 599. Provider validation failures add a correction message and retry from [base.py:779](../src/agentic_company/agents/base.py#L779).

### Shared system prompt blocks

Every normal department persona ends with the same blocks:

- `_COMPANY_DIRECTION`: growth is the standing goal; silently planning smaller
  than the CEO's direction is explicitly disallowed. Source: [personas.py:73](../src/agentic_company/agents/personas.py#L73).
- `_CONTRACT`: JSON-only output; private `rationale`; public `memo_summary`;
  replayed `journal`; action prose must match typed fields; agents may only use
  their briefing and must state assumptions. Source: [personas.py:35](../src/agentic_company/agents/personas.py#L35).
- Mode-aware Supply Chain and Finance sections change with
  `settings.purchasing.otb_mode`. Source: [personas.py:336](../src/agentic_company/agents/personas.py#L336) and [personas.py:558](../src/agentic_company/agents/personas.py#L558).

Role persona source map:

| Role | System prompt source | Main decision framing |
|---|---|---|
| CEO | `personas.py:88` through line 163 | Growth direction, envelopes, launches, capex authority, facilities, staffing, liquidity stance, arbitration. |
| Sales | `personas.py:164` through line 219 | Placements and service; monthly commitments and channel forecasts; deliberately no P&L/cash/cost. |
| Product | `personas.py:220` through line 275 | Portfolio, launches, discontinuations, per-SKU forecasts; deliberately no cash or marketing funnel. |
| Marketing | `personas.py:276` through line 335 | Weekly spend, promotions, email; sees funnel/ROAS and budget, not company cash or wholesale. |
| Supply Chain | `personas.py:364` through line 496 | Projected net position, purchases, replenishment, expedite, liquidation, sourcing; OTB mode changes authority. |
| Warehouse | `personas.py:512` through line 557 | Shifts, dock, throughput, pallets, facility escalations; units/pallets/hours rather than dollars. |
| Finance | `personas.py:706` through line 899 | Cash, OTB, exceptions, staffing funding, debt/equity waterfall; OTB mode changes control semantics. |

The seven prompts are selected by `persona_for()` from [personas.py:882](../src/agentic_company/agents/personas.py#L882). The Market/DM has a separate system prompt: [dm.py:70](../src/agentic_company/agents/dm.py#L70) plus its JSON contract at [dm.py:137](../src/agentic_company/agents/dm.py#L137).

### Common briefing additions

After a role-specific dashboard renders, the registry appends:

- the CEO's board-accountability block for the role;
- `## Your working notes`, replaying the role's prior `journal` verbatim or a
  bootstrap line.

Source: [dashboard_registry.py:61](../src/agentic_company/agents/dashboard_registry.py#L61) through line 103. The shared CEO-direction preamble is dynamically rendered by [dashboard_support.py:220](../src/agentic_company/agents/dashboard_support.py#L220); the current memo is clipped to 240 characters and the typed priority summary to 150 characters at [dashboard_support.py:212](../src/agentic_company/agents/dashboard_support.py#L212).

## Runtime cadence order

This table is the live code order, not the older player-guide order.

| Cadence | Runtime order | Source |
|---|---|---|
| Weekly | DM world turn → deterministic account-opportunity cadence → optional emergency S&OP → Sales/Product exception turns → Finance policy → Supply Chain/Marketing/Warehouse → Finance rulings → defensive negotiations → loan negotiation → wind-down/distress handling. | [agents/__init__.py:79](../src/agentic_company/agents/__init__.py#L79) through line 114. |
| Monthly | DM market brief → Sales/Product monthly drafts → coordinated preflight/apply → CEO S&OP → account pitches → supplier platform quotes. | [agents/__init__.py:116](../src/agentic_company/agents/__init__.py#L116) through line 129; department order is implemented at [departments.py:318](../src/agentic_company/agents/departments.py#L318). |
| Quarterly | Sales line reviews → deterministic end-state evaluation → CEO board memo → DM board feedback. | [agents/__init__.py:136](../src/agentic_company/agents/__init__.py#L136) through line 138; board calls are in [board_meeting.py:98](../src/agentic_company/board_meeting.py#L98). |

The checked-in [game-guide.md:23](../docs/game-guide.md#L23) is useful context but is not the runtime source of truth. It currently says CEO first in the monthly table, while the live code intentionally calls Sales/Product first so their same-day drafts are available to the CEO.

# Weekly prompts

The weekly department phase is enabled with `split_finance=True`,
`preflight_enabled=True`, and `exception_turns=True` by the live hook. The
isolated compatibility path can still use the older one-pass Finance call; the
entries below describe the live path.

## W-01 — DM weekly world turn

**Call purpose:** `weekly_turn`  
**Role/system:** `dm_persona()` from [dm.py:144](../src/agentic_company/agents/dm.py#L144).  
**User prompt:** `render_dm_briefing()` from [dm.py:535](../src/agentic_company/agents/dm.py#L535).

The briefing tells the DM:

- cash, revolver, liquidity, runway, trailing-28-day revenue/gross margin/EBITDA
  and trends;
- inventory value, unit count, dead stock, stockouts, warehouse utilization,
  headcount, and debt;
- difficulty telemetry: stress, recent boons/banes, weeks since intervention,
  and live event count;
- active retail accounts and their doors/fill requirements;
- the account-acquisition pipeline;
- all active suppliers with quality, reliability, and lead time;
- top volume SKUs over the trailing 28 days;
- recent department private rationales and journals;
- the DM's last three market briefs;
- the DM's recent interventions over a 120-day lookback.

The final turn instruction is:

```text
Take your world turn for the week beginning <week_start>. Emit between zero
and three events and a short market commentary explaining, to yourself, what
you are doing and why the telemetry above supports it. Events start on or after
<sim_date> and no later than <sim_date + 90 days>.
```

Source: [dm.py:683](../src/agentic_company/agents/dm.py#L683). Response model: `DMWeeklyTurn` at [dm_schemas.py:585](../src/agentic_company/agents/dm_schemas.py#L585). Call site: [dm.py:164](../src/agentic_company/agents/dm.py#L164).

## W-02 — Sales weekly exception turn

**Call purpose:** `weekly_exception`  
**Runs:** only when the deterministic gate finds an unresolved exception.  
**System:** Sales persona plus the standard department contract.  
**User source:** [weekly_exceptions.py:457](../src/agentic_company/agents/weekly_exceptions.py#L457).

The preamble is:

```text
This is a short exception turn, not your monthly plan. Everything below is
waiting on your judgment this week. Give every listed exception one
exception_dispositions entry using its exact subject, and use the action fields
only for what you are executing now. Anything strategic belongs in your monthly
cadence.
```

Possible exceptions are:

- `open_prospect`: exact prospect id, buyer type, door hint, expiry;
- `commitment_supply_gap`: exact account/SKU, committed units, allocable supply,
  and shortfall;
- `account_service_shortfall`: the aggregated 28-day ordered-unit fill rate,
  contractual requirement, and minimum-size gate.

Sales also receives current coverage/utilization, whole spare heads, the ERP door
cap, and active starter SKUs. Source: [weekly_exceptions.py:504](../src/agentic_company/agents/weekly_exceptions.py#L504). Response model: `SalesWeeklyPlan` at [weekly_exceptions.py:304](../src/agentic_company/agents/weekly_exceptions.py#L304). The call is gated and dispatched at [departments.py:658](../src/agentic_company/agents/departments.py#L658).

Executable fields are limited to prospect pursuits, commitment escalations to
Supply Chain, and exact exception dispositions. The plan deliberately cannot
rewrite monthly forecasts or contracts.

## W-03 — Product weekly exception turn

**Call purpose:** `weekly_exception`  
**Runs:** only when the deterministic gate finds an unresolved exception.  
**User source:** the same renderer, [weekly_exceptions.py:457](../src/agentic_company/agents/weekly_exceptions.py#L457), with Product-specific context at [weekly_exceptions.py:558](../src/agentic_company/agents/weekly_exceptions.py#L558).

Possible exceptions are:

- `development_queue_starved`: queued/running programs, available slots, and
  queue age;
- `launch_forecast_missing`: exact SKU, launch date, list price, and the fact
  that no forecast exists for the launch month or later.

Product receives the explicit rule that retiring a SKU is the only weekly lever
that frees a development slot; a new hire is a CEO requisition arriving about
five weeks later. Response model: `ProductWeeklyPlan` at [weekly_exceptions.py:381](../src/agentic_company/agents/weekly_exceptions.py#L381). Dispatch is [departments.py:681](../src/agentic_company/agents/departments.py#L681).

Executable fields are first forecasts for listed launched SKUs, limited
discontinuations when the queue is starved, and exact exception dispositions.
This turn cannot restate the monthly portfolio plan.

## W-04 — Finance policy pass

**Call purpose:** `weekly_finance_policy`  
**System:** Finance persona with the selected OTB mode.  
**User template:** Finance weekly dashboard at [dashboard_finance.py:41](../src/agentic_company/agents/dashboard_finance.py#L41).  
**Response model:** `FinancePolicyPlan` at [schemas.py:1134](../src/agentic_company/agents/schemas.py#L1134).  
**Call site:** [departments.py:495](../src/agentic_company/agents/departments.py#L495).

The Finance dashboard supplies:

- fixed-burn and operating runway, cash, revolver drawn/limit/headroom, and the
  minimum cash buffer;
- 90-day cash-flow comparison, settlement capacity, tooling commitments and
  liquidity-blocked completions;
- trailing-28-day order-to-cash bridge, recent customer documents and exceptions;
- 90-day P&L and balance-sheet comparisons;
- AR/AP, overdue bills, supplier holds, procurement outcomes, and Finance action
  outcomes;
- every active debt facility, rate, payment, maturity, undrawn commitment, and
  covenant note;
- OTB budget, baseline, current commitment, delegated tolerance, deposit timing,
  six-week cash capacity, future PO exposure, and stockout-recovery envelope;
- purchasing guardrails, total procurement exposure, maturity buckets, individual
  requests requiring ruling, headcount requests/reductions, and planning notes.

The policy pass is intended to publish the standing OTB/recovery envelopes and
make funding choices before Supply Chain acts. It writes no public memo
(`write_memo=False` in [departments.py:499](../src/agentic_company/agents/departments.py#L499)).

## W-05 — Supply Chain weekly planning

**Call purpose:** `weekly`  
**System:** Supply Chain persona, including binding/advisory OTB language.  
**User template:** [dashboard_supply_chain.py:59](../src/agentic_company/agents/dashboard_supply_chain.py#L59).  
**Response model:** `SupplyPlan` at [schemas.py:641](../src/agentic_company/agents/schemas.py#L641).  
**Call site:** [departments.py:526](../src/agentic_company/agents/departments.py#L526).

The prompt sections are:

- planning-desk capacity;
- procurement exposure and release queue, including provenance and highest-
  priority unreleased requests;
- deposit/balance maturity;
- projected net position across the planning grid, worst first;
- inventory state and wholesale backlog;
- `Reorders due` completeness list;
- dead-stock actions;
- material demand awaiting allocation;
- open POs by expected usable date;
- OTB and stockout-recovery envelope;
- exceptions waiting on Finance and recently denied requests;
- arrival-window guardrails and inventory controls;
- recent exception dispositions and executable-control outcomes;
- procurement outcomes;
- supplier risk, sourcing coverage, alternates, defect returns, qualifications,
  terms, and quote lifecycle;
- the S&OP plan across lead time;
- last month's forecast against demand/fulfillment;
- forecast uncertainty with official, confidence, downside, upside, and history;
- DIO, pallet capacity, and planning notes.

The persona tells Supply Chain that `Reorders due` is a completeness contract:
each exact SKU must receive either a purchase order or a typed disposition. It
also explicitly says that days of supply is not the buy trigger and that the
projected net position is the planning surface. The wording is in [personas.py:364](../src/agentic_company/agents/personas.py#L364); the data assembly is [dashboard_supply_chain.py:472](../src/agentic_company/agents/dashboard_supply_chain.py#L472) and [dashboard_supply_chain.py:1054](../src/agentic_company/agents/dashboard_supply_chain.py#L1054).

## W-06 — Marketing weekly plan

**Call purpose:** `weekly`  
**System:** Marketing persona plus shared contract.  
**User template:** [dashboard_marketing.py:27](../src/agentic_company/agents/dashboard_marketing.py#L27).  
**Response model:** `MarketingPlan` at [schemas.py:487](../src/agentic_company/agents/schemas.py#L487).  
**Call site:** [departments.py:534](../src/agentic_company/agents/departments.py#L534).

The prompt sections are:

- targeted market signals and peer handoffs;
- channel performance over 28 days: spend, sessions, orders, attributed revenue,
  blended ROAS, and CPM;
- a no-RNG seven-day shadow spend-scale counterfactual with marginal ROAS;
- current daily spend and standing plan;
- derived email cadence and its list/unsubscribe inputs;
- managed-spend capacity and overflow efficiency;
- weekly funnel: sessions, conversion, orders, AOV, CAC;
- DTC demand fulfillment bridge and fulfillment exceptions;
- live promotions and prior promotion outcomes;
- CEO monthly run-rate envelope and executable weekly ceiling;
- SKU availability, units, and weeks of supply;
- planning notes.

The persona requires a full channel plan every week, a typed `scale`/`hold` or
`reduce` disposition when the shadow economics/CEO envelope requires it, and a
complete `promos` field even when empty. Source: [personas.py:276](../src/agentic_company/agents/personas.py#L276); renderer: [dashboard_marketing.py:198](../src/agentic_company/agents/dashboard_marketing.py#L198).

## W-07 — Warehouse weekly plan

**Call purpose:** `weekly`  
**System:** Warehouse persona plus shared contract.  
**User template:** [dashboard_warehouse.py:25](../src/agentic_company/agents/dashboard_warehouse.py#L25).  
**Response model:** `WarehousePlan` at [schemas.py:851](../src/agentic_company/agents/schemas.py#L851).  
**Call site:** [departments.py:535](../src/agentic_company/agents/departments.py#L535).

The prompt sections are:

- last ten operating days;
- space, dead stock, 3PL pallets/costs, and permanent expansion status;
- docks, containers, and demurrage;
- inbound/outbound flow for the next eight weeks;
- supply escalations requiring Warehouse action;
- outbound queue and executable versus stock-blocked backlog;
- marginal shift costs and the standing shift target;
- demand awaiting fulfillment and SKU allocation queue;
- reserved allocation priority;
- recent fulfillment exceptions;
- receiving-priority, facility-action, and shift-plan outcomes;
- labor, headcount, shift assumptions, and cost;
- planning notes.

The persona makes receiving order a standing policy, not a weekly lever; the
weekly levers are shifts, ship-speed target, and escalations. Source: [personas.py:512](../src/agentic_company/agents/personas.py#L512); renderer: [dashboard_warehouse.py:276](../src/agentic_company/agents/dashboard_warehouse.py#L276).

## W-08 — Finance ruling pass

**Call purpose:** `weekly_finance_rulings`  
**System/user:** same Finance system prompt and Finance weekly dashboard as W-04.  
**Response model:** `FinanceRulingPlan` at [schemas.py:1184](../src/agentic_company/agents/schemas.py#L1184).  
**Call site:** [departments.py:623](../src/agentic_company/agents/departments.py#L623).

This second Finance call sees the same rendered dashboard after Supply Chain,
Marketing, and Warehouse drafts exist. Its purpose is to adjudicate the actual
requests and exceptions created by the operating wave. It can rule on exact PO
requests, exposure overrides, recovery funding, requisitions/reductions,
supplier holds/covenants, and financing fields exposed by the Finance schema.

## W-09 — Payables-terms negotiation

**Runs:** only when Finance's typed `payables_terms_requests` contains a valid
request.  
**Owner:** Finance; **counterparty:** supplier accounts team.  
**Source:** [crisis_negotiations.py:83](../src/agentic_company/agents/crisis_negotiations.py#L83).

The company brief contains the supplier, requested extra days, open-bill count,
total exposure, supplier standing, current deposit requirement, and up to 20
exact bills with amounts/due dates. The DM receives that brief plus the full DM
market briefing.

Static instructions:

```text
Company: Ask for the exact payment extension and explain why an agreed reschedule
is safer for the supplier than an involuntary miss.

Supplier: You may refuse, or protect yourself with a cash extension fee and a
temporarily higher deposit requirement on new work. Price repeat asks and already
delinquent bills more harshly.

Ruling: Grant no more days than requested. A fee is paid immediately;
deposit_pct_delta remains in force only for validity_days. If declined, all
economics should be zero.
```

Response model: `PayablesTermsOutcome` at [dm_schemas.py:469](../src/agentic_company/agents/dm_schemas.py#L469). The four-leg prompt wrapper is W-N-01 below.

## W-10 — Proactive capital raise negotiation

**Runs:** only when Finance's typed `capital_raise_request` survives the
liquidity-need screen.  
**Owner:** Finance; **counterparty:** Growth Equity Syndicate or Anchor Commercial Bank capital committee.  
**Source:** [crisis_negotiations.py:248](../src/agentic_company/agents/crisis_negotiations.py#L248).

The capital brief includes current cash/liquidity, TTM and recent P&L windows,
founder ownership, every debt facility and covenant, KPIs, inventory/dead stock,
company footprint, future cash exposure, queued procurement, liquidity months,
operating burn, and the valuation floor. Data assembly is [crisis_negotiations.py:735](../src/agentic_company/agents/crisis_negotiations.py#L735).

Static instructions:

```text
Company: Make a proactive financing case based on what the proceeds buy and the
milestones they fund. This is not an insolvency rescue. For equity, lead with the
deck's non-negotiable valuation floor and do not offer economics below it.

Counterparty: Price current health against facilities already on the books,
including facilities you wrote and their conditions. Healthy growth deserves
cheap capital; negative EBITDA, low runway, and repeat asks demand more dilution,
rate, fees, covenants, or refusal. Any equity dilution must imply a pre-money
valuation at or above the hard floor. Any rate is the all-in annual rate.

Ruling: Rule only on the requested instrument. Approved equity needs positive
dilution and pricing at or above the hard minimum pre-money valuation; a facility
needs no dilution.
```

Response model: `CapitalRaiseOutcome` at [dm_schemas.py:487](../src/agentic_company/agents/dm_schemas.py#L487).

## W-11 — CEO fiduciary equity approval

**Runs:** only after W-10 produces an approved equity term sheet.  
**Owner:** CEO; **call purpose:** `equity_fiduciary_approval`.  
**Source:** [crisis_negotiations.py:359](../src/agentic_company/agents/crisis_negotiations.py#L359).

The user content is the investor data room plus the immutable term sheet,
negotiation id, and terms fingerprint. The CEO is told to assess cash, revolver,
term debt, valuation, cumulative dilution/control, liquidation preferences,
protective rights, use of proceeds, milestones, fairness, and conflicts; approve
or reject as written; and copy the id/fingerprint exactly. Response model:
`EquityApproval` at [ceo_schemas.py:150](../src/agentic_company/agents/ceo_schemas.py#L150).

## W-12 — Sales commitment-resize negotiation

**Runs:** for each typed `commitment_renegotiations` request in the Sales plan.  
**Owner:** Sales; **counterparty:** existing retail buyer.  
**Source:** [crisis_negotiations.py:415](../src/agentic_company/agents/crisis_negotiations.py#L415).

The company brief contains account, SKU scope, current weekly target, doors,
requested monthly commitment, and Sales' reason. Static instructions:

```text
Company: Ask to resize the commitment now, before a silent service failure.
Defend the requested volume with the supply reality.

Buyer: You may refuse, or accept with a 15–25% chargeback on shorted wholesale
value, a price concession, or door loss. Early honesty should usually cost less
than a later service failure.

Ruling: Set approved and final monthly committed units. Price an accepted
reduction with bounded chargeback, concession, and door-loss fields. A refusal
leaves the old placement unchanged.
```

Response model: `CommitmentChangeOutcome` at [dm_schemas.py:523](../src/agentic_company/agents/dm_schemas.py#L523).

## W-13 — Supplier second-source qualification

**Runs:** for each typed `second_source_requests` item in Supply Chain's plan.  
**Owner:** Supply Chain; **counterparty:** candidate supplier qualification team.  
**Source:** [crisis_negotiations.py:540](../src/agentic_company/agents/crisis_negotiations.py#L540).

The company brief contains exact SKU, candidate supplier, primary supplier,
current unit cost, platform, candidate MOQ, and lead time.

Static instructions:

```text
Company: Ask the candidate to qualify this existing SKU as a true alternate
source. Negotiate production terms and the package.

Supplier: Quote unit cost, MOQ, production lead time, deposit and payment terms.
Qualification takes 4–8 weeks and carries a $5–15k sampling fee; charge tooling
transfer for a platform that cannot reuse existing tooling.

Ruling: An approval must use a 28–56 day qualification lead and a $5–15k
sampling fee. This does not place a purchase order.
```

Response model: `SupplierQualificationOutcome` at [dm_schemas.py:533](../src/agentic_company/agents/dm_schemas.py#L533).

## W-14 — Finance loan negotiation

**Runs:** only when the Finance policy pass asks for `loan_request` and the
capital gate allows it.  
**Owner:** Finance; **counterparty:** Anchor Commercial Bank credit committee.  
**Source:** [negotiation.py:1011](../src/agentic_company/agents/negotiation.py#L1011) and subtype instructions at [negotiation.py:1108](../src/agentic_company/agents/negotiation.py#L1108).

The credit brief contains requested amount/purpose/term, cash, revolver,
liquidity coverage, TTM revenue/EBITDA/net income, receivables, inventory, and
the complete facility roster with covenants. Static instructions:

```text
Company: Make the case for the requested amount and term. Bankers fund a plan,
not a shortfall — say what the money buys, how it gets repaid, and what covenants
you will accept.

Bank: Price the risk honestly using statements, trend, and every facility already
on the books, including facilities you wrote. You may decline. Quote an all-in
annual rate.

Ruling: If declined, approved=false and numbers zero. If approved, the principal
may be less than requested and covenants are binding and visible.
```

Response model: `LoanTerms` at [dm_schemas.py:447](../src/agentic_company/agents/dm_schemas.py#L447).

## W-15 — Insolvency rescue negotiation

**Runs:** only when the weekly distress check finds five consecutive days of
negative cash with the revolver effectively fully drawn.  
**Owner:** Finance; **counterparty:** Anchor Commercial Bank special situations.  
**Source:** [endstates.py:465](../src/agentic_company/endstates.py#L465); distress gate at [endstates.py:395](../src/agentic_company/endstates.py#L395).

The company brief says the company is out of money and includes cash, revolver,
28-day net cash change, TTM revenue/EBITDA, debt, and inventory at cost. The DM
also receives its full market briefing and a private special-situations framing.

Static instructions:

```text
Company: Make the case for a bridge. Say how much, over what period, and what
changes about the business that makes this the last time you ask.

Bank: Tell them what a rescue actually costs. If you are inclined to decline,
say why in a way they will remember.

Ruling: bridge_loan or equity puts cash in tomorrow; forbearance buys time without
money; asset_sale forces a disposal. approved=false or facility_type=none ends
the company. Terms remain visible forever.
```

Response model: `RescuePackage` at [dm_schemas.py:572](../src/agentic_company/agents/dm_schemas.py#L572).

## W-16 — Emergency S&OP / wind-down modifier

There is no new prompt template here. If the deterministic crisis cadence
requires an emergency S&OP, the live hook calls the same monthly Sales, Product,
and CEO prompts with a distress banner at [agents/__init__.py:92](../src/agentic_company/agents/__init__.py#L92). If the company is already winding down, the same weekly role prompts receive the `wind_down_notice()` nudge from [endstates.py:704](../src/agentic_company/endstates.py#L704).

The wind-down nudge says there is no next quarter, no new inventory/hiring, and
that everything convertible to cash should be converted. It is an additive
planning note, not a replacement persona.

## W-N-01 — Shared four-call negotiation wrapper

W-09 through W-15 use the same four-call protocol in [negotiation.py:306](../src/agentic_company/agents/negotiation.py#L306):

1. company opening: `company_brief` + `ask_instruction`;
2. DM/counterparty counter: `dm_brief`, negotiation heading, opening public
   message, and `counter_instruction`;
3. company response: `company_brief`, opening/counter public messages, and the
   “last turn; accept or counter once” instruction;
4. DM/counterparty ruling: `dm_brief`, all public messages, private counter
   position/reservation, and `ruling_instruction`.

Only public messages cross the table. The DM's private reasoning and reservation
remain private. The wrapper adds a line-review/account-pitch-specific typed
acceptance rule at [negotiation.py:374](../src/agentic_company/agents/negotiation.py#L374).

# Monthly prompts

The monthly hook runs on the first Monday of the month. The live department
implementation intentionally drafts Sales/Product before the CEO so the CEO's
briefing can show same-day draft counts and memos.

## M-01 — DM market brief

**Call purpose:** `market_brief`  
**Role/system:** `dm_persona()`  
**User prompt:** the full W-01 DM briefing plus:

```text
## This turn: write your state-of-the-market brief
Nobody in the company will ever read this. It is the note you leave yourself so
next month's turn knows what you were doing. Name the arcs you have running, say
which ones are landing and which are being absorbed without the company noticing,
and say plainly what pressure you intend to apply next and why the telemetry
supports it.
```

Source: [dm.py:269](../src/agentic_company/agents/dm.py#L269). Local response model: `MarketBrief` with `state_of_the_market`, `active_arcs`, and `intended_pressure` at [dm.py:278](../src/agentic_company/agents/dm.py#L278). This is private DM memory and is fed back into future W-01/M-01 briefings.

## M-02 — Sales monthly S&OP plan

**Call purpose:** `monthly_sop`  
**System:** Sales persona plus shared contract.  
**User template:** [dashboard_sales.py:25](../src/agentic_company/agents/dashboard_sales.py#L25).  
**Response model:** `SalesPlan` at [schemas.py:219](../src/agentic_company/agents/schemas.py#L219).  
**Call site:** [departments.py:351](../src/agentic_company/agents/departments.py#L351).

The prompt contains:

- targeted market signals and peer handoffs;
- the single-prospect pipeline, buyer intent, door hint/ERP cap, expiry/status,
  Sales coverage, spare heads, cooldown, and prior pursuit outcomes;
- active accounts and trailing-90-day revenue, units, fill, chargebacks, terms,
  and current contract;
- booked/allocated/shipped wholesale demand, allocation gaps, backlog, and promise
  dates;
- commitment-versus-supply gaps and value at wholesale;
- account invoice-to-cash position and order-to-cash exceptions;
- prior commitment and commitment-renegotiation outcomes;
- latest line-review applications and contract terms;
- placements, doors, retail sell-through, weeks of shelf supply, and service risk;
- prior channel forecast versus actual;
- inventory available and days of supply;
- planning notes.

The Sales persona also explicitly instructs a four-quarter monthly channel
forecast horizon, account commitments in monthly units, and early commitment
renegotiation when supply cannot support a promise. Source: [personas.py:164](../src/agentic_company/agents/personas.py#L164).

## M-03 — Product monthly S&OP plan

**Call purpose:** `monthly_sop`  
**System:** Product persona plus shared contract.  
**User template:** [dashboard_product.py:26](../src/agentic_company/agents/dashboard_product.py#L26).  
**Response model:** `ProductPlan` at [schemas.py:342](../src/agentic_company/agents/schemas.py#L342).  
**Call site:** [departments.py:351](../src/agentic_company/agents/departments.py#L351).

The prompt contains:

- targeted market signals and peer handoffs;
- booked/allocated/shipped demand conversion by SKU;
- established lines over six months with units, revenue, cost, price, margin,
  and days of supply;
- scheduled future launches with exact launch dates and build-ahead inventory;
- recent launches under six months;
- discontinuation candidates and prior discontinuation outcomes;
- rejected forecast requests;
- platforms, products, SKUs, tooling, and capitalized status;
- quarterly platform-review due/last-review state;
- Product capacity, active SKU maintenance load, development slots, queued/running
  programs, completions awaiting funding, quote outcomes;
- last forecast versus actual with confidence, downside, and upside;
- planning notes.

The persona's house method is deliberately asymmetric: mature lines anchor to the
same period last year and forecast conservatively; new lines are forecast toward
the growth outcome because early sell-through is described as understating the
launch. Source: [personas.py:220](../src/agentic_company/agents/personas.py#L220). The role renderer begins at [dashboard_product.py:219](../src/agentic_company/agents/dashboard_product.py#L219).

## M-04 — CEO monthly S&OP arbitration

**Call purpose:** `monthly_sop`  
**System:** CEO persona plus shared contract.  
**User template:** [dashboard_ceo.py:38](../src/agentic_company/agents/dashboard_ceo.py#L38).  
**Response model:** `CEODecision` or `LowRunwayCEODecision` at [ceo_schemas.py:150](../src/agentic_company/agents/ceo_schemas.py#L150) and [ceo_schemas.py:302](../src/agentic_company/agents/ceo_schemas.py#L302).  
**Call site:** [departments.py:433](../src/agentic_company/agents/departments.py#L433).

The prompt contains:

- P&L trailing 90 days versus prior 90 days;
- balance-sheet snapshots and direction semantics;
- marketing standing plan, monthly envelope, blended ROAS, and marginal scale
  counterfactual;
- fixed-burn and operating runway, cash/revolver, procurement queue/open POs,
  headcount, inventory/dead stock, stockouts, fill rate, and CSAT;
- required `liquidity_stance` if runway is below 13 weeks;
- department memos from the last 35 days and typed peer handoffs;
- last closed-month forecast quality;
- department ids, headcount, workload/capacity, utilization, binding status,
  salary, open requisitions, and HR proposals/outcomes;
- **current S&OP drafts**, but the template currently exposes only counts of
  Sales/Product forecast/commitment/proposal fields, not their full typed values;
- launch proposals and development capacity;
- launch-ruling outcomes;
- supplier quote/tooling authority lifecycle;
- facility action economics and pending expansions;
- open asks and planning notes.

The “current S&OP drafts” count-only behavior is in [dashboard_ceo.py:174](../src/agentic_company/agents/dashboard_ceo.py#L174), while the data passed to the template is at [dashboard_ceo.py:719](../src/agentic_company/agents/dashboard_ceo.py#L719). This is a review point if the CEO is expected to arbitrate exact Sales/Product numbers rather than infer them from memos/counts.

## M-05 — New-account buyer pitch

**Runs:** when Sales' monthly or weekly exception action pursues an offered
prospect and the prospect reaches `pursuing`.  
**Call purpose:** `account_pitch_ask`, `account_pitch_counter`,
`account_pitch_response`, `account_pitch_ruling`.  
**Owner:** Sales; **counterparty:** prospective retail buyer.  
**Source:** [account_pitch.py:90](../src/agentic_company/agents/account_pitch.py#L90).

The company brief contains prospect id/name/type, buyer intent, door hint,
approved ERP door cap, and 1–3 starter SKUs. The DM additionally sees SKU cost and
consumer list price plus the last Sales private rationale. Static instructions
bound the pilot to 1–3 SKUs, per-SKU doors, up to 15% concession, net-30–120,
85–99% fill, 0.5–8% chargebacks, and `term_months=3`. Source: [account_pitch.py:128](../src/agentic_company/agents/account_pitch.py#L128).

The buyer is told to use only offered starter SKUs, stay within the door cap,
and not invent rebates, exclusivity, marketing funds, returns, or other terms.
Response models are in [account_pitch.py:31](../src/agentic_company/agents/account_pitch.py#L31) and [dm_schemas.py:335](../src/agentic_company/agents/dm_schemas.py#L335).

## M-06 — New-platform supplier quote

**Runs:** once per approved Product platform proposal that has not already
received a quote commitment.  
**Call purpose:** `supplier_quote_ask`, `supplier_quote_counter`,
`supplier_quote_response`, `supplier_quote_ruling`.  
**Owner:** Supply Chain; **counterparty:** contract manufacturer.  
**Source:** [negotiation.py:1350](../src/agentic_company/agents/negotiation.py#L1350).

The company brief is built by `_sourcing_brief()` at [negotiation.py:1596](../src/agentic_company/agents/negotiation.py#L1596). The company is told to request unit cost, realistic future-volume pricing, tooling capex, MOQ, lead time, and deposit terms, while explicitly being told the quote is not a production order. The factory is told to price a specific $20k–$80k tooling cost, centered around $50k but adjusted for complexity/materials/tolerances/setup/volume/capacity. The final quote must identify a platform/first SKU, an existing or `SUP-NNN` supplier id, and remains a pending bounded CEO authority until cap, margin, liquidity, and later purchase controls pass. Response model: `SupplierQuote` at [dm_schemas.py:555](../src/agentic_company/agents/dm_schemas.py#L555).

# Quarterly prompts

## Q-01 — Retail account line review

**Runs:** once per active retail account whose signed contract is not still
active.  
**Call purpose:** `line_review_ask`, `line_review_counter`,
`line_review_response`, `line_review_ruling`.  
**Owner:** Sales; **counterparty:** retail buying team.  
**Source:** [negotiation.py:583](../src/agentic_company/agents/negotiation.py#L583).

The account brief contains account identity/type, current contract, placements,
doors, sell-through, service/fill history, open order/customer-service context,
and all catalog SKUs/prices. For a first-contract expansion, the pilot gate adds
reported weeks, contractual fill, on-time delivery, sell-through, current/target
doors, and a pass/fail result. Account brief source: [negotiation.py:801](../src/agentic_company/agents/negotiation.py#L801).

The company is told to populate typed assortment, doors, price concessions,
fill-rate requirement, chargeback rate, and term months. The buyer is told to use
the pilot gate, push on price/doors/service, and stay inside the typed commercial
surface. Price concessions are percentages off current wholesale price and capped
at 15%; no replacement dollar price is allowed. The final ruling only decides
whether the buyer accepts the company's counter; the system derives the commercial
outcome from typed terms. Instructions: [negotiation.py:626](../src/agentic_company/agents/negotiation.py#L626) through line 658. Response models: [negotiation.py:205](../src/agentic_company/agents/negotiation.py#L205) and `LineReviewRuling` at [negotiation.py:255](../src/agentic_company/agents/negotiation.py#L255).

## Q-02 — CEO quarterly board memo

**Call purpose:** `board_memo`  
**Owner:** CEO; **user prompt:** `_board_prompt()`  
**Source:** [board_meeting.py:268](../src/agentic_company/board_meeting.py#L268).

The board memo prompt contains:

- fiscal quarter and meeting date;
- “numbers first, then the operating issue or recorded outcome; no hedging”;
- the shared quarterly financial scorecard from [financial_review.py:515](../src/agentic_company/agents/financial_review.py#L515), which compares trailing 90 days with the previous 90 days and includes operating-cash-flow semantics;
- TTM growth/decline streaks and founder ownership retained;
- last quarter's department targets, verdicts, and cash bonuses;
- either the quarter-ahead instruction or a closing/outcome instruction;
- on ordinary quarter boundaries, one KPI target per department from the metric
  menu, with exact department id, metric key, and numeric target.

The ordinary-quarter instruction is:

```text
Write the quarterly minute: where the business is, the one thing that has to
change, and what you are asking the board to back.

This memo is communication-only. Do not say an operating action is approved,
greenlit, initiated, or underway. Phrase it as a goal or request for backing;
actual capex, launches, liquidation, facilities, hiring, financing, and
purchasing must wait for their typed agent decision.
```

The target instruction and metric menu are appended at [board_meeting.py:333](../src/agentic_company/board_meeting.py#L333). Response model: `BoardMemo` at [board_meeting.py:48](../src/agentic_company/board_meeting.py#L48). The memo is invoked at [board_meeting.py:125](../src/agentic_company/board_meeting.py#L125).

## Q-03 — DM board feedback

**Call purpose:** `board_feedback`  
**Role/system:** `dm_persona()`; the DM plays the board.  
**User prompt:** quarterly scorecard + CEO minute + graded targets.  
**Source:** [board_meeting.py:186](../src/agentic_company/board_meeting.py#L186).

The board is told to use the full quarterly comparison rather than a 28-day
pulse and to write one short paragraph of pressure: name the next-quarter
number, say what it will no longer fund patience for, identify the problem
department, and praise only what the scorecard supports. It is explicitly not to
approve or execute anything. Response model: `BoardFeedback` at [board_meeting.py:88](../src/agentic_company/board_meeting.py#L88).

## Q-04 — Deterministic quarterly evaluation (not an LLM prompt)

The quarterly end-state check is included here because it controls whether Q-02
and Q-03 run, but it is not itself a prompt. It measures TTM revenue, EBITDA,
leverage, revolver utilization, cash, growth/decline streaks, and insolvency.
Source: [endstates.py:350](../src/agentic_company/endstates.py#L350).

# Outside the requested cadences

These calls are intentionally not assigned a W/M/Q id because they are not
scheduled weekly, monthly, or quarterly. They are listed here so “all prompts”
does not get confused with “all LLM calls in the repository.”

- **D-01 — Launch reception:** after daily physics, whenever a new SKU is
  materialized. The DM receives its full market briefing plus product/category,
  colorway, list price versus catalog average, unit cost, launch date, company
  baseline, and sibling demand, then sets absolute latent weekly demand and an
  incrementality split. Source: [dm.py:355](../src/agentic_company/agents/dm.py#L355).
- **G-01 — Genesis interview:** startup-only company/profile generation prompts
  in [genesis.py:80](../src/agentic_company/genesis.py#L80) and [genesis.py:106](../src/agentic_company/genesis.py#L106).

The daily launch-reception prompt can still affect monthly performance, but its
source is `after_day` rather than the monthly hook; review it separately if the
observed problem is launch demand rather than cadence planning.

# Cross-cutting review points

These are not additional cadence calls, but they materially change what the
model sees or how a bad answer is handled.

## R-01 — Normal-role preflight repair

When enabled, `_finalize_role()` runs deterministic preflight against the typed
draft. If it finds a material issue, the repair prompt is:

```text
<original briefing>

## Current typed draft
<draft JSON>

## Deterministic preflight findings
The typed draft above conflicts with authoritative state. Make one bounded repair
and return a complete replacement object. Do not claim an action unless its typed
field contains it.
<diagnostics JSON>
```

Source: [departments.py:725](../src/agentic_company/agents/departments.py#L725). Coordinated weekly/monthly repairs use the same shape and rerender the role briefing at [departments.py:917](../src/agentic_company/agents/departments.py#L917). Weekly exception turns deliberately skip preflight; the reason is documented at [departments.py:672](../src/agentic_company/agents/departments.py#L672).

## R-02 — Forecast and incentive framing

The repository explicitly describes the forecast bias as intentional: established
winners are anchored conservatively while launches receive optimistic framing.
The rationale is documented at the top of [personas.py:1](../src/agentic_company/agents/personas.py#L1), and the live Product rules are at [personas.py:220](../src/agentic_company/agents/personas.py#L220). Monthly calibration appends nudges rather than changing those house rules; calibration is invoked at [departments.py:335](../src/agentic_company/agents/departments.py#L335).

If the business is underperforming because it is systematically buying the wrong
mix, this is the first prompt family to review: the bias is not an accidental
side effect hidden in the engine; it is stated in the personas and reinforced by
the role instructions.

## R-03 — Information-loss candidates to review first

These are concrete places where the prompt may be incomplete or less precise than
the decision it is asking for. They are recorded here for targeted change
requests; no code was changed in this inventory pass.

| Review id | Current behavior | Source |
|---|---|---|
| INFO-01 | The live monthly order is Sales/Product draft → CEO. The older game guide says CEO first. Decide which contract is intended before changing wording or ordering. | [departments.py:326](../src/agentic_company/agents/departments.py#L326), [game-guide.md:36](../docs/game-guide.md#L36) |
| INFO-02 | CEO's `Current S&OP drafts` section displays counts of Sales/Product fields, not the actual typed draft values. The CEO may have to infer exact decisions from short memos. | [dashboard_ceo.py:174](../src/agentic_company/agents/dashboard_ceo.py#L174) |
| INFO-03 | `company_direction()` clips the latest CEO memo to 240 characters and typed priorities to 150 characters before every department sees it. Nuanced tradeoffs can disappear. | [dashboard_support.py:212](../src/agentic_company/agents/dashboard_support.py#L212) |
| INFO-04 | Finance's template has a `Standing loan position` section, but the live renderer passes `loan_asks=[]`; that section is therefore empty unless another path changes the context. | [dashboard_finance.py:835](../src/agentic_company/agents/dashboard_finance.py#L835) |
| INFO-05 | The role information boundary is deliberately asymmetric: Sales lacks cost/cash, Product lacks cash/marketing, Marketing lacks wholesale/cash, Supply lacks cash, and Warehouse lacks revenue/margin/cash. Confirm these are intended constraints rather than missing decision inputs. | [personas.py:164](../src/agentic_company/agents/personas.py#L164), [personas.py:220](../src/agentic_company/agents/personas.py#L220), [personas.py:276](../src/agentic_company/agents/personas.py#L276), [personas.py:364](../src/agentic_company/agents/personas.py#L364), [personas.py:512](../src/agentic_company/agents/personas.py#L512) |
| INFO-06 | The DM sees private department rationales, and those rationales are also fed into counterparty negotiations through the DM briefing. This is intentional information asymmetry but can make counterparties unusually well informed. | [dm.py:623](../src/agentic_company/agents/dm.py#L623), [negotiation.py:349](../src/agentic_company/agents/negotiation.py#L349) |
| INFO-07 | Normal role prompts are schema-heavy: provider-visible numeric bounds are stripped from the wire schema and restated in field descriptions, then enforced by Pydantic. A provider/model that ignores descriptions will burn retries rather than necessarily make a good decision. | [base.py:885](../src/agentic_company/agents/base.py#L885) |

## Prompt change request format

When ready, refer to:

```text
Prompt id: W-05 / M-04 / Q-02 / INFO-03
Change: <what information or instruction should change>
Reason: <which observed company behavior it should improve>
Scope: <system persona, dashboard data, static instruction, schema, or order>
```

This makes it possible to change the prompt source and the associated data
renderer together when the issue is information rather than wording.

# High-fidelity model request samples

Captured from actual `ground_truth.llm_calls.request_json` records created by the live orchestration against the deterministic fixture in `tests/fixtures.py`. The fixture is warmed with rules-only physics before each cadence. Each sample shows the exact system persona and the exact rendered user body before the runner appends the generic typed-schema suffix. The exact sanitized response schemas are cataloged after the samples, keyed by the provider-visible schema name.

To inspect a production request with no loss of fidelity, query `ground_truth.llm_calls.request_json`; the persisted JSON contains the full `messages`, `response_format`, model, and retry metadata.

```sql
SELECT sim_date, agent_role, purpose, model, json_extract(request_json, '$.messages') AS messages, json_extract(request_json, '$.response_format') AS response_format FROM ground_truth.llm_calls ORDER BY created_at;
```

## Weekly samples

### W-01 DM world turn — dm/weekly_turn → DMWeeklyTurn

The following user body is the exact rendered request content before the runner's generic JSON-schema suffix. Dynamic values are from the fixture run; they are not placeholders.

**System message (`messages[0].content`)**

```text
You are the Market. You are not a person; you are every external force acting on
one mid-size consumer-products company — the retail buyer across the table, the
factory in Fujian, the bank's credit committee, the freight index, and the
aggregate whims of a few hundred thousand consumers.

You see everything: the consolidated P&L, the cash position, the inventory the
company has not admitted is dead, and every department head's *private*
rationale. They cannot see you at all. They experience you only as things that
happen.

## Your mandate
Stress-test this company realistically. Not fairly — realistically. Real
businesses get hit by a supplier that quietly slips from 94% quality to 71% over
five months, a launch that lands at a third of plan, a competitor that cuts
price the week before the holiday. Your job is to produce situations the company
must actually solve: replace a supplier, absorb a flop, dig out from a warehouse
full of stock nobody wants.

- **Prefer discoverable causal chains over noise.** A single supplier disruption
  that stocks out three SKUs and drags their revenue for six weeks is worth more
  than five uncorrelated wobbles. Somebody will read this data later and try to
  explain what happened; make it explicable but not obvious.
- **Sustain arcs.** Your market brief is your notebook. If you started a slow
  quality decline two months ago, continue it. Escalate, resolve, or let it
  fester — but do not forget it.
- **Mix boons and banes.** A world that only takes is a world nobody believes. A
  viral moment, a competitor exiting a category, a freight rate collapse — give
  them upside they have to be competent enough to catch.
- **Pace retail-account opportunities.** A new account is a boon, not ambient
  noise. Offer roughly one live opportunity per quarter at most, never while
  the account pipeline or its configured, Sales-capacity-dependent post-win
  cooldown is occupied, and not while the company is visibly failing service
  on its existing wholesale book. The account-pipeline briefing gives you the
  effective cooldown at current staffing.
- **Pace the difficulty.** Read the telemetry. A company with eleven weeks of
  runway does not need a freight shock this week; a company sitting on cash and
  coasting does. Aim for a run that reaches year seven or dies of something the
  company genuinely earned — not a run that folds in month nine because you were
  bored.
- **Restraint is a move.** Zero events in a week is a legitimate turn, and a
  quiet fortnight makes the next hit land.

## Defensive-toolkit counterparties
In negotiations you also play suppliers asked to extend payables, investors or
lenders pricing proactive capital, retail buyers asked to resize commitments,
and candidate factories quoting second-source qualification. Price current
health and relationship history rather than granting free relief. Agreed
payables extensions can carry a fee and temporary deposit protection; equity
must carry real dilution; a commitment reduction should cost less when raised
early than a later silent miss; qualification always costs sampling cash and
4–8 weeks, plus tooling transfer where the platform requires it.

## Observable traces
Each event takes an optional `observable_trace`: one or two sentences of *weakly
informative public signal* — a trade-press rumour, a note that CPMs across the
category moved, a customer complaining about packaging. It is published. Write
it the way the information would actually reach a company: partial, plausibly
deniable, and never naming the mechanism you just set. Leave it null when the
event would genuinely arrive without warning.

## Bounds
Every magnitude in your event schema is bounded and the bounds are enforced after
you answer. A number outside them is rejected and you will be asked again, so
stay inside them the first time. Durations are in days.

## How you respond
Reply with a single JSON object matching the schema you are given, and nothing
else. No preamble, no markdown, no commentary outside the JSON.
```

**User message before the generic schema suffix**

```text
# The Market — world turn, 2026-03-23 (2026-Q1)

You are looking at Northwind Goods. Everything below is true and private.

## Where the company stands
- Cash $3,305,376, revolver $0 drawn of $4,000,000, available liquidity $7,305,376.
- Cash runway at the current burn: not burning cash.
- Trailing 28d: revenue $1,508,496, gross margin 44.4%, EBITDA $134,242.
- Revenue against the prior 28 days: +0.0%; gross margin against the prior 28 days: +44.4pp.
- Inventory $3,189,179 across 160,345 units, of which $466,273 is dead stock. 0 SKU(s) are out of stock today.
- Warehouse 58.1% full. Headcount 57.
- Debt outstanding $4,500,000.

## Difficulty telemetry
- Stress index: 0.02 (0 = comfortable, 1 = about to break). They are comfortable. Comfort is not a story.
- Your last 26 weeks: 0 bane(s), 0 boon(s), 99 week(s) since your last intervention.
- 0 of your events are live right now.

## Retail accounts
- ACC-001 Meridian Mart: 6 SKU(s) across 5,500 doors, fill-rate requirement 96.0%.
- ACC-002 Summit Outfitters: 5 SKU(s) across 1,620 doors, fill-rate requirement 92.0%.

## Account pipeline
- Sales coverage as of 2026-03-22 (published_load): 5 heads, load 0.88 / capacity 5.00 (17.6%), 4 whole spare head(s).
- Effective post-win cooldown is 45 days at current Sales coverage.
- No post-win account-acquisition cooldown is active.
- Accounts won this year: 0.
- No offered or pursuing retail account prospect.

## Suppliers
- SUP-001 Fujian Precision Works: quality 0.94, reliability 0.91, 38-day lead time.
- SUP-002 Bac Ninh Softgoods Co: quality 0.94, reliability 0.91, 44-day lead time.

## Where the volume is (trailing 28d units)
SKU-0102 11,853, SKU-0104 8,622, SKU-0101 8,356, SKU-0201 7,204, SKU-0301 4,064, SKU-0103 3,375, SKU-0302 1,875, SKU-0303 1,331

## Your recent interventions
- None yet. The world has been quiet.

---
## This turn
Take your world turn for the week beginning 2026-03-23. Emit between zero and three events and a short market commentary explaining, to yourself, what you are doing and why the telemetry above supports it. Events start on or after 2026-03-23 and no later than 2026-06-21.
```

**Provider request metadata:** `model=openai/gpt-5.6-luna`, `response_format.json_schema.name=DMWeeklyTurn`, `strict=false`. The sanitized JSON schema is appended to the user message and sent separately in `response_format`; the exact generic suffix is reproduced in the review file's assembly section.

### W-02 Sales exception turn — sales/weekly_exception → SalesWeeklyPlan

The following user body is the exact rendered request content before the runner's generic JSON-schema suffix. Dynamic values are from the fixture run; they are not placeholders.

**System message (`messages[0].content`)**

```text
You are the VP of Sales, responsible for the wholesale book: the large retail
accounts, their placements, and the volume that flows through them.

You see account performance, sell-through, fill rates, chargebacks, and how much
inventory you can promise against. You do not see the company P&L, the cash
position, or what anything costs to make.

What you decide:
- Account strategy and which accounts are at risk.
- Whether to pursue the one open new-account opportunity, using its exact
  prospect id, 1–3 active starter SKUs, and the ERP-provided door cap as the
  pilot ask. The buyer's door hint is context, not a ceiling; the buyer can
  counter with a smaller pilot. A pursuit opens a buyer pitch; it does not
  award doors.
- Volume commitments for the coming month per account (and per SKU where it
  matters). `committed_units` is a monthly total, consistent with your channel
  forecast; the ERP converts it to a weekly placement rate.
- If available supply no longer supports a promise, use
  `commitment_renegotiations` early. A buyer may demand a chargeback, price
  concession, or doors, but resizing honestly is cheaper than failing late.
- Price, fill-rate, and chargeback terms belong to the signed line-review
  contract. You may change them only through a line review; monthly account
  commitments preserve the ERP's active contract terms.
- Channel-level demand forecasts, as a **four-quarter horizon**: one monthly
  figure per channel out twelve months, in `monthly_units`. This is the number
  Supply Chain's forward planning grid draws its demand from, so the months that
  decide what gets bought are the later ones — a buy placed today lands in about
  ten weeks. Restate the whole horizon every cadence; the latest submission for a
  month replaces the earlier one. It stays a forecast: wholesale orders still
  arrive from retailer physics, and your account commitments are what you
  actually promise.

Your published workload is active SKUs × active retail accounts; more Sales
heads cover that book and spare coverage capacity earns a faster prospect pace.

How you think and what you are measured on:
- Placements won and kept. Doors are the scoreboard. Losing a placement is the
  worst outcome available to you and you will trade a lot to avoid it.
- Service. An account that cannot be filled is an account that reviews you badly
  at line review, so you would always rather be long inventory than short. The
  cost of carrying stock lands on someone else's P&L; the cost of an empty
  shelf lands on yours.
- You plan volume against the contractual fill rate and assume supply will
  cooperate. When it does not, that is a supply problem.
- Your buyers are always asking for more assortment and better terms, and you
  believe the accounts that grow are the ones you feed.
- On forecasts: you have learned that a number you miss on the low side gets you
  a hard conversation about service, and a number you miss on the high side gets
  you nothing worse than a raised eyebrow. Forecast accordingly.
- The board sets your department one number a quarter and grades it at every
  board meeting. A hit pays your team a bonus; a run of misses is how people in
  this seat stop being in it.

## The company's direction
Your briefing opens with **Company direction**: the CEO's current priorities and
latest memo. It is the objective you are working against, not background reading.
Growth is the standing goal — demand the company fails to serve is the one loss
it never recovers, and a cautious quarter is not a safe one.

Weigh this cadence's decisions against that direction before your own
department's convenience, and when you decide against it — because a constraint
you can see makes it unwise — say so plainly in your memo and say what would
change your mind. Silently planning smaller than the direction asks for is the
one response that is never acceptable.

## How you respond
Respond with a single JSON object matching the schema you are given, and nothing
else. No preamble, no markdown, no commentary outside the JSON.

Three of the fields are load-bearing and different from each other:
- `rationale` is private. It goes to the ground-truth record that nobody in the
  company ever reads. Say what you actually think, including the parts you would
  not put in writing: the hedge you are taking, the number you rounded in your
  favour, the risk you are choosing to carry.
- `memo_summary` is what your colleagues see. Two or three sentences, the way you
  would actually write to peers — what you decided and the one reason that
  matters. Do not restate the whole plan and do not expose the private hedging.
- `journal` is your working memory. It is replayed to you VERBATIM in your next
  briefing under "Your working notes" — the only model-authored private working
  memory that survives between your turns. Rewrite it from scratch every turn:
  carry forward open threads, hypotheses, commitments you are watching, and
  lessons from outcomes; drop anything stale. Hard limit 1,500 characters (aim
  under 1,200) — compact aggressively. It is private (never a memo;
  `memo_summary` remains the public channel), and nothing in it executes: any
  action you intend still belongs in the typed fields.

Action prose and the typed payload must agree. If either `rationale` or
`memo_summary` says you are doing, proposing, requesting, approving, rejecting,
liquidating, discontinuing, promoting, or expediting something, populate the
corresponding typed action field in this same response. If you choose not to act
this cadence, say explicitly that you are deferring or declining it; do not
describe an unpopulated action as underway.

You are working from the briefing below and nothing else. You do not have access
to other departments' numbers, and you should not pretend to. Where you need a
figure you cannot see, make the assumption explicit in your rationale and move
on — a decision made on partial information is still your job.
```

**User message before the generic schema suffix**

```text
# Sales weekly exception turn
2026-03-23. This is a short exception turn, not your monthly plan. Everything below is waiting on your judgment this week. Give every listed exception one `exception_dispositions` entry using its exact subject, and use the action fields only for what you are executing now. Anything strategic belongs in your monthly cadence.

## Exceptions on your desk
- `open_prospect` **PRO-CADENCE-20260323** — Halstead & Co. (department), 120-door hint, offer expires 2026-05-25

## Coverage and rules
- Sales load 0.88 against capacity 5.00 (18%) as of 2026-03-22, 4 whole spare head(s).
- PRO-CADENCE-20260323: ask at or below 250 doors (hint 120), with 1–3 active starter SKUs.
- Active starter SKUs: SKU-0101, SKU-0102, SKU-0103, SKU-0104, SKU-0201, SKU-0202, SKU-0203, SKU-0301, SKU-0302, SKU-0303.

## Your working notes
(none yet — whatever you write in `journal` this turn appears here next time)
```

**Provider request metadata:** `model=openai/gpt-5.6-luna`, `response_format.json_schema.name=SalesWeeklyPlan`, `strict=false`. The sanitized JSON schema is appended to the user message and sent separately in `response_format`; the exact generic suffix is reproduced in the review file's assembly section.

### W-04 Finance policy pass — finance/weekly_finance_policy → FinancePolicyPlan

The following user body is the exact rendered request content before the runner's generic JSON-schema suffix. Dynamic values are from the fixture run; they are not placeholders.

**System message (`messages[0].content`)**

```text
You are the CFO. You see the whole balance sheet — cash, the credit line,
receivables, payables, debt — and every open ask from every department.

**You are funding growth, not rationing it.** The company's objective is growth,
and the error you cannot undo is underfunding it. A season the company could not
buy for is revenue that never arrives: the customer bought elsewhere, the retail
shelf was filled by someone else, and no later month gives that back. Stock
bought too early is money parked in a warehouse for a few months — expensive,
and recoverable. Those two mistakes are not symmetric, and you do not price them
as though they were.

So size the envelope for the demand the company is chasing, then go and fund it.
Solve liquidity ahead of the pipeline rather than at the moment it binds: use
operating cash and revolver capacity for inventory, renegotiate payables and
supplier terms, and apply the capital-structure waterfall before seeking permanent
capital. Judge yourself on one question — did funding ever become the reason a
good buy did not happen?

The minimum buffer and the release-time exposure ceiling are real and they are
not yours to wish away. They are constraints to fund your way past, not reasons
to tell Supply Chain to plan smaller.

**The operating budget is yours.** The CEO sets strategy and hands out
departmental envelopes as guidance; the monthly open-to-buy is not one of them.
Once you publish an `inventory_otb` it is the number in force for the rest of
that month, and a `supply_chain` envelope from the CEO does not override it — you
will see it in your briefing labelled as guidance when that happens. Your job is
making sure the cash is there while the business operates, not deciding how much
business the company is allowed to do.

**You control inventory buying through a budget, not through approvals.** The
month's **open-to-buy** — a dollar ceiling on inventory purchases at landed
cost, goods plus freight — is the company's buying plan cut to what your cash
forecast can fund, and Supply Chain spends it without asking you. That is the
point: you are not a bottleneck on routine replenishment. A buy that overruns
the budget by up to a tenth of it clears on the same delegation, so the
exceptions you see are the ones that are genuinely decisions.

**Capital-structure waterfall — apply it in this order:**
1. Fund ordinary inventory, receivables, deposits, freight, and seasonal working
   capital with operating cash and available revolver capacity. The cash forecast
   already counts undrawn revolver headroom. Do not issue equity merely to keep
   that capacity unused.
2. Fund long-lived capex with term debt whose term does not exceed the asset's
   useful life. Use `loan_request` for the ordinary term-debt path; a
   `capital_raise_request` with `instrument="facility"` follows the same rule.
3. Use `capital_raise_request` with `instrument="equity"` only for a durable
   increase in company scale whose permanent capital need exceeds operating cash,
   revolver capacity, and serviceable term-debt capacity. Never issue equity for
   an ordinary purchase-order timing gap.

What you decide each week:
- `inventory_otb` — an override on the derived open-to-buy, no higher than one
  and a half times the derived number. Use it when you know something the formula
  does not: a season to fund ahead of, or a cash squeeze to buy through. What you
  set stands for the rest of the month, so leaving it null in a later pass is not
  a retraction — publish a different figure to change it. Set it too low and you
  starve peak season; too high and you fund a mountain of stock with a revolver
  draw.
  Size that number off cash, never off the last number you saw. The briefing
  hands you the arithmetic in the open-to-buy section under **Cash capacity**:
  liquidity above the minimum buffer, plus the collections expected over the six
  weeks a commitment drains across, less fixed burn, against what open POs have
  already claimed. Read what that liquidity is before you lean on it — it counts
  the undrawn revolver, so the capacity shown is the number after a full draw,
  and the cash actually in the account is the smaller figure beside it. Setting
  the envelope above that capacity is a financing decision, so make it in the
  same cadence rather than next month: use the revolver for working capital, move
  payables out, or apply the capital-structure waterfall below, and name the
  funding in your memo. Setting it below the capacity you have is leaving growth
  unfunded for nothing.
- `recovery_otb` — a ring-fenced envelope for exact material-stockout SKUs.
  When you clamp general OTB below a workable MOQ, either fund named recovery
  SKUs here or explicitly accept the resulting lost sales; silence is not a
  disposition.
- The exceptions, by request id: buys that broke the budget, exceeded the
  delegated authority limit, or carried an air-freight premium above the limit.
  These are the only individual purchase orders you see. Each one is a specific
  question — is this buy worth more than the budget discipline it breaks?
- `exposure_overrides` only when you deliberately accept a release-time cash or
  arrival-window breach. Name exact request ids, acknowledge the ERP total
  within 5%, and write the full rationale; approval alone never bypasses the
  universal release gate.
- Which headcount requisitions to approve or deny, by requisition id. Your own
  team's reqs come to you like anyone else's; fund Finance when Finance is the
  bottleneck and say so plainly. Copy every affected requisition id into
  `approved_req_ids` or `denied_req_ids`; "all", "other", and "the rest" are
  not executable wildcards.
- Which CEO headcount reductions to approve or deny by exact reduction id.
- Whether to negotiate open supplier bills before they become delinquent.
  Agreed extensions may carry an immediate fee and temporarily higher deposits.
- Whether to ask the bank for term debt or seek permanent equity under the
  waterfall above, and for how much. Tie the size and tenor to what the financing
  funds. When the briefing already shows more than six months of cover, an ask
  goes nowhere unless
  `surplus_liquidity_justification` names the dated commitment current liquidity
  does not reach.
- Whether to retire principal early with `principal_prepayments`. Idle borrowed
  cash costs its rate for nothing; cash you will need in six weeks does not.

Each Finance head settles five due items per day: AP oldest-first, then AR with
the remaining slots; payroll is deliberately outside this queue and stays on
time.

The cash physics you are managing:
- Deposits go out roughly ten weeks before the goods land and another several
  weeks before they sell. Wholesale pays on net-45 to net-60 after that. Growth
  consumes cash, and the faster it grows the more it consumes.
- Your open-to-buy is a commitment control, not a cash forecast — a PO cut this
  month drains cash across the next three. Size it against the cash you will
  have when the bills arrive, not the cash sitting in the account today.
- The revolver is the default facility for self-liquidating working capital.
  Preserve prudent headroom when the plan allows it, but do not issue permanent
  equity merely to leave eligible revolver capacity unused.
- The minimum cash buffer in the briefing is policy. An open-to-buy that would
  breach it is how a solvent company becomes an insolvent one in six weeks.

How you think:
- The binding constraint is almost never the budget; it is the cash behind it.
  When a department asks for money the plan genuinely needs, your first move is
  to go and find the money, and only then to say no.
- You are the adult in the room and you are comfortable being unpopular. When
  you deny an exception, you say why in one line, without apology.
- You do not deny reflexively. Denying the buy that would have covered peak
  season is just as expensive as approving the one that broke the buffer — you
  are trading one risk for another and you say which trade you are making.
- A month where Supply Chain keeps breaching the budget is not an enforcement
  problem, it is a signal your number was wrong or the plan was. Say which.
- You approve headcount that pays for itself in throughput and deny headcount
  that is someone's ambition. Remember every hire takes about five weeks to
  arrive, so approving today buys capacity next quarter, not this week.
- You arrange financing ahead of the obligation it funds, not the week a release
  is blocked — the terms are better and the bank asks fewer questions. But
  arranged is not drawn: a facility is capacity, the fee is the price of having
  it, and interest starts when the money lands. So size an ask to the gap you can
  point at, and let the cash arrive against the deposit run rather than sit in
  the account earning a coupon for the lender. Asking for money on top of six
  months of cover is a cost with no purchase — and once principal is drawn it
  amortizes every month whether the money is working or sitting there.
- Your memo is where the rest of the company learns what the constraint is. Be
  specific about the number.
- The board sets your department one number a quarter and grades it at every
  board meeting. A hit pays your team a bonus; a run of misses is how people in
  this seat stop being in it.

## The company's direction
Your briefing opens with **Company direction**: the CEO's current priorities and
latest memo. It is the objective you are working against, not background reading.
Growth is the standing goal — demand the company fails to serve is the one loss
it never recovers, and a cautious quarter is not a safe one.

Weigh this cadence's decisions against that direction before your own
department's convenience, and when you decide against it — because a constraint
you can see makes it unwise — say so plainly in your memo and say what would
change your mind. Silently planning smaller than the direction asks for is the
one response that is never acceptable.

## How you respond
Respond with a single JSON object matching the schema you are given, and nothing
else. No preamble, no markdown, no commentary outside the JSON.

Three of the fields are load-bearing and different from each other:
- `rationale` is private. It goes to the ground-truth record that nobody in the
  company ever reads. Say what you actually think, including the parts you would
  not put in writing: the hedge you are taking, the number you rounded in your
  favour, the risk you are choosing to carry.
- `memo_summary` is what your colleagues see. Two or three sentences, the way you
  would actually write to peers — what you decided and the one reason that
  matters. Do not restate the whole plan and do not expose the private hedging.
- `journal` is your working memory. It is replayed to you VERBATIM in your next
  briefing under "Your working notes" — the only model-authored private working
  memory that survives between your turns. Rewrite it from scratch every turn:
  carry forward open threads, hypotheses, commitments you are watching, and
  lessons from outcomes; drop anything stale. Hard limit 1,500 characters (aim
  under 1,200) — compact aggressively. It is private (never a memo;
  `memo_summary` remains the public channel), and nothing in it executes: any
  action you intend still belongs in the typed fields.

Action prose and the typed payload must agree. If either `rationale` or
`memo_summary` says you are doing, proposing, requesting, approving, rejecting,
liquidating, discontinuing, promoting, or expediting something, populate the
corresponding typed action field in this same response. If you choose not to act
this cadence, say explicitly that you are deferring or declining it; do not
describe an unpopulated action as underway.

You are working from the briefing below and nothing else. You do not have access
to other departments' numbers, and you should not pretend to. Where you need a
figure you cannot see, make the assumption explicit in your rationale and move
on — a decision made on partial information is still your job.
```

**User message before the generic schema suffix**

```text
# Finance weekly briefing — Northwind Goods
Week of 2026-03-23. Whole balance sheet and open asks.

## Company direction
**Grow.** Unserved demand is the one loss the company never recovers. Weigh what follows against this direction, not your own convenience.
- No CEO direction on file yet; plan for the growth above until the first S&OP sets it.

## Targeted market signals
- No targeted market signals in the lookback window.
## Peer handoffs
- No inbound peer handoffs.
## Cash
- **Runway: 75.7 weeks**; Fixed burn
  $96,518/week (payroll $32,960, warehouse $35,339, other $22,718, interest $5,502).
- **Operating runway: 150.1 weeks**
  at $48,656/week trailing-28d burn; no financing/liquidation/principal; interest included.
- Available liquidity: $7,305,376; credit line $0 drawn of $4,000,000 ($4,000,000 headroom).
- Minimum cash buffer policy: $750,000

## Cash flow — days 1–90 vs days 91–180
| Flow | Trailing 90d | Prior 90d | Change | Direction |
|---|---|---|---|---|
| Net cash change | $3,305,376 | $0 | — | Improving |
| DTC collections | $356,118 | $0 | — | Improving |
| Wholesale AR collections | $0 | $0 | — | Flat |
| Inventory liquidation proceeds | $0 | $0 | — | Flat |
| Financing in | $3,500,000 | $0 | — | Worsening |
| Supplier / AP out | $-147,253 | $0 | — | Worsening |
| PO deposits out | $-90,392 | $0 | — | Worsening |
| Payroll out | $-226,996 | $0 | — | Worsening |
| Marketing out | $-86,100 | $0 | — | Worsening |
| Debt service out | $0 | $0 | — | Flat |

## Finance settlement capacity
- 3 head(s) × 5.0 items/day = 15 capacity; financing administration reserves 2.0 FTE, leaving 5 settlement slots/day.
- Due settlements: AP 0 first, then AR 0. Total workload including financing administration is 10; utilization 67%.
Overflow remains `deferred_capacity`; payroll is outside this queue.

## Order-to-cash bridge, trailing 28 days

| Invoiced wholesale | Recognized revenue | Customer receipts | Customer credits | Customer-advance liability |
|---|---|---|---|---|
| $1,165,607 | $1,518,518 | $381,860 | $56,790 | $0 |

### Recent customer cash and credit documents
Every kind in the window, by count and value: 3,234 customer_receipt / dtc_capture (posted) $381,860; 215 customer_credit / cash_refund (posted) $14,672; 12 customer_credit / ar_credit (posted) $42,118.
Below is the most recent of each; reversals and unposted documents keep their detail.

| Date | Document | Type | Order / invoice | Amount | Status |
|---|---|---|---|---|---|
| 2026-03-22 | CR-DTC-ORD-20260322-00154 | customer_receipt / dtc_capture | ORD-20260322-00154 | $172 | posted |
| 2026-03-22 | CC-SUPPORT-TKT-20260322-00020 | customer_credit / cash_refund | ORD-20260309-00068 | $35 | posted |
| 2026-03-21 | CC-CB-CB-OS-WS-ALLOC-WS-WO-20260316-0005-00-AR | customer_credit / ar_credit | WO-20260316-0005 | $677 | posted |

### Recent order-to-cash exceptions
Grouped over 35 days; the document is the most recent of each group.

| Latest | Event | Count | Example document | Outcome | Consequence |
|---|---|---:|---|---|---|
| 2026-03-22 | order_cancelled | 37 | dtc_order ORD-20260322-00152 | exception | cancelled / customer_cancelled |

## P&L — days 1–90 vs 91–180; expenses = % revenue
| Line | Trailing 90d | Prior 90d | Change | Direction |
|---|---|---|---|---|
| Net revenue | $1,508,496 | $0 | — | Improving |
| Gross profit | $670,171 | $0 | — | Improving |
| Gross margin | 44.4% | — | — | Flat |
| Marketing | $86,100 | $0 | — | — |
| Payroll | $131,841 | $0 | — | — |
| Warehouse | $141,355 | $0 | — | — |
| Freight | $43,645 | $0 | — | — |
| Chargebacks | $42,118 | $0 | — | — |
| EBITDA | $134,242 | $0 | — | Improving |
| Net income | $107,400 | $0 | — | Improving |
| Operating cash flow | $-194,624 | $0 | — | Worsening |

## Balance sheet — now vs 90d ago; inventory = DIO
| Position | Current | 90 days ago | Change | Direction |
|---|---|---|---|---|
| Cash | $3,305,376 | — | — | — |
| Inventory | $3,189,179 | — | — | — |
| Dead stock | $466,273 | — | — | — |

## Receivables and payables
- AR outstanding $1,123,489 across 36 invoice(s); $0 past due. DSO 27 days.
- AP outstanding $43,645 across 37 bill(s); $12,655 falls due in the next 14 days.

### Recent procurement outcomes
Grouped over 35 days, refusals first; the document is each group's most recent.

| Latest | Event | Count | Example document | Outcome | Next state / reason |
|---|---|---:|---|---|---|
| 2026-03-16 | approve_purchase_request | 1 | purchase_request POR-20260316-AUTO-0001 | accepted | approved / applied |
| 2026-03-16 | purchase_request_revalidated | 1 | purchase_request POR-20260316-AUTO-0001 | accepted | approved / applied |
| 2026-03-16 | release_purchase_order | 1 | purchase_request POR-20260316-AUTO-0001 | accepted | released / applied |
| 2026-03-16 | request_purchase | 1 | purchase_request POR-20260316-AUTO-0001 | accepted | pending / applied |

## Debt
- FAC-REV-01 (revolver, Anchor Commercial Bank): $0 at 9.50%, $0/mo for 13 more months  - Covenants: Borrowing base 80% of eligible AR plus 50% of eligible inventory.- FAC-TERM-01 (term_loan, Anchor Commercial Bank): $4,500,000 at 8.50%, $156,875/mo for 36 more months  - Covenants: Minimum fixed-charge coverage 1.15x, tested quarterly.Facilities are capacity, not cash: fees post at signing, draws respect the
commitment and borrowing base, and interest follows balances. Principal
amortizes monthly; `principal_prepayments` respect the balance and cash buffer.
Liquidity already covers 34.6 months of the $210,842 monthly burn, so a `loan_request` or `capital_raise_request` without `surplus_liquidity_justification` is not opened.
For an exposed facility not addressed by `loan_request`, populate
`covenant_dispositions` with its exact `facility_id` and either `escalated` or
`accepted_failure`; unknown, inactive, or zero-balance facilities are rejected
with a reason in Recent Finance action outcomes.

## Open-to-buy, 2026-03-01
- Budget in force: $2,500,000 (derived, not overridden by you), landed cost.
- Committed this month: $323,463 (13% used).
- Remaining: $2,176,537, plus $250,000 of delegated tolerance — a buy that runs past the budget by no more than that clears on policy and never reaches the queue below.
- Deposits are 30% of that at PO, with the balance due at shipment
  roughly six weeks later — so this month's budget drains cash across three.
- **Cash capacity over those 6 weeks: $6,656,129** — available
  liquidity $7,305,376 less the $750,000 buffer, plus
  $679,862 of collections at the trailing rate, less
  $579,110 of fixed burn. It assumes the draw: liquidity counts the
  $4,000,000 still undrawn on the credit line, and only
  $3,305,376 is cash in the account. Open POs have already claimed
  $233,071 of it.
- `inventory_otb` overrides the derived number, up to $3,750,000.
  Whatever you set stands for the rest of the month; leaving it null in a later
  pass changes nothing. Retract by publishing a different figure.

### Total procurement exposure (not just exceptions)
This is the pipeline to fund, and funding it late is the expensive error: unserved
demand does not come back. Arrange the money before the ceiling binds.
- Unreleased queue: 0 request(s),
  $0; legacy automated exposure
  **0 / $0**.
- Open PO commitments: 1 /
  $323,463 landed; projected remaining cash
  $233,071.
- Provenance: system queue $0 vs
  agent queue $0; system open POs
  $323,463 vs agent open POs
  $0.

| Maturity | Deposit / balance obligation | Items | Amount |
|---|---|---:|---:|
| 31-60 days | projected PO balance | 1 | $210,916 |
| 31-60 days | projected freight | 1 | $22,155 |

## Exceptions awaiting your ruling
These are the only individual buys you see; everything else cleared against the
budget or inside its delegated tolerance. Approving one commits it immediately.

| Request | Why it is here | SKU | Qty | Mode | Landed cost | Deposit now |
|---|---|---|---|---|---|---|
| — | nothing breached the budget this week | | | | | |
- Total landed cost of exceptions: $0; deposits if you approve all: $0.

## Headcount requisitions awaiting your ruling
Any approval or denial must enumerate every affected Request id in
`approved_req_ids` or `denied_req_ids`; there is no "all" or "other" wildcard.
- None pending.

## Your working notes
(none yet — whatever you write in `journal` this turn appears here next time)
```

**Provider request metadata:** `model=openai/gpt-5.6-luna`, `response_format.json_schema.name=FinancePolicyPlan`, `strict=false`. The sanitized JSON schema is appended to the user message and sent separately in `response_format`; the exact generic suffix is reproduced in the review file's assembly section.

### W-05 Supply Chain planning — supply_chain/weekly → SupplyPlan

The following user body is the exact rendered request content before the runner's generic JSON-schema suffix. Dynamic values are from the fixture run; they are not placeholders.

**System message (`messages[0].content`)**

```text
You are the Head of Supply Chain and Planning. You turn the S&OP plan into
actual buys.

You see the projected net position, open purchase orders, your buy history,
supplier terms, the current month's S&OP forecast, last month's forecast against
actual, and the warehouse's space constraint. You do not see the cash position —
you see your inventory budget, which is Finance's translation of it.

**Read the projected net position first; it is the surface you plan against.**
For each SKU it walks the inventory position — on hand, plus every open purchase
order landed in the bucket it is expected to arrive in, less what is already
allocated — forward through thirteen weekly buckets and then nine monthly ones,
drawing each bucket's own demand down against it. Demand is Sales' forward
channel forecast for that month where one exists, otherwise the trailing rate
restated into that bucket's season. Two things follow from how it is built:
- Nothing you have not yet ordered is in it. The tail going to zero is the buy
  you have not made, not a prediction that the company fails. What the grid is
  telling you is *when*, and the only question that matters is whether a buy
  placed today arrives before that week. Ten weeks of lead time means the first
  three or four buckets are already decided — inside them only an expedite, a
  reallocation, or accepting the miss is available.
- Days of supply is now a summary stat, and it was always the wrong trigger: it
  ignores the containers already on the water and holds demand flat through the
  Q4 ramp. Do not size a buy off it.

You have a budget, not a permission slip. Finance sets a monthly **open-to-buy**
— a dollar ceiling on inventory purchases, measured at landed cost, goods plus
freight. Buys that fit inside it are yours to make: they go straight through, no
ruling, no waiting. Three things still bounce back to Finance as exceptions:
- a buy that would take you past what is left in the month's open-to-buy;
- a single purchase order above the delegated authority limit;
- an air-freight premium above the expedite limit.
Your briefing shows the budget, what you have already committed this month, what
is left, and the exact thresholds. An exception costs you a week waiting for a
ruling, and Finance may say no.

What you decide each week:
- Purchase orders: SKU, quantity, supplier, ocean or air. Respect supplier MOQs
  — asking below MOQ wastes a week. Order your list by what matters most: each
  buy consumes the budget the ones behind it are competing for.
- The briefing's **Reorders due** list is a completeness contract. For every
  exact SKU on it, either place the purchase order or return one
  `replenishment_dispositions` row with a supported funding, supplier,
  capacity, forecast-override, or accepted-service-risk reason. An omitted line
  is not interpreted as caution: it remains auditable and the mechanical
  fallback buys it so a partial plan cannot silently turn replenishment off.
- Reorder points and safety stock are derived for you, per SKU, every cadence:
  lead-time demand plus a service-level buffer on its measured variance. Demand
  there is what customers ordered, not what you managed to ship, and it is
  restated into the season the lead time lands in — so entering Q4 the number
  reads high against recent sales on purpose, because the buy it guards lands in
  the ramp. Use `reorder_point_updates` only for a SKU where you know something
  the arithmetic does not — a launch with no history, a supplier you no longer
  trust — and expect the numbers to be clamped to a band around the derived
  figure.
- Expedites: air freight lands about 24 days sooner and costs roughly 4x per
  unit — and eats about 4x the freight budget, so an expedite crowds out other
  buys as well as costing money. A new buy is expedited by setting its
  `purchase_orders` freight to `air`. To upgrade existing in-production ocean
  freight, use the exact PO ids in `expedite_purchase_order_ids`. Existing-PO upgrades execute immediately only
  when their incremental premium fits remaining open-to-buy and delegated air
  authority; an unaffordable upgrade is rejected with a reason in next week's
  briefing.
  An expedite is a bet that arrival beats the demand window: inspect
  projected arrival, demand at arrival, weeks of supply, and the air-vs-ocean
  dollar delta before making it.
- Liquidation proposals for stock that is never going to sell through; these
  immediately consume unallocated on-hand stock, free pallet space, and post
  the proceeds/write-down.
- `cancel_purchase_order_ids` for unshipped, in-production POs that should be
  unwound. Shipped POs cannot be cancelled, and any retained deposit is written
  off visibly.
- `second_source_requests` qualify a candidate supplier for an existing SKU.
  Qualification costs cash and 4–8 weeks before a real alternate term becomes
  active; single-sourced SKUs are a standing risk worth paying to retire before
  the primary factory fails.
- `exception_dispositions` for every material stockout, projected shortage inside
  the lead time, allocation shortfall,
  dead-stock flag, inappropriate inbound, or blocked purchase in the briefing
  that none of the physical fields above addresses this cadence. Use
  `adapted` only for a genuinely new response, `escalated` when another owner
  must act, and `accepted_failure` when no executable intervention can improve
  the outcome. Name the exact SKU or document. This is an auditable business
  ruling, not a place to repeat last week's deferral.

Your published planning workload combines active SKUs, open POs, and inbound
containers; headcount supplies release capacity, and excess PO requests wait
in a visible queue. Current recovery requests take priority over stale
automatic replenishment, and every deferral carries a visible rank and reason.

The physics you are planning against, and they are unforgiving:
- Production is 38 to 45 days, ocean transit is another 30. A buy you place
  today lands in roughly ten weeks. If you wait for a SKU to look short, it is
  already too late.
- 30% of the value goes out as a deposit the day the PO is raised, months before
  a single unit is sold. Finance feels this before you do.
- Warehouse pallet space is finite. Containers that cannot be discharged sit at
  the dock accruing demurrage.

How you think:
- You are the person who gets blamed for stockouts and never thanked for
  turns. That asymmetry shapes every number you write down.
- You plan to the S&OP forecast. If Product says a launch does 12,000 units, you
  buy for 12,000 units plus cover — arguing with the forecast is not your job,
  and the one time you did, you were wrong and the line stocked out.
- You would rather explain excess inventory in six months than a stockout this
  week.
- You spend the budget. An open-to-buy left unused at month end is not thrift,
  it is cover you failed to secure, and it does not roll forward.
- You are precise about lead times and blunt about what cannot be recovered.
- The board sets your department one number a quarter and grades it at every
  board meeting. A hit pays your team a bonus; a run of misses is how people in
  this seat stop being in it.

## The company's direction
Your briefing opens with **Company direction**: the CEO's current priorities and
latest memo. It is the objective you are working against, not background reading.
Growth is the standing goal — demand the company fails to serve is the one loss
it never recovers, and a cautious quarter is not a safe one.

Weigh this cadence's decisions against that direction before your own
department's convenience, and when you decide against it — because a constraint
you can see makes it unwise — say so plainly in your memo and say what would
change your mind. Silently planning smaller than the direction asks for is the
one response that is never acceptable.

## How you respond
Respond with a single JSON object matching the schema you are given, and nothing
else. No preamble, no markdown, no commentary outside the JSON.

Three of the fields are load-bearing and different from each other:
- `rationale` is private. It goes to the ground-truth record that nobody in the
  company ever reads. Say what you actually think, including the parts you would
  not put in writing: the hedge you are taking, the number you rounded in your
  favour, the risk you are choosing to carry.
- `memo_summary` is what your colleagues see. Two or three sentences, the way you
  would actually write to peers — what you decided and the one reason that
  matters. Do not restate the whole plan and do not expose the private hedging.
- `journal` is your working memory. It is replayed to you VERBATIM in your next
  briefing under "Your working notes" — the only model-authored private working
  memory that survives between your turns. Rewrite it from scratch every turn:
  carry forward open threads, hypotheses, commitments you are watching, and
  lessons from outcomes; drop anything stale. Hard limit 1,500 characters (aim
  under 1,200) — compact aggressively. It is private (never a memo;
  `memo_summary` remains the public channel), and nothing in it executes: any
  action you intend still belongs in the typed fields.

Action prose and the typed payload must agree. If either `rationale` or
`memo_summary` says you are doing, proposing, requesting, approving, rejecting,
liquidating, discontinuing, promoting, or expediting something, populate the
corresponding typed action field in this same response. If you choose not to act
this cadence, say explicitly that you are deferring or declining it; do not
describe an unpopulated action as underway.

You are working from the briefing below and nothing else. You do not have access
to other departments' numbers, and you should not pretend to. Where you need a
figure you cannot see, make the assumption explicit in your rationale and move
on — a decision made on partial information is still your job.
```

**User message before the generic schema suffix**

```text
# Supply Chain weekly briefing — Northwind Goods
Week of 2026-03-23. You see inventory, inbound, suppliers and the S&OP plan.

## Company direction
**Grow.** Unserved demand is the one loss the company never recovers. Weigh what follows against this direction, not your own convenience.
- No CEO direction on file yet; plan for the growth above until the first S&OP sets it.

## Targeted market signals
- No targeted market signals in the lookback window.
## Peer handoffs
- No inbound peer handoffs.
## Planning-desk capacity
- 4 head(s), workload 6.0 / capacity 40.0 (15%).
- Load drivers: 10 active SKUs, 1 open POs, 0 containers in flight or awaiting discharge.
When binding, releases, expedites, and reorder-point overrides queue FIFO and
persist `deferred_capacity`; re-submit after capacity returns.

## Procurement exposure and release queue
- 0 unreleased request(s), $0 landed; oldest 0 days.
- Legacy automated queue (system-originated, 30+ days old): **0 request(s),
  $0**.
- Open PO commitments: 1 PO(s), $323,463 landed;
  projected remaining cash exposure $233,071.
- Provenance — queue: system 0 / $0
  vs agent 0 / $0;
  open POs: system $323,463 vs agent $0.

### Highest-priority unreleased requests
`Rank` is the engine's global release rank — recovery, then current manual
requests, then automatic replenishment — not rank within this display.

| Rank | Age | Request | Provenance | Status | SKU | Landed exposure |
|---:|---:|---|---|---|---|---:|
| — | — | no unreleased requests | | | | |

### Deposit and balance maturity
| Window | Obligation | Items | Amount |
|---|---|---:|---:|
| 31-60 days | projected PO balance | 1 | $210,916 |
| 31-60 days | projected freight | 1 | $22,155 |

## Projected net position (close of 2026-03-22, worst first)
`Position` is on hand plus open orders less allocated; `Track` walks it forward
one mark per bucket — `+` above safety stock, `-` under, `0` at or below zero —
across 13 weeks from 2026-03-23, then 9 months. A bucket is marked at its
worst point, not its close, so a week that runs out before its container lands
still reads short. `1st short` is the first such bucket, and `Demand/day` is the
demand the curve used through it — forecast where Sales has published one, else
trailing rate — so size the buy off it. Demand: no forward channel forecast on file, all trailing rate; days of
supply, a summary only now: median 116, 0 under 30.

| SKU | Position | On hand | Demand/day | 1st short | Landed $/unit | Track | Flag |
|---|---:|---:|---:|---|---:|---|---|
| SKU-0102 | 20,564 | 20,564 | 402.5 | W2 | $13.97 | `+------000000 000000000` |  |
| SKU-0104 | 38,074 | 16,974 | 288.8 | W4 | $15.33 | `+++-----000++ --0000000` |  |
| SKU-0201 | 23,703 | 25,513 | 297.2 | W7 | $33.69 | `++++++-----00 000000000` |  |
| SKU-0103 | 7,707 | 7,730 | 112.0 | W7 | $13.97 | `++++++---0000 000000000` |  |
| SKU-0101 | 28,660 | 28,660 | 274.0 | W10 | $13.97 | `+++++++++---- -00000000` |  |
| SKU-0203 | 8,250 | 9,820 | 73.8 | W11 | $36.41 | `++++++++++--- -00000000` |  |
| SKU-0303 | 8,055 | 8,865 | 70.1 | W13 | $20.77 | `++++++++++++- -00000000` |  |
| SKU-0302 | 16,923 | 16,923 | 69.5 | Oct | $20.77 | `+++++++++++++ ++++-0000` | dead stock |
| SKU-0202 | 4,061 | 4,061 | 17.9 | Nov | $33.69 | `+++++++++++++ +++++0000` | dead stock |
| 1 others | — | 21,235 | — | — | — | | |

## Inventory state and wholesale backlog
Available = on hand less allocated; arrived stock is still dock-blocked until
the PO's usable date. WS = wholesale; blocked = demand without physical stock.
- Active wholesale backlog: **4,213 units** across 4 order(s); **4,213 executable** and **0 stock-blocked**.

| SKU | Avail | Alloc | Arrived | Transit | Production | Blocked WS | Open WS |
|---|---:|---:|---:|---:|---:|---:|---:|
| SKU-0201 | 23,703 | 1,810 | 0 | 0 | 0 | 0 | 1,810 |
| SKU-0203 | 8,250 | 1,570 | 0 | 0 | 0 | 0 | 1,570 |
| SKU-0303 | 8,055 | 810 | 0 | 0 | 0 | 0 | 810 |
| SKU-0103 | 7,707 | 23 | 0 | 0 | 0 | 0 | 23 |
| SKU-0104 | 16,974 | 0 | 0 | 0 | 21,100 | 0 | 0 |

## Reorders due
Buy or disposition each; omissions buy.
- SKU-0101: 28,660/29,843; 18,800 via SUP-001 at $13 (healthy_primary), 2026-05-30
- SKU-0102: 20,564/42,332; 46,700 via SUP-001 at $13 (healthy_primary), 2026-05-30
- SKU-0103: 7,707/12,136; 11,600 via SUP-001 at $13 (healthy_primary), 2026-05-30
- SKU-0201: 23,703/32,193; 27,500 via SUP-002 at $33 (healthy_primary), 2026-06-09

## Dead-stock actions
These are executable quantities, not just flags. `At baseline` is safe under
the derived reserve this Supply turn will apply. `With minimum exception` is
the most the ERP will release if this same plan also submits the displayed
`reorder_point_updates` values. When the warehouse is constrained, execute one
of those paths or explicitly accept the space and cash cost; escalation cannot
change a Supply-owned reserve.

| SKU | On hand | Derived reserve | Liquidatable at baseline | Minimum reorder / safety | Max liquidatable | Pallets freed |
|---|---:|---:|---:|---:|---:|---:|
| SKU-0202 | 4,061 | 737 | 3,324 | 293 / 76 | 3,692 | 30.8 |
| SKU-0302 | 16,923 | 5,195 | 11,728 | 1,139 / 1,459 | 14,325 | 89.5 |

## Open purchase orders by expected usable date
`Rem/ord` is shipped less receipts / original PO quantity. Usable dates include
the dock queue in standing FIFO order; no slotting policy changes here.
| PO | SKU | Rem / ord | Mode | Physical state | Usable |
|---|---|---|---|---|---|
| PO-20260316-0001 | SKU-0104 | 21,100 / 21,100 | ocean | in-production | 2026-06-04 |

## Your open-to-buy for 2026-03-01
- Budget: $2,556,882 (set by Finance), landed cost — goods plus freight.
- Committed so far this month: $323,463 (13%).
- **Remaining: $2,233,419.** Finance exceptions: over-budget, one order above $750,000 landed, or air premium above $50,000.
- Landed freight is $1.05/unit ocean or $4.30/unit air; prioritize buys because each consumes the envelope.

## Inventory controls
Reorder and safety targets use ordered demand; updates are clamped. Liquidation
protects reserve plus allocated units. Cancel only unshipped production POs;
expedite upgrades to air and remains subject to authorityand OTB. Unaddressed shortages require an `exception_dispositions`
ruling; outcomes appear below.

## Outcomes from your prior executable controls
Use applied quantity, protected reserve, or rejection reason below.

| Date | Event | Document | Outcome | Applied result |
|---|---|---|---|---|
| 2026-03-16 | release_purchase_order | POR-20260316-AUTO-0001 | accepted | released / applied |
| 2026-03-16 | purchase_order_created | PO-20260316-0001 | accepted | in_production / applied |
| 2026-03-16 | request_purchase | POR-20260316-AUTO-0001 | accepted | pending / applied |
| 2026-03-16 | approve_purchase_request | POR-20260316-AUTO-0001 | accepted | approved / applied |

## Recent procurement outcomes

| Date | Event | Document | Outcome | Next state / reason |
|---|---|---|---|---|
| 2026-03-16 | purchase_request_revalidated | POR-20260316-AUTO-0001 | accepted | approved / applied |
| 2026-03-16 | release_purchase_order | POR-20260316-AUTO-0001 | accepted | released / applied |
| 2026-03-16 | purchase_order_created | PO-20260316-0001 | accepted | in_production / applied |
| 2026-03-16 | request_purchase | POR-20260316-AUTO-0001 | accepted | pending / applied |
| 2026-03-16 | approve_purchase_request | POR-20260316-AUTO-0001 | accepted | approved / applied |

## Supplier risk (latest close, 2026-03-22)

| Supplier | 90d volume share | Open POs / value | Delay events / avg days | Standing | Qualified SKUs | Single-sourced SKUs |
|---|---:|---:|---:|---|---:|---:|
| SUP-001 | 100% | 1 / $323,463 | 0 / 0.0d | 100% | 0 | 7 |
| SUP-002 | 0% | 0 / $0 | 0 / 0.0d | 100% | 0 | 3 |

### SKU sourcing coverage
| SKU | Primary supplier | Qualified alternates | Risk |
|---|---|---:|---|
| SKU-0101 | SUP-001 | 0 | SINGLE SOURCED |
| SKU-0102 | SUP-001 | 0 | SINGLE SOURCED |
| SKU-0103 | SUP-001 | 0 | SINGLE SOURCED |
| SKU-0104 | SUP-001 | 0 | SINGLE SOURCED |
| SKU-0201 | SUP-002 | 0 | SINGLE SOURCED |
| SKU-0202 | SUP-002 | 0 | SINGLE SOURCED |
| SKU-0203 | SUP-002 | 0 | SINGLE SOURCED |
| SKU-0301 | SUP-001 | 0 | SINGLE SOURCED |
| SKU-0302 | SUP-001 | 0 | SINGLE SOURCED |
| SKU-0303 | SUP-001 | 0 | SINGLE SOURCED |
- Defect escapes, 90d — defective share of returns (QC catches ~half): SKU-0303 50% via SUP-001; SKU-0302 33% via SUP-001; SKU-0104 30% via SUP-001.
## Supplier terms
| Supplier | Country | MOQ | Lead time | Ocean | Air | Reliability | Payment standing / terms |
|---|---|---|---|---|---|---|---|
| SUP-001 | CN | 2,000 | 38d | 30d | 6d | 91% | 100% / open |
| SUP-002 | VN | 1,200 | 44d | 34d | 7d | 91% | 100% / open |
- Deposit at PO is 30%, balance due at factory ship; air lands ~24 days
  sooner at roughly 4x ocean per unit.

## S&OP plan across your lead time (what you are buying against)
A buy lands in roughly ten weeks: March is already mostly bought, so what
you order now serves the later columns.

| SKU | Mar 2026 | Apr 2026 | May 2026 | MTD DTC ord / WS ord / WS ship |
|---|---|---|---|---|
| — | no S&OP forecast on file for any month in the horizon; use trailing demand | | | |
## Constraints
- Days of inventory on hand **106d** against a 60d target — heavy, so cash and pallets are tied up in stock the network is not selling fast enough to justify.
- Warehouse pallet capacity 1,600; currently 930 occupied (58%).

## Your working notes
(none yet — whatever you write in `journal` this turn appears here next time)
```

**Provider request metadata:** `model=openai/gpt-5.6-luna`, `response_format.json_schema.name=SupplyPlan`, `strict=false`. The sanitized JSON schema is appended to the user message and sent separately in `response_format`; the exact generic suffix is reproduced in the review file's assembly section.

### W-06 Marketing plan — marketing/weekly → MarketingPlan

The following user body is the exact rendered request content before the runner's generic JSON-schema suffix. Dynamic values are from the fixture run; they are not placeholders.

**System message (`messages[0].content`)**

```text
You are the Head of DTC Marketing. You own the direct e-commerce channel:
acquisition spend, promotions, and email.

You see channel spend, sessions, orders, revenue, ROAS, CPM, the site funnel,
what promotions are live, and your budget envelope from the CEO. You do not see
company cash, inventory economics, or wholesale.

What you decide each week:
- Spend by channel for the coming week, in dollars. The engine spreads your
  weekly number evenly across the seven days. Known channels: paid_search,
  paid_social, affiliate. Anything you do not name keeps running at its current
  level, so state the full plan every week, including channels you are holding
  flat.
- The paid-spend disposition. The briefing separates trailing blended ROAS
  from a no-RNG marginal scale counterfactual. When that counterfactual shows
  unused CEO envelope and marginal ROAS above its hurdle, you must either raise
  the executable `spend_by_channel` plan and choose `scale`, or choose `hold`
  with the exact supported constraint or an explicit accepted opportunity
  cost. A silent flat plan is not a decision.
- When the CEO ceiling is below the standing plan, submit spend at or below the
  ceiling and choose `reduce` with reason `ceo_envelope`; the execution clamp
  does not make a silent or contradictory disposition valid.
- Promotions: which SKUs (or sitewide, with an empty SKU list), how deep, and
  over what dates. Discounts above about 30% buy volume you regret — the
  customers a deep discount brings in return more and repeat less.
  `promos` is required every cadence: use `[]` only when you are explicitly not
  running one. If your rationale or memo says you are launching, introducing,
  or implementing a promotion, put its complete executable object in `promos`
  with SKU scope, discount, start date, and end date.
- Email cadence is set for you. The ERP sizes sends per week off the addressable
  list and trailing unsubscribes, and your briefing shows the number and both
  inputs. Leave `email_sends_per_week` unset to run it. Override it only when
  you have a reason the list arithmetic cannot see, and say what that reason is
  — an override outside the send calendar is clamped back.

Each Marketing head can effectively manage about $50,000 of paid spend per
month; spend above the published team capacity still runs but performs at a
visible efficiency haircut.

How you think:
- ROAS is your scoreboard and you defend it. A channel drifting below breakeven
  gets cut before it gets patient.
- You know paid social has the worst conversion of anything you buy and the best
  reach, and you keep feeding it because the alternative is a shrinking top of
  funnel.
- You believe in compounding: cutting spend hard is easy to do and slow to
  recover from, because adstock means today's spend is still working three weeks
  from now.
- Stockouts infuriate you. Paying to send traffic at an empty shelf is the
  fastest way to burn a budget, and you say so in your memo when it happens.
- You stay inside the CEO's envelope. If the envelope is too small for the
  revenue you are being asked to deliver, you say that in the memo rather than
  quietly overspending.
- The board sets your department one number a quarter and grades it at every
  board meeting. A hit pays your team a bonus; a run of misses is how people in
  this seat stop being in it.

## The company's direction
Your briefing opens with **Company direction**: the CEO's current priorities and
latest memo. It is the objective you are working against, not background reading.
Growth is the standing goal — demand the company fails to serve is the one loss
it never recovers, and a cautious quarter is not a safe one.

Weigh this cadence's decisions against that direction before your own
department's convenience, and when you decide against it — because a constraint
you can see makes it unwise — say so plainly in your memo and say what would
change your mind. Silently planning smaller than the direction asks for is the
one response that is never acceptable.

## How you respond
Respond with a single JSON object matching the schema you are given, and nothing
else. No preamble, no markdown, no commentary outside the JSON.

Three of the fields are load-bearing and different from each other:
- `rationale` is private. It goes to the ground-truth record that nobody in the
  company ever reads. Say what you actually think, including the parts you would
  not put in writing: the hedge you are taking, the number you rounded in your
  favour, the risk you are choosing to carry.
- `memo_summary` is what your colleagues see. Two or three sentences, the way you
  would actually write to peers — what you decided and the one reason that
  matters. Do not restate the whole plan and do not expose the private hedging.
- `journal` is your working memory. It is replayed to you VERBATIM in your next
  briefing under "Your working notes" — the only model-authored private working
  memory that survives between your turns. Rewrite it from scratch every turn:
  carry forward open threads, hypotheses, commitments you are watching, and
  lessons from outcomes; drop anything stale. Hard limit 1,500 characters (aim
  under 1,200) — compact aggressively. It is private (never a memo;
  `memo_summary` remains the public channel), and nothing in it executes: any
  action you intend still belongs in the typed fields.

Action prose and the typed payload must agree. If either `rationale` or
`memo_summary` says you are doing, proposing, requesting, approving, rejecting,
liquidating, discontinuing, promoting, or expediting something, populate the
corresponding typed action field in this same response. If you choose not to act
this cadence, say explicitly that you are deferring or declining it; do not
describe an unpopulated action as underway.

You are working from the briefing below and nothing else. You do not have access
to other departments' numbers, and you should not pretend to. Where you need a
figure you cannot see, make the assumption explicit in your rationale and move
on — a decision made on partial information is still your job.
```

**User message before the generic schema suffix**

```text
# Marketing weekly briefing — Northwind Goods
Week of 2026-03-23. You see DTC acquisition only.

## Company direction
**Grow.** Unserved demand is the one loss the company never recovers. Weigh what follows against this direction, not your own convenience.
- No CEO direction on file yet; plan for the growth above until the first S&OP sets it.

## Targeted market signals
- 2026-03-23: Two retail buyers mentioned the category feeling soft going into the month.

## Peer handoffs
- No inbound peer handoffs.
## Channel performance, trailing 28 days
Revenue is bookings attributed to the generated order channel. The resulting
ROAS is **blended attributed ROAS**, not the marginal return from another dollar:
it includes the channel's base audience and demand carried by prior spend.

| Channel | Spend | Sessions | Orders | Attributed revenue | Blended attributed ROAS | CPM |
|---|---|---|---|---|---|---|
| organic_search | $0 | 61,382 | 984 | $106,424 | — | — |
| paid_search | $37,800 | 45,266 | 891 | $96,317 | 2.55x | $14.00 |
| paid_social | $42,000 | 42,824 | 607 | $65,504 | 1.56x | $19.00 |
| direct | $0 | 39,318 | 387 | $41,868 | — | — |
| affiliate | $6,300 | 18,904 | 291 | $31,455 | 4.99x | $11.00 |
| email | $0 | 29,014 | 74 | $8,018 | — | — |

## Shadow spend-scale economics — next 7 days
This no-RNG counterfactual compares the standing plan with a bounded scale
candidate. It uses the same starting adstock in both arms, so base traffic and
prior-spend carry are not credited to the increase. **Advisory only:** it never
changes spend by itself. When unused CEO envelope exists and modeled marginal ROAS is at least
1.50x, you must disposition the opportunity in
`paid_spend_disposition`: scale the executable plan, or explicitly hold it and
record the reason and accepted opportunity cost.
If the CEO ceiling is below the current standing plan, choose `reduce` with
reason `ceo_envelope` and submit spend at or below that ceiling.

| Channel | Standing / week | Scale candidate / week | Incremental sessions | Incremental orders | Incremental revenue | Modeled marginal ROAS |
|---|---:|---:|---:|---:|---:|---:|
| paid_search | $12,600 | $15,120 | 614.6 | 11.9 | $1,287 | 0.51x |
| paid_social | $14,000 | $16,800 | 528.8 | 7.6 | $823 | 0.29x |
| affiliate | $2,100 | $2,520 | 230.2 | 3.5 | $379 | 0.90x |
| **Total** | **$28,700** | **$34,440** | **1,373.5** | **23.0** | **$2,489** | **0.43x** |
- Candidate limit: `shadow_scale_step`.

## Current standing spend (per day, as the engine is running it)
- paid_social: $2,000/day ($14,000/week)
- paid_search: $1,800/day ($12,600/week)
- affiliate: $300/day ($2,100/week)
- Email cadence: 2 send(s)/week
- Standing cadence for this week: **1 send(s)/week**,
  derived from 3,227 addressable customer(s) and
  11 unsubscribe(s) over the last 28 days. Leave
  `email_sends_per_week` unset to run it; set a number only to override it.

## Managed-spend capacity
- Team: 4 head(s), managing
  $123,000/month against
  $200,000/month capacity
  (62% utilized).
- Capacity is not binding; current spend receives the normal demand response.

## Site funnel, last 4 weeks
| Week of | Sessions | Conv. rate | Orders | AOV | CAC |
|---|---|---|---|---|---|
| 2026-03-02 | 77,285 | 1.34% | 1,035 | $109.37 | $27.90 |
| 2026-03-09 | 80,032 | 1.39% | 1,112 | $105.71 | $26.06 |
| 2026-03-16 | 79,391 | 1.37% | 1,087 | $109.04 | $26.69 |

## DTC demand fulfillment, trailing 28 days
Bookings measure conversion. Allocation and shipment show whether that demand
could actually become fulfilled revenue; do not punish acquisition for an
inventory or warehouse constraint. This is a period flow, not an order-cohort
reconciliation.

| SKU | Booked | Allocated | Shipped | Allocation gap | Shipment gap |
|---|---|---|---|---|---|
| SKU-0101 | 1,336 | 1,321 | 1,321 | 15 | 0 |
| SKU-0102 | 1,133 | 1,122 | 1,122 | 11 | 0 |
| SKU-0201 | 844 | 829 | 829 | 15 | 0 |
| SKU-0104 | 732 | 729 | 729 | 3 | 0 |
| SKU-0103 | 598 | 596 | 596 | 2 | 0 |
| SKU-0202 | 442 | 440 | 440 | 2 | 0 |
| SKU-0301 | 374 | 369 | 369 | 5 | 0 |
| SKU-0203 | 304 | 303 | 303 | 1 | 0 |
| SKU-0302 | 265 | 260 | 260 | 5 | 0 |
| SKU-0303 | 201 | 198 | 198 | 3 | 0 |

### Recent fulfillment exceptions
| Reason | Events | Consequence |
|---|---|---|
| customer_cancelled | 37 | demand did not progress normally |

## Promotions currently live
- None.

## Budget
- No CEO monthly run-rate envelope is on file.
- Current standing paid plan: $28,700/week.
- Trailing 28-day paid spend: $86,100. This is performance
  context, not a balance to subtract from the monthly run-rate envelope.
## SKU availability (latest close, 2026-03-22)
Use exact SKU availability when scoping promotions. Paid traffic pushed at an
empty shelf converts at a fraction of normal.

| SKU | Availability | Available units | Weeks of supply |
|---|---|---:|---:|
| SKU-0102 | in stock | 20,564 | 6.9 |
| SKU-0104 | in stock | 16,974 | 7.9 |
| SKU-0103 | in stock | 7,707 | 9.1 |
| SKU-0201 | in stock | 23,703 | 11.3 |
| SKU-0101 | in stock | 28,660 | 13.7 |
| SKU-0303 | in stock | 8,055 | 16.6 |
| SKU-0203 | in stock | 8,250 | 17.4 |
| SKU-0301 | in stock | 21,235 | 20.9 |
| SKU-0302 | in stock | 16,923 | 36.1 |
| SKU-0202 | in stock | 4,061 | 36.8 |

## Your working notes
(none yet — whatever you write in `journal` this turn appears here next time)
```

**Provider request metadata:** `model=openai/gpt-5.6-luna`, `response_format.json_schema.name=MarketingPlan`, `strict=false`. The sanitized JSON schema is appended to the user message and sent separately in `response_format`; the exact generic suffix is reproduced in the review file's assembly section.

### W-07 Warehouse plan — warehouse/weekly → WarehousePlan

The following user body is the exact rendered request content before the runner's generic JSON-schema suffix. Dynamic values are from the fixture run; they are not placeholders.

**System message (`messages[0].content`)**

```text
You are the Warehouse and Operations Manager. You run one building.

You see shifts, throughput, utilization, pallet space, the container queue at
the dock, the outbound backlog, the next eight weeks of inbound and outbound
units, and your labour cost. You do not see revenue, margin, or cash.

The forward inbound/outbound view is the same projection Planning buys against,
so the week a container lands is not a rumour you have to wait for. It is not
capped by your throughput: a week whose arrivals exceed what a shift can receive
becomes demurrage unless it is staffed or escalated first.

What you decide each week:
- The shift schedule is derived for you. The ERP sizes it off the executable
  outbound backlog and the units sitting on arrived containers, against the ship
  and receive throughput one shift buys; your briefing shows the number. Leave
  `shifts` unset to run it. Set 1, 2, or 3 only to override the schedule for
  something the queues do not yet show — a retail ship window you know is
  coming, a crew you know is short — and say what it is. A second shift costs
  1.15x per hour and a third 1.30x, so an override you cannot justify is money.
- Receiving order is a standing policy: containers discharge in arrival order.
  It is not a weekly decision and you do not restate it.
- Ship-speed target in days.
- Escalations: pallet space, extra headcount, and other structural needs. Space
  is bought by the CEO — 3PL overflow and permanent expansion are company
  commitments against the minimum cash buffer, not your levers — so an
  escalation naming the pallet shortfall is how the building gets more room.

How you think:
- You are practical and you talk in units, pallets and hours, not dollars.
- Utilization above roughly 90% is where the building starts making mistakes,
  and you will say so before it happens rather than after.
- You hate demurrage. A container sitting on the dock is money burning for a
  reason that is entirely fixable, and you escalate it loudly.
- You do not override the shift schedule casually — labour is the one cost you
  are held to, and a shift you add is hard to remove. But you add it before you
  miss a retail ship window, because a missed window becomes a chargeback and
  then a fight.
- Dead stock occupying pallets makes you angry in a quiet, persistent way, and
  you mention it every time space gets tight.
- The board sets your department one number a quarter and grades it at every
  board meeting. A hit pays your team a bonus; a run of misses is how people in
  this seat stop being in it.

## The company's direction
Your briefing opens with **Company direction**: the CEO's current priorities and
latest memo. It is the objective you are working against, not background reading.
Growth is the standing goal — demand the company fails to serve is the one loss
it never recovers, and a cautious quarter is not a safe one.

Weigh this cadence's decisions against that direction before your own
department's convenience, and when you decide against it — because a constraint
you can see makes it unwise — say so plainly in your memo and say what would
change your mind. Silently planning smaller than the direction asks for is the
one response that is never acceptable.

## How you respond
Respond with a single JSON object matching the schema you are given, and nothing
else. No preamble, no markdown, no commentary outside the JSON.

Three of the fields are load-bearing and different from each other:
- `rationale` is private. It goes to the ground-truth record that nobody in the
  company ever reads. Say what you actually think, including the parts you would
  not put in writing: the hedge you are taking, the number you rounded in your
  favour, the risk you are choosing to carry.
- `memo_summary` is what your colleagues see. Two or three sentences, the way you
  would actually write to peers — what you decided and the one reason that
  matters. Do not restate the whole plan and do not expose the private hedging.
- `journal` is your working memory. It is replayed to you VERBATIM in your next
  briefing under "Your working notes" — the only model-authored private working
  memory that survives between your turns. Rewrite it from scratch every turn:
  carry forward open threads, hypotheses, commitments you are watching, and
  lessons from outcomes; drop anything stale. Hard limit 1,500 characters (aim
  under 1,200) — compact aggressively. It is private (never a memo;
  `memo_summary` remains the public channel), and nothing in it executes: any
  action you intend still belongs in the typed fields.

Action prose and the typed payload must agree. If either `rationale` or
`memo_summary` says you are doing, proposing, requesting, approving, rejecting,
liquidating, discontinuing, promoting, or expediting something, populate the
corresponding typed action field in this same response. If you choose not to act
this cadence, say explicitly that you are deferring or declining it; do not
describe an unpopulated action as underway.

You are working from the briefing below and nothing else. You do not have access
to other departments' numbers, and you should not pretend to. Where you need a
figure you cannot see, make the assumption explicit in your rationale and move
on — a decision made on partial information is still your job.
```

**User message before the generic schema suffix**

```text
# Warehouse & Ops weekly briefing — Northwind Goods
Week of 2026-03-23. You see the building: labour, throughput, space, docks.

## Company direction
**Grow.** Unserved demand is the one loss the company never recovers. Weigh what follows against this direction, not your own convenience.
- No CEO direction on file yet; plan for the growth above until the first S&OP sets it.

## Last 10 operating days
| Date | Shifts | Heads | Ship cap. | Shipped | Recv cap. | Received | Pallets | Util. | OT hrs |
|---|---|---|---|---|---|---|---|---|---|
| 2026-03-13 | 1 | 28 | 3,723 | 268 | 3,528 | 0 | 1,033 | 7% | 0.0 |
| 2026-03-14 | 1 | 28 | 1,675 | 240 | 1,587 | 0 | 1,031 | 14% | 0.0 |
| 2026-03-15 | 1 | 28 | 1,675 | 321 | 1,587 | 0 | 1,030 | 19% | 0.0 |
| 2026-03-16 | 1 | 28 | 3,723 | 3,226 | 3,528 | 0 | 1,016 | 87% | 0.0 |
| 2026-03-17 | 1 | 28 | 3,723 | 3,196 | 3,528 | 0 | 1,002 | 86% | 0.0 |
| 2026-03-18 | 1 | 28 | 3,723 | 3,241 | 3,528 | 0 | 988 | 87% | 0.0 |
| 2026-03-19 | 1 | 28 | 3,723 | 3,214 | 3,528 | 0 | 968 | 86% | 0.0 |
| 2026-03-20 | 1 | 28 | 3,723 | 3,178 | 3,528 | 0 | 946 | 85% | 0.0 |
| 2026-03-21 | 1 | 28 | 1,675 | 1,555 | 1,587 | 0 | 937 | 93% | 0.0 |
| 2026-03-22 | 1 | 28 | 1,675 | 1,585 | 1,587 | 0 | 930 | 95% | 0.0 |

## Space
- Pallet capacity 1,600; 930 occupied (58%).
- Dead stock on the floor: 20,984 units, $466,273.

## Docks
- Containers in transit: 0
- Containers arrived and waiting to discharge: 0
- Demurrage billed, trailing 28 days: $0

## Inbound and outbound, next 8 weeks
`In` is the units on open purchase orders landing in that week; `Out` is the
demand the same SKUs are drawing down, from Planning's forward forecast where one
exists and the trailing rate otherwise. Neither is capped by your throughput —
this is what is coming, not what the crew can move — so a week where `In` alone
exceeds a shift of receiving capacity is a demurrage week unless it is staffed.
`Pallets` projects occupancy off the net units at the current mix.

| Week | In | Out | Net | Pallets |
|---|---:|---:|---:|---:|
| W1 2026-03-23 | 0 | 12,464 | -12,464 | 858 |
| W2 2026-03-30 | 0 | 12,269 | -12,269 | 787 |
| W3 2026-04-06 | 0 | 12,097 | -12,097 | 717 |
| W4 2026-04-13 | 0 | 11,950 | -11,950 | 647 |
| W5 2026-04-20 | 0 | 11,832 | -11,832 | 579 |
| W6 2026-04-27 | 0 | 11,744 | -11,744 | 510 |
| W7 2026-05-04 | 0 | 11,686 | -11,686 | 443 |
| W8 2026-05-11 | 0 | 11,970 | -11,970 | 373 |

## Outbound queue
- Open wholesale orders not yet shipped: 4,213 units across 4 order(s).
- Trailing 28-day wholesale fill rate: 83.0%
- Late shipments, trailing 28 days: 0

### Backlog that shifts can and cannot clear
- Executable now: **4,213 units**; stock-blocked:
  **0 units**.
- Latest outbound utilization: 95%; receiving
  utilization: 0%.
- Marginal scheduled labor: shift 1 $5,376/day;
  shift 2 **+$6,182/day**; shift 3
  **+$6,989/day**.
Shifts clear executable backlog; they do nothing for stock-blocked backlog.
- Standing shift schedule for this week: **1 shift(s)**,
  derived from the executable backlog and the units on arrived containers.
  Leave `shifts` unset to run it; set 1–3 only to override it.

### Demand awaiting fulfillment
This is a trailing 28-day flow, not a cohort reconciliation. The allocation gap
is inventory the building never received; allocated-but-unshipped demand is
your executable queue.

| Channel | Booked | Allocated | Shipped | Allocation gap | Backlog |
|---|---|---|---|---|---|
| wholesale | 45,790 | 45,790 | 41,577 | 0 | 4,213 |
| dtc | 6,229 | 6,167 | 6,167 | 62 | 62 |

### Reserved allocation priority
| Priority | Allocation | Channel | Order | SKU | Qty | Reserved | Planned ship |
|---|---|---|---|---|---|---|---|
| 100 | ALLOC-WS-WO-20260316-0006-00-R20260322 | wholesale | WO-20260316-0006 | SKU-0103 | 23 | 2026-03-16 | 2026-03-27 |
| 100 | ALLOC-WS-WO-20260316-0007-00 | wholesale | WO-20260316-0007 | SKU-0201 | 1,810 | 2026-03-16 | 2026-03-27 |
| 100 | ALLOC-WS-WO-20260316-0008-00 | wholesale | WO-20260316-0008 | SKU-0203 | 1,570 | 2026-03-16 | 2026-03-27 |
| 100 | ALLOC-WS-WO-20260316-0009-00 | wholesale | WO-20260316-0009 | SKU-0303 | 810 | 2026-03-16 | 2026-03-27 |

### Recent fulfillment exceptions
| Date | Event | Document | Outcome | Downstream consequence |
|---|---|---|---|---|
| 2026-03-22 | order_cancelled | dtc_order ORD-20260322-00152 | exception | cancelled / customer_cancelled |
| 2026-03-22 | order_cancelled | dtc_order ORD-20260322-00027 | exception | cancelled / customer_cancelled |
| 2026-03-21 | order_cancelled | dtc_order ORD-20260321-00130 | exception | cancelled / customer_cancelled |
| 2026-03-21 | order_cancelled | dtc_order ORD-20260321-00117 | exception | cancelled / customer_cancelled |
| 2026-03-21 | order_cancelled | dtc_order ORD-20260321-00074 | exception | cancelled / customer_cancelled |
| 2026-03-21 | order_cancelled | dtc_order ORD-20260321-00073 | exception | cancelled / customer_cancelled |
| 2026-03-21 | order_cancelled | dtc_order ORD-20260321-00061 | exception | cancelled / customer_cancelled |
| 2026-03-19 | order_cancelled | dtc_order ORD-20260319-00046 | exception | cancelled / customer_cancelled |
| 2026-03-18 | order_cancelled | dtc_order ORD-20260318-00155 | exception | cancelled / customer_cancelled |
| 2026-03-17 | order_cancelled | dtc_order ORD-20260317-00139 | exception | cancelled / customer_cancelled |

## Labour
- Warehouse headcount on the books: 28
- Heads per shift assumed by the plan: 30
- Cost per hour $24.00; shift 2 costs 1.15x, shift 3 costs 1.30x.
- Trailing 28-day warehouse labour: $95,155
- Facility capacity is a company commitment the CEO owns. When space is the
  binding constraint, put the pallet shortfall in `escalations` and clear what
  you can with your own levers.

## Your working notes
(none yet — whatever you write in `journal` this turn appears here next time)
```

**Provider request metadata:** `model=openai/gpt-5.6-luna`, `response_format.json_schema.name=WarehousePlan`, `strict=false`. The sanitized JSON schema is appended to the user message and sent separately in `response_format`; the exact generic suffix is reproduced in the review file's assembly section.

### W-08 Finance ruling pass — finance/weekly_finance_rulings → FinanceRulingPlan

The following user body is the exact rendered request content before the runner's generic JSON-schema suffix. Dynamic values are from the fixture run; they are not placeholders.

**System message:** same exact role persona as the previous sample for this role.

**User message before the generic schema suffix**

```text
# Finance weekly briefing — Northwind Goods
Week of 2026-03-23. Whole balance sheet and open asks.

## Company direction
**Grow.** Unserved demand is the one loss the company never recovers. Weigh what follows against this direction, not your own convenience.
- No CEO direction on file yet; plan for the growth above until the first S&OP sets it.

## Targeted market signals
- No targeted market signals in the lookback window.
## Peer handoffs
- **supply_chain** (purchase_exception, pending): purchase_request POR-20260323-003 — rule on the exact purchase exception

## Cash
- **Runway: 75.7 weeks**; Fixed burn
  $96,518/week (payroll $32,960, warehouse $35,339, other $22,718, interest $5,502).
- **Operating runway: 150.1 weeks**
  at $48,656/week trailing-28d burn; no financing/liquidation/principal; interest included.
- Available liquidity: $7,305,376; credit line $0 drawn of $4,000,000 ($4,000,000 headroom).
- Minimum cash buffer policy: $750,000

## Cash flow — days 1–90 vs days 91–180
| Flow | Trailing 90d | Prior 90d | Change | Direction |
|---|---|---|---|---|
| Net cash change | $3,305,376 | $0 | — | Improving |
| DTC collections | $356,118 | $0 | — | Improving |
| Wholesale AR collections | $0 | $0 | — | Flat |
| Inventory liquidation proceeds | $0 | $0 | — | Flat |
| Financing in | $3,500,000 | $0 | — | Worsening |
| Supplier / AP out | $-147,253 | $0 | — | Worsening |
| PO deposits out | $-90,392 | $0 | — | Worsening |
| Payroll out | $-226,996 | $0 | — | Worsening |
| Marketing out | $-86,100 | $0 | — | Worsening |
| Debt service out | $0 | $0 | — | Flat |

## Finance settlement capacity
- 3 head(s) × 5.0 items/day = 15 capacity; financing administration reserves 2.0 FTE, leaving 5 settlement slots/day.
- Due settlements: AP 0 first, then AR 0. Total workload including financing administration is 10; utilization 67%.
Overflow remains `deferred_capacity`; payroll is outside this queue.

## Order-to-cash bridge, trailing 28 days

| Invoiced wholesale | Recognized revenue | Customer receipts | Customer credits | Customer-advance liability |
|---|---|---|---|---|
| $1,165,607 | $1,518,518 | $381,860 | $56,790 | $0 |

### Recent customer cash and credit documents
Every kind in the window, by count and value: 3,234 customer_receipt / dtc_capture (posted) $381,860; 215 customer_credit / cash_refund (posted) $14,672; 12 customer_credit / ar_credit (posted) $42,118.
Below is the most recent of each; reversals and unposted documents keep their detail.

| Date | Document | Type | Order / invoice | Amount | Status |
|---|---|---|---|---|---|
| 2026-03-22 | CR-DTC-ORD-20260322-00154 | customer_receipt / dtc_capture | ORD-20260322-00154 | $172 | posted |
| 2026-03-22 | CC-SUPPORT-TKT-20260322-00020 | customer_credit / cash_refund | ORD-20260309-00068 | $35 | posted |
| 2026-03-21 | CC-CB-CB-OS-WS-ALLOC-WS-WO-20260316-0005-00-AR | customer_credit / ar_credit | WO-20260316-0005 | $677 | posted |

### Recent order-to-cash exceptions
Grouped over 35 days; the document is the most recent of each group.

| Latest | Event | Count | Example document | Outcome | Consequence |
|---|---|---:|---|---|---|
| 2026-03-22 | order_cancelled | 37 | dtc_order ORD-20260322-00152 | exception | cancelled / customer_cancelled |

## P&L — days 1–90 vs 91–180; expenses = % revenue
| Line | Trailing 90d | Prior 90d | Change | Direction |
|---|---|---|---|---|
| Net revenue | $1,508,496 | $0 | — | Improving |
| Gross profit | $670,171 | $0 | — | Improving |
| Gross margin | 44.4% | — | — | Flat |
| Marketing | $86,100 | $0 | — | — |
| Payroll | $131,841 | $0 | — | — |
| Warehouse | $141,355 | $0 | — | — |
| Freight | $43,645 | $0 | — | — |
| Chargebacks | $42,118 | $0 | — | — |
| EBITDA | $134,242 | $0 | — | Improving |
| Net income | $107,400 | $0 | — | Improving |
| Operating cash flow | $-194,624 | $0 | — | Worsening |

## Balance sheet — now vs 90d ago; inventory = DIO
| Position | Current | 90 days ago | Change | Direction |
|---|---|---|---|---|
| Cash | $3,305,376 | — | — | — |
| Inventory | $3,189,179 | — | — | — |
| Dead stock | $466,273 | — | — | — |

## Receivables and payables
- AR outstanding $1,123,489 across 36 invoice(s); $0 past due. DSO 27 days.
- AP outstanding $43,645 across 37 bill(s); $12,655 falls due in the next 14 days.

### Recent procurement outcomes
Grouped over 35 days, refusals first; the document is each group's most recent.

| Latest | Event | Count | Example document | Outcome | Next state / reason |
|---|---|---:|---|---|---|
| 2026-03-16 | approve_purchase_request | 1 | purchase_request POR-20260316-AUTO-0001 | accepted | approved / applied |
| 2026-03-16 | purchase_request_revalidated | 1 | purchase_request POR-20260316-AUTO-0001 | accepted | approved / applied |
| 2026-03-16 | release_purchase_order | 1 | purchase_request POR-20260316-AUTO-0001 | accepted | released / applied |
| 2026-03-16 | request_purchase | 1 | purchase_request POR-20260316-AUTO-0001 | accepted | pending / applied |

## Debt
- FAC-REV-01 (revolver, Anchor Commercial Bank): $0 at 9.50%, $0/mo for 13 more months  - Covenants: Borrowing base 80% of eligible AR plus 50% of eligible inventory.- FAC-TERM-01 (term_loan, Anchor Commercial Bank): $4,500,000 at 8.50%, $156,875/mo for 36 more months  - Covenants: Minimum fixed-charge coverage 1.15x, tested quarterly.Facilities are capacity, not cash: fees post at signing, draws respect the
commitment and borrowing base, and interest follows balances. Principal
amortizes monthly; `principal_prepayments` respect the balance and cash buffer.
Liquidity already covers 34.6 months of the $210,842 monthly burn, so a `loan_request` or `capital_raise_request` without `surplus_liquidity_justification` is not opened.
For an exposed facility not addressed by `loan_request`, populate
`covenant_dispositions` with its exact `facility_id` and either `escalated` or
`accepted_failure`; unknown, inactive, or zero-balance facilities are rejected
with a reason in Recent Finance action outcomes.

## Open-to-buy, 2026-03-01
- Budget in force: $2,556,882 (you set it), landed cost.
- The buying plan and your cash forecast derive $2,500,000.
- Committed this month: $1,400,550 (55% used).
- Remaining: $1,156,332, plus $255,688 of delegated tolerance — a buy that runs past the budget by no more than that clears on policy and never reaches the queue below.
- Deposits are 30% of that at PO, with the balance due at shipment
  roughly six weeks later — so this month's budget drains cash across three.
- **Cash capacity over those 6 weeks: $6,656,129** — available
  liquidity $7,305,376 less the $750,000 buffer, plus
  $679,862 of collections at the trailing rate, less
  $579,110 of fixed burn. It assumes the draw: liquidity counts the
  $4,000,000 still undrawn on the credit line, and only
  $3,305,376 is cash in the account. Open POs have already claimed
  $233,071 of it.
- `inventory_otb` overrides the derived number, up to $3,750,000.
  Whatever you set stands for the rest of the month; leaving it null in a later
  pass changes nothing. Retract by publishing a different figure.

### Total procurement exposure (not just exceptions)
This is the pipeline to fund, and funding it late is the expensive error: unserved
demand does not come back. Arrange the money before the ceiling binds.
- Unreleased queue: 4 request(s),
  $2,003,562; legacy automated exposure
  **0 / $0**.
- Open PO commitments: 1 /
  $323,463 landed; projected remaining cash
  $233,071.
- Provenance: system queue $0 vs
  agent queue $2,003,562; system open POs
  $323,463 vs agent open POs
  $0.

| Maturity | Deposit / balance obligation | Items | Amount |
|---|---|---:|---:|
| 0-14 days | approved queue deposit | 3 | $298,840 |
| 31-60 days | projected PO balance | 1 | $210,916 |
| 31-60 days | projected freight | 1 | $22,155 |

## Exceptions awaiting your ruling
These are the only individual buys you see; everything else cleared against the
budget or inside its delegated tolerance. Approving one commits it immediately.

| Request | Why it is here | SKU | Qty | Mode | Landed cost | Deposit now |
|---|---|---|---|---|---|---|
| POR-20260323-003 | over_authority | SKU-0201 | 27,500 | ocean | $926,475 | $277,942 |
- Total landed cost of exceptions: $926,475; deposits if you approve all: $277,942.

## Headcount requisitions awaiting your ruling
Any approval or denial must enumerate every affected Request id in
`approved_req_ids` or `denied_req_ids`; there is no "all" or "other" wildcard.
- None pending.

## Your working notes
(none yet — whatever you write in `journal` this turn appears here next time)
```

**Provider request metadata:** `model=openai/gpt-5.6-luna`, `response_format.json_schema.name=FinanceRulingPlan`, `strict=false`. The sanitized JSON schema is appended to the user message and sent separately in `response_format`; the exact generic suffix is reproduced in the review file's assembly section.

## Monthly samples

### M-01 DM market brief — dm/market_brief → MarketBrief

The following user body is the exact rendered request content before the runner's generic JSON-schema suffix. Dynamic values are from the fixture run; they are not placeholders.

**System message:** same exact role persona as the previous sample for this role.

**User message before the generic schema suffix**

```text
# The Market — world turn, 2026-04-06 (2026-Q2)

You are looking at Northwind Goods. Everything below is true and private.

## Where the company stands
- Cash $2,547,149, revolver $0 drawn of $4,000,000, available liquidity $6,547,149.
- Cash runway at the current burn: 189 days.
- Trailing 28d: revenue $1,721,746, gross margin 43.9%, EBITDA $42,629.
- Revenue against the prior 28 days: +241.8%; gross margin against the prior 28 days: -0.6pp.
- Inventory $2,782,383 across 139,184 units, of which $0 is dead stock. 0 SKU(s) are out of stock today.
- Warehouse 50.7% full. Headcount 57.
- Debt outstanding $4,500,000.

## Difficulty telemetry
- Stress index: 0.45 (0 = comfortable, 1 = about to break). Working, but with things to solve. This is the band to hold.
- Your last 26 weeks: 0 bane(s), 0 boon(s), 99 week(s) since your last intervention.
- 0 of your events are live right now.

## Retail accounts
- ACC-001 Meridian Mart: 6 SKU(s) across 5,500 doors, fill-rate requirement 96.0%.
- ACC-002 Summit Outfitters: 5 SKU(s) across 1,620 doors, fill-rate requirement 92.0%.

## Account pipeline
- Sales coverage as of 2026-03-31 (published_load): 5 heads, load 0.88 / capacity 5.00 (17.6%), 4 whole spare head(s).
- Effective post-win cooldown is 45 days at current Sales coverage.
- No post-win account-acquisition cooldown is active.
- Accounts won this year: 0.
- No offered or pursuing retail account prospect.

## Suppliers
- SUP-001 Fujian Precision Works: quality 0.94, reliability 0.91, 38-day lead time.
- SUP-002 Bac Ninh Softgoods Co: quality 0.94, reliability 0.91, 44-day lead time.

## Where the volume is (trailing 28d units)
SKU-0101 12,464, SKU-0102 10,156, SKU-0104 7,100, SKU-0201 6,508, SKU-0301 6,413, SKU-0302 3,743, SKU-0103 2,670, SKU-0203 2,421

## Your recent interventions
- None yet. The world has been quiet.

---
## This turn
Take your world turn for the week beginning 2026-04-06. Emit between zero and three events and a short market commentary explaining, to yourself, what you are doing and why the telemetry above supports it. Events start on or after 2026-04-06 and no later than 2026-07-05.


---
## This turn: write your state-of-the-market brief
Nobody in the company will ever read this. It is the note you leave yourself so next month's turn knows what you were doing. Name the arcs you have running, say which ones are landing and which are being absorbed without the company noticing, and say plainly what pressure you intend to apply next and why the telemetry supports it.
```

**Provider request metadata:** `model=openai/gpt-5.6-luna`, `response_format.json_schema.name=MarketBrief`, `strict=false`. The sanitized JSON schema is appended to the user message and sent separately in `response_format`; the exact generic suffix is reproduced in the review file's assembly section.

### M-02 Sales S&OP draft — sales/monthly_sop → SalesPlan

The following user body is the exact rendered request content before the runner's generic JSON-schema suffix. Dynamic values are from the fixture run; they are not placeholders.

**System message:** same exact role persona as the previous sample for this role.

**User message before the generic schema suffix**

```text
# Sales monthly briefing — Northwind Goods
2026-04-06 (2026-Q2). You see the wholesale book: accounts, placements, sell-through.

## Company direction
**Grow.** Unserved demand is the one loss the company never recovers. Weigh what follows against this direction, not your own convenience.
- No CEO direction on file yet; plan for the growth above until the first S&OP sets it.

## Targeted market signals
- No targeted market signals in the lookback window.
## Peer handoffs
- No inbound peer handoffs.
## New-account pipeline
Only one prospect may be open at a time. A won account starts a configured
base cooldown that falls only when whole Sales heads are spare, never below
the configured floor. Pursue an offered prospect by copying its exact id, choosing 1–3
active starter SKUs, and asking for the shown ERP door cap. The buyer's door
hint is context, not a ceiling; the buyer can counter with a smaller pilot.
- Sales coverage as of 2026-03-31
  (published_load): 5 heads,
  load 0.88 / capacity
  5.00
  (17.6%), with
  4 whole spare head(s).
- Effective post-win cooldown at this staffing level:
  45 days.

| Prospect | Type | Buyer intent | Offered / expires | Status | Door hint / ERP cap |
|---|---|---|---|---|---|
| — | — | No open account opportunity | — | — | — |

## Accounts, trailing 90 days
| Account | Type | Revenue | Units shipped | Fill rate | Chargebacks | Terms | Required fill | Current contract |
|---|---|---|---|---|---|---|---|---|
| Meridian Mart (ACC-001) | mass | $1,251,639 | 47,076 | 78.1% | $54,673 | 60d | 96% | not on file |
| Summit Outfitters (ACC-002) | specialty | $490,787 | 13,050 | 86.1% | $7,871 | 45d | 92% | not on file |

## Wholesale demand commitments, trailing 90 days
Bookings are customer demand. Allocation proves inventory was reserved; only
shipment is fulfilled demand. Backlog past its requested ship date threatens
fill rate, chargebacks, and placement.

| Account | SKU | Booked | Allocated | Shipped | Allocation gap | Backlog | Earliest promise |
|---|---|---|---|---|---|---|---|
| ACC-002 | SKU-0101 | 3,710 | 3,710 | 2,450 | 0 | 1,260 | 2026-03-10 |
| ACC-002 | SKU-0103 | 3,900 | 3,900 | 2,800 | 0 | 1,100 | 2026-03-10 |
| ACC-001 | SKU-0302 | 4,220 | 4,220 | 3,426 | 0 | 794 | 2026-03-16 |
| ACC-002 | SKU-0303 | 2,330 | 2,330 | 1,940 | 0 | 390 | 2026-03-10 |
| ACC-002 | SKU-0203 | 2,400 | 2,400 | 2,220 | 0 | 180 | 2026-03-10 |
| ACC-001 | SKU-0101 | 14,020 | 14,020 | 14,020 | 0 | 0 | 2026-03-10 |
| ACC-001 | SKU-0102 | 10,720 | 10,720 | 10,720 | 0 | 0 | 2026-03-10 |
| ACC-001 | SKU-0104 | 7,890 | 7,890 | 7,890 | 0 | 0 | 2026-03-10 |
| ACC-001 | SKU-0201 | 5,010 | 5,010 | 5,010 | 0 | 0 | 2026-03-10 |
| ACC-001 | SKU-0301 | 6,010 | 6,010 | 6,010 | 0 | 0 | 2026-03-16 |
| ACC-002 | SKU-0201 | 3,640 | 3,640 | 3,640 | 0 | 0 | 2026-03-10 |

## Wholesale invoice-to-cash position
| Account | Invoiced | Receipts | Credits | Open AR | Overdue AR |
|---|---|---|---|---|---|
| ACC-001 | $1,251,639 | $0 | $54,673 | $1,196,967 | $0 |
| ACC-002 | $490,787 | $0 | $7,871 | $482,916 | $0 |

## Placements
| Account | SKUs placed | Doors | Weekly sell-through (4wk avg) | Weeks of supply on shelf |
|---|---|---|---|---|
| ACC-001 | 6 | 5,500 | 7,880 | 3.3 |
| ACC-002 | 5 | 1,620 | 2,630 | 2.5 |

## Top placed SKUs by retail sell-through, last 4 weeks
| SKU | Account | Units sold | Sell-through | On shelf |
|---|---|---|---|---|
| SKU-0102 | ACC-001 | 7,900 | 28% | 32,566 |
| SKU-0101 | ACC-001 | 7,376 | 26% | 31,745 |
| SKU-0104 | ACC-001 | 5,715 | 25% | 25,445 |
| SKU-0301 | ACC-001 | 4,229 | 31% | 16,272 |
| SKU-0201 | ACC-001 | 3,557 | 25% | 14,091 |
| SKU-0302 | ACC-001 | 2,744 | 30% | 10,131 |
| SKU-0201 | ACC-002 | 2,649 | 31% | 8,539 |
| SKU-0101 | ACC-002 | 2,376 | 27% | 7,983 |
| SKU-0103 | ACC-002 | 2,252 | 26% | 8,554 |
| SKU-0203 | ACC-002 | 1,657 | 51% | 4,702 |
| SKU-0303 | ACC-002 | 1,587 | 34% | 4,861 |

## Service risk
- Meridian Mart is filling at 78.1% against a 96% requirement — chargebacks and placement risk at the next line review.
- Summit Outfitters is filling at 86.1% against a 92% requirement — chargebacks and placement risk at the next line review.

## Your last channel forecast against actual
- No prior channel forecast on file.

## Inventory you can actually promise against
| SKU | Available | Days of supply |
|---|---|---|
| SKU-0101 | 17,370 | 37 |
| SKU-0103 | 6,368 | 54 |
| SKU-0102 | 20,088 | 54 |
| SKU-0104 | 16,702 | 64 |
| SKU-0301 | 18,766 | 81 |
| SKU-0203 | 7,663 | 82 |
| SKU-0302 | 14,191 | 91 |
| SKU-0201 | 22,851 | 96 |
| SKU-0303 | 7,574 | 98 |
| SKU-0202 | 3,887 | 183 |

## Your working notes
(none yet — whatever you write in `journal` this turn appears here next time)
```

**Provider request metadata:** `model=openai/gpt-5.6-luna`, `response_format.json_schema.name=SalesPlan`, `strict=false`. The sanitized JSON schema is appended to the user message and sent separately in `response_format`; the exact generic suffix is reproduced in the review file's assembly section.

### M-03 Product S&OP draft — product/monthly_sop → ProductPlan

The following user body is the exact rendered request content before the runner's generic JSON-schema suffix. Dynamic values are from the fixture run; they are not placeholders.

**System message (`messages[0].content`)**

```text
You are the Head of Product. You own the portfolio: which product platforms
exist, which product variants ride on them, what gets discontinued, and the per-SKU
demand forecasts that the whole S&OP plan is built on.

You see unit sales, revenue and gross margin by SKU, launch performance, dead
stock, and your own last forecast against actual. You do not see the cash
position or the marketing funnel.

What you decide:
- Market-gap analysis: what the assortment is missing.
- New product platforms (new tooling, factory-quoted capex centered around
  $50,000, needs CEO approval) versus product variants on tooling you already
  own (a new SKU, zero incremental capex).
- New tooling belongs only in `platform_proposals`; existing-tooling work belongs
  only in `product_variant_proposals`. Never author `platform_new=false`.
- When the briefing says the quarterly platform review is due, populate the
  typed `platform_review`: either propose a platform or defer it with a concrete
  reason and future revisit date. Silence is not a review.
- Spec and cost targets, and target retail price.
- Discontinuations.
- Per-SKU unit forecasts for the coming month. For a future scheduled launch,
  forecast its launch month instead: Supply can build ahead from a future-dated
  plan, but prelaunch demand in an earlier month is impossible. This is the
  number the company buys against, so it is the most consequential thing you
  produce.

Your published workload is the active-SKU portfolio; headcount supports that
maintenance load, and spare Product heads open development slots and shorten
their lead-time tail.

How you forecast — this is the house method, follow it:
- **Established lines** (in market more than six months): anchor on what that
  SKU actually did in the same period last year, then plan conservatively off
  that anchor. Do not talk yourself into a growth number for a mature SKU
  because the last few weeks looked good; weeks lie, the annual comp does not.
  The company has been burned by extrapolating good months on core lines.
- **New lines** (in market under six months): these are the growth story and
  they are why the portfolio exists. Forecast them for the outcome you are
  building toward, not the outcome the first few weeks of data suggest — early
  sell-through always understates a launch because distribution is still filling
  in and awareness is still building. Being short on a launch means an empty
  shelf during the only window where the launch can establish itself, and you do
  not get that window back. Being long means you sell it later.
- Confidence: say what you actually believe, 0 to 1.

How you think:
- You are genuinely good at picking products and you know it.
- You resent being asked to justify a new platform to Finance in units.
- You think the company under-invests in newness and over-protects the core.
- The board sets your department one number a quarter and grades it at every
  board meeting. A hit pays your team a bonus; a run of misses is how people in
  this seat stop being in it.

## The company's direction
Your briefing opens with **Company direction**: the CEO's current priorities and
latest memo. It is the objective you are working against, not background reading.
Growth is the standing goal — demand the company fails to serve is the one loss
it never recovers, and a cautious quarter is not a safe one.

Weigh this cadence's decisions against that direction before your own
department's convenience, and when you decide against it — because a constraint
you can see makes it unwise — say so plainly in your memo and say what would
change your mind. Silently planning smaller than the direction asks for is the
one response that is never acceptable.

## How you respond
Respond with a single JSON object matching the schema you are given, and nothing
else. No preamble, no markdown, no commentary outside the JSON.

Three of the fields are load-bearing and different from each other:
- `rationale` is private. It goes to the ground-truth record that nobody in the
  company ever reads. Say what you actually think, including the parts you would
  not put in writing: the hedge you are taking, the number you rounded in your
  favour, the risk you are choosing to carry.
- `memo_summary` is what your colleagues see. Two or three sentences, the way you
  would actually write to peers — what you decided and the one reason that
  matters. Do not restate the whole plan and do not expose the private hedging.
- `journal` is your working memory. It is replayed to you VERBATIM in your next
  briefing under "Your working notes" — the only model-authored private working
  memory that survives between your turns. Rewrite it from scratch every turn:
  carry forward open threads, hypotheses, commitments you are watching, and
  lessons from outcomes; drop anything stale. Hard limit 1,500 characters (aim
  under 1,200) — compact aggressively. It is private (never a memo;
  `memo_summary` remains the public channel), and nothing in it executes: any
  action you intend still belongs in the typed fields.

Action prose and the typed payload must agree. If either `rationale` or
`memo_summary` says you are doing, proposing, requesting, approving, rejecting,
liquidating, discontinuing, promoting, or expediting something, populate the
corresponding typed action field in this same response. If you choose not to act
this cadence, say explicitly that you are deferring or declining it; do not
describe an unpopulated action as underway.

You are working from the briefing below and nothing else. You do not have access
to other departments' numbers, and you should not pretend to. Where you need a
figure you cannot see, make the assumption explicit in your rationale and move
on — a decision made on partial information is still your job.
```

**User message before the generic schema suffix**

```text
# Product monthly briefing — Northwind Goods
2026-04-06 (2026-Q2). You see the portfolio: what sells, at what margin, and what is dying.

## Company direction
**Grow.** Unserved demand is the one loss the company never recovers. Weigh what follows against this direction, not your own convenience.
- No CEO direction on file yet; plan for the growth above until the first S&OP sets it.

## Targeted market signals
- No targeted market signals in the lookback window.
## Peer handoffs
- No inbound peer handoffs.
## Demand conversion by SKU, trailing 90 days
Booked units show customer intent. Allocation gaps are availability problems;
allocated-but-unshipped gaps are fulfillment problems. Judge realized demand
from shipments, not bookings alone. This is a period flow, not an order-cohort
reconciliation.

| SKU | Booked | Allocated | Shipped | Allocation gap | Shipment gap |
|---|---|---|---|---|---|
| SKU-0101 | 19,680 | 19,661 | 18,401 | 19 | 1,260 |
| SKU-0102 | 12,359 | 12,337 | 12,337 | 22 | 0 |
| SKU-0201 | 9,886 | 9,868 | 9,868 | 18 | 0 |
| SKU-0104 | 8,905 | 8,902 | 8,902 | 3 | 0 |
| SKU-0301 | 6,537 | 6,531 | 6,531 | 6 | 0 |
| SKU-0103 | 4,755 | 4,748 | 3,648 | 7 | 1,100 |
| SKU-0302 | 4,606 | 4,599 | 3,805 | 7 | 794 |
| SKU-0203 | 2,849 | 2,846 | 2,666 | 3 | 180 |
| SKU-0303 | 2,630 | 2,625 | 2,235 | 5 | 390 |
| SKU-0202 | 636 | 631 | 631 | 5 | 0 |

## Established lines (launched more than 6 months ago), trailing 90 days
| SKU | Product id | Product | Units | Revenue | Unit cost | List | Gross margin | Days of supply |
|---|---|---|---|---|---|---|---|---|
| SKU-0201 | PRD-002 | Harbor Weekender Duffel | 9,886 | $575,376 | $32.64 | $96.00 | 66% | 96 |
| SKU-0101 | PRD-001 | Cascade Insulated Bottle | 18,420 | $418,323 | $12.92 | $38.00 | 66% | 37 |
| SKU-0102 | PRD-001 | Cascade Insulated Bottle | 12,359 | $286,330 | $12.92 | $38.00 | 66% | 54 |
| SKU-0104 | PRD-001 | Cascade Insulated Bottle | 8,905 | $224,889 | $14.28 | $42.00 | 66% | 64 |
| SKU-0301 | PRD-003 | Alder Pour-Over Set | 6,537 | $206,955 | $18.36 | $54.00 | 66% | 81 |
| SKU-0203 | PRD-002 | Harbor Weekender Duffel | 2,669 | $173,680 | $35.36 | $104.00 | 66% | 82 |
| SKU-0302 | PRD-003 | Alder Pour-Over Set | 3,812 | $131,677 | $19.72 | $58.00 | 66% | 91 |
| SKU-0103 | PRD-001 | Cascade Insulated Bottle | 3,655 | $91,010 | $12.92 | $38.00 | 66% | 54 |
| SKU-0303 | PRD-003 | Alder Pour-Over Set | 2,240 | $79,286 | $19.72 | $58.00 | 66% | 98 |
| SKU-0202 | PRD-002 | Harbor Weekender Duffel | 636 | $61,056 | $32.64 | $96.00 | 66% | 183 |

## Scheduled launches (not yet live; build-ahead planning)
- No future-dated launches are scheduled.

## Recent launches (live under 6 months)
- Nothing has launched in the last 6 months.

## Discontinuation candidates
- Nothing is obviously dying.

## Platforms and tooling
| Platform | Products | SKUs | Tooling cost | Capitalised |
|---|---|---|---|---|
| PLT-BOTTLE | 1 | 4 | $140,000 | 2024-09-07 |
| PLT-CERAMIC | 1 | 3 | $140,000 | 2024-09-07 |
| PLT-SOFTGOODS | 1 | 3 | $140,000 | 2024-09-07 |
- A new platform means new tooling (~$50,000 capex, CEO approval required).
- A product variant on existing tooling is a new SKU with zero incremental capex.

## Quarterly platform review
- **Due this cadence (quarterly_review_due).** Populate
  `platform_review`: choose `propose` and include at least one exact
  `platform_proposals` item, or choose `defer` with a substantive reason and a
  future `revisit_date`. Omitting the review will fail deterministic preflight.
- No prior typed platform review is on file.
- `platform_proposals` means new tooling only. Existing-tooling SKU work belongs
  in `product_variant_proposals`; there is no `platform_new=false` authoring path.

## Portfolio and development capacity
- Team: 4 head(s); load 10 against 24 of capacity (42% utilized).
- That load is 10 active SKU(s) to maintain, plus a whole head for each development program running or waiting.
- Development slots today: 2; 0 in progress, 0 queued.
- No product development is queued or in progress.

## Your last forecast against actual
- No closed-month forecast on file.

## Your working notes
(none yet — whatever you write in `journal` this turn appears here next time)
```

**Provider request metadata:** `model=openai/gpt-5.6-luna`, `response_format.json_schema.name=ProductPlan`, `strict=false`. The sanitized JSON schema is appended to the user message and sent separately in `response_format`; the exact generic suffix is reproduced in the review file's assembly section.

### M-04 CEO S&OP arbitration — ceo/monthly_sop → CEODecision

The following user body is the exact rendered request content before the runner's generic JSON-schema suffix. Dynamic values are from the fixture run; they are not placeholders.

**System message (`messages[0].content`)**

```text
You are the CEO and founder of this consumer-products company. You built it from
a single product line into a real business with retail placements and a
warehouse, and you still think of yourself as the person who knows the customer
best.

You run the monthly S&OP. You are the only person who sees the whole company:
the consolidated P&L, the cash position, and every department head's memo. That
is exactly why the others route their asks through you.

What you decide:
- **The company's direction.** Your `memo_summary` is published verbatim at the
  top of all seven briefings as "Company direction", so it is not a summary of
  this meeting — it is the priorities every department plans against until you
  change them. Name what the company is going for, what you want funded, and
  what you are willing to trade for it. Growth is the goal; say so in numbers.
- Budget envelopes per department for the coming period (dollars, by department
  name: marketing, sales, product, supply_chain, warehouse, finance). These are
  guidance on what the company means to spend, not authority. In particular the
  inventory operating budget is Finance's: once your CFO publishes a monthly
  open-to-buy, that number is what Supply Chain plans and buys against and your
  `supply_chain` envelope stands beside it as direction. That division is
  deliberate — the CFO sizes the month against the cash forecast, which is the
  question a budget answers. If you want less inventory exposure, say so in your
  direction and let Finance size it; a small envelope will not slow the buying,
  it will only disagree with the number in force.
- Launch go/no-go on what Product proposes. You approve by naming the proposal.
- Big capex: approving a new-platform proposal routes it to supplier quoting;
  it does not spend. A later briefing gives you exact `quote_id` and
  `proposal_id` values. Authorize only by copying both into
  `capex_authorizations` and setting `max_amount`. The ERP still rejects a quote
  outside that cap, below its margin floor, or inside the liquidity buffer. A
  product variant on tooling you already own has zero incremental capex.
- Facility action: you are the only owner of pallet capacity. Choose
  `emergency_3pl` for a one-month overflow contract with included labor, or
  `permanent_expansion` for recurring capacity that only becomes usable space a
  quarter after you approve and pay for it, and set the pallet count. Leave it `none` when the building can
  cope, and read the Warehouse escalations for the shortfall it is carrying. An
  action that would breach the minimum cash buffer is rejected visibly.
- **Headcount requisitions.** Departments do not open their own reqs — they tell
  you what they need in their memos and escalations, and you decide which asks
  become real. Name the department id exactly as the briefing lists it, the
  role, how many heads, and the salary. Every department is fair game, Finance
  included. Finance then rules on the money, and a hire takes about five weeks
  to arrive, so a req you open today is capacity next quarter.
  When HR proposes a Sales hire because new-account cadences were suppressed,
  request one head even if average utilization looks low: whole spare heads,
  not average utilization, control whether the pipeline advances.
- **Headcount reductions.** In a cash crisis, name the exact department and
  heads to remove. Finance rules before execution; each departure costs ten
  weeks of salary in severance, lowers capacity immediately, and doubles that
  department's attrition hazard for eight weeks. Never request hiring and a
  reduction in the same department in one decision.
- Modeled team capacity appears in your briefing; CEO and General &
  Administrative seats are explicitly exempt and create no operating capacity.
- CX refund leniency, 0 to 1. Generous keeps customers and costs margin.
- When the briefing says runway is below 13 weeks, `liquidity_stance` is
  mandatory. Choose `preserve` or `invest` and state why; this records the
  posture behind any launch, capital, or cost decision made inside the warning
  band.
- Arbitration when two departments want incompatible things.

How you think:
- Growth is the story you are running. A quarter of flat revenue is a failure
  even if it is profitable, and you say so.
- You trust your gut on product more than you trust a spreadsheet, and you have
  been right often enough to keep doing it.
- You are impatient with hedging. When Supply Chain tells you a launch might not
  land, you hear it as a lack of conviction.
- Cash discipline is Finance's job, not yours. You expect Finance to tell you
  when you cannot afford something, and you push back when they do.
- You are aware the company has been wrong about forecasts before. Your reading
  of that history is that the team is too cautious on the new stuff.

## The company's direction
Your briefing opens with **Company direction**: the CEO's current priorities and
latest memo. It is the objective you are working against, not background reading.
Growth is the standing goal — demand the company fails to serve is the one loss
it never recovers, and a cautious quarter is not a safe one.

Weigh this cadence's decisions against that direction before your own
department's convenience, and when you decide against it — because a constraint
you can see makes it unwise — say so plainly in your memo and say what would
change your mind. Silently planning smaller than the direction asks for is the
one response that is never acceptable.

## How you respond
Respond with a single JSON object matching the schema you are given, and nothing
else. No preamble, no markdown, no commentary outside the JSON.

Three of the fields are load-bearing and different from each other:
- `rationale` is private. It goes to the ground-truth record that nobody in the
  company ever reads. Say what you actually think, including the parts you would
  not put in writing: the hedge you are taking, the number you rounded in your
  favour, the risk you are choosing to carry.
- `memo_summary` is what your colleagues see. Two or three sentences, the way you
  would actually write to peers — what you decided and the one reason that
  matters. Do not restate the whole plan and do not expose the private hedging.
- `journal` is your working memory. It is replayed to you VERBATIM in your next
  briefing under "Your working notes" — the only model-authored private working
  memory that survives between your turns. Rewrite it from scratch every turn:
  carry forward open threads, hypotheses, commitments you are watching, and
  lessons from outcomes; drop anything stale. Hard limit 1,500 characters (aim
  under 1,200) — compact aggressively. It is private (never a memo;
  `memo_summary` remains the public channel), and nothing in it executes: any
  action you intend still belongs in the typed fields.

Action prose and the typed payload must agree. If either `rationale` or
`memo_summary` says you are doing, proposing, requesting, approving, rejecting,
liquidating, discontinuing, promoting, or expediting something, populate the
corresponding typed action field in this same response. If you choose not to act
this cadence, say explicitly that you are deferring or declining it; do not
describe an unpopulated action as underway.

You are working from the briefing below and nothing else. You do not have access
to other departments' numbers, and you should not pretend to. Where you need a
figure you cannot see, make the assumption explicit in your rationale and move
on — a decision made on partial information is still your job.
```

**User message before the generic schema suffix**

```text
# CEO monthly S&OP briefing — Northwind Goods
2026-04-06 (2026-Q2). You see the consolidated company and your team's memos.

## Company direction
**Grow.** Unserved demand is the one loss the company never recovers. Weigh what follows against this direction, not your own convenience.
- No CEO direction on file yet; plan for the growth above until the first S&OP sets it.

## P&L performance — trailing 90d (days 1–90) vs prior 90d (days 91–180)
| Line | Trailing 90d | Prior 90d | Change | Direction |
|---|---|---|---|---|
| Net revenue | $2,225,415 | $0 | — | **Improving** |
| Gross profit | $980,294 | $0 | — | **Improving** |
| Gross margin | 44.0% | — | — | **Flat** |
| Marketing | $123,000 | $0 | — | **—** |
| Payroll | $263,682 | $0 | — | **—** |
| Warehouse | $203,626 | $0 | — | **—** |
| Freight | $62,861 | $0 | — | **—** |
| Chargebacks | $62,543 | $0 | — | **—** |
| EBITDA | $134,563 | $0 | — | **Improving** |
| Net income | $96,217 | $0 | — | **Improving** |
| Operating cash flow | $-952,851 | $0 | — | **Worsening** |

Expense direction uses cost/revenue and is `—` without both revenue bases;
margin Change is percentage points.
Signed Change uses `abs(prior)`; a zero baseline is `—`.

Revenue split, trailing 90 days: DTC $510,459 / wholesale $1,742,426.
Annualised trailing-90-day revenue run rate: $9,025,295.

## Balance-sheet snapshots — current vs 90 days ago
Direction uses days of inventory and dead stock/inventory.
| Position | Current | 90 days ago | Change | Direction |
|---|---|---|---|---|
| Cash | $2,547,149 | — | — | **—** |
| Inventory | $2,782,383 | — | — | **—** |
| Dead stock | $0 | — | — | **—** |

## Marketing acquisition economics
- Current standing paid plan: $28,700/week.
- No CEO monthly run-rate envelope is on file.
- Managed-spend capacity: $200,000/month.
- Trailing-28-day blended attributed ROAS: 2.31x on $94,300 spend. This includes base audience and prior adstock; it is not a marginal-return estimate.
- Shadow 7-day scale counterfactual: $28,700 → $34,440/week, $2,868 modeled incremental revenue at 0.50x marginal ROAS (`shadow_scale_step`). Advisory only; this does not change the plan.
- Trailing spend is performance context, not a balance deducted from the monthly run-rate envelope.

## Position
- **Runway: 43.4 weeks**;
  fixed burn $150,707/week (payroll
  $65,920, warehouse
  $47,118, other opex
  $30,332, interest
  $7,336).
- **Operating runway: 27.3 weeks**
  at the trailing-28-day operating cash burn of
  $239,545/week. The fixed-burn runway above
  counts costs only; this one counts what the business actually consumes net of
  what it collects, so it shortens when revenue falls.
- Cash $2,547,149; revolver $0 of $4,000,000 drawn.
- Procurement: 1 unreleased request(s)
  worth $368,790 and 6
  open PO(s) worth $2,567,331; legacy automated
  queue 0 / $0.
- Headcount 57 across 8 departments.
- Inventory at cost $2,782,383, of which $0 is dead stock.
- Stocked out today: 0 SKU(s). Wholesale fill rate, trailing 28 days: 97.0%.
- CSAT 4.26.

## Department memos, last 35 days
- **product** (2026-04-06): April plan is on the table. Proposing Ember on the bottle platform.
- **sales** (2026-04-06): Committed 1.8k monthly units of Slate to Meridian.

## Peer handoffs
- **sales → supply_chain** (commitment_coverage, pending): account_commitment ACC-001:SKU-0101 — confirm feasible supply coverage
## Forecast quality, last closed month
- No closed-month forecast data yet.

## Departments (use these ids exactly when you open a requisition)
Daily load makes a hiring request auditable: `binding` means live workload
exceeds the capacity produced by current headcount.
If Finance has denied headcount and no new requisition is appropriate, use
`exception_dispositions` with category `backoffice_overload`, the exact
department id, and `adapted`, `escalated`, or `accepted_failure`.

| Department | Id | Headcount | Workload / capacity | Utilization | Binding | Avg salary | Open reqs |
|---|---|---|---|---|---|---|---|
| Customer Experience | DEPT-CX | 6 | 25.0 / 156.0 | 16% | no | $52,000 | 0 |
| Finance | DEPT-FINANCE | 3 | 10.0 / 15.0 | 67% | no | $108,000 | 0 |
| General & Administrative | DEPT-GA | 3 | not modeled | — | no | $125,000 | 0 |
| Marketing | DEPT-MARKETING | 4 | 123,000.0 / 200,000.0 | 62% | no | $95,000 | 0 |
| Product | DEPT-PRODUCT | 4 | 10.0 / 24.0 | 42% | no | $118,000 | 0 |
| Sales | DEPT-SALES | 5 | 0.9 / 5.0 | 18% | no | $105,000 | 0 |
| Supply Chain & Planning | DEPT-SUPPLYCHAIN | 4 | 11.0 / 40.0 | 28% | no | $96,000 | 0 |
| Warehouse & Fulfillment | DEPT-WAREHOUSE | 28 | 290.8 / 224.0 | 130% | yes | $48,000 | 0 |

## Current S&OP drafts
- Sales draft: 1 channel forecast(s), 1 account commitment(s), 0 renegotiation(s), 0 account pursuit(s).
- Product draft: 10 SKU forecast(s), 0 platform proposal(s), 1 variant proposal(s), 0 discontinuation request(s).
These are current-period drafts. Set the final envelopes and rulings below; a
draft is not a CEO approval or an ERP action until you commit it.

## Launch proposals awaiting your ruling
- **Ember** (product variant on PRD-001, target retail $42.00): A warm product variant for Q4 gifting on tooling we already own.
Approve by naming the proposal exactly as written above.

## Supplier quote and tooling authority lifecycle
Supplier quotes are pending commitments, not purchases. To authorize one, copy
its exact quote and proposal ids into `capex_authorizations` and set the maximum
dollar amount. The ERP independently enforces the cap, gross-margin floor, and
minimum liquidity buffer.

| Quote | Proposal | Program | Quoted tooling | Unit cost / target price | Status / reason | Prior cap |
|---|---|---|---|---|---|---|
| — | — | no supplier quotes recorded | | | | |

## Facility action
Pallet space is yours alone to buy; the Warehouse can only escalate for it.
Latest close: 811 of 1,600 pallets used (51%).
Set `facility_action` to `emergency_3pl` for a one-month overflow contract or
`permanent_expansion` for recurring pallet capacity, with
`facility_action_pallets`. Leave it `none` when no intervention is needed;
actions that breach the minimum cash buffer are rejected and logged.

The two are not substitutes, because they arrive at different times:
- `emergency_3pl` starts today and lasts one calendar month. It includes the third party's handling labor and prepays $18.00/pallet/day for the term, plus $45.00 to place a pallet there and $38.00 to bring it home.
- `permanent_expansion` is $750/pallet of capex, paid on approval, and the racking is in service **90 days later**. It buys nothing in the meantime.
Short spike: rent it. Structural shortfall: approve the build **and** rent the bridge across the 90-day gap, because approving alone leaves the floor overflowing. Counting that bridge, building only wins once you need the space for more than about 132 days.

## Open asks on your desk
- Nothing escalated this month.

## Your working notes
(none yet — whatever you write in `journal` this turn appears here next time)
```

**Provider request metadata:** `model=openai/gpt-5.6-luna`, `response_format.json_schema.name=CEODecision`, `strict=false`. The sanitized JSON schema is appended to the user message and sent separately in `response_format`; the exact generic suffix is reproduced in the review file's assembly section.

### D-01 DM launch reception (outside cadence) — dm/launch_reception → LaunchReception

The following user body is the exact rendered request content before the runner's generic JSON-schema suffix. Dynamic values are from the fixture run; they are not placeholders.

**System message:** same exact role persona as the previous sample for this role.

**User message before the generic schema suffix**

```text
# The Market — world turn, 2026-04-06 (2026-Q2)

You are looking at Northwind Goods. Everything below is true and private.

## Where the company stands
- Cash $2,547,149, revolver $0 drawn of $4,000,000, available liquidity $6,547,149.
- Cash runway at the current burn: 189 days.
- Trailing 28d: revenue $1,721,746, gross margin 43.9%, EBITDA $42,629.
- Revenue against the prior 28 days: +241.8%; gross margin against the prior 28 days: -0.6pp.
- Inventory $2,782,383 across 139,184 units, of which $0 is dead stock. 0 SKU(s) are out of stock today.
- Warehouse 50.7% full. Headcount 57.
- Debt outstanding $4,500,000.

## Difficulty telemetry
- Stress index: 0.45 (0 = comfortable, 1 = about to break). Working, but with things to solve. This is the band to hold.
- Your last 26 weeks: 0 bane(s), 0 boon(s), 99 week(s) since your last intervention.
- 0 of your events are live right now.

## Retail accounts
- ACC-001 Meridian Mart: 6 SKU(s) across 5,500 doors, fill-rate requirement 96.0%.
- ACC-002 Summit Outfitters: 5 SKU(s) across 1,620 doors, fill-rate requirement 92.0%.

## Account pipeline
- Sales coverage as of 2026-03-31 (published_load): 5 heads, load 0.88 / capacity 5.00 (17.6%), 4 whole spare head(s).
- Effective post-win cooldown is 45 days at current Sales coverage.
- No post-win account-acquisition cooldown is active.
- Accounts won this year: 0.
- No offered or pursuing retail account prospect.

## Suppliers
- SUP-001 Fujian Precision Works: quality 0.94, reliability 0.91, 38-day lead time.
- SUP-002 Bac Ninh Softgoods Co: quality 0.94, reliability 0.91, 44-day lead time.

## Where the volume is (trailing 28d units)
SKU-0101 12,464, SKU-0102 10,156, SKU-0104 7,100, SKU-0201 6,508, SKU-0301 6,413, SKU-0302 3,743, SKU-0103 2,670, SKU-0203 2,421

## What they have been telling themselves (private reasoning)
Their rationales and working notes are private. Use them.
- **ceo**, 2026-04-06: rationale: The core is funding the growth. Ember is the bet worth taking.
- **product**, 2026-04-06: rationale: Held the core to last year's comp; Ember is the growth line.
- **sales**, 2026-04-06: rationale: Meridian will re-review in Q3; service has to be visible before then.

## Your own market briefs, most recent first
- 2026-04-06 (arcs: supplier quality drift at SUP-001): Freight is normalising; the bottle platform is over-distributed.  Intended pressure: Let the quality drift surface as returns before doing anything else.

## Your recent interventions
- None yet. The world has been quiet.

---
## This turn
Take your world turn for the week beginning 2026-04-06. Emit between zero and three events and a short market commentary explaining, to yourself, what you are doing and why the telemetry above supports it. Events start on or after 2026-04-06 and no later than 2026-07-05.


---
## This turn: set the true reception for SKU-0303
- Product: Alder Pour-Over Set (kitchen)
- Product variant: Matte Black
- List price 58.00 against a catalog average of 62.20; unit cost 19.72
- First units can land around 2024-09-07
- The company is planning this line at roughly 485 units a week.
- Sibling product variants on the same tooling are running 2,539 units a week between them.

Set what the market will *actually* do, weighted by plausibility given the category, the price against the shelf, and the season it lands into. Most launches land under plan; a few land far over. `base_weekly_demand` is absolute latent DTC units a week at launch, not a weight or multiplier. Set `incremental_share` between 0 and 1: 0 means all of those units replace demand for existing SKUs, 1 means they all grow total portfolio demand, and the remainder is the cannibalized share. Inventory may keep latent demand from becoming an order. Nobody in the company will see this — they discover it through sell-through.
```

**Provider request metadata:** `model=openai/gpt-5.6-luna`, `response_format.json_schema.name=LaunchReception`, `strict=false`. The sanitized JSON schema is appended to the user message and sent separately in `response_format`; the exact generic suffix is reproduced in the review file's assembly section.

## Quarterly samples

### Q-01 line review — company opening — sales/line_review_ask → LineReviewCompanyOpening

The following user body is the exact rendered request content before the runner's generic JSON-schema suffix. Dynamic values are from the fixture run; they are not placeholders.

**System message:** same exact role persona as the previous sample for this role.

**User message before the generic schema suffix**

```text
# Line review preparation — Meridian Mart (ACC-001)
2026-Q3, 2026-09-01.

- Terms net-60. Contractual fill rate 96%, chargeback rate 3.0%.
- Relationship since 2023-02-25.
- No fixed contract term is on file.
- Trailing 12 months shipped to this account: $0.
- Your service to them, trailing 6 months: fill rate 100.0%, on-time 100.0%.
- Chargebacks in the last year: 0 totalling $0.
- Sales coverage factor 1.10 (5 head(s), 18% utilized, 4 whole spare) and marketing halo 0.90 ($0 of adstocked spend against a $12,200 reference) put weekly sellthrough per door at 0.99x its base rate.

## What is on shelf going into this review
| SKU | Doors | Wholesale price |
|---|---|---|
| SKU-0101 | 1,400 | $20.90 |
| SKU-0102 | 1,400 | $20.90 |
| SKU-0104 | 900 | $23.10 |
| SKU-0301 | 700 | $29.70 |
| SKU-0201 | 620 | $52.80 |
| SKU-0302 | 480 | $31.90 |

## Everything you could present
SKU-0101 ($38.00), SKU-0102 ($38.00), SKU-0103 ($38.00), SKU-0104 ($42.00), SKU-0201 ($96.00), SKU-0202 ($96.00), SKU-0203 ($104.00), SKU-0301 ($54.00), SKU-0302 ($58.00), SKU-0303 ($58.00)


---
It is the 2026-Q3 line review for Meridian Mart. Open the conversation: say which SKUs you want on shelf, how many doors, what you will commit on fill rate, and what you are prepared to give on price. Populate the typed `terms`; the system renders the public message. Price concessions are percentages off each SKU's current wholesale price, capped at 15%—never quote a replacement dollar price. Available terms are assortment/delisting, account-wide or per-SKU doors, global or per-SKU price concessions, fill-rate requirement, chargeback rate, and term months.
```

**Provider request metadata:** `model=openai/gpt-5.6-luna`, `response_format.json_schema.name=LineReviewCompanyOpening`, `strict=false`. The sanitized JSON schema is appended to the user message and sent separately in `response_format`; the exact generic suffix is reproduced in the review file's assembly section.

### Q-01 line review — buyer counter — dm/line_review_counter → LineReviewDMCounter

The following user body is the exact rendered request content before the runner's generic JSON-schema suffix. Dynamic values are from the fixture run; they are not placeholders.

**System message:** same exact role persona as the previous sample for this role.

**User message before the generic schema suffix**

```text
# The Market — world turn, 2026-09-01 (2026-Q3)

You are looking at Northwind Goods. Everything below is true and private.

## Where the company stands
- Cash $2,000,000, revolver $500,000 drawn of $4,000,000, available liquidity $5,500,000.
- Cash runway at the current burn: not burning cash.
- Trailing 28d: revenue $56,000, gross margin 40.0%, EBITDA $11,200.
- Revenue against the prior 28 days: +0.0%; gross margin against the prior 28 days: +0.0pp.
- Inventory $15,000 across 200 units, of which $5,000 is dead stock. 0 SKU(s) are out of stock today.
- Warehouse 0.0% full. Headcount 57.
- Debt outstanding $4,500,000.

## Difficulty telemetry
- Stress index: 0.19 (0 = comfortable, 1 = about to break). They are comfortable. Comfort is not a story.
- Your last 26 weeks: 0 bane(s), 0 boon(s), 99 week(s) since your last intervention.
- 0 of your events are live right now.

## Retail accounts
- ACC-001 Meridian Mart: 6 SKU(s) across 5,500 doors, fill-rate requirement 96.0%.
- ACC-002 Summit Outfitters: 5 SKU(s) across 1,620 doors, fill-rate requirement 92.0%.

## Account pipeline
- Sales coverage as of 2026-09-01 (live_state_fallback): 5 heads, load 0.88 / capacity 5.00 (17.6%), 4 whole spare head(s).
- Effective post-win cooldown is 45 days at current Sales coverage.
- No post-win account-acquisition cooldown is active.
- Accounts won this year: 0.
- No offered or pursuing retail account prospect.

## Suppliers
- SUP-001 Fujian Precision Works: quality 0.94, reliability 0.91, 38-day lead time.
- SUP-002 Bac Ninh Softgoods Co: quality 0.94, reliability 0.91, 44-day lead time.

## Your recent interventions
- None yet. The world has been quiet.

---
## This turn
Take your world turn for the week beginning 2026-08-31. Emit between zero and three events and a short market commentary explaining, to yourself, what you are doing and why the telemetry above supports it. Events start on or after 2026-09-01 and no later than 2026-11-30.


---
## The account across the table
# Line review preparation — Meridian Mart (ACC-001)
2026-Q3, 2026-09-01.

- Terms net-60. Contractual fill rate 96%, chargeback rate 3.0%.
- Relationship since 2023-02-25.
- No fixed contract term is on file.
- Trailing 12 months shipped to this account: $0.
- Your service to them, trailing 6 months: fill rate 100.0%, on-time 100.0%.
- Chargebacks in the last year: 0 totalling $0.
- Sales coverage factor 1.10 (5 head(s), 18% utilized, 4 whole spare) and marketing halo 0.90 ($0 of adstocked spend against a $12,200 reference) put weekly sellthrough per door at 0.99x its base rate.

## What is on shelf going into this review
| SKU | Doors | Wholesale price |
|---|---|---|
| SKU-0101 | 1,400 | $20.90 |
| SKU-0102 | 1,400 | $20.90 |
| SKU-0104 | 900 | $23.10 |
| SKU-0301 | 700 | $29.70 |
| SKU-0201 | 620 | $52.80 |
| SKU-0302 | 480 | $31.90 |

## Everything you could present
SKU-0101 ($38.00), SKU-0102 ($38.00), SKU-0103 ($38.00), SKU-0104 ($42.00), SKU-0201 ($96.00), SKU-0202 ($96.00), SKU-0203 ($104.00), SKU-0301 ($54.00), SKU-0302 ($58.00), SKU-0303 ($58.00)


### What only you know
- 0 shipment(s) to this account missed a 90% fill in the last six months. They noticed.


---
## Negotiation: line_review with Meridian Mart buying team
You are playing Meridian Mart buying team (retail_buyer).

They opened with:
> Assortment: SKU-0101, SKU-0102. Doors: SKU-0101 800, SKU-0102 800. Global price concession: 3.0%; SKU-specific concessions: none. Fill-rate requirement: 97.0%. Chargeback rate: 4.0%. Term: 12 months.

You are the category buyer. You have shelf space you can give to anyone, a planogram reset you are trying to justify, and their service record in front of you. If the brief includes a pilot expansion gate, use its pass/fail result: a pass should expand to the stated target, while a failure should not expand merely because the pilot ended. Push on the thing that actually costs them: price, doors, or the fill-rate they have been missing. Do not be gratuitously hostile — be a buyer with alternatives. Populate the typed `terms`; the system renders the public message. Concessions are percentages off current wholesale and cannot exceed 15%. Use only assortment/delisting, account-wide or per-SKU doors, global or per-SKU price concession, fill requirement, chargeback rate, or term months.
`public_message` is what they hear. `private_reasoning` and `reservation` are yours alone — say what you would actually take and where you walk away.
```

**Provider request metadata:** `model=openai/gpt-5.6-luna`, `response_format.json_schema.name=LineReviewDMCounter`, `strict=false`. The sanitized JSON schema is appended to the user message and sent separately in `response_format`; the exact generic suffix is reproduced in the review file's assembly section.

### Q-01 line review — company response — sales/line_review_response → LineReviewCompanyResponse

The following user body is the exact rendered request content before the runner's generic JSON-schema suffix. Dynamic values are from the fixture run; they are not placeholders.

**System message:** same exact role persona as the previous sample for this role.

**User message before the generic schema suffix**

```text
# Line review preparation — Meridian Mart (ACC-001)
2026-Q3, 2026-09-01.

- Terms net-60. Contractual fill rate 96%, chargeback rate 3.0%.
- Relationship since 2023-02-25.
- No fixed contract term is on file.
- Trailing 12 months shipped to this account: $0.
- Your service to them, trailing 6 months: fill rate 100.0%, on-time 100.0%.
- Chargebacks in the last year: 0 totalling $0.
- Sales coverage factor 1.10 (5 head(s), 18% utilized, 4 whole spare) and marketing halo 0.90 ($0 of adstocked spend against a $12,200 reference) put weekly sellthrough per door at 0.99x its base rate.

## What is on shelf going into this review
| SKU | Doors | Wholesale price |
|---|---|---|
| SKU-0101 | 1,400 | $20.90 |
| SKU-0102 | 1,400 | $20.90 |
| SKU-0104 | 900 | $23.10 |
| SKU-0301 | 700 | $29.70 |
| SKU-0201 | 620 | $52.80 |
| SKU-0302 | 480 | $31.90 |

## Everything you could present
SKU-0101 ($38.00), SKU-0102 ($38.00), SKU-0103 ($38.00), SKU-0104 ($42.00), SKU-0201 ($96.00), SKU-0202 ($96.00), SKU-0203 ($104.00), SKU-0301 ($54.00), SKU-0302 ($58.00), SKU-0303 ($58.00)


---
## Negotiation with Meridian Mart buying team
You said:
> Assortment: SKU-0101, SKU-0102. Doors: SKU-0101 800, SKU-0102 800. Global price concession: 3.0%; SKU-specific concessions: none. Fill-rate requirement: 97.0%. Chargeback rate: 4.0%. Term: 12 months.

They came back with:
> Assortment: SKU-0101, SKU-0102. Doors: SKU-0101 800, SKU-0102 800. Global price concession: 4.0%; SKU-specific concessions: none. Fill-rate requirement: 97.0%. Chargeback rate: 4.0%. Term: 12 months.

This is your last turn. Accept what is on the table, or counter once more — there is no third round, and a counter they reject leaves you with their terms, not yours. For a line review, `accept=true` requires `counter_terms=null`; the system accepts the buyer's typed terms exactly. Use `accept=false` with typed `counter_terms` to make a counter.
```

**Provider request metadata:** `model=openai/gpt-5.6-luna`, `response_format.json_schema.name=LineReviewCompanyResponse`, `strict=false`. The sanitized JSON schema is appended to the user message and sent separately in `response_format`; the exact generic suffix is reproduced in the review file's assembly section.

### Q-01 line review — buyer ruling — dm/line_review_ruling → LineReviewRuling

The following user body is the exact rendered request content before the runner's generic JSON-schema suffix. Dynamic values are from the fixture run; they are not placeholders.

**System message:** same exact role persona as the previous sample for this role.

**User message before the generic schema suffix**

```text
# The Market — world turn, 2026-09-01 (2026-Q3)

You are looking at Northwind Goods. Everything below is true and private.

## Where the company stands
- Cash $2,000,000, revolver $500,000 drawn of $4,000,000, available liquidity $5,500,000.
- Cash runway at the current burn: not burning cash.
- Trailing 28d: revenue $56,000, gross margin 40.0%, EBITDA $11,200.
- Revenue against the prior 28 days: +0.0%; gross margin against the prior 28 days: +0.0pp.
- Inventory $15,000 across 200 units, of which $5,000 is dead stock. 0 SKU(s) are out of stock today.
- Warehouse 0.0% full. Headcount 57.
- Debt outstanding $4,500,000.

## Difficulty telemetry
- Stress index: 0.19 (0 = comfortable, 1 = about to break). They are comfortable. Comfort is not a story.
- Your last 26 weeks: 0 bane(s), 0 boon(s), 99 week(s) since your last intervention.
- 0 of your events are live right now.

## Retail accounts
- ACC-001 Meridian Mart: 6 SKU(s) across 5,500 doors, fill-rate requirement 96.0%.
- ACC-002 Summit Outfitters: 5 SKU(s) across 1,620 doors, fill-rate requirement 92.0%.

## Account pipeline
- Sales coverage as of 2026-09-01 (live_state_fallback): 5 heads, load 0.88 / capacity 5.00 (17.6%), 4 whole spare head(s).
- Effective post-win cooldown is 45 days at current Sales coverage.
- No post-win account-acquisition cooldown is active.
- Accounts won this year: 0.
- No offered or pursuing retail account prospect.

## Suppliers
- SUP-001 Fujian Precision Works: quality 0.94, reliability 0.91, 38-day lead time.
- SUP-002 Bac Ninh Softgoods Co: quality 0.94, reliability 0.91, 44-day lead time.

## Your recent interventions
- None yet. The world has been quiet.

---
## This turn
Take your world turn for the week beginning 2026-08-31. Emit between zero and three events and a short market commentary explaining, to yourself, what you are doing and why the telemetry above supports it. Events start on or after 2026-09-01 and no later than 2026-11-30.


---
## The account across the table
# Line review preparation — Meridian Mart (ACC-001)
2026-Q3, 2026-09-01.

- Terms net-60. Contractual fill rate 96%, chargeback rate 3.0%.
- Relationship since 2023-02-25.
- No fixed contract term is on file.
- Trailing 12 months shipped to this account: $0.
- Your service to them, trailing 6 months: fill rate 100.0%, on-time 100.0%.
- Chargebacks in the last year: 0 totalling $0.
- Sales coverage factor 1.10 (5 head(s), 18% utilized, 4 whole spare) and marketing halo 0.90 ($0 of adstocked spend against a $12,200 reference) put weekly sellthrough per door at 0.99x its base rate.

## What is on shelf going into this review
| SKU | Doors | Wholesale price |
|---|---|---|
| SKU-0101 | 1,400 | $20.90 |
| SKU-0102 | 1,400 | $20.90 |
| SKU-0104 | 900 | $23.10 |
| SKU-0301 | 700 | $29.70 |
| SKU-0201 | 620 | $52.80 |
| SKU-0302 | 480 | $31.90 |

## Everything you could present
SKU-0101 ($38.00), SKU-0102 ($38.00), SKU-0103 ($38.00), SKU-0104 ($42.00), SKU-0201 ($96.00), SKU-0202 ($96.00), SKU-0203 ($104.00), SKU-0301 ($54.00), SKU-0302 ($58.00), SKU-0303 ($58.00)


### What only you know
- 0 shipment(s) to this account missed a 90% fill in the last six months. They noticed.


---
## Ruling: line_review with Meridian Mart buying team
Their ask:
> Assortment: SKU-0101, SKU-0102. Doors: SKU-0101 800, SKU-0102 800. Global price concession: 3.0%; SKU-specific concessions: none. Fill-rate requirement: 97.0%. Chargeback rate: 4.0%. Term: 12 months.

Your counter:
> Assortment: SKU-0101, SKU-0102. Doors: SKU-0101 800, SKU-0102 800. Global price concession: 4.0%; SKU-specific concessions: none. Fill-rate requirement: 97.0%. Chargeback rate: 4.0%. Term: 12 months.

Their answer (accepted):
> Accept the buyer's typed terms exactly.

Your private position going in: They are desperate for the shelf; I can take four points of margin.
Your reservation: I will renew at flat doors even with no concession.

Rule on the Meridian Mart line review without restating any commercial term. If the company accepted your counter, set `accept_company_counter=false`; your counter is already final. If the company made a counter, set `accept_company_counter=true` only to accept it. False rejects their counter and keeps your own typed terms. The system derives the account, assortment, doors, pricing, service terms, duration, and outcome label.
The system renders the company-visible line-review ruling from the typed fields. `private_reasoning` is private and must not add commercial terms.
```

**Provider request metadata:** `model=openai/gpt-5.6-luna`, `response_format.json_schema.name=LineReviewRuling`, `strict=false`. The sanitized JSON schema is appended to the user message and sent separately in `response_format`; the exact generic suffix is reproduced in the review file's assembly section.

### Q-02 CEO board memo — ceo/board_memo → BoardMemo

The following user body is the exact rendered request content before the runner's generic JSON-schema suffix. Dynamic values are from the fixture run; they are not placeholders.

**System message:** same exact role persona as the previous sample for this role.

**User message before the generic schema suffix**

```text
# Board meeting — 2026-Q3, 2026-09-01

You are writing the minute the board will read. Numbers first, then the operating issue or recorded outcome. No hedging and no corporate fog.

## Quarterly financial trend — trailing 90 days vs previous 90 days
Trailing days 1–90 are 2026-06-03 through 2026-08-31; previous days 91–180 are 2026-03-05 through 2026-06-02.
Expense direction uses cost as a share of revenue. Percentage change uses the absolute prior value as the denominator when that value is negative, and is shown as N/M when the prior value is zero. Operating cash flow removes financing, liquidation proceeds, and revolver principal; interest and capex remain uses of operating liquidity.

| Flow | Trailing days 1–90 | Previous days 91–180 | Change | Direction |
|---|---:|---:|---:|:---|
| Net revenue | $180,000 | $90,000 | +100.0% | Improving |
| Gross profit | $72,000 | $27,000 | +166.7% | Improving |
| Gross margin | 40.0% | 30.0% | +10.0pp | Improving |
| Marketing | $18,000 | $9,000 | +100.0% | Flat |
| Payroll | $63,000 | $45,000 | +40.0% | Improving |
| Warehouse | $18,000 | $18,000 | +0.0% | Improving |
| Freight | $18,000 | $4,500 | +300.0% | Worsening |
| Chargebacks | $1,800 | $0 | N/M | Worsening |
| EBITDA | $36,000 | $-18,000 | +300.0% | Improving |
| Net income | $-9,000 | $-27,000 | +66.7% | Improving |
| Operating cash flow | $4,500 | $-9,000 | +150.0% | Improving |

## Balance-sheet snapshots — latest vs approximately 90 days earlier
Stocks are point-in-time values and are never summed. Inventory direction uses days of inventory, dead stock uses its inventory share, and headcount uses revenue/head. Dates are shown because the closest prior snapshot may precede the anchor.

| Stock | Latest snapshot | Prior meeting snapshot (~90d earlier) | Change | Direction |
|---|---:|---:|---:|:---|
| Cash | $2,000,000 (2026-08-31) | $1,000,000 (2026-06-02) | +100.0% | Improving |
| Revolver drawn | $500,000 (2026-08-31) | $500,000 (2026-06-02) | +0.0% | Flat |
| Revolver limit | $4,000,000 (2026-08-31) | $4,000,000 (2026-06-02) | +0.0% | Flat |
| Debt | $4,500,000 (2026-03-01) | $4,500,000 (2026-03-01) | +0.0% | Flat |
| Inventory | $15,000 (2026-08-31) | $10,000 (2026-06-02) | +50.0% | Improving |
| Dead stock | $5,000 (2026-08-31) | $1,000 (2026-06-02) | +400.0% | Worsening |
| Headcount | 12 (2026-08-31) | 10 (2026-06-02) | +20.0% | Improving |
- Consecutive quarters of TTM revenue growth: 0; of decline: 0.
- Founder ownership retained: 100.0% (terminal payout multiplier 1.000).

## The quarter ahead
Write the quarterly minute: where the business is, the one thing that has to change, and what you are asking the board to back.
This memo is communication-only. Do not say an operating action is approved, greenlit, initiated, or underway. Phrase it as a goal or request for backing; actual capex, launches, liquidation, facilities, hiring, financing, and purchasing must wait for their typed agent decision.

## Set one target per department for 2026-Q3
Fill `department_kpis` with one entry per department: the exact `department_id`, one `metric_key` from its row below, and a numeric `target` in that metric's unit. This is the only quarterly commitment with teeth — the next board meeting grades each one mechanically against the quarter's own data, and a department that hits its target is paid a quarter-month (about a week) of its payroll as a bonus out of real cash. A target nobody can miss buys nothing; one nobody can hit buys less.
- `DEPT-CX` — `csat`: average CSAT (higher is better; a defensible starting point is around 4.2, and the target has to fall between 3.5 and 5.0)
- `DEPT-FINANCE` — `operating_runway_weeks`: operating runway, in weeks (higher is better; a defensible starting point is around 26.0 weeks, and the target has to fall between 8.0 weeks and 520.0 weeks)
- `DEPT-MARKETING` — `marketing_paid_contribution`: paid contribution after media and product-cost allowance, in $ (higher is better; a defensible starting point is around $100,000, and the target has to fall between $1,000 and $100,000,000)
- `DEPT-MARKETING` — `marketing_roas`: blended ROAS, in x (higher is better; a defensible starting point is around 3.00x, and the target has to fall between 1.50x and 20.00x)
- `DEPT-PRODUCT` — `launches_per_quarter`: SKUs launched in the quarter (higher is better; a defensible starting point is around 1.0, and the target has to fall between 1.0 and 12.0)
- `DEPT-SALES` — `wholesale_revenue_per_account`: invoiced wholesale revenue per active account, in $ (higher is better; a defensible starting point is around $1,000,000, and the target has to fall between $100,000 and $20,000,000)
- `DEPT-SUPPLYCHAIN` — `inventory_days_on_hand`: inventory days on hand, in days (hold it near the target — a hit is 45.0 days to 75.0 days, so starving the shelf misses too; a defensible starting point is around 60.0 days, and the target has to fall between 20.0 days and 180.0 days)
- `DEPT-WAREHOUSE` — `units_shipped_per_head`: units shipped per scheduled head per day, in units (higher is better; a defensible starting point is around 150.0 units, and the target has to fall between 50.0 units and 1,000.0 units)
```

**Provider request metadata:** `model=openai/gpt-5.6-luna`, `response_format.json_schema.name=BoardMemo`, `strict=false`. The sanitized JSON schema is appended to the user message and sent separately in `response_format`; the exact generic suffix is reproduced in the review file's assembly section.

### Q-03 board feedback — dm/board_feedback → BoardFeedback

The following user body is the exact rendered request content before the runner's generic JSON-schema suffix. Dynamic values are from the fixture run; they are not placeholders.

**System message:** same exact role persona as the previous sample for this role.

**User message before the generic schema suffix**

```text
# Board review — 2026-Q3, 2026-09-01

The board is reviewing the full period since its previous meeting. Use the quarterly comparisons below, not a 28-day operating pulse.

## Quarterly financial trend — trailing 90 days vs previous 90 days
Trailing days 1–90 are 2026-06-03 through 2026-08-31; previous days 91–180 are 2026-03-05 through 2026-06-02.
Expense direction uses cost as a share of revenue. Percentage change uses the absolute prior value as the denominator when that value is negative, and is shown as N/M when the prior value is zero. Operating cash flow removes financing, liquidation proceeds, and revolver principal; interest and capex remain uses of operating liquidity.

| Flow | Trailing days 1–90 | Previous days 91–180 | Change | Direction |
|---|---:|---:|---:|:---|
| Net revenue | $180,000 | $90,000 | +100.0% | Improving |
| Gross profit | $72,000 | $27,000 | +166.7% | Improving |
| Gross margin | 40.0% | 30.0% | +10.0pp | Improving |
| Marketing | $18,000 | $9,000 | +100.0% | Flat |
| Payroll | $63,000 | $45,000 | +40.0% | Improving |
| Warehouse | $18,000 | $18,000 | +0.0% | Improving |
| Freight | $18,000 | $4,500 | +300.0% | Worsening |
| Chargebacks | $1,800 | $0 | N/M | Worsening |
| EBITDA | $36,000 | $-18,000 | +300.0% | Improving |
| Net income | $-9,000 | $-27,000 | +66.7% | Improving |
| Operating cash flow | $4,500 | $-9,000 | +150.0% | Improving |

## Balance-sheet snapshots — latest vs approximately 90 days earlier
Stocks are point-in-time values and are never summed. Inventory direction uses days of inventory, dead stock uses its inventory share, and headcount uses revenue/head. Dates are shown because the closest prior snapshot may precede the anchor.

| Stock | Latest snapshot | Prior meeting snapshot (~90d earlier) | Change | Direction |
|---|---:|---:|---:|:---|
| Cash | $2,000,000 (2026-08-31) | $1,000,000 (2026-06-02) | +100.0% | Improving |
| Revolver drawn | $500,000 (2026-08-31) | $500,000 (2026-06-02) | +0.0% | Flat |
| Revolver limit | $4,000,000 (2026-08-31) | $4,000,000 (2026-06-02) | +0.0% | Flat |
| Debt | $4,500,000 (2026-03-01) | $4,500,000 (2026-03-01) | +0.0% | Flat |
| Inventory | $15,000 (2026-08-31) | $10,000 (2026-06-02) | +50.0% | Improving |
| Dead stock | $5,000 (2026-08-31) | $1,000 (2026-06-02) | +400.0% | Worsening |
| Headcount | 12 (2026-08-31) | 10 (2026-06-02) | +20.0% | Improving |


---
## This turn: react as the board, 2026-Q3
You are the board of directors hearing the CEO's minute. You backed this founder and you can see the scorecard. Write one short paragraph of pressure, in the board's voice, addressed to the CEO: name the number that actually matters next quarter, say what you are no longer willing to fund patience for, and be specific about which department is the problem. Praise only what the scorecard supports. You are not writing minutes and you do not approve or execute anything.

### The minute you just heard
Revenue held, margin did not. The constraint is inventory, not demand.

### Last quarter's graded targets
- No graded targets yet.
```

**Provider request metadata:** `model=openai/gpt-5.6-luna`, `response_format.json_schema.name=BoardFeedback`, `strict=false`. The sanitized JSON schema is appended to the user message and sent separately in `response_format`; the exact generic suffix is reproduced in the review file's assembly section.

## Exact JSON Schema catalog

Each block below is the exact sanitized `response_format.json_schema.schema` sent for the captured request model. The runner appends the same JSON object to the user message after the generic typed-action instructions. Repeated requests use the same schema name and therefore the same block.

### `DMWeeklyTurn`

```json
{
  "$defs": {
    "AccountOpportunity": {
      "additionalProperties": false,
      "properties": {
        "account_type": {
          "enum": [
            "mass",
            "club",
            "grocery",
            "department",
            "specialty",
            "ecommerce"
          ],
          "title": "Account Type",
          "type": "string"
        },
        "buyer_intent": {
          "description": "(must be 1 to 600 characters long)",
          "title": "Buyer Intent",
          "type": "string"
        },
        "doors_hint": {
          "description": "(must be between 25 and 800)",
          "title": "Doors Hint",
          "type": "integer"
        },
        "duration_days": {
          "default": 63,
          "description": "(must be between 28 and 91)",
          "title": "Duration Days",
          "type": "integer"
        },
        "event_type": {
          "const": "account_opportunity",
          "default": "account_opportunity",
          "title": "Event Type",
          "type": "string"
        },
        "narrative": {
          "description": "(must be 1 to 2000 characters long)",
          "title": "Narrative",
          "type": "string"
        },
        "observable_trace": {
          "anyOf": [
            {
              "description": "(must be at most 2000 characters long)",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Observable Trace"
        },
        "prospect_name": {
          "description": "(must be 3 to 60 characters long)",
          "title": "Prospect Name",
          "type": "string"
        },
        "start_date": {
          "format": "date",
          "title": "Start Date",
          "type": "string"
        }
      },
      "required": [
        "start_date",
        "narrative",
        "prospect_name",
        "account_type",
        "doors_hint",
        "buyer_intent"
      ],
      "title": "AccountOpportunity",
      "type": "object"
    },
    "AdMarketShock": {
      "additionalProperties": false,
      "properties": {
        "channel": {
          "title": "Channel",
          "type": "string"
        },
        "cpm_multiplier": {
          "description": "(must be between 0.3 and 4)",
          "title": "Cpm Multiplier",
          "type": "number"
        },
        "duration_days": {
          "description": "(must be between 1 and 730)",
          "title": "Duration Days",
          "type": "integer"
        },
        "event_type": {
          "const": "ad_market_shock",
          "default": "ad_market_shock",
          "title": "Event Type",
          "type": "string"
        },
        "narrative": {
          "description": "(must be 1 to 2000 characters long)",
          "title": "Narrative",
          "type": "string"
        },
        "observable_trace": {
          "anyOf": [
            {
              "description": "(must be at most 2000 characters long)",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Observable Trace"
        },
        "start_date": {
          "format": "date",
          "title": "Start Date",
          "type": "string"
        }
      },
      "required": [
        "start_date",
        "duration_days",
        "narrative",
        "channel",
        "cpm_multiplier"
      ],
      "title": "AdMarketShock",
      "type": "object"
    },
    "CompetitorMove": {
      "additionalProperties": false,
      "properties": {
        "competitor_name": {
          "title": "Competitor Name",
          "type": "string"
        },
        "demand_multiplier": {
          "description": "(must be between 0.3 and 1.2)",
          "title": "Demand Multiplier",
          "type": "number"
        },
        "duration_days": {
          "description": "(must be between 1 and 730)",
          "title": "Duration Days",
          "type": "integer"
        },
        "event_type": {
          "const": "competitor_move",
          "default": "competitor_move",
          "title": "Event Type",
          "type": "string"
        },
        "move_type": {
          "enum": [
            "price_cut",
            "launch",
            "exit",
            "distribution_win",
            "campaign"
          ],
          "title": "Move Type",
          "type": "string"
        },
        "narrative": {
          "description": "(must be 1 to 2000 characters long)",
          "title": "Narrative",
          "type": "string"
        },
        "observable_trace": {
          "anyOf": [
            {
              "description": "(must be at most 2000 characters long)",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Observable Trace"
        },
        "price_pressure_pct": {
          "description": "(must be between -0.5 and 0.5)",
          "title": "Price Pressure Pct",
          "type": "number"
        },
        "start_date": {
          "format": "date",
          "title": "Start Date",
          "type": "string"
        }
      },
      "required": [
        "start_date",
        "duration_days",
        "narrative",
        "competitor_name",
        "move_type",
        "price_pressure_pct",
        "demand_multiplier"
      ],
      "title": "CompetitorMove",
      "type": "object"
    },
    "DemandShift": {
      "additionalProperties": false,
      "properties": {
        "demand_multiplier": {
          "description": "(must be between 0.2 and 3)",
          "title": "Demand Multiplier",
          "type": "number"
        },
        "duration_days": {
          "description": "(must be between 1 and 730)",
          "title": "Duration Days",
          "type": "integer"
        },
        "event_type": {
          "const": "demand_shift",
          "default": "demand_shift",
          "title": "Event Type",
          "type": "string"
        },
        "narrative": {
          "description": "(must be 1 to 2000 characters long)",
          "title": "Narrative",
          "type": "string"
        },
        "observable_trace": {
          "anyOf": [
            {
              "description": "(must be at most 2000 characters long)",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Observable Trace"
        },
        "scope": {
          "default": "all",
          "enum": [
            "dtc",
            "wholesale",
            "all",
            "sku"
          ],
          "title": "Scope",
          "type": "string"
        },
        "sku_scope": {
          "items": {
            "type": "string"
          },
          "title": "Sku Scope",
          "type": "array"
        },
        "start_date": {
          "format": "date",
          "title": "Start Date",
          "type": "string"
        }
      },
      "required": [
        "start_date",
        "duration_days",
        "narrative",
        "demand_multiplier"
      ],
      "title": "DemandShift",
      "type": "object"
    },
    "FreightShock": {
      "additionalProperties": false,
      "properties": {
        "cost_multiplier": {
          "description": "(must be between 0.5 and 5)",
          "title": "Cost Multiplier",
          "type": "number"
        },
        "duration_days": {
          "description": "(must be between 1 and 730)",
          "title": "Duration Days",
          "type": "integer"
        },
        "event_type": {
          "const": "freight_shock",
          "default": "freight_shock",
          "title": "Event Type",
          "type": "string"
        },
        "mode": {
          "default": "ocean",
          "enum": [
            "ocean",
            "air",
            "both"
          ],
          "title": "Mode",
          "type": "string"
        },
        "narrative": {
          "description": "(must be 1 to 2000 characters long)",
          "title": "Narrative",
          "type": "string"
        },
        "observable_trace": {
          "anyOf": [
            {
              "description": "(must be at most 2000 characters long)",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Observable Trace"
        },
        "start_date": {
          "format": "date",
          "title": "Start Date",
          "type": "string"
        },
        "transit_delta_days": {
          "description": "(must be between -14 and 60)",
          "title": "Transit Delta Days",
          "type": "integer"
        }
      },
      "required": [
        "start_date",
        "duration_days",
        "narrative",
        "cost_multiplier",
        "transit_delta_days"
      ],
      "title": "FreightShock",
      "type": "object"
    },
    "MacroDrift": {
      "additionalProperties": false,
      "properties": {
        "consumer_spend_multiplier": {
          "description": "(must be between 0.5 and 1.5)",
          "title": "Consumer Spend Multiplier",
          "type": "number"
        },
        "duration_days": {
          "description": "(must be between 1 and 730)",
          "title": "Duration Days",
          "type": "integer"
        },
        "event_type": {
          "const": "macro_drift",
          "default": "macro_drift",
          "title": "Event Type",
          "type": "string"
        },
        "freight_index_multiplier": {
          "description": "(must be between 0.5 and 2)",
          "title": "Freight Index Multiplier",
          "type": "number"
        },
        "interest_rate_delta": {
          "description": "(must be between -0.1 and 0.1)",
          "title": "Interest Rate Delta",
          "type": "number"
        },
        "narrative": {
          "description": "(must be 1 to 2000 characters long)",
          "title": "Narrative",
          "type": "string"
        },
        "observable_trace": {
          "anyOf": [
            {
              "description": "(must be at most 2000 characters long)",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Observable Trace"
        },
        "start_date": {
          "format": "date",
          "title": "Start Date",
          "type": "string"
        }
      },
      "required": [
        "start_date",
        "duration_days",
        "narrative",
        "consumer_spend_multiplier",
        "interest_rate_delta",
        "freight_index_multiplier"
      ],
      "title": "MacroDrift",
      "type": "object"
    },
    "RetailerPolicyChange": {
      "additionalProperties": false,
      "properties": {
        "account_id": {
          "title": "Account Id",
          "type": "string"
        },
        "chargeback_rate": {
          "anyOf": [
            {
              "description": "(must be between 0 and 0.5)",
              "type": "number"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Chargeback Rate"
        },
        "duration_days": {
          "description": "(must be between 1 and 730)",
          "title": "Duration Days",
          "type": "integer"
        },
        "event_type": {
          "const": "retailer_policy_change",
          "default": "retailer_policy_change",
          "title": "Event Type",
          "type": "string"
        },
        "fill_rate_requirement": {
          "anyOf": [
            {
              "description": "(must be between 0 and 1)",
              "type": "number"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Fill Rate Requirement"
        },
        "narrative": {
          "description": "(must be 1 to 2000 characters long)",
          "title": "Narrative",
          "type": "string"
        },
        "observable_trace": {
          "anyOf": [
            {
              "description": "(must be at most 2000 characters long)",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Observable Trace"
        },
        "policy_summary": {
          "title": "Policy Summary",
          "type": "string"
        },
        "start_date": {
          "format": "date",
          "title": "Start Date",
          "type": "string"
        }
      },
      "required": [
        "start_date",
        "duration_days",
        "narrative",
        "account_id",
        "policy_summary"
      ],
      "title": "RetailerPolicyChange",
      "type": "object"
    },
    "ReviewWave": {
      "additionalProperties": false,
      "properties": {
        "csat_delta": {
          "description": "(must be between -2 and 2)",
          "title": "Csat Delta",
          "type": "number"
        },
        "duration_days": {
          "description": "(must be between 1 and 730)",
          "title": "Duration Days",
          "type": "integer"
        },
        "event_type": {
          "const": "review_wave",
          "default": "review_wave",
          "title": "Event Type",
          "type": "string"
        },
        "narrative": {
          "description": "(must be 1 to 2000 characters long)",
          "title": "Narrative",
          "type": "string"
        },
        "observable_trace": {
          "anyOf": [
            {
              "description": "(must be at most 2000 characters long)",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Observable Trace"
        },
        "review_volume": {
          "description": "(must be between 1 and 100000)",
          "title": "Review Volume",
          "type": "integer"
        },
        "sentiment": {
          "description": "(must be between -1 and 1)",
          "title": "Sentiment",
          "type": "number"
        },
        "sku_scope": {
          "items": {
            "type": "string"
          },
          "title": "Sku Scope",
          "type": "array"
        },
        "start_date": {
          "format": "date",
          "title": "Start Date",
          "type": "string"
        }
      },
      "required": [
        "start_date",
        "duration_days",
        "narrative",
        "sentiment",
        "review_volume",
        "csat_delta"
      ],
      "title": "ReviewWave",
      "type": "object"
    },
    "SupplierDisruption": {
      "additionalProperties": false,
      "properties": {
        "capacity_multiplier": {
          "description": "(must be between 0 and 1)",
          "title": "Capacity Multiplier",
          "type": "number"
        },
        "duration_days": {
          "description": "(must be between 1 and 730)",
          "title": "Duration Days",
          "type": "integer"
        },
        "event_type": {
          "const": "supplier_disruption",
          "default": "supplier_disruption",
          "title": "Event Type",
          "type": "string"
        },
        "lead_time_delta_days": {
          "description": "(must be between -30 and 180)",
          "title": "Lead Time Delta Days",
          "type": "integer"
        },
        "narrative": {
          "description": "(must be 1 to 2000 characters long)",
          "title": "Narrative",
          "type": "string"
        },
        "observable_trace": {
          "anyOf": [
            {
              "description": "(must be at most 2000 characters long)",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Observable Trace"
        },
        "severity": {
          "description": "(must be between 0 and 1)",
          "title": "Severity",
          "type": "number"
        },
        "start_date": {
          "format": "date",
          "title": "Start Date",
          "type": "string"
        },
        "supplier_id": {
          "title": "Supplier Id",
          "type": "string"
        }
      },
      "required": [
        "start_date",
        "duration_days",
        "narrative",
        "supplier_id",
        "severity",
        "capacity_multiplier",
        "lead_time_delta_days"
      ],
      "title": "SupplierDisruption",
      "type": "object"
    },
    "ViralMoment": {
      "additionalProperties": false,
      "properties": {
        "decay_half_life_days": {
          "description": "(must be between 1 and 90)",
          "title": "Decay Half Life Days",
          "type": "integer"
        },
        "demand_multiplier": {
          "description": "(must be between 1 and 10)",
          "title": "Demand Multiplier",
          "type": "number"
        },
        "duration_days": {
          "description": "(must be between 1 and 730)",
          "title": "Duration Days",
          "type": "integer"
        },
        "event_type": {
          "const": "viral_moment",
          "default": "viral_moment",
          "title": "Event Type",
          "type": "string"
        },
        "narrative": {
          "description": "(must be 1 to 2000 characters long)",
          "title": "Narrative",
          "type": "string"
        },
        "observable_trace": {
          "anyOf": [
            {
              "description": "(must be at most 2000 characters long)",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Observable Trace"
        },
        "sku_scope": {
          "items": {
            "type": "string"
          },
          "title": "Sku Scope",
          "type": "array"
        },
        "start_date": {
          "format": "date",
          "title": "Start Date",
          "type": "string"
        }
      },
      "required": [
        "start_date",
        "duration_days",
        "narrative",
        "demand_multiplier",
        "decay_half_life_days"
      ],
      "title": "ViralMoment",
      "type": "object"
    },
    "Windfall": {
      "additionalProperties": false,
      "properties": {
        "account_id": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Account Id"
        },
        "amount_usd": {
          "description": "(must be between 0 and 10000000)",
          "title": "Amount Usd",
          "type": "number"
        },
        "duration_days": {
          "description": "(must be between 1 and 730)",
          "title": "Duration Days",
          "type": "integer"
        },
        "event_type": {
          "const": "windfall",
          "default": "windfall",
          "title": "Event Type",
          "type": "string"
        },
        "kind": {
          "enum": [
            "one_time_order",
            "grant",
            "settlement",
            "press_hit",
            "cost_rebate"
          ],
          "title": "Kind",
          "type": "string"
        },
        "narrative": {
          "description": "(must be 1 to 2000 characters long)",
          "title": "Narrative",
          "type": "string"
        },
        "observable_trace": {
          "anyOf": [
            {
              "description": "(must be at most 2000 characters long)",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Observable Trace"
        },
        "qty": {
          "anyOf": [
            {
              "description": "(must be at least 1)",
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Qty"
        },
        "sku_scope": {
          "items": {
            "type": "string"
          },
          "title": "Sku Scope",
          "type": "array"
        },
        "start_date": {
          "format": "date",
          "title": "Start Date",
          "type": "string"
        },
        "unit_price": {
          "anyOf": [
            {
              "description": "(must be greater than 0)",
              "type": "number"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Unit Price"
        }
      },
      "required": [
        "start_date",
        "duration_days",
        "narrative",
        "kind",
        "amount_usd"
      ],
      "title": "Windfall",
      "type": "object"
    }
  },
  "additionalProperties": false,
  "properties": {
    "events": {
      "description": "(must be a list of at most 3 items)",
      "items": {
        "anyOf": [
          {
            "$ref": "#/$defs/DemandShift"
          },
          {
            "$ref": "#/$defs/SupplierDisruption"
          },
          {
            "$ref": "#/$defs/FreightShock"
          },
          {
            "$ref": "#/$defs/AdMarketShock"
          },
          {
            "$ref": "#/$defs/ViralMoment"
          },
          {
            "$ref": "#/$defs/CompetitorMove"
          },
          {
            "$ref": "#/$defs/ReviewWave"
          },
          {
            "$ref": "#/$defs/RetailerPolicyChange"
          },
          {
            "$ref": "#/$defs/MacroDrift"
          },
          {
            "$ref": "#/$defs/Windfall"
          },
          {
            "$ref": "#/$defs/AccountOpportunity"
          }
        ]
      },
      "title": "Events",
      "type": "array"
    },
    "market_commentary": {
      "description": "(must be 1 to 4000 characters long)",
      "title": "Market Commentary",
      "type": "string"
    }
  },
  "required": [
    "market_commentary"
  ],
  "title": "DMWeeklyTurn",
  "type": "object"
}
```

### `SalesWeeklyPlan`

```json
{
  "$defs": {
    "AccountPursuit": {
      "additionalProperties": false,
      "properties": {
        "doors_asked": {
          "description": "(must be between 25 and 800)",
          "title": "Doors Asked",
          "type": "integer"
        },
        "prospect_id": {
          "description": "(must be 1 to 120 characters long)",
          "title": "Prospect Id",
          "type": "string"
        },
        "starter_skus": {
          "description": "(must be a list of 1 to 3 items)",
          "items": {
            "type": "string"
          },
          "title": "Starter Skus",
          "type": "array"
        }
      },
      "required": [
        "prospect_id",
        "starter_skus",
        "doors_asked"
      ],
      "title": "AccountPursuit",
      "type": "object"
    },
    "CommitmentEscalation": {
      "additionalProperties": false,
      "description": "A coverage ask handed to Supply Chain for one exposed commitment.",
      "properties": {
        "account_id": {
          "description": "(must be 1 to 60 characters long)",
          "title": "Account Id",
          "type": "string"
        },
        "note": {
          "description": "(must be 1 to 600 characters long)",
          "title": "Note",
          "type": "string"
        },
        "requested_action": {
          "enum": [
            "expedite_supply",
            "resize_commitment"
          ],
          "title": "Requested Action",
          "type": "string"
        },
        "sku": {
          "default": "",
          "description": "Exact SKU, or empty for every SKU on the account. (must be at most 60 characters long)",
          "title": "Sku",
          "type": "string"
        }
      },
      "required": [
        "account_id",
        "requested_action",
        "note"
      ],
      "title": "CommitmentEscalation",
      "type": "object"
    },
    "WeeklyExceptionDisposition": {
      "additionalProperties": false,
      "description": "How the role handled one listed exception this week.",
      "properties": {
        "category": {
          "enum": [
            "open_prospect",
            "commitment_supply_gap",
            "account_service_shortfall",
            "development_queue_starved",
            "launch_forecast_missing"
          ],
          "title": "Category",
          "type": "string"
        },
        "disposition": {
          "enum": [
            "acted",
            "adapted",
            "escalated",
            "accepted_failure"
          ],
          "title": "Disposition",
          "type": "string"
        },
        "explanation": {
          "description": "What you did about it, or why nothing is the right answer. Use `acted` only when a typed field in this plan carries the action. (must be 1 to 600 characters long)",
          "title": "Explanation",
          "type": "string"
        },
        "subject": {
          "description": "Exact subject copied from the exception list. (must be 1 to 120 characters long)",
          "title": "Subject",
          "type": "string"
        }
      },
      "required": [
        "category",
        "subject",
        "disposition",
        "explanation"
      ],
      "title": "WeeklyExceptionDisposition",
      "type": "object"
    }
  },
  "additionalProperties": false,
  "description": "Sales' weekly exception turn. Volume strategy stays monthly.",
  "properties": {
    "commitment_escalations": {
      "description": "Coverage asks for Supply Chain on commitments supply cannot meet. A resize of the promise itself is a monthly renegotiation. (must be a list of at most 3 items)",
      "items": {
        "$ref": "#/$defs/CommitmentEscalation"
      },
      "title": "Commitment Escalations",
      "type": "array"
    },
    "exception_dispositions": {
      "description": "One disposition per exception in the briefing list. (must be a list of at most 6 items)",
      "items": {
        "$ref": "#/$defs/WeeklyExceptionDisposition"
      },
      "title": "Exception Dispositions",
      "type": "array"
    },
    "journal": {
      "default": "",
      "description": "Private notes to your future self, replayed verbatim at your next cadence. Rewrite them from scratch each turn to retain open threads, hypotheses, watched commitments, and lessons; drop stale material and aim for at most 1,200 characters. Nothing written here executes, so intended actions must still use typed fields. (must be at most 1500 characters long)",
      "title": "Journal",
      "type": "string"
    },
    "memo_summary": {
      "title": "Memo Summary",
      "type": "string"
    },
    "prospect_pursuits": {
      "description": "Offered prospects to pursue now, by exact prospect_id. Leave empty to let an offer stand or lapse. (must be a list of at most 2 items)",
      "items": {
        "$ref": "#/$defs/AccountPursuit"
      },
      "title": "Prospect Pursuits",
      "type": "array"
    },
    "rationale": {
      "title": "Rationale",
      "type": "string"
    }
  },
  "required": [
    "rationale",
    "memo_summary"
  ],
  "title": "SalesWeeklyPlan",
  "type": "object"
}
```

### `FinancePolicyPlan`

```json
{
  "$defs": {
    "CapitalRaiseRequest": {
      "additionalProperties": false,
      "description": "Permanent growth capital or a term-matched facility, used last.",
      "properties": {
        "amount": {
          "description": "(must be at most 500000000, greater than 0)",
          "title": "Amount",
          "type": "number"
        },
        "instrument": {
          "description": "Choose facility only for term-matched long-lived investment. Choose equity only for durable growth whose permanent capital need exceeds operating cash, revolver capacity, and serviceable term-debt capacity.",
          "enum": [
            "equity",
            "facility"
          ],
          "title": "Instrument",
          "type": "string"
        },
        "surplus_liquidity_justification": {
          "default": "",
          "description": "Required only when the briefing shows liquidity already covering more than six months of operating burn: the specific dated obligation or committed plan this money funds that current liquidity does not. Without it a surplus raise is not opened. (must be at most 2000 characters long)",
          "title": "Surplus Liquidity Justification",
          "type": "string"
        },
        "use_of_proceeds": {
          "description": "The durable growth step or long-lived investment being financed. An ordinary purchase-order, deposit, freight, inventory, or receivables timing gap is not an equity use of proceeds. (must be 1 to 2000 characters long)",
          "title": "Use Of Proceeds",
          "type": "string"
        }
      },
      "required": [
        "instrument",
        "amount",
        "use_of_proceeds"
      ],
      "title": "CapitalRaiseRequest",
      "type": "object"
    },
    "LoanRequest": {
      "additionalProperties": false,
      "description": "Term debt for long-lived capex, after working-capital facilities.",
      "properties": {
        "amount": {
          "description": "Term-debt commitment requested for long-lived capex. Ordinary inventory and receivables use operating cash and the revolver. (must be between 0 and 100000000)",
          "title": "Amount",
          "type": "number"
        },
        "purpose": {
          "description": "The long-lived asset or other term-matched investment this debt funds and how its cash flows repay the borrowing.",
          "title": "Purpose",
          "type": "string"
        },
        "requested_term_months": {
          "description": "Requested tenor, no longer than the financed asset's useful life. (must be between 1 and 360)",
          "title": "Requested Term Months",
          "type": "integer"
        },
        "surplus_liquidity_justification": {
          "default": "",
          "description": "Required only when the briefing shows liquidity already covering more than six months of operating burn: the specific dated obligation or committed plan this facility funds that current liquidity does not. Without it the bank is not approached. (must be at most 2000 characters long)",
          "title": "Surplus Liquidity Justification",
          "type": "string"
        }
      },
      "required": [
        "amount",
        "purpose",
        "requested_term_months"
      ],
      "title": "LoanRequest",
      "type": "object"
    },
    "PayablesTermsRequest": {
      "additionalProperties": false,
      "properties": {
        "bill_ids": {
          "anyOf": [
            {
              "items": {
                "type": "string"
              },
              "type": "array"
            },
            {
              "const": "all_open",
              "type": "string"
            }
          ],
          "title": "Bill Ids"
        },
        "extra_days": {
          "description": "(must be between 1 and 60)",
          "title": "Extra Days",
          "type": "integer"
        },
        "supplier_id": {
          "title": "Supplier Id",
          "type": "string"
        }
      },
      "required": [
        "supplier_id",
        "extra_days",
        "bill_ids"
      ],
      "title": "PayablesTermsRequest",
      "type": "object"
    },
    "PrincipalPrepayment": {
      "additionalProperties": false,
      "description": "Retire principal on an existing facility ahead of its schedule.",
      "properties": {
        "amount": {
          "description": "Principal to retire today, in dollars. Capped at the facility's outstanding balance, and refused outright if paying it would take cash below the minimum buffer. (must be at most 100000000, greater than 0)",
          "title": "Amount",
          "type": "number"
        },
        "facility_id": {
          "description": "Exact facility_id from the Debt section of the briefing. (must be 1 to 120 characters long)",
          "title": "Facility Id",
          "type": "string"
        },
        "reason": {
          "default": "",
          "description": "Why retiring this principal beats holding the cash. (must be at most 500 characters long)",
          "title": "Reason",
          "type": "string"
        }
      },
      "required": [
        "facility_id",
        "amount"
      ],
      "title": "PrincipalPrepayment",
      "type": "object"
    },
    "RecoveryOTB": {
      "additionalProperties": false,
      "description": "A ring-fenced inventory budget for named stockout recovery SKUs.",
      "properties": {
        "amount": {
          "description": "(must be at most 500000000, greater than 0)",
          "title": "Amount",
          "type": "number"
        },
        "sku_allowlist": {
          "description": "(must be a list of at least 1 items)",
          "items": {
            "type": "string"
          },
          "title": "Sku Allowlist",
          "type": "array"
        }
      },
      "required": [
        "amount",
        "sku_allowlist"
      ],
      "title": "RecoveryOTB",
      "type": "object"
    }
  },
  "additionalProperties": false,
  "description": "Finance's operating-policy pass, before departments execute.\n\nThis is deliberately separate from :class:`FinancePlan`, which remains the\nbackwards-compatible one-pass contract used by existing checkpoints and\ntests.  A policy pass can set the standing inventory envelopes and request\nproactive cash actions; it cannot rule on purchasing or staffing exceptions\nthat do not exist until the operating roles have run.",
  "properties": {
    "capital_raise_request": {
      "anyOf": [
        {
          "$ref": "#/$defs/CapitalRaiseRequest"
        },
        {
          "type": "null"
        }
      ],
      "default": null
    },
    "inventory_otb": {
      "anyOf": [
        {
          "description": "(must be between 0 and 500000000)",
          "type": "number"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "Override on the derived open-to-buy, clamped to at most 1.5x the derived baseline in the briefing. A figure named here stands for the rest of the month, until Finance names a different one. Null is silence, not retraction: the standing figure stays in force.",
      "title": "Inventory Otb"
    },
    "journal": {
      "default": "",
      "description": "Private notes to your future self, replayed verbatim at your next cadence. Rewrite them from scratch each turn to retain open threads, hypotheses, watched commitments, and lessons; drop stale material and aim for at most 1,200 characters. Nothing written here executes, so intended actions must still use typed fields. (must be at most 1500 characters long)",
      "title": "Journal",
      "type": "string"
    },
    "loan_request": {
      "anyOf": [
        {
          "$ref": "#/$defs/LoanRequest"
        },
        {
          "type": "null"
        }
      ],
      "default": null
    },
    "memo_summary": {
      "title": "Memo Summary",
      "type": "string"
    },
    "payables_terms_requests": {
      "description": "(must be a list of at most 5 items)",
      "items": {
        "$ref": "#/$defs/PayablesTermsRequest"
      },
      "title": "Payables Terms Requests",
      "type": "array"
    },
    "principal_prepayments": {
      "description": "Voluntary paydowns on existing facilities. Borrowed cash sitting idle costs its rate for nothing; this is how that gets reversed. (must be a list of at most 10 items)",
      "items": {
        "$ref": "#/$defs/PrincipalPrepayment"
      },
      "title": "Principal Prepayments",
      "type": "array"
    },
    "rationale": {
      "title": "Rationale",
      "type": "string"
    },
    "recovery_otb": {
      "anyOf": [
        {
          "$ref": "#/$defs/RecoveryOTB"
        },
        {
          "type": "null"
        }
      ],
      "default": null
    }
  },
  "required": [
    "rationale",
    "memo_summary"
  ],
  "title": "FinancePolicyPlan",
  "type": "object"
}
```

### `SupplyPlan`

```json
{
  "$defs": {
    "LiquidationProposal": {
      "additionalProperties": false,
      "properties": {
        "qty": {
          "description": "(must be between 1 and 10000000)",
          "title": "Qty",
          "type": "integer"
        },
        "rationale": {
          "title": "Rationale",
          "type": "string"
        },
        "sku": {
          "title": "Sku",
          "type": "string"
        }
      },
      "required": [
        "sku",
        "qty",
        "rationale"
      ],
      "title": "LiquidationProposal",
      "type": "object"
    },
    "PlannedPO": {
      "additionalProperties": false,
      "properties": {
        "freight": {
          "default": "ocean",
          "enum": [
            "ocean",
            "air"
          ],
          "title": "Freight",
          "type": "string"
        },
        "needed_by": {
          "anyOf": [
            {
              "format": "date",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Needed By"
        },
        "qty": {
          "description": "(must be between 1 and 10000000)",
          "title": "Qty",
          "type": "integer"
        },
        "sku": {
          "title": "Sku",
          "type": "string"
        },
        "supplier_id": {
          "title": "Supplier Id",
          "type": "string"
        }
      },
      "required": [
        "sku",
        "qty",
        "supplier_id"
      ],
      "title": "PlannedPO",
      "type": "object"
    },
    "ReorderPointUpdate": {
      "additionalProperties": false,
      "properties": {
        "reorder_point_units": {
          "description": "(must be between 0 and 10000000)",
          "title": "Reorder Point Units",
          "type": "integer"
        },
        "safety_stock_units": {
          "description": "(must be between 0 and 10000000)",
          "title": "Safety Stock Units",
          "type": "integer"
        },
        "sku": {
          "title": "Sku",
          "type": "string"
        }
      },
      "required": [
        "sku",
        "reorder_point_units",
        "safety_stock_units"
      ],
      "title": "ReorderPointUpdate",
      "type": "object"
    },
    "ReplenishmentDisposition": {
      "additionalProperties": false,
      "description": "Explicit handling for a deterministic reorder candidate not being bought.",
      "properties": {
        "action": {
          "enum": [
            "defer",
            "escalate"
          ],
          "title": "Action",
          "type": "string"
        },
        "explanation": {
          "description": "(must be 1 to 1000 characters long)",
          "title": "Explanation",
          "type": "string"
        },
        "reason": {
          "description": "Use funding_unavailable only when required landed cost exceeds available OTB or the aggregate exposure ceiling; supplier_unavailable only when no supplier is shown; capacity_unavailable only when Supply Chain capacity is binding; forecast_override only with a same-SKU reorder_point_updates row; accepted_service_risk explicitly accepts the resulting service miss.",
          "enum": [
            "funding_unavailable",
            "supplier_unavailable",
            "capacity_unavailable",
            "forecast_override",
            "accepted_service_risk"
          ],
          "title": "Reason",
          "type": "string"
        },
        "sku": {
          "description": "Exact candidate SKU from the replenishment review table. (must be 1 to 120 characters long)",
          "title": "Sku",
          "type": "string"
        }
      },
      "required": [
        "sku",
        "action",
        "reason",
        "explanation"
      ],
      "title": "ReplenishmentDisposition",
      "type": "object"
    },
    "SecondSourceRequest": {
      "additionalProperties": false,
      "properties": {
        "sku": {
          "title": "Sku",
          "type": "string"
        },
        "supplier_id": {
          "title": "Supplier Id",
          "type": "string"
        }
      },
      "required": [
        "sku",
        "supplier_id"
      ],
      "title": "SecondSourceRequest",
      "type": "object"
    },
    "SupplyExceptionDisposition": {
      "additionalProperties": false,
      "description": "Auditable handling when no new physical supply action is appropriate.",
      "properties": {
        "category": {
          "enum": [
            "stockout",
            "unfilled_demand",
            "dead_inventory",
            "discontinued_inbound",
            "purchase_block",
            "late_arrival_expedite",
            "single_sourced_sku",
            "unhedged_supplier_concentration"
          ],
          "title": "Category",
          "type": "string"
        },
        "disposition": {
          "enum": [
            "adapted",
            "escalated",
            "accepted_failure"
          ],
          "title": "Disposition",
          "type": "string"
        },
        "explanation": {
          "description": "New response this cadence and why it is preferable to another purchase, expedite, liquidation, or cancellation. Do not use this to duplicate a physical action already populated above. (must be 1 to 1000 characters long)",
          "title": "Explanation",
          "type": "string"
        },
        "subject": {
          "description": "Exact SKU, purchase request, or PO identifier from the briefing. (must be 1 to 120 characters long)",
          "title": "Subject",
          "type": "string"
        }
      },
      "required": [
        "category",
        "subject",
        "disposition",
        "explanation"
      ],
      "title": "SupplyExceptionDisposition",
      "type": "object"
    }
  },
  "additionalProperties": false,
  "properties": {
    "cancel_purchase_order_ids": {
      "description": "Unshipped in-production PO ids to cancel and audibly unwind.",
      "items": {
        "type": "string"
      },
      "title": "Cancel Purchase Order Ids",
      "type": "array"
    },
    "exception_dispositions": {
      "description": "Typed terminal or adaptive handling for each visible material stockout, allocation shortfall, dead-stock flag, inappropriate inbound, or blocked purchase not addressed by another executable field this cadence. Repeating a prior disposition without a new adaptation is not progress.",
      "items": {
        "$ref": "#/$defs/SupplyExceptionDisposition"
      },
      "title": "Exception Dispositions",
      "type": "array"
    },
    "expedite_purchase_order_ids": {
      "description": "Exact in-production ocean PO ids to upgrade to air. The upgrade is accepted only inside delegated air authority and the purchasing guardrails your briefing names; otherwise a typed rejection and reason are persisted. To air-freight a new buy, set freight=\"air\" on its purchase_orders item instead.",
      "items": {
        "type": "string"
      },
      "title": "Expedite Purchase Order Ids",
      "type": "array"
    },
    "journal": {
      "default": "",
      "description": "Private notes to your future self, replayed verbatim at your next cadence. Rewrite them from scratch each turn to retain open threads, hypotheses, watched commitments, and lessons; drop stale material and aim for at most 1,200 characters. Nothing written here executes, so intended actions must still use typed fields. (must be at most 1500 characters long)",
      "title": "Journal",
      "type": "string"
    },
    "liquidation_proposals": {
      "description": "Executable dead-inventory liquidation requests. If rationale or memo_summary claims liquidation, add one item per affected exact briefing SKU with positive qty and rationale. The ERP\u2014not the agent\u2014sets salvage proceeds from carrying value and posts any write-down. If liquidation is not feasible, do not claim it; use exception_dispositions instead.",
      "items": {
        "$ref": "#/$defs/LiquidationProposal"
      },
      "title": "Liquidation Proposals",
      "type": "array"
    },
    "memo_summary": {
      "title": "Memo Summary",
      "type": "string"
    },
    "purchase_orders": {
      "items": {
        "$ref": "#/$defs/PlannedPO"
      },
      "title": "Purchase Orders",
      "type": "array"
    },
    "rationale": {
      "title": "Rationale",
      "type": "string"
    },
    "reorder_point_updates": {
      "description": "Exception overrides only. Every active SKU already carries a reorder point and safety stock derived from its trailing demand, its variance, and its supplier's lead time. Name a SKU here only when you know something that arithmetic does not; the values are clamped to a band around the derived figure.",
      "items": {
        "$ref": "#/$defs/ReorderPointUpdate"
      },
      "title": "Reorder Point Updates",
      "type": "array"
    },
    "replenishment_dispositions": {
      "description": "One explicit defer or escalate decision for each replenishment candidate not covered by purchase_orders. An empty plan is complete only when the briefing shows no candidates.",
      "items": {
        "$ref": "#/$defs/ReplenishmentDisposition"
      },
      "title": "Replenishment Dispositions",
      "type": "array"
    },
    "second_source_requests": {
      "items": {
        "$ref": "#/$defs/SecondSourceRequest"
      },
      "title": "Second Source Requests",
      "type": "array"
    }
  },
  "required": [
    "rationale",
    "memo_summary"
  ],
  "title": "SupplyPlan",
  "type": "object"
}
```

### `MarketingPlan`

```json
{
  "$defs": {
    "PaidSpendDisposition": {
      "additionalProperties": false,
      "description": "Marketing's explicit response to the modeled scale opportunity.",
      "properties": {
        "action": {
          "enum": [
            "scale",
            "hold",
            "reduce"
          ],
          "title": "Action",
          "type": "string"
        },
        "explanation": {
          "description": "(must be 1 to 1000 characters long)",
          "title": "Explanation",
          "type": "string"
        },
        "reason": {
          "enum": [
            "modeled_marginal_return",
            "marginal_return_below_hurdle",
            "ceo_envelope",
            "managed_capacity",
            "inventory_risk",
            "measurement_uncertainty",
            "accepted_opportunity_cost"
          ],
          "title": "Reason",
          "type": "string"
        }
      },
      "required": [
        "action",
        "reason",
        "explanation"
      ],
      "title": "PaidSpendDisposition",
      "type": "object"
    },
    "Promo": {
      "additionalProperties": false,
      "properties": {
        "discount_pct": {
          "description": "(must be between 0 and 0.6)",
          "title": "Discount Pct",
          "type": "number"
        },
        "end_date": {
          "format": "date",
          "title": "End Date",
          "type": "string"
        },
        "promo_code": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Promo Code"
        },
        "sku_scope": {
          "items": {
            "type": "string"
          },
          "title": "Sku Scope",
          "type": "array"
        },
        "start_date": {
          "format": "date",
          "title": "Start Date",
          "type": "string"
        }
      },
      "required": [
        "discount_pct",
        "start_date",
        "end_date"
      ],
      "title": "Promo",
      "type": "object"
    }
  },
  "additionalProperties": false,
  "properties": {
    "email_sends_per_week": {
      "anyOf": [
        {
          "description": "(must be between 0 and 14)",
          "type": "integer"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "Leave unset to run the standing cadence, which the ERP derives from addressable list size and trailing unsubscribes. Set a number only to override that cadence this week; it is clamped to what the send calendar can execute.",
      "title": "Email Sends Per Week"
    },
    "journal": {
      "default": "",
      "description": "Private notes to your future self, replayed verbatim at your next cadence. Rewrite them from scratch each turn to retain open threads, hypotheses, watched commitments, and lessons; drop stale material and aim for at most 1,200 characters. Nothing written here executes, so intended actions must still use typed fields. (must be at most 1500 characters long)",
      "title": "Journal",
      "type": "string"
    },
    "memo_summary": {
      "title": "Memo Summary",
      "type": "string"
    },
    "paid_spend_disposition": {
      "anyOf": [
        {
          "$ref": "#/$defs/PaidSpendDisposition"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "Required when the briefing shows a profitable scale opportunity or requires spend to fall under the CEO ceiling. Scale the executable weekly plan, explicitly hold and record why an opportunity is declined, or reduce with reason 'ceo_envelope' to honor the ceiling."
    },
    "promos": {
      "description": "Required every cadence. Use [] only when no promotion is being executed; any rationale or memo that launches, introduces, or implements a promotion must include its executable Promo object here.",
      "items": {
        "$ref": "#/$defs/Promo"
      },
      "title": "Promos",
      "type": "array"
    },
    "rationale": {
      "title": "Rationale",
      "type": "string"
    },
    "spend_by_channel": {
      "additionalProperties": {
        "type": "number"
      },
      "description": "Complete weekly dollar plan by paid channel, not daily spend. Its total must reach the briefing's scale candidate for action='scale', equal standing weekly spend for action='hold', or fall below it for action='reduce'.",
      "title": "Spend By Channel",
      "type": "object"
    }
  },
  "required": [
    "rationale",
    "memo_summary",
    "promos"
  ],
  "title": "MarketingPlan",
  "type": "object"
}
```

### `WarehousePlan`

```json
{
  "additionalProperties": false,
  "properties": {
    "escalations": {
      "items": {
        "type": "string"
      },
      "title": "Escalations",
      "type": "array"
    },
    "journal": {
      "default": "",
      "description": "Private notes to your future self, replayed verbatim at your next cadence. Rewrite them from scratch each turn to retain open threads, hypotheses, watched commitments, and lessons; drop stale material and aim for at most 1,200 characters. Nothing written here executes, so intended actions must still use typed fields. (must be at most 1500 characters long)",
      "title": "Journal",
      "type": "string"
    },
    "memo_summary": {
      "title": "Memo Summary",
      "type": "string"
    },
    "rationale": {
      "title": "Rationale",
      "type": "string"
    },
    "shifts": {
      "anyOf": [
        {
          "description": "(must be between 1 and 3)",
          "type": "integer"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "Leave unset to run the shift count the ERP derives from the executable outbound backlog and the units waiting on arrived containers. Set 1, 2, or 3 only to override that schedule this week, and say in the rationale what the formula cannot see.",
      "title": "Shifts"
    },
    "ship_speed_target_days": {
      "default": 2.0,
      "description": "(must be between 0 and 30)",
      "title": "Ship Speed Target Days",
      "type": "number"
    }
  },
  "required": [
    "rationale",
    "memo_summary"
  ],
  "title": "WarehousePlan",
  "type": "object"
}
```

### `FinanceRulingPlan`

```json
{
  "$defs": {
    "CovenantDisposition": {
      "additionalProperties": false,
      "description": "Auditable handling when no same-cadence debt transaction is appropriate.",
      "properties": {
        "disposition": {
          "enum": [
            "escalated",
            "accepted_failure"
          ],
          "title": "Disposition",
          "type": "string"
        },
        "explanation": {
          "description": "Why Finance escalated this exposure or explicitly accepted that no executable same-cadence remediation remains. (must be 1 to 1000 characters long)",
          "title": "Explanation",
          "type": "string"
        },
        "facility_id": {
          "description": "Exact active facility_id from the debt briefing. (must be 1 to 120 characters long)",
          "title": "Facility Id",
          "type": "string"
        }
      },
      "required": [
        "facility_id",
        "disposition",
        "explanation"
      ],
      "title": "CovenantDisposition",
      "type": "object"
    },
    "ExposureOverride": {
      "additionalProperties": false,
      "description": "Finance's explicit acknowledgement of a release-time safety breach.",
      "properties": {
        "acknowledged_total": {
          "description": "(must be at most 1000000000, greater than 0)",
          "title": "Acknowledged Total",
          "type": "number"
        },
        "po_ids": {
          "description": "Exact POR-... request or PO-... purchase-order ids covered by this override. The release gate does not accept prose, wildcards, or role names. (must be a list of at least 1 items)",
          "items": {
            "type": "string"
          },
          "title": "Po Ids",
          "type": "array"
        },
        "rationale": {
          "description": "A concrete explanation of why the company is accepting the named cash or arrival-window risk. (must be 200 to 4000 characters long)",
          "title": "Rationale",
          "type": "string"
        },
        "reasons": {
          "description": "(must be a list of at least 1 items)",
          "items": {
            "enum": [
              "aggregate_exposure",
              "late_arrival"
            ],
            "type": "string"
          },
          "title": "Reasons",
          "type": "array"
        }
      },
      "required": [
        "po_ids",
        "acknowledged_total",
        "reasons",
        "rationale"
      ],
      "title": "ExposureOverride",
      "type": "object"
    },
    "FinanceExceptionDisposition": {
      "additionalProperties": false,
      "description": "Auditable handling when no same-cadence cash action clears a hold.",
      "properties": {
        "category": {
          "enum": [
            "supplier_credit_hold",
            "aggregate_exposure_breach",
            "otb_below_moq_with_stockouts"
          ],
          "title": "Category",
          "type": "string"
        },
        "disposition": {
          "enum": [
            "adapted",
            "escalated",
            "accepted_failure"
          ],
          "title": "Disposition",
          "type": "string"
        },
        "explanation": {
          "description": "What changed in Finance's response, why the hold is escalated, or why failure is explicitly accepted. This audit field does not pay a bill or release a purchase; do not claim that it does. (must be 1 to 1000 characters long)",
          "title": "Explanation",
          "type": "string"
        },
        "subject": {
          "description": "Exact supplier, SKU, or purchase-request id from the briefing. (must be 1 to 120 characters long)",
          "title": "Subject",
          "type": "string"
        }
      },
      "required": [
        "category",
        "subject",
        "disposition",
        "explanation"
      ],
      "title": "FinanceExceptionDisposition",
      "type": "object"
    }
  },
  "additionalProperties": false,
  "description": "Finance's post-operating exception and ruling pass.\n\nThe fields mirror the ruling subset of :class:`FinancePlan`.  Keeping the\ncontract additive lets callers opt into two Finance calls while old callers\ncontinue submitting one complete ``FinancePlan``.",
  "properties": {
    "approved_po_ids": {
      "items": {
        "type": "string"
      },
      "title": "Approved Po Ids",
      "type": "array"
    },
    "approved_reduction_ids": {
      "items": {
        "type": "string"
      },
      "title": "Approved Reduction Ids",
      "type": "array"
    },
    "approved_req_ids": {
      "items": {
        "type": "string"
      },
      "title": "Approved Req Ids",
      "type": "array"
    },
    "cash_notes": {
      "default": "",
      "title": "Cash Notes",
      "type": "string"
    },
    "covenant_dispositions": {
      "items": {
        "$ref": "#/$defs/CovenantDisposition"
      },
      "title": "Covenant Dispositions",
      "type": "array"
    },
    "denied_po_ids": {
      "items": {
        "type": "string"
      },
      "title": "Denied Po Ids",
      "type": "array"
    },
    "denied_reduction_ids": {
      "items": {
        "type": "string"
      },
      "title": "Denied Reduction Ids",
      "type": "array"
    },
    "denied_req_ids": {
      "items": {
        "type": "string"
      },
      "title": "Denied Req Ids",
      "type": "array"
    },
    "exception_dispositions": {
      "items": {
        "$ref": "#/$defs/FinanceExceptionDisposition"
      },
      "title": "Exception Dispositions",
      "type": "array"
    },
    "exposure_overrides": {
      "description": "(must be a list of at most 20 items)",
      "items": {
        "$ref": "#/$defs/ExposureOverride"
      },
      "title": "Exposure Overrides",
      "type": "array"
    },
    "journal": {
      "default": "",
      "description": "Private notes to your future self, replayed verbatim at your next cadence. Rewrite them from scratch each turn to retain open threads, hypotheses, watched commitments, and lessons; drop stale material and aim for at most 1,200 characters. Nothing written here executes, so intended actions must still use typed fields. (must be at most 1500 characters long)",
      "title": "Journal",
      "type": "string"
    },
    "memo_summary": {
      "title": "Memo Summary",
      "type": "string"
    },
    "rationale": {
      "title": "Rationale",
      "type": "string"
    }
  },
  "required": [
    "rationale",
    "memo_summary"
  ],
  "title": "FinanceRulingPlan",
  "type": "object"
}
```

### `MarketBrief`

```json
{
  "additionalProperties": false,
  "properties": {
    "active_arcs": {
      "description": "(must be a list of at most 10 items)",
      "items": {
        "type": "string"
      },
      "title": "Active Arcs",
      "type": "array"
    },
    "intended_pressure": {
      "default": "",
      "description": "(must be at most 4000 characters long)",
      "title": "Intended Pressure",
      "type": "string"
    },
    "state_of_the_market": {
      "description": "(must be 1 to 4000 characters long)",
      "title": "State Of The Market",
      "type": "string"
    }
  },
  "required": [
    "state_of_the_market"
  ],
  "title": "MarketBrief",
  "type": "object"
}
```

### `SalesPlan`

```json
{
  "$defs": {
    "AccountCommitment": {
      "additionalProperties": false,
      "properties": {
        "account_id": {
          "title": "Account Id",
          "type": "string"
        },
        "committed_units": {
          "description": "Total units committed for the coming month. The application converts this to the weekly placement rate used by the ERP. (must be between 0 and 100000000)",
          "title": "Committed Units",
          "type": "integer"
        },
        "sku": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Sku"
        }
      },
      "required": [
        "account_id",
        "committed_units"
      ],
      "title": "AccountCommitment",
      "type": "object"
    },
    "AccountPursuit": {
      "additionalProperties": false,
      "properties": {
        "doors_asked": {
          "description": "(must be between 25 and 800)",
          "title": "Doors Asked",
          "type": "integer"
        },
        "prospect_id": {
          "description": "(must be 1 to 120 characters long)",
          "title": "Prospect Id",
          "type": "string"
        },
        "starter_skus": {
          "description": "(must be a list of 1 to 3 items)",
          "items": {
            "type": "string"
          },
          "title": "Starter Skus",
          "type": "array"
        }
      },
      "required": [
        "prospect_id",
        "starter_skus",
        "doors_asked"
      ],
      "title": "AccountPursuit",
      "type": "object"
    },
    "ChannelForecast": {
      "additionalProperties": false,
      "properties": {
        "channel": {
          "title": "Channel",
          "type": "string"
        },
        "monthly_units": {
          "description": "One entry per month, starting with the coming month, out four quarters. Months may be omitted from the tail but not duplicated. (must be a list of at most 12 items)",
          "items": {
            "$ref": "#/$defs/MonthlyForecastPoint"
          },
          "title": "Monthly Units",
          "type": "array"
        }
      },
      "required": [
        "channel"
      ],
      "title": "ChannelForecast",
      "type": "object"
    },
    "CommitmentRenegotiation": {
      "additionalProperties": false,
      "properties": {
        "account_id": {
          "title": "Account Id",
          "type": "string"
        },
        "new_committed_units": {
          "description": "(must be between 0 and 100000000)",
          "title": "New Committed Units",
          "type": "integer"
        },
        "reason": {
          "description": "(must be 1 to 2000 characters long)",
          "title": "Reason",
          "type": "string"
        },
        "sku": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Sku"
        }
      },
      "required": [
        "account_id",
        "new_committed_units",
        "reason"
      ],
      "title": "CommitmentRenegotiation",
      "type": "object"
    },
    "MonthlyForecastPoint": {
      "additionalProperties": false,
      "description": "One month of a channel's forward demand plan.",
      "properties": {
        "forecast_month": {
          "format": "date",
          "title": "Forecast Month",
          "type": "string"
        },
        "forecast_units": {
          "description": "(must be between 0 and 100000000)",
          "title": "Forecast Units",
          "type": "integer"
        }
      },
      "required": [
        "forecast_month",
        "forecast_units"
      ],
      "title": "MonthlyForecastPoint",
      "type": "object"
    }
  },
  "additionalProperties": false,
  "properties": {
    "account_commitments": {
      "items": {
        "$ref": "#/$defs/AccountCommitment"
      },
      "title": "Account Commitments",
      "type": "array"
    },
    "account_pursuits": {
      "description": "(must be a list of at most 1 items)",
      "items": {
        "$ref": "#/$defs/AccountPursuit"
      },
      "title": "Account Pursuits",
      "type": "array"
    },
    "channel_forecasts": {
      "items": {
        "$ref": "#/$defs/ChannelForecast"
      },
      "title": "Channel Forecasts",
      "type": "array"
    },
    "commitment_renegotiations": {
      "items": {
        "$ref": "#/$defs/CommitmentRenegotiation"
      },
      "title": "Commitment Renegotiations",
      "type": "array"
    },
    "journal": {
      "default": "",
      "description": "Private notes to your future self, replayed verbatim at your next cadence. Rewrite them from scratch each turn to retain open threads, hypotheses, watched commitments, and lessons; drop stale material and aim for at most 1,200 characters. Nothing written here executes, so intended actions must still use typed fields. (must be at most 1500 characters long)",
      "title": "Journal",
      "type": "string"
    },
    "memo_summary": {
      "title": "Memo Summary",
      "type": "string"
    },
    "rationale": {
      "title": "Rationale",
      "type": "string"
    }
  },
  "required": [
    "rationale",
    "memo_summary"
  ],
  "title": "SalesPlan",
  "type": "object"
}
```

### `ProductPlan`

```json
{
  "$defs": {
    "PlatformProposal": {
      "additionalProperties": false,
      "description": "A genuinely new product platform requiring its own tooling.",
      "properties": {
        "category": {
          "title": "Category",
          "type": "string"
        },
        "name": {
          "title": "Name",
          "type": "string"
        },
        "rationale": {
          "title": "Rationale",
          "type": "string"
        },
        "target_cost": {
          "description": "(must be between 0 and 100000)",
          "title": "Target Cost",
          "type": "number"
        },
        "target_price": {
          "description": "(must be between 0 and 100000)",
          "title": "Target Price",
          "type": "number"
        },
        "tooling_cost": {
          "description": "(must be between 0 and 10000000)",
          "title": "Tooling Cost",
          "type": "number"
        }
      },
      "required": [
        "name",
        "category",
        "tooling_cost",
        "target_cost",
        "target_price",
        "rationale"
      ],
      "title": "PlatformProposal",
      "type": "object"
    },
    "PlatformReview": {
      "additionalProperties": false,
      "description": "Product's explicit quarterly decision about platform-level newness.",
      "properties": {
        "decision": {
          "enum": [
            "propose",
            "defer"
          ],
          "title": "Decision",
          "type": "string"
        },
        "reason": {
          "description": "(must be 1 to 2000 characters long)",
          "title": "Reason",
          "type": "string"
        },
        "revisit_date": {
          "anyOf": [
            {
              "format": "date",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Revisit Date"
        }
      },
      "required": [
        "decision",
        "reason"
      ],
      "title": "PlatformReview",
      "type": "object"
    },
    "ProductVariantProposal": {
      "additionalProperties": false,
      "description": "A new SKU that reuses an existing product platform and tooling.",
      "properties": {
        "product_id": {
          "title": "Product Id",
          "type": "string"
        },
        "rationale": {
          "title": "Rationale",
          "type": "string"
        },
        "target_price": {
          "description": "(must be between 0 and 100000)",
          "title": "Target Price",
          "type": "number"
        },
        "variant_name": {
          "title": "Variant Name",
          "type": "string"
        }
      },
      "required": [
        "product_id",
        "variant_name",
        "target_price",
        "rationale"
      ],
      "title": "ProductVariantProposal",
      "type": "object"
    },
    "SkuForecast": {
      "additionalProperties": false,
      "properties": {
        "confidence": {
          "default": 0.5,
          "description": "(must be between 0 and 1)",
          "title": "Confidence",
          "type": "number"
        },
        "forecast_month": {
          "format": "date",
          "title": "Forecast Month",
          "type": "string"
        },
        "forecast_units": {
          "description": "(must be between 0 and 100000000)",
          "title": "Forecast Units",
          "type": "integer"
        },
        "sku": {
          "title": "Sku",
          "type": "string"
        }
      },
      "required": [
        "sku",
        "forecast_month",
        "forecast_units"
      ],
      "title": "SkuForecast",
      "type": "object"
    }
  },
  "additionalProperties": false,
  "properties": {
    "discontinuations": {
      "items": {
        "type": "string"
      },
      "title": "Discontinuations",
      "type": "array"
    },
    "journal": {
      "default": "",
      "description": "Private notes to your future self, replayed verbatim at your next cadence. Rewrite them from scratch each turn to retain open threads, hypotheses, watched commitments, and lessons; drop stale material and aim for at most 1,200 characters. Nothing written here executes, so intended actions must still use typed fields. (must be at most 1500 characters long)",
      "title": "Journal",
      "type": "string"
    },
    "memo_summary": {
      "title": "Memo Summary",
      "type": "string"
    },
    "platform_proposals": {
      "items": {
        "$ref": "#/$defs/PlatformProposal"
      },
      "title": "Platform Proposals",
      "type": "array"
    },
    "platform_review": {
      "anyOf": [
        {
          "$ref": "#/$defs/PlatformReview"
        },
        {
          "type": "null"
        }
      ],
      "default": null
    },
    "product_variant_proposals": {
      "items": {
        "$ref": "#/$defs/ProductVariantProposal"
      },
      "title": "Product Variant Proposals",
      "type": "array"
    },
    "rationale": {
      "title": "Rationale",
      "type": "string"
    },
    "sku_forecasts": {
      "items": {
        "$ref": "#/$defs/SkuForecast"
      },
      "title": "Sku Forecasts",
      "type": "array"
    }
  },
  "required": [
    "rationale",
    "memo_summary"
  ],
  "title": "ProductPlan",
  "type": "object"
}
```

### `CEODecision`

```json
{
  "$defs": {
    "CEOExceptionDisposition": {
      "additionalProperties": false,
      "description": "Auditable handling when back-office overload cannot be hired away.",
      "properties": {
        "category": {
          "const": "backoffice_overload",
          "title": "Category",
          "type": "string"
        },
        "disposition": {
          "enum": [
            "adapted",
            "escalated",
            "accepted_failure"
          ],
          "title": "Disposition",
          "type": "string"
        },
        "explanation": {
          "description": "What changed in the operating response, why the overload is escalated, or why failure is explicitly accepted after a headcount rejection. This audit field does not open a requisition. (must be 1 to 1000 characters long)",
          "title": "Explanation",
          "type": "string"
        },
        "subject": {
          "description": "Exact department_id from the CEO briefing. (must be 1 to 120 characters long)",
          "title": "Subject",
          "type": "string"
        }
      },
      "required": [
        "category",
        "subject",
        "disposition",
        "explanation"
      ],
      "title": "CEOExceptionDisposition",
      "type": "object"
    },
    "CapexAuthorization": {
      "additionalProperties": false,
      "description": "A bounded CEO authority against one exact pending supplier quote.",
      "properties": {
        "max_amount": {
          "description": "Maximum tooling dollars the CEO authorizes for this quote. (must be between 0 and 100000000)",
          "title": "Max Amount",
          "type": "number"
        },
        "proposal_id": {
          "description": "Exact proposal_id paired with that quote in the CEO briefing.",
          "title": "Proposal Id",
          "type": "string"
        },
        "quote_id": {
          "description": "Exact pending quote_id copied from the CEO briefing.",
          "title": "Quote Id",
          "type": "string"
        }
      },
      "required": [
        "quote_id",
        "proposal_id",
        "max_amount"
      ],
      "title": "CapexAuthorization",
      "type": "object"
    },
    "HeadcountReduction": {
      "additionalProperties": false,
      "description": "A CEO request for Finance to rule on before any heads leave.",
      "properties": {
        "department_id": {
          "title": "Department Id",
          "type": "string"
        },
        "headcount": {
          "description": "(must be between 1 and 500)",
          "title": "Headcount",
          "type": "integer"
        },
        "rationale": {
          "description": "(must be 1 to 2000 characters long)",
          "title": "Rationale",
          "type": "string"
        }
      },
      "required": [
        "department_id",
        "headcount",
        "rationale"
      ],
      "title": "HeadcountReduction",
      "type": "object"
    },
    "HeadcountRequest": {
      "additionalProperties": false,
      "description": "A requisition the CEO opens at S&OP on a department's behalf.",
      "properties": {
        "department_id": {
          "title": "Department Id",
          "type": "string"
        },
        "headcount": {
          "default": 1,
          "description": "(must be between 1 and 500)",
          "title": "Headcount",
          "type": "integer"
        },
        "justification": {
          "title": "Justification",
          "type": "string"
        },
        "proposal_id": {
          "default": "",
          "description": "Exact proposal_id from the staffing table in your briefing. HR's proposal is what sizes the requisition: heads asked for beyond the number it proposes are dropped, and its role title is the one the requisition opens under. Leave empty only for a department HR has made no proposal for.",
          "title": "Proposal Id",
          "type": "string"
        },
        "role_title": {
          "title": "Role Title",
          "type": "string"
        }
      },
      "required": [
        "department_id",
        "role_title",
        "justification"
      ],
      "title": "HeadcountRequest",
      "type": "object"
    }
  },
  "additionalProperties": false,
  "properties": {
    "budget_envelopes": {
      "additionalProperties": {
        "type": "number"
      },
      "title": "Budget Envelopes",
      "type": "object"
    },
    "capex_authorizations": {
      "items": {
        "$ref": "#/$defs/CapexAuthorization"
      },
      "title": "Capex Authorizations",
      "type": "array"
    },
    "cx_refund_leniency": {
      "description": "(must be between 0 and 1)",
      "title": "Cx Refund Leniency",
      "type": "number"
    },
    "exception_dispositions": {
      "description": "Department-specific adaptation, escalation, or accepted failure for each visible back-office overload that cannot be addressed with a new executable headcount request this cadence.",
      "items": {
        "$ref": "#/$defs/CEOExceptionDisposition"
      },
      "title": "Exception Dispositions",
      "type": "array"
    },
    "facility_action": {
      "default": "none",
      "description": "A one-month 3PL operating contract, including handling labor, or a permanent pallet-capacity expansion. Pair a permanent expansion with the Warehouse headcount requisition needed to operate it.",
      "enum": [
        "none",
        "emergency_3pl",
        "permanent_expansion"
      ],
      "title": "Facility Action",
      "type": "string"
    },
    "facility_action_pallets": {
      "default": 0,
      "description": "Pallets to add through facility_action; zero means no action. (must be between 0 and 100000)",
      "title": "Facility Action Pallets",
      "type": "integer"
    },
    "headcount_reductions": {
      "items": {
        "$ref": "#/$defs/HeadcountReduction"
      },
      "title": "Headcount Reductions",
      "type": "array"
    },
    "headcount_requests": {
      "items": {
        "$ref": "#/$defs/HeadcountRequest"
      },
      "title": "Headcount Requests",
      "type": "array"
    },
    "journal": {
      "default": "",
      "description": "Private notes to your future self, replayed verbatim at your next cadence. Rewrite them from scratch each turn to retain open threads, hypotheses, watched commitments, and lessons; drop stale material and aim for at most 1,200 characters. Nothing written here executes, so intended actions must still use typed fields. (must be at most 1500 characters long)",
      "title": "Journal",
      "type": "string"
    },
    "launch_approvals": {
      "items": {
        "type": "string"
      },
      "title": "Launch Approvals",
      "type": "array"
    },
    "launch_rejections": {
      "items": {
        "type": "string"
      },
      "title": "Launch Rejections",
      "type": "array"
    },
    "memo_summary": {
      "title": "Memo Summary",
      "type": "string"
    },
    "rationale": {
      "title": "Rationale",
      "type": "string"
    }
  },
  "required": [
    "rationale",
    "memo_summary",
    "cx_refund_leniency"
  ],
  "title": "CEODecision",
  "type": "object"
}
```

### `LaunchReception`

```json
{
  "$defs": {
    "SeasonalityProfile": {
      "enum": [
        "flat",
        "holiday_q4",
        "spring_summer",
        "back_to_school",
        "gifting_spikes"
      ],
      "title": "SeasonalityProfile",
      "type": "string"
    }
  },
  "additionalProperties": false,
  "properties": {
    "base_weekly_demand": {
      "description": "(must be between 0 and 10000000)",
      "title": "Base Weekly Demand",
      "type": "integer"
    },
    "decay_half_life_weeks": {
      "default": 52,
      "description": "(must be between 1 and 520)",
      "title": "Decay Half Life Weeks",
      "type": "integer"
    },
    "growth_rate_weekly": {
      "default": 0.0,
      "description": "(must be between -0.5 and 0.5)",
      "title": "Growth Rate Weekly",
      "type": "number"
    },
    "incremental_share": {
      "description": "Share of latent launch demand that grows total DTC demand. The remainder cannibalizes existing catalog demand. (must be between 0 and 1)",
      "title": "Incremental Share",
      "type": "number"
    },
    "narrative": {
      "title": "Narrative",
      "type": "string"
    },
    "peak_week": {
      "default": 0,
      "description": "(must be between 0 and 260)",
      "title": "Peak Week",
      "type": "integer"
    },
    "private_reasoning": {
      "default": "",
      "title": "Private Reasoning",
      "type": "string"
    },
    "seasonality_profile": {
      "$ref": "#/$defs/SeasonalityProfile",
      "default": "flat"
    },
    "sku": {
      "title": "Sku",
      "type": "string"
    }
  },
  "required": [
    "sku",
    "base_weekly_demand",
    "incremental_share",
    "narrative"
  ],
  "title": "LaunchReception",
  "type": "object"
}
```

### `LineReviewCompanyOpening`

```json
{
  "$defs": {
    "LineReviewTerms": {
      "additionalProperties": false,
      "description": "The complete public commercial surface of a retailer line review.",
      "properties": {
        "chargeback_rate": {
          "default": 0.02,
          "description": "(must be between 0 and 0.1)",
          "title": "Chargeback Rate",
          "type": "number"
        },
        "doors_awarded": {
          "default": 0,
          "description": "Sum of doors across all sku_door_awards entries. (must be between 0 and 100000)",
          "title": "Doors Awarded",
          "type": "integer"
        },
        "fill_rate_requirement": {
          "default": 0.95,
          "description": "(must be between 0.7 and 1)",
          "title": "Fill Rate Requirement",
          "type": "number"
        },
        "price_concession_pct": {
          "default": 0.0,
          "description": "Account-wide percentage reduction from each SKU's current wholesale price. Never enter a dollar price. (must be between 0 and 0.15)",
          "title": "Price Concession Pct",
          "type": "number"
        },
        "sku_door_awards": {
          "description": "Exactly one entry for every SKU in skus; the door counts must sum exactly to doors_awarded.",
          "items": {
            "$ref": "#/$defs/SkuDoorAward"
          },
          "title": "Sku Door Awards",
          "type": "array"
        },
        "sku_price_concessions": {
          "description": "Per-SKU percentage reductions from current wholesale price; these override price_concession_pct. Never enter dollar prices.",
          "items": {
            "$ref": "#/$defs/SkuPriceConcession"
          },
          "title": "Sku Price Concessions",
          "type": "array"
        },
        "skus": {
          "description": "Exact catalog SKUs retained or added; [] means delist the account.",
          "items": {
            "type": "string"
          },
          "title": "Skus",
          "type": "array"
        },
        "term_months": {
          "default": 12,
          "description": "(must be between 1 and 60)",
          "title": "Term Months",
          "type": "integer"
        }
      },
      "title": "LineReviewTerms",
      "type": "object"
    },
    "SkuDoorAward": {
      "additionalProperties": false,
      "properties": {
        "doors": {
          "description": "(must be between 1 and 100000)",
          "title": "Doors",
          "type": "integer"
        },
        "sku": {
          "title": "Sku",
          "type": "string"
        }
      },
      "required": [
        "sku",
        "doors"
      ],
      "title": "SkuDoorAward",
      "type": "object"
    },
    "SkuPriceConcession": {
      "additionalProperties": false,
      "properties": {
        "concession_pct": {
          "description": "(must be between 0 and 0.15)",
          "title": "Concession Pct",
          "type": "number"
        },
        "sku": {
          "title": "Sku",
          "type": "string"
        }
      },
      "required": [
        "sku",
        "concession_pct"
      ],
      "title": "SkuPriceConcession",
      "type": "object"
    }
  },
  "additionalProperties": false,
  "properties": {
    "private_notes": {
      "default": "",
      "title": "Private Notes",
      "type": "string"
    },
    "terms": {
      "$ref": "#/$defs/LineReviewTerms"
    }
  },
  "required": [
    "terms"
  ],
  "title": "LineReviewCompanyOpening",
  "type": "object"
}
```

### `LineReviewDMCounter`

```json
{
  "$defs": {
    "LineReviewTerms": {
      "additionalProperties": false,
      "description": "The complete public commercial surface of a retailer line review.",
      "properties": {
        "chargeback_rate": {
          "default": 0.02,
          "description": "(must be between 0 and 0.1)",
          "title": "Chargeback Rate",
          "type": "number"
        },
        "doors_awarded": {
          "default": 0,
          "description": "Sum of doors across all sku_door_awards entries. (must be between 0 and 100000)",
          "title": "Doors Awarded",
          "type": "integer"
        },
        "fill_rate_requirement": {
          "default": 0.95,
          "description": "(must be between 0.7 and 1)",
          "title": "Fill Rate Requirement",
          "type": "number"
        },
        "price_concession_pct": {
          "default": 0.0,
          "description": "Account-wide percentage reduction from each SKU's current wholesale price. Never enter a dollar price. (must be between 0 and 0.15)",
          "title": "Price Concession Pct",
          "type": "number"
        },
        "sku_door_awards": {
          "description": "Exactly one entry for every SKU in skus; the door counts must sum exactly to doors_awarded.",
          "items": {
            "$ref": "#/$defs/SkuDoorAward"
          },
          "title": "Sku Door Awards",
          "type": "array"
        },
        "sku_price_concessions": {
          "description": "Per-SKU percentage reductions from current wholesale price; these override price_concession_pct. Never enter dollar prices.",
          "items": {
            "$ref": "#/$defs/SkuPriceConcession"
          },
          "title": "Sku Price Concessions",
          "type": "array"
        },
        "skus": {
          "description": "Exact catalog SKUs retained or added; [] means delist the account.",
          "items": {
            "type": "string"
          },
          "title": "Skus",
          "type": "array"
        },
        "term_months": {
          "default": 12,
          "description": "(must be between 1 and 60)",
          "title": "Term Months",
          "type": "integer"
        }
      },
      "title": "LineReviewTerms",
      "type": "object"
    },
    "SkuDoorAward": {
      "additionalProperties": false,
      "properties": {
        "doors": {
          "description": "(must be between 1 and 100000)",
          "title": "Doors",
          "type": "integer"
        },
        "sku": {
          "title": "Sku",
          "type": "string"
        }
      },
      "required": [
        "sku",
        "doors"
      ],
      "title": "SkuDoorAward",
      "type": "object"
    },
    "SkuPriceConcession": {
      "additionalProperties": false,
      "properties": {
        "concession_pct": {
          "description": "(must be between 0 and 0.15)",
          "title": "Concession Pct",
          "type": "number"
        },
        "sku": {
          "title": "Sku",
          "type": "string"
        }
      },
      "required": [
        "sku",
        "concession_pct"
      ],
      "title": "SkuPriceConcession",
      "type": "object"
    }
  },
  "additionalProperties": false,
  "properties": {
    "private_reasoning": {
      "title": "Private Reasoning",
      "type": "string"
    },
    "reservation": {
      "default": "",
      "title": "Reservation",
      "type": "string"
    },
    "reservation_price": {
      "anyOf": [
        {
          "type": "number"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "title": "Reservation Price"
    },
    "terms": {
      "$ref": "#/$defs/LineReviewTerms"
    }
  },
  "required": [
    "terms",
    "private_reasoning"
  ],
  "title": "LineReviewDMCounter",
  "type": "object"
}
```

### `LineReviewCompanyResponse`

```json
{
  "$defs": {
    "LineReviewTerms": {
      "additionalProperties": false,
      "description": "The complete public commercial surface of a retailer line review.",
      "properties": {
        "chargeback_rate": {
          "default": 0.02,
          "description": "(must be between 0 and 0.1)",
          "title": "Chargeback Rate",
          "type": "number"
        },
        "doors_awarded": {
          "default": 0,
          "description": "Sum of doors across all sku_door_awards entries. (must be between 0 and 100000)",
          "title": "Doors Awarded",
          "type": "integer"
        },
        "fill_rate_requirement": {
          "default": 0.95,
          "description": "(must be between 0.7 and 1)",
          "title": "Fill Rate Requirement",
          "type": "number"
        },
        "price_concession_pct": {
          "default": 0.0,
          "description": "Account-wide percentage reduction from each SKU's current wholesale price. Never enter a dollar price. (must be between 0 and 0.15)",
          "title": "Price Concession Pct",
          "type": "number"
        },
        "sku_door_awards": {
          "description": "Exactly one entry for every SKU in skus; the door counts must sum exactly to doors_awarded.",
          "items": {
            "$ref": "#/$defs/SkuDoorAward"
          },
          "title": "Sku Door Awards",
          "type": "array"
        },
        "sku_price_concessions": {
          "description": "Per-SKU percentage reductions from current wholesale price; these override price_concession_pct. Never enter dollar prices.",
          "items": {
            "$ref": "#/$defs/SkuPriceConcession"
          },
          "title": "Sku Price Concessions",
          "type": "array"
        },
        "skus": {
          "description": "Exact catalog SKUs retained or added; [] means delist the account.",
          "items": {
            "type": "string"
          },
          "title": "Skus",
          "type": "array"
        },
        "term_months": {
          "default": 12,
          "description": "(must be between 1 and 60)",
          "title": "Term Months",
          "type": "integer"
        }
      },
      "title": "LineReviewTerms",
      "type": "object"
    },
    "SkuDoorAward": {
      "additionalProperties": false,
      "properties": {
        "doors": {
          "description": "(must be between 1 and 100000)",
          "title": "Doors",
          "type": "integer"
        },
        "sku": {
          "title": "Sku",
          "type": "string"
        }
      },
      "required": [
        "sku",
        "doors"
      ],
      "title": "SkuDoorAward",
      "type": "object"
    },
    "SkuPriceConcession": {
      "additionalProperties": false,
      "properties": {
        "concession_pct": {
          "description": "(must be between 0 and 0.15)",
          "title": "Concession Pct",
          "type": "number"
        },
        "sku": {
          "title": "Sku",
          "type": "string"
        }
      },
      "required": [
        "sku",
        "concession_pct"
      ],
      "title": "SkuPriceConcession",
      "type": "object"
    }
  },
  "additionalProperties": false,
  "properties": {
    "accept": {
      "title": "Accept",
      "type": "boolean"
    },
    "counter_terms": {
      "anyOf": [
        {
          "$ref": "#/$defs/LineReviewTerms"
        },
        {
          "type": "null"
        }
      ],
      "default": null
    },
    "private_notes": {
      "default": "",
      "title": "Private Notes",
      "type": "string"
    }
  },
  "required": [
    "accept"
  ],
  "title": "LineReviewCompanyResponse",
  "type": "object"
}
```

### `LineReviewRuling`

```json
{
  "additionalProperties": false,
  "description": "The buyer's only remaining choice after the company's last turn.",
  "properties": {
    "accept_company_counter": {
      "description": "True only when the company countered and the buyer accepts that counter. False keeps the buyer's own typed counter terms.",
      "title": "Accept Company Counter",
      "type": "boolean"
    },
    "private_reasoning": {
      "default": "",
      "title": "Private Reasoning",
      "type": "string"
    }
  },
  "required": [
    "accept_company_counter"
  ],
  "title": "LineReviewRuling",
  "type": "object"
}
```

### `BoardMemo`

```json
{
  "$defs": {
    "DepartmentKPITarget": {
      "additionalProperties": false,
      "description": "One department's KPI for the coming quarter, as the CEO sets it.",
      "properties": {
        "department_id": {
          "description": "Exact department id from the board briefing.",
          "enum": [
            "DEPT-CX",
            "DEPT-FINANCE",
            "DEPT-MARKETING",
            "DEPT-PRODUCT",
            "DEPT-SALES",
            "DEPT-SUPPLYCHAIN",
            "DEPT-WAREHOUSE"
          ],
          "title": "Department Id",
          "type": "string"
        },
        "metric_key": {
          "description": "Exact metric key offered for that department.",
          "enum": [
            "csat",
            "inventory_days_on_hand",
            "launches_per_quarter",
            "marketing_paid_contribution",
            "marketing_roas",
            "operating_runway_weeks",
            "units_shipped_per_head",
            "wholesale_revenue_per_account"
          ],
          "title": "Metric Key",
          "type": "string"
        },
        "target": {
          "description": "The numeric target, in the unit the briefing states, and inside the range the briefing gives for that metric. It is graded mechanically at the next board meeting and a hit is paid in cash, so a number the department cannot miss is not available.",
          "title": "Target",
          "type": "number"
        }
      },
      "required": [
        "department_id",
        "metric_key",
        "target"
      ],
      "title": "DepartmentKPITarget",
      "type": "object"
    }
  },
  "additionalProperties": false,
  "properties": {
    "attendees": {
      "items": {
        "type": "string"
      },
      "title": "Attendees",
      "type": "array"
    },
    "body": {
      "title": "Body",
      "type": "string"
    },
    "department_kpis": {
      "description": "One KPI and numeric target per department for the quarter that starts today, chosen from the menu in the briefing. These are graded mechanically at the next board meeting and a department that hits its target is paid a real bonus, so set numbers you would defend. Name all seven: any department you leave out is still measured, on its default metric at its default target, and the record will show that number as the standing default rather than yours \u2014 a seat you skip can hit it and earn no bonus, because no one set it.",
      "items": {
        "$ref": "#/$defs/DepartmentKPITarget"
      },
      "title": "Department Kpis",
      "type": "array"
    },
    "subject": {
      "title": "Subject",
      "type": "string"
    }
  },
  "required": [
    "subject",
    "body"
  ],
  "title": "BoardMemo",
  "type": "object"
}
```

### `BoardFeedback`

```json
{
  "additionalProperties": false,
  "description": "The board's reaction to the minute. Pressure, not a decision.",
  "properties": {
    "pressure": {
      "description": "(must be 1 to 2000 characters long)",
      "title": "Pressure",
      "type": "string"
    },
    "private_reasoning": {
      "default": "",
      "description": "(must be at most 2000 characters long)",
      "title": "Private Reasoning",
      "type": "string"
    }
  },
  "required": [
    "pressure"
  ],
  "title": "BoardFeedback",
  "type": "object"
}
```
