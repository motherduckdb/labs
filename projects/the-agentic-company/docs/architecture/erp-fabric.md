# ERP Fabric Architecture Contract

Status: authoritative

Ratified: 2026-07-28

Applies to: the simulation engine, agent decision surfaces, DuckDB timelines,
and published analytical replicas

This document is the architectural contract for the ERP fabric. The
[ERP fabric plan](../erp-fabric-plan.md) remains the planning history and
migration sequence; where the two documents differ, this contract governs the
implemented system.

## Decision

The simulation runs on an in-process, modular ERP backed by one DuckDB database
per timeline.

- Master data, current-state business documents, and declared operational
  balance records are authoritative.
- `finance.gl_entries` is the financial source of truth.
- Agents set effective-dated policies or submit discrete business commands.
- Deterministic physics and the calendar emit physical or scheduled events.
- A document's sole workflow owner validates and applies every lifecycle
  transition.
- Related document, inventory, capacity, material-audit, and accounting effects
  commit in the same simulated-day transaction.
- `workflow.events` is a small, append-only public causal spine. It is not a
  duplicate transaction store.
- Private model rationale and hidden market causes stay in `ground_truth`.
- Analytical snapshots, KPIs, dashboards, statements, and MotherDuck copies
  are projections, never workflow authority. A table named "snapshot" is not
  rebuildable merely because of its name.

This is a hybrid transactional model, not event sourcing and not a generic
command bus.

## Value gate

Every table, command, event, transition, posting, projection, and abstraction
must do at least one of the following:

1. make business causality clearer;
2. prevent an impossible world state;
3. improve an agent's next decision.

If it does none of the three, it does not belong in the fabric. Every
implementation change must name the causal question it answers, the invalid
state it prevents, or the decision it improves.

## Vocabulary

| Term | Meaning |
| --- | --- |
| Master | Authoritative identity, relationship, or standing terms used by workflows. |
| Document | Authoritative business record with an identity, economic meaning, or lifecycle. Document lines and operational execution records are included. |
| Operational state | Authoritative physical or counterparty balance carried between simulation periods when no complete movement ledger exists. |
| Material audit | Append-only evidence needed to explain a material decision, outcome, exception, communication, or financial effect. |
| Private causality | Simulation control state, hidden market causes, model inputs/outputs, rationale, and diagnostics that cannot be published. |
| Projection | Rebuildable read model, summary, snapshot, statement, or analytical replica. It cannot authorize or perform a transition. |
| Policy | Effective-dated rule that influences later execution, such as a cash buffer or target days of supply. |
| Business command | A discrete actor intent that receives an accepted, rejected, or pending outcome. |
| Physical event | Deterministic observation from the simulated world, such as production completion or receipt. |
| Scheduled event | Calendar-driven occurrence, such as a due date or depreciation run. |
| Workflow owner | The sole module allowed to transition a document's lifecycle state. |
| Participant | Actor or module that requests, authorizes, observes, or supplies facts without owning the state. |

The classification is by authority, not by schema name or the presence of
`sim_date`. A row with `sim_date` may still be mutable. A published table may
still be only a projection.

## System-of-record rules

### Commands are not facts

An intent becomes an operational fact only after its workflow accepts it.
Normal business rejection is data and must have a stable reason code.
Programming errors, invalid references, illegal transitions, duplicate
effects, negative physical quantities, or unbalanced journals abort the day.

### Documents own state

Departments do not own lifecycle fields. Each document type has one workflow
owner; participants may request or authorize transitions only through that
owner.

### Workflows are document graphs

A purchase request, purchase order, container, receipt, bill, and payment are
separate documents. An order, allocation, shipment, invoice, receipt, return,
chargeback, and refund are also separate documents. No cross-document
"overall status" may substitute for their individual state.

### Operational and financial effects are atomic

The simulated day is the transaction boundary. A transition and all of its
inventory, capacity, audit, and ledger consequences either commit together or
none commit.

### Journals have real provenance

Every material journal identifies the owning business document and its
proximate cause: command, policy, physical event, or schedule. A journal does
not require a fabricated agent command.

### Replay is idempotent

Replaying a day or resubmitting an identity-bearing command cannot duplicate a
document, inventory movement, material event, payment, receipt, or journal.
Identifiers are deterministic within `run_id` and `sim_date`.

### Projections cannot become authority

Physics and workflows read masters, documents, the ledger, and private control
state. They do not make decisions from MotherDuck, daily statements, KPIs, or
snapshots when an authoritative record exists.

## Complete table classification

The inventory below covers all 62 tables declared by
`src/agentic_company/db/schema.sql`, including the procure-to-pay and
order-to-cash fabric additions, plus the runtime-managed `sim.publish_log` for
63 tables in a live timeline.

Publishing modes describe the current publisher:

- **incremental** means append-only rows with `sim_date` are copied after the
  target watermark;
- **full refresh** means the target table is transactionally replaced because
  rows mutate or the table has no `sim_date`;
- **private** means the table never leaves the local timeline.

### Catalog and customer masters

