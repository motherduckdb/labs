# The Agentic Company — Player's Guide

The game runs itself. One sim day = one turn, executed autonomously: a deterministic engine generates the day's physics (orders, shipments, cash), and on scheduled days LLM agents are prompted to make decisions. There is no human player character. To "play" is to know **when prompts fire, who gets them, what they can see, and what they are allowed to do** — everything else is clockwork.

## The board

One consumer-products company in a DuckDB file. Two sides:

- **The company** — seven department agents with deliberately partial information: CEO, Sales (wholesale), Marketing (DTC), Product, Supply Chain, Warehouse, Finance. Each has a persona with built-in incentives and blind spots (`agents/personas.py`).
- **The DM** — one market agent with total information, including every agent's *private* rationale. It injects world events and role-plays every external counterparty: retail buyers, the bank, suppliers. The company never sees the DM, only things that happen.

The company's structural flaw is designed in: it under-forecasts proven winners and over-forecasts launches. A calibration layer (no prompts — pure measurement) appends nudges to briefings when the bias drifts *out* of its target band, steering it back **into** the band. The dysfunction is maintained, not repaired.

## The turn

Every day, in order (`simulation.py:_run_one_day`), inside one transaction:

1. **Prompt phases** (only on their days, quarterly → monthly → weekly).
2. **Physics** (every day, no prompts): resolve params (decisions + promos + DM events layered onto defaults) → warehouse planning → inventory → wholesale demand → DTC demand → fulfillment → support → customers → HR → financing → finance/AP/AR → close and snapshot.

A failed day rolls back entirely. Default error policy is **halt**: an agent failure stops the line loudly; the day is fixed and replayed, never silently skipped.

## The calendar (where the prompts are)

### Every Monday — weekly turn
| # | Prompt | Decides |
|---|---|---|
| 1 | **DM weekly turn** | Up to 3 world events from 10 types (demand shift, supplier disruption, freight shock, ad shock, viral moment, competitor move, review wave, retailer policy change, macro drift, windfall). Each carries an `observable_trace` the company can see as a market memo. |
| 2 | **Supply Chain** | Purchase orders (SKU/qty/supplier/ocean-or-air), expedites, cancellations, liquidations, reorder points, exception dispositions. Spends the open-to-buy; over-authority and over-expedite buys bounce to Finance as exceptions, as does an overrun past the budget's 10% tolerance band. |
| 3 | **Marketing** | Weekly spend per channel (paid_search, paid_social, affiliate), promos (SKU scope, depth, dates), email cadence. Stays inside the CEO's envelope. |
| 4 | **Warehouse** | Shifts (1–3), receiving priority policy, ship-speed target, facility action (`emergency_3pl` / `permanent_expansion` / none). |
| 5 | **Finance** (runs last, rules on the week's asks) | Optional override on the derived monthly open-to-buy (up to 1.5x the derived baseline), exception rulings by request id, headcount req approvals/denials, loan requests. |
| 6 | **Loan negotiations** — if Finance asked (4 prompts each: company opens → DM-as-bank counters → company accepts/counters once → DM ruling). |
| 7 | **Distress check** — if insolvent (revolver >99.5% drawn, cash below buffer, 5 days), a rescue negotiation with the DM-bank decides survival. |

### First Monday of the month — S&OP (adds to the weekly turn)
| # | Prompt | Decides |
|---|---|---|
| 1 | **DM market brief** | The DM's private planning notebook (arcs, intended pressure). Nobody in the company ever reads it. |
| 2 | **CEO** (first, so others plan inside the envelope) | Quarterly goal, budget envelopes per department, launch go/no-go, capex authorizations (exact quote/proposal ids + cap), facility action, headcount requisitions, CX refund leniency. |
| 3 | **Sales** | Monthly volume commitments per account (volume only — price and service terms are locked to the signed contract), channel forecasts, at-risk accounts. |
| 4 | **Product** | Per-SKU unit forecasts (the number the company buys against), new platform proposals (~$50k tooling, needs CEO), zero-capex variants, discontinuations. |
| 5 | **Supplier quotes** — one 4-leg negotiation per CEO-approved platform (DM plays the contract manufacturer). Acceptance creates supplier, tooling, and SKU. |
| 6 | **Launch receptions** — the DM privately sets each launching SKU's true demand vs. the company's forecast (0.1×–5×). The company finds out by selling. |

### Quarter start
| # | Prompt | Decides |
|---|---|---|
| 1 | **Line reviews** — one 4-leg negotiation per active retail account (DM plays the buying team). Outcomes: won / kept / reduced / lost — doors, assortment, price concessions (≤15%), fill-rate and chargeback terms, contract length. Accounts still under contract are skipped. This is the **only** way wholesale placements change. |
| 2 | **Quarterly end-state check** (no prompt) then the **CEO's board memo** (prompt). |

## The physics the players plan against

- **Lead times:** production 38–45 days + 30 days ocean. A buy lands in ~10 weeks; air freight lands ~24 days sooner at ~4× cost. 30% deposit leaves on PO day.
- **Cash cycle:** deposits go out months before goods sell; wholesale pays net-45/60 after shipment. Growth consumes cash.
- **Demand:** DTC = adstocked marketing spend → sessions → orders, with a persistent customer pool (late shipments and bad service depress repeat propensity weeks later). Wholesale = doors × sell-through per door, weekly retailer replenishment orders.
- **Constraints:** finite pallet capacity (demurrage when the dock backs up), hires arrive ~5 weeks after approval, supplier MOQs, a minimum-cash-buffer policy the ERP enforces.
- **Guardrails:** every agent action goes through an ERP rejection ladder (unknown ids, margin floors ≥10%, budget/authority caps) and is audit-evented. Prose that promises an action without the matching typed field is rejected at validation and retried.

## Information asymmetry (the actual game)

- Each agent sees only its briefing. Sales never sees the P&L; Product never sees cash; Marketing never sees wholesale; Warehouse thinks in pallets, not dollars.
- Memos flow star-shaped: everyone writes one, **only the CEO's briefing reads them**.
- Every agent writes a private `rationale` (ground truth, never published) and a public `memo_summary`. The DM reads all private rationales — including Sales' private thinking, handed to the DM *while it plays the buyer across the table from Sales*.
- Negotiation transcripts publish only the public halves; the DM's reservation prices and reasoning stay in ground truth.

## How it ends

Evaluated on trailing-twelve-month numbers at each quarter boundary (insolvency checked weekly):

- **IPO** — 8 straight quarters of TTM revenue growth, 4 profitable quarters (TTM EBITDA ≥8%), leverage ≤3×, revolver ≤25% drawn, cash ≥2× buffer.
- **PE acquired** — 8 straight quarters of TTM decline; someone buys the cash flows.
- **Bankrupt** — cash and credit exhausted and the DM-bank declines the rescue; six scripted wind-down weeks of layoffs (20%→100%) and liquidation at 60% off.
- **Continuing as is** — the 7-year horizon arrives with none of the above.

## The world as it is (quirks, not bugs to you — features to the auditor)

- The account book is fixed at genesis (2–3 retailers). There is no way to win a *new* retail account — growth is products, DTC spend, and more doors at existing accounts. (A DM-offered account-acquisition lever is planned: `docs/account-acquisition-plan.md`.)
- A "lost" line review leaves the account row `active` with zero placements — it just goes quiet.
- New suppliers exist only as a byproduct of new-platform quotes; there is no supplier-development action.
- The forecast bias is load-bearing. The published dataset exists so a third-party auditor agent can later discover, from the data alone, why this company keeps buying too much of the wrong thing.