| Table | Class | Authority and owner | Publish mode |
| --- | --- | --- | --- |
| `catalog.products` | Master | Product identity and current lifecycle attributes; Product lifecycle owns status. | Full refresh |
| `catalog.skus` | Master | Sellable SKU identity, economics, and supplier relationship; Product lifecycle owns active state. | Full refresh |
| `catalog.suppliers` | Master | Supplier identity and standing commercial/operating terms; Procure-to-pay consumes it, Commercial lifecycle changes negotiated terms. | Full refresh |
| `catalog.tooling_assets` | Document | Tooling asset register; Capital asset lifecycle owns status and capitalization. | Full refresh |
| `dtc.customers` | Master | Customer identity and current relationship attributes; Customer master owner maintains it. Lifetime metrics are denormalized convenience fields, not separate authority. | Full refresh |
| `dtc.customer_experience_effects` | Material audit | Immutable, observable delivery, return, and service effects on repeat propensity; Customer master consumes them and Order-to-cash or Case operations owns each source effect. | Incremental |
| `wholesale.retail_accounts` | Master | Retail account identity and standing terms; Commercial lifecycle owns status and negotiated terms. | Full refresh |
| `hr.departments` | Master | Department, cost-center, and current capacity identity; Hire-to-pay owns headcount changes. | Full refresh |

### Commercial and order-to-cash records

| Table | Class | Authority and owner | Publish mode |
| --- | --- | --- | --- |
| `dtc.orders` | Document | DTC order header; Order-to-cash owns status. | Full refresh |
| `dtc.order_items` | Document | Immutable DTC order lines; Order-to-cash owns creation. | Incremental |
| `dtc.returns` | Document | DTC return request, receipt, and resolution lifecycle; Order-to-cash owns status. Legacy rows without lifecycle fields remain transitional. | Full refresh |
| `dtc.web_sessions_daily` | Projection | Daily acquisition and conversion read model produced by demand physics. | Incremental |
| `wholesale.line_reviews` | Document | Retailer review and award record; Commercial lifecycle owns the outcome. | Incremental |
| `wholesale.placements` | Document | Account/SKU placement agreement; Commercial lifecycle owns status. | Full refresh |
| `wholesale.wholesale_orders` | Document | Wholesale order header; Order-to-cash owns status and shipped quantity. | Full refresh |
| `wholesale.wholesale_order_items` | Document | Immutable wholesale order lines; Order-to-cash owns creation. | Incremental |
| `wholesale.wholesale_shipments` | Document | Wholesale shipment execution record; Order-to-cash owns creation. | Incremental |
| `wholesale.chargebacks` | Document | Retailer deduction/dispute record; Order-to-cash owns resolution. Legacy rows without lifecycle fields remain transitional. | Full refresh |
| `wholesale.retail_sellthrough_weekly` | Operational state | Retailer shelf stock is carried between weeks and mutated by sell-through and wholesale receipts; Order-to-cash owns the balance until a complete retailer movement ledger exists. | Full refresh |
| `ops.order_allocations` | Document | Inventory reservation belonging to one order line and at most one shipment; Order-to-cash owns status. | Full refresh |
| `ops.outbound_shipments` | Document | Channel-neutral planned, shipped, delivered, or cancelled physical shipment line; Order-to-cash owns status. | Full refresh |
| `finance.ar_invoices` | Document | Customer invoice and open balance; Order-to-cash owns status. | Full refresh |
| `finance.customer_receipts` | Document | DTC capture, wholesale collection, or compensating receipt reversal; Order-to-cash owns status. | Full refresh |
| `finance.customer_credits` | Document | Cash refund, AR credit, or compensating reversal tied to an authorized source; Order-to-cash owns status. | Full refresh |
| `finance.o2c_journal_links` | Material audit | Immutable document-to-batch-journal bridge with signed account deltas; Order-to-cash owns creation. | Incremental |

### Procure-to-pay and operations records

| Table | Class | Authority and owner | Publish mode |
| --- | --- | --- | --- |
| `ops.po_requests` | Document | Purchase request, ruling, and release reference; Procure-to-pay owns status. | Full refresh |
| `ops.purchase_orders` | Document | Supplier commitment and production/transit state; Procure-to-pay owns status. | Full refresh |
| `ops.inbound_containers` | Document | Inbound logistics unit and arrival/discharge state; Procure-to-pay owns status. | Full refresh |
| `ops.po_receipts` | Document | Immutable receiving record; Procure-to-pay owns creation. | Incremental |
| `finance.ap_bills` | Document | Supplier/freight bill and open balance; Procure-to-pay owns status. | Full refresh |
| `finance.ap_payments` | Document | Immutable supplier payment child record; Procure-to-pay owns creation and any compensating reversal. | Incremental |
| `ops.inventory_snapshots` | Operational state | The latest row is the next day's authoritative opening stock balance. Inventory and fulfillment workflows own its physical effects until a complete inventory movement ledger exists. | Incremental |
| `ops.warehouse_shifts` | Projection | Daily capacity, throughput, utilization, and labor read model. | Incremental |

### Marketing, service, people, and treasury records

| Table | Class | Authority and owner | Publish mode |
| --- | --- | --- | --- |
| `marketing.ad_spend_daily` | Projection | Daily channel delivery, spend, and attribution read model; Campaign operations produces it. | Incremental |
| `marketing.campaigns` | Document | Campaign commitment and lifecycle; Campaign operations owns status and spend commitment. | Full refresh |
| `marketing.email_sends` | Document | Marketing execution/delivery record; Campaign operations owns creation. | Incremental |
| `cx.support_tickets` | Document | Service case and refund consequence; Case operations owns status. | Full refresh |
| `cx.csat_responses` | Document | Immutable customer service observation; Case operations owns creation. | Incremental |
| `hr.headcount_monthly` | Projection | Month-end workforce and cost summary. | Full refresh |
| `hr.requisitions` | Document | Hiring request, ruling, and fulfillment; Hire-to-pay owns status. | Full refresh |
| `hr.payroll_runs` | Document | Payroll obligation/execution record; Hire-to-pay owns creation. | Incremental |
| `finance.debt_facilities` | Document | Financing contract, draw, balance, and lifecycle; Treasury owns status and balance. | Full refresh |
| `finance.capex` | Document | Capital asset and depreciation register; Capital asset lifecycle owns it. | Full refresh |

### Financial, communication, and planning records

| Table | Class | Authority and owner | Publish mode |
| --- | --- | --- | --- |
| `finance.gl_entries` | Material audit | Immutable journal lines and financial source of truth; Posting service owns creation. | Incremental |
| `finance.pnl_daily` | Projection | Daily income-statement read model derived from the ledger. | Incremental |
| `finance.cash_daily` | Projection | Daily cash-flow and liquidity read model derived from the ledger and facilities. | Incremental |
| `finance.kpi_daily` | Projection | Daily cross-domain KPI read model. | Incremental |
| `comms.memos` | Material audit | Public business communication and decision summary; Communications recorder owns creation. | Incremental |
| `comms.negotiation_transcripts` | Material audit | Public negotiation transcript and observable outcome; Negotiation recorder owns creation. | Incremental |
| `comms.board_minutes` | Material audit | Board deliberation and ruling record; Governance owns creation. | Incremental |
| `comms.forecasts` | Document | Versioned planning document submitted by an agent; Planning document owner owns creation. | Incremental |

### Private control and causality

| Table | Class | Authority and owner | Publish mode |
| --- | --- | --- | --- |
| `ground_truth.decisions` | Private causality | Raw agent decision payload, rationale, and model linkage. | Private |
| `ground_truth.dm_events` | Private causality | Hidden market event definition and narrative cause. | Private |
| `ground_truth.dm_negotiations` | Private causality | Hidden counterparty reasoning and reservation position. | Private |
| `ground_truth.dm_market_briefs` | Private causality | Hidden market-agent planning context. | Private |
| `ground_truth.params_daily` | Private causality | Resolved daily control parameters and their hidden sources. | Private |
| `ground_truth.forecast_calibration` | Private causality | Evaluator calibration and agent nudge state. | Private |
| `ground_truth.llm_calls` | Private causality | Model requests, responses, errors, usage, and latency. | Private |
| `sim.state` | Private causality | Timeline identity, lineage, seed, date, phase, and company profile. | Private |
| `sim.schema_fallbacks` | Private causality | Provider capability memo used by the model adapter. | Private |
| `sim.run_log` | Private causality | Operational diagnostics and sanity findings. It is not the business audit. | Private |
| `sim.publish_log` | Private causality | Runtime-created publishing diagnostics used by `sim status`; not declared in `schema.sql`. | Private |

### ERP material audit

| Table | Class | Authority and owner | Publish mode |
| --- | --- | --- | --- |
| `workflow.events` | Material audit | Sanitized decisions, outcomes, exceptions, handoffs, and consequential transitions. Each workflow owns its event vocabulary; the audit helper owns append semantics. | Incremental |

The table classification is a required schema-review checklist. Adding or
changing a table requires updating this inventory and its explicit publish
mode.

## Lifecycle ownership

Ownership is exclusive. A participant may supply a command, approval, policy,
or physical observation but cannot directly assign another owner's lifecycle
fields.

| Document or fact | Sole owner | Participants |
| --- | --- | --- |
| Product proposal, approval, product status, SKU active state | Product lifecycle | Product, CEO, Supply Chain, Finance |
| Tooling asset and capital asset | Capital asset lifecycle | Product, Finance, supplier |
| Supplier terms | Commercial lifecycle | Supply Chain, Finance, supplier/market |
| Retail account terms, line review, placement | Commercial lifecycle | Sales, retailer/market, Finance |
| DTC order and order line | Order-to-cash | Demand physics, customer/market |
| Wholesale order | Order-to-cash | Sales, retailer/market |
| Allocation, outbound shipment, customer invoice, customer receipt | Order-to-cash | Warehouse, Finance, payment physics |
| Return, chargeback, refund, credit | Order-to-cash | Customer/retailer, Case operations, Finance |
| Purchase request, purchase order | Procure-to-pay | Supply Chain, Finance, supplier/market |
| Container, receipt, supplier/freight bill, supplier payment | Procure-to-pay | Supplier/market, Warehouse, Finance |
| Campaign and marketing execution | Campaign operations | Marketing, Finance |
| Support ticket and service resolution | Case operations | Customer/market, CX physics, Finance policy |
| Hiring requisition, hire, payroll obligation, payroll payment | Hire-to-pay | CEO, department heads, Finance, HR physics |
| Debt facility, draw, repayment | Treasury | Finance, bank/market |
| General-ledger journal | Posting service | Every workflow |
| Forecast | Planning document owner | Authoring role, S&OP |
| Memo and negotiation transcript | Communications recorder | Agents, counterparties |
| Board minutes and end-state ruling | Governance | Board/CEO, Finance, market |
| Inventory, capacity, financial, and KPI projections | Projection owner at engine close | Every contributing workflow |
| Timeline state, hidden events, resolved parameters, model records | Simulation control plane | Agent runtime, market runtime |

No direct SQL update to a lifecycle field is permitted outside the sole owner
after that document is migrated. A migration deletes the replaced mutation path
in the same change.

## Material audit contract

`workflow.events` answers:

> What did the company attempt, what happened, who or what caused it, and which
> business document changed?

It must contain stable event identity, `run_id`, `sim_date`, workflow and event
type, actor, causal source, correlation, document identity, transition,
outcome, reason code, sanitized detail, and creation time.

| Field | Contract |
| --- | --- |
| `event_id` | Caller-supplied deterministic primary key; an exact replay is a no-op and a changed payload under the same ID is a collision. |
| `run_id`, `sim_date` | Required timeline provenance; `run_id` comes from `sim.state`. |
| `workflow`, `event_type` | Required workflow-local vocabulary; there is no universal event registry. |
| `actor_type`, `actor_id` | Required observable actor identity. |
| `causation_type`, `causation_id` | Required proximate cause; supported semantic kinds are command, policy, physical event, and schedule. |
| `correlation_id` | Required end-to-end workflow instance or decision chain. |
| `document_type`, `document_id` | Required authoritative document affected. |
| `from_status`, `to_status` | Nullable because a rejection or exception may not transition state. |
| `outcome`, `reason_code` | Required outcome and optional stable reason. |
| `detail` | Nullable canonical JSON; private fields are rejected or removed before insertion. |
| `created_at` | Required append time, defaulted by DuckDB. |

The private control plane answers:

> Why did the model or hidden market choose to cause it?

Public material events never contain chain-of-thought, unrestricted model
payloads, reservation prices, hidden event definitions, or private rationale.

An audit row is justified only by a named question:

| Material event | Question it makes answerable |
| --- | --- |
| Purchase requested | What did Supply Chain ask the company to commit to? |
| Purchase approved or denied | Why was the buy permitted or refused, and by whom? |
| Purchase release blocked | Why did an approved buy still fail to become a PO? |
| Purchase released | Which approved request created this supplier commitment? |
| Supplier schedule exception | Why did expected availability move after commitment? |
| Receipt blocked or partial | Why did goods at the dock fail to become available stock? |
| Supplier payment deferred | Why did a due bill remain unpaid? |
| Allocation shortfall | Why could accepted demand not be promised or shipped? |
| Shipment delayed or cancelled | Why did fulfillment miss its promise? |
| Refund approved or denied | Why did the company return or retain customer cash? |
| Chargeback opened, disputed, or resolved | Why did invoiced revenue fail to become cash? |

Routine order creation, ordinary shipment completion, daily depreciation,
ordinary receipt, and routine payment need no event when their authoritative
document and journal already answer the question. Exceptions and material
decisions do.

## Procure-to-pay contract

Procure-to-pay crosses agent authority, supplier physics, inventory, warehouse
capacity, liquidity, AP, cash, and the ledger. It is the first vertical slice.

### Document graph

```mermaid
flowchart LR
    PR["Purchase request"] -->|"0..1 approved release"| PO["Purchase order"]
    PO -->|"0..many production lots"| C["Container"]
    C -->|"1..many partial receipts"| R["Receipt"]
    PO -->|"0..many goods bills"| GB["Goods bill"]
    C -->|"0..many freight / accessorial bills"| FB["Freight bill"]
    GB -->|"0..many, not above open balance"| P["Supplier payment"]
    FB -->|"0..many, not above open balance"| P
```

### Cardinalities and identity

- A purchase request belongs to one requested SKU, supplier, quantity, mode,
  and need-by date.
- A request may be denied without a PO or release at most one PO.
- Every migrated PO has exactly one originating request. Mechanical
  replenishment creates an automatically ruled request before release; it does
  not bypass the document graph.
- A PO may create zero containers when cancelled, or one or more containers.
  The first procure-to-pay policy emits at most one container per PO, but that
  implementation limit is not a one-to-one domain constraint.
- A container belongs to exactly one PO and may be received in one or more
  receipts.
- A receipt belongs to exactly one container and one PO. Cumulative good plus
  damaged receipt quantity cannot exceed the container's shipped quantity.
- A goods bill belongs to one PO. Freight, demurrage, and other accessorial
  bills identify the relevant PO or container.
- A bill may have zero or more payment records. Payment sum cannot exceed its
  amount.
- Request, PO, container, receipt, bill, payment, audit event, and journal
  identities are deterministic and unique within the timeline.

`finance.ap_payments` supplies first-class immutable payment identity. The
aggregate `amount_paid`, `paid_date`, and `status` on `finance.ap_bills` are a
current-state summary and must equal the sum and resulting state of their child
payments. Existing timelines that predate payment rows may retain a
compatibility balance until migrated, but new payments always create a child
document.

### States

| Document | Legal states and transitions |
| --- | --- |
| Purchase request | `pending -> approved \| denied`; `approved -> released`; terminal: `denied`, `released` |
| Purchase order | `in_production -> in_transit \| cancelled`; `in_transit -> received`; terminal: `received`, `cancelled` |
| Container | `in_transit -> arrived -> discharged`; terminal: `discharged` |
| Receipt | Immutable after posting; corrections use a new adjustment document, never an in-place quantity rewrite. |
| Bill | `open -> partially_paid -> paid`; `open -> paid`; terminal: `paid` |
| Payment | Immutable after posting; reversal uses a new compensating document and journal. |

Document states advance independently. For example, an arrived container does
not imply a received PO, and a received PO does not imply a paid bill.

### Commands, physical events, and results

| Input | Kind | Result |
| --- | --- | --- |
| `RequestPurchase` | Business command | Pending or within-authority approved request, or stable rejection |
| `ApprovePurchaseRequest` | Business command | Approved request or authority/liquidity rejection |
| `DenyPurchaseRequest` | Business command | Denied request and reason |
| `PaySupplierBill` | Business command or effective payment policy | Payment, pending liquidity exception, or rejection |
| `ProductionCompleted` | Physical event | Container(s), bills, PO transit transition |
| `ContainerArrived` | Physical event | Container arrival transition |
| `GoodsReceived` | Physical event | Receipt, inventory effect, container/PO transition |
| `BillBecameDue` | Scheduled event | Routes the bill to payment policy, producing a posted payment or deferred exception |

### Hard invariants and enforcement points

| Invariant | Enforcement |
| --- | --- |
| Supplier and SKU exist and are active | Before request acceptance and again before PO release |
| Positive quantity and non-negative cost/balance | Before every document mutation |
| Request releases at most one PO | Deterministic identity plus uniqueness check before release |
| Production respects the minimum window | Before `ProductionCompleted` |
| Container quantity does not exceed its PO | Before container creation |
| Cumulative receipts do not exceed shipped quantity | Before each receipt |
| Inventory receipt occurs exactly once | Receipt identity and inventory mutation in one transaction |
| Payment does not exceed open balance | Before each payment |
| Paid bill cannot be paid again | Bill state check before payment |
| Deposit, in-transit inventory, AP, freight, cash, and physical quantities reconcile | Workflow pre-commit checks and journal assertions |
| Audit and journal provenance reference real documents and causal sources | Before day commit |

P2P enforces this contract in two layers. Sole-owner handlers reject illegal
transitions, references, quantities, replay collisions, and missing causes as
they write. Before commit, a compact reconciler checks the facts that span
handlers or persisted batches: receipt/container/PO totals and terminal state,
inventory-in-transit, AP payment children and bill state, exact payment journal
provenance, carrier-manifest bill and accrual equality, and supplier-deposit
balances. The exhaustive `assert_consistent` scan remains available for
operator audits through `sim audit`; the daily gate does not duplicate
handler-local proofs. Supplier-schedule rewind recomputes the prior schedule
from the PO baseline and prior effective parameters, so public audit-detail
redaction cannot change operational replay.

### Posting matrix

Accounts below use the current chart of accounts. "No posting" is deliberate:
an approval changes authority or commitment, not the financial ledger.

| Transition | Debit | Credit | Document provenance |
| --- | --- | --- | --- |
| Request submitted, approved, or denied | No posting | No posting | Purchase request and command outcome |
| PO released with deposit | Supplier Deposits (`1300`) | Cash (`1000`) | Purchase order; request/approval cause |
| Production completed and goods shipped | Inventory In Transit (`1250`) | Supplier Deposits (`1300`) for applied deposit; Accounts Payable (`2000`) for balance | Purchase order and goods bill; physical event |
| Inbound freight billed | Inbound Freight Ocean/Air (`6310`/`6311`) | Accounts Payable (`2000`) | Freight bill; production/shipment event |
| Goods received | Inventory (`1200`) for good units; Inventory Shrinkage (`5100`) for damaged units | Inventory In Transit (`1250`) | Receipt; physical event |
| Demurrage billed | Demurrage (`6320`) | Accounts Payable (`2000`) | Accessorial bill; capacity exception |
| Supplier bill paid | Accounts Payable (`2000`) | Cash (`1000`) | Payment and bill; command/policy cause |
| Payment reversed | Cash (`1000`) | Accounts Payable (`2000`) | Reversal document; reversal cause |

Every posting is balanced in cents and shares the transaction with its
document and any required material event.

### Agent feedback

The next Supply Chain briefing must distinguish:

- request outcomes and stable rejection reasons;
- approved-but-unreleased commitments and their blocking condition;
- expected production, transit, arrival, and receipt by SKU;
- supplier schedule changes and receipt/capacity exceptions;
- quantity, mode, supplier, cash commitment, and inventory consequence.

The next Finance briefing must distinguish:

- approvals, denials, and current cash commitment;
- goods, freight, demurrage, and deposit exposure;
- open, overdue, partially paid, and liquidity-blocked bills;
- expected payment dates and liquidity consequences;
- document and journal provenance for material cash movement.

The Warehouse briefing receives arrived containers, receipt priority,
remaining quantity, pallet and labor constraints, and demurrage consequence.

## Order-to-cash contract

Order-to-cash proves which concepts are genuinely shared with procure-to-pay.
It owns both DTC and wholesale fulfillment while preserving their different
payment terms.

### Document graph

```mermaid
flowchart LR
    O["Order"] -->|"1..many lines"| L["Order line"]
    L -->|"0..many reservations"| A["Allocation"]
    A -->|"0..1 consuming shipment line"| S["Shipment"]
    S -->|"wholesale: exactly 1"| I["Invoice"]
    I -->|"0..many, not above open balance"| CR["Customer receipt"]
    S -->|"0..many"| RT["Return / chargeback"]
    RT -->|"0..many"| RC["Refund / credit / resolution"]
    O -->|"eligible pre-shipment cancellation"| RC
```

DTC payment capture occurs when the order is accepted; wholesale payment is
collected against an invoice. The graph does not invent an invoice for DTC.

### Cardinalities and identity

- An order has one or more immutable lines.
- An order line may have zero or more allocations. Each allocation reserves a
  positive quantity of one SKU at one location and belongs to one line.
- Multiple allocations represent partial fulfillment; each is consumed by at
  most one shipment line or explicitly released.
- An order may create zero or more shipments. Cumulative shipped quantity by
  line cannot exceed ordered quantity.
- A wholesale shipment creates exactly one invoice. A DTC shipment creates no
  AR invoice because customer cash was captured at checkout.
- An invoice belongs to one wholesale shipment and account and may receive
  zero or more receipts up to its open balance.
- A return references one original order line and shipment. Cumulative returned
  quantity cannot exceed shipped quantity.
- A chargeback references the affected invoice and order.
- A refund or credit references one accepted return, support ruling,
  chargeback resolution, or eligible pre-shipment DTC order cancellation.
- Every inventory, revenue, AR, cash, fee, return, chargeback, refund, audit,
  and journal effect has deterministic identity and executes once.

The implemented storage model keeps each lifecycle fact explicit:

- `ops.order_allocations` persists reservations, releases, consumption, partial
  split lineage, and the consuming shipment;
- `ops.outbound_shipments` separates planned, shipped, expected-delivery, and
  actual-delivery facts for both channels;
- each wholesale shipment line owns one `finance.ar_invoices` record, and
  `finance.customer_receipts` records collections and compensating reversals;
- `dtc.returns` persists request, physical receipt, acceptance, restocking,
  resolution, and the resulting credit;
- `wholesale.chargebacks` persists open, dispute, and resolution state; and
- `finance.customer_credits` and `finance.o2c_journal_links` make every refund,
  AR credit, cancellation, chargeback, and posting bridge independently
  traceable.

The engine may cache allocations and customer aggregates during one tick for
performance, but those caches are rebuilt from authoritative documents and
never replace them.

### States

| Document | Legal states and transitions |
| --- | --- |
| Order | `pending -> partially_shipped \| shipped \| cancelled`; `partially_shipped -> shipped \| cancelled`; terminal: `shipped`, `cancelled` |
| Allocation | `reserved -> consumed \| released`; terminal: `consumed`, `released` |
| Shipment | `planned -> shipped -> delivered`; `planned -> cancelled`; terminal: `delivered`, `cancelled` |
| Invoice | `open -> partially_paid -> paid`; `open -> paid \| void`; terminal: `paid`, `void` |
| Customer receipt | `posted -> reversed`; reversal uses a compensating record. |
| Return | `requested -> received -> refunded \| rejected`; `requested -> rejected`; terminal: `refunded`, `rejected` |
| Chargeback | `open -> disputed \| accepted`; `disputed -> upheld \| reversed`; terminal: `accepted`, `upheld`, `reversed` |
| Refund or credit | `posted -> reversed`; reversal uses a compensating record. |

### Hard invariants and enforcement points

| Invariant | Enforcement |
| --- | --- |
| Customer/account, order, line, SKU, and placement references exist | Before order acceptance |
| Allocation is positive and does not exceed available inventory | Before reservation |
| Cumulative allocations do not exceed ordered quantity | Before reservation |
| Cumulative shipments do not exceed consumed allocation or order quantity | Before shipment |
| Inventory decrements exactly once per shipment or accepted DTC reservation policy | Same transaction as the consuming document |
| One invoice per wholesale shipment | Before invoice creation and by deterministic identity |
| Receipts do not exceed invoice open balance | Before receipt |
| Returns do not exceed shipped quantity net of prior returns | Before return receipt |
| Refund or credit does not exceed accepted return/chargeback amount | Before refund/credit |
| Revenue, COGS, AR, tax, fees, returns, chargebacks, cash, and inventory reconcile | Workflow pre-commit and posting checks |

O2C enforces this contract in two complementary layers. Sole-owner command
handlers reject illegal transitions, null or broken causes, invalid references,
quantity overruns, replay collisions, reversal errors, and discontinuous
customer effects before those writes leave the handler. Once every handler has
finished and the day's batch journals exist, one commit reconciler checks only
facts no individual handler can prove: affected wholesale headers and invoices,
receipt/credit aggregates, global reservations, per-order customer advances,
one accounting link per affected document, supported GL accounts, and exact
signed-link-to-GL equality. Both layers run inside the same day transaction
before commit. This division removes duplicate whole-graph validation from the
hot path without removing an invariant; `assert_consistent` remains the
exhaustive scoped diagnostic and full-history operator audit.

### Posting matrix

The target recognizes revenue and COGS at shipment. DTC cash captured before
shipment is posted to Customer Advances (`2150`); this avoids recognizing
fulfilled revenue for an order that has not shipped.

| Transition | Debit | Credit | Document provenance |
| --- | --- | --- | --- |
| DTC order accepted and payment captured | Cash net of fee; Payment Processing expense (`6500`) | Customer Advances (`2150`); Sales Tax Payable (`2200`) | DTC order; demand/payment event |
| DTC shipment | Customer Advances; Discounts (`4200`) | DTC Revenue (`4000`); Shipping Revenue (`4150`) | Shipment; fulfillment event |
| Any sale shipment COGS | Cost of Goods Sold (`5000`) | Inventory (`1200`) | Shipment; fulfillment event |
| Wholesale shipment/invoice | Accounts Receivable (`1100`) | Wholesale Revenue (`4100`) | Shipment and invoice; fulfillment event |
| Outbound freight billed | Outbound Freight (`6300`) | Accounts Payable (`2000`) or Cash (`1000`) | Shipment/freight bill |
| Customer receipt | Cash (`1000`) | Accounts Receivable (`1100`) | Customer receipt and invoice; payment event |
| Chargeback accepted/upheld | Retailer Chargebacks (`6400`) | Accounts Receivable (`1100`) or Cash (`1000`) | Chargeback resolution |
| Return/refund | Returns & Allowances (`4300`), plus tax reversal when applicable | Cash (`1000`) or Accounts Receivable (`1100`) | Return and refund/credit |
| Sellable return restocked | Inventory (`1200`) | Cost of Goods Sold (`5000`) | Return receipt |
| Order cancelled before DTC shipment | Customer Advances and Sales Tax Payable | Cash (`1000`) | Cancellation/refund |

DTC acceptance now records captured cash, processing fee, sales tax, and a
customer advance. Revenue, discounts, COGS, and inventory move only when the
owning shipment transition succeeds. A pre-shipment cancellation releases the
reservation and reverses the advance and tax through a first-class customer
credit; it cannot leave an unshipped order recorded as fulfilled.

### Agent feedback

The next Sales briefing must show unfilled wholesale demand, allocation
shortfall, shipment promise, invoice/receipt status, fill-rate consequence,
chargebacks, and placement risk by account and SKU.

The next Finance briefing must show the revenue-to-cash bridge, open/overdue AR,
customer advances, receipts, returns, refunds, chargebacks, and their document
and journal provenance.

The next Warehouse briefing must show allocation priority, shipment backlog,
capacity constraint, late promise, and downstream customer/account
consequence.

The next Product and Marketing briefings must separate demand from fulfillable
and fulfilled demand so a stockout is not mistaken for weak product-market fit
or poor campaign performance.

Case operations must receive return/refund outcomes, delivery failures, and
customer/account consequences without receiving hidden market rationale.

## Agent decision contract

Every role briefing distinguishes:

1. **current state** — what is true now;
2. **open commitments** — accepted actions not yet completed;
3. **recent outcomes** — what happened to prior commands;
4. **exceptions** — rejected, delayed, partial, or financially blocked work;
5. **decision consequences** — expected cash, inventory, service, margin, or
   capacity effect.

A command result contains command identity, accepted/rejected/pending outcome,
stable reason code, affected document identity, material resource consequence,
and the next date or condition that matters.

Direct reads from `ground_truth` in role dashboards are transitional. An agent
may receive an observable, sanitized policy or calibration projection, but
private event definitions, model payloads, and hidden rationale never enter a
role briefing or published table.

## Required causal questions

The fabric is valuable only if it improves real decisions. Each briefing and
the public analyst surface must answer these questions from allowed data.

| Consumer | Required causal questions |
| --- | --- |
| CEO | Why did revenue, margin, cash, service, or headcount miss plan? Which prior decision, commitment, or external event drove it? What open commitment threatens the next operating period? |
| Sales | Why was account/SKU demand unfilled? Was the cause placement, inventory, allocation, warehouse capacity, shipment, chargeback, or payment? Which account promise should change next? |
| Product | Is weak realized demand a product problem or a stockout/placement/fulfillment problem? Which launch or tooling commitment caused current inventory and margin exposure? |
| Marketing | Did spend create demand that converted, was fulfillable, shipped, and produced margin? Which inventory or service constraint should change the next campaign decision? |
| Supply Chain | Why did a SKU stock out? Was the buy never requested, denied, blocked on cash, delayed in production/transit, or blocked at receipt? Which quantity, supplier, timing, or mode should change? |
| Warehouse | Which receipts or shipments are blocked by labor, pallet space, or priority? What demurrage, late-service, revenue, and customer consequence follows from the queue? |
| Finance | Why does revenue differ from cash? Which requests, deposits, bills, invoices, receipts, returns, chargebacks, or financing actions explain liquidity? Which due commitment should be funded, deferred, or rejected? |
| Published-data analyst | Can a business outcome be traced through public masters, documents, material events, and journals without private rationale? Can it distinguish a company decision from a physical or external cause? |
| Private evaluator | Did the public evidence expose the observable consequences of the hidden cause without leaking that cause? Did agent behavior adapt after receiving the outcome? |

The required reference traces are:

- stockout -> demand -> inventory position -> request -> ruling -> PO ->
  supplier schedule -> container -> receipt;
- revenue miss -> order -> allocation -> shipment -> invoice, return, or
  chargeback;
- cash miss -> revenue recognition -> invoice/advance -> receipt/refund ->
  payable/deposit/debt movement;
- unfulfilled customer/account -> order -> allocation -> capacity -> shipment
  exception;
- decision consequence -> command/policy -> material outcome -> document ->
  journal or operational effect.

Tests assert the chain, not merely the presence of audit rows.

## Projection and publishing contract

MotherDuck is a read-only analytical replica. It is never a transaction source,
workflow input, or recovery authority.

- `ground_truth` and `sim` are always excluded.
- Publish mode follows the classification and actual row lifecycle, not merely
  the presence of `sim_date`.
- Append-only `sim_date` tables use target-watermark incremental sync.
- Mutable lifecycle tables and tables without `sim_date` use transactional full
  refresh so updates and deletions converge.
- `workflow.events` may publish only its sanitized material fields.
- A full refresh or `--since` repair must be safe to repeat.
- Each branch publishes to a distinct target database.
- Genuine projection rebuild and source/target convergence are testable
  properties. Declared operational state must instead have explicit ownership
  and replay compensation until its movement source exists.

Current `publish.py` explicitly full-refreshes mutable lifecycle tables even
when they have `sim_date`; it does not infer append-only behavior from a date
column. Any new document table must declare its lifecycle in the classification
before it is published.

## Conformance and migration

The architecture becomes executable one workflow at a time:

1. procure-to-pay ships with local command/event types, document rules, audit
   events, postings, feedback, and hard invariants;
2. the slice is reviewed against the value gate and unearned machinery is
   deleted;
3. order-to-cash implements its own graph and proves which concepts repeat;
4. only then may deterministic IDs, result shapes, posting protocols, audit
   helpers, or invariant runners become shared primitives.

No generic registry, event bus, status engine, or forwarding layer is approved
without at least two concrete workflow consumers.

A migrated workflow is conformant only when:

- one owner performs every lifecycle transition;
- every legal edge and representative illegal edge is tested;
- invalid references and duplicate effects fail before commit;
- document, inventory/capacity, audit, and financial effects are atomic;
- replay and branch lineage remain deterministic;
- command outcomes reach the next responsible briefing;
- public causal traces answer the required questions;
- private causality remains private;
- behavior and runtime stay within approved parity budgets.

## Remaining transitional boundaries

These are explicit migration work, not alternative interpretations of the
contract:

- pre-fabric DTC return/refund and wholesale chargeback rows can have null
  lifecycle fields and remain compatibility records; all new O2C activity uses
  the explicit lifecycle;
- workflows outside procure-to-pay and order-to-cash still use their legacy
  mutation paths until they independently pass the same three-part value gate;
- some role briefings read allowlisted `ground_truth` parameter/calibration
  rows instead of sanitized projections;
- foreign-key relationships remain implicit in DuckDB. P2P and O2C enforce
  their structural rules before the day commits; unmigrated domains still rely
  partly on post-day sanity checks;
- `catalog.products` and `dtc.customers` mix master attributes with convenience
  lifecycle or projection fields;
- `sim.publish_log` is runtime-created instead of declared with the rest of the
  schema.

Implementation resolves these in vertical slices. It must not hide them behind
a synthetic overall status or a generic framework.
