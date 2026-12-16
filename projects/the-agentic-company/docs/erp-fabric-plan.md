# ERP Fabric Plan

Status: revised after architectural review
Scope: architecture and incremental migration plan
Primary objective: improve business causality, prevent impossible world states,
and give agents better information for their next decision

## Executive decision

The simulation should run on an in-process, modular ERP backed by one DuckDB
database per timeline.

- Existing domain schemas remain the ERP modules.
- Current-state business documents remain authoritative.
- The general ledger remains the financial source of truth.
- Agents submit policies or typed business commands; they do not directly write
  operational facts.
- Deterministic physics produces observable business events; it does not need
  to masquerade as an agent command.
- Workflow owners validate document transitions and commit their operational
  and financial effects atomically.
- A small append-only audit records only decisions, rejections, exceptions, and
  material transitions that improve explanation or future decisions.
- Dashboards, analytical snapshots, KPIs, and MotherDuck are projections.
  Period-end balances that feed the next period remain operational state until
  a complete movement source makes them rebuildable.
- Private rationale and hidden market causes remain in `ground_truth`.

This is a hybrid transactional model, not event sourcing. The audit is a causal
spine for important actions, not a second copy of every operational row.

## The value gate

Every proposed table, abstraction, command, event, transition, and test must
answer at least one of these questions:

1. **Does it make business causality clearer?**
2. **Does it prevent an impossible world state?**
3. **Does it create a better next decision for an agent?**

If the answer is no to all three, it does not belong in the ERP fabric.

Every implementation PR must state:

- the causal question it makes answerable;
- the invalid state it prevents;
- the agent decision it improves, or why the change is intentionally
  agent-neutral.

Passing this gate matters more than completing a predetermined ERP feature
checklist.

## Goals

1. Give every material business document one transition owner.
2. Separate policies, commands, physical events, and operational facts.
3. Model end-to-end workflows as graphs of related documents, not one giant
   status chain.
4. Enforce legal states when each workflow is introduced, before the day can
   commit.
5. Commit related document, inventory, capacity, audit, and accounting effects
   atomically.
6. Make command outcomes visible to the responsible agent in time to affect its
   next turn.
7. Preserve deterministic replay, branching, and day-level rollback.
8. Make every material financial outcome traceable to a business document and
   proximate causal source.
9. Declare sources of truth and projections explicitly.
10. Preserve the single-process DuckDB architecture and its performance.

## Non-goals

- Adopting or imitating a commercial ERP product.
- Introducing services, queues, distributed transactions, or a network event
  bus.
- Replacing DuckDB.
- Full event sourcing.
- Logging every generated order, status update, or physics step into a second
  generic event stream.
- Modeling ERP features that do not create useful simulation consequences.
- Rewriting working demand, customer, warehouse, or market physics.
- Building a generic workflow framework before two concrete workflows prove
  which concepts are actually shared.

## System-of-record model

| Plane | Canonical contents | Authority |
| --- | --- | --- |
| Master data | Products, SKUs, tooling, suppliers, accounts, departments | Existing domain tables |
| Operational documents | Requests, orders, POs, containers, receipts, invoices, bills, returns, requisitions | Existing current-state domain tables |
| Operational state | Inventory and retailer shelf balances carried into the next period | Owning inventory or fulfillment workflow |
| Material workflow audit | Agent commands, outcomes, exceptions, approvals, and consequential transitions | Minimal append-only `workflow.events` |
| Financial record | Journals and balances | `finance.gl_entries`; statements remain derived |
| Private causality | Agent rationale, hidden DM events, parameter resolution | `ground_truth` and `sim` |
| Operational projections | KPIs, statements, and role dashboards | Derived and reproducible |
| Analytical replica | Published operational data in MotherDuck | Read-only downstream copy |

The public operational audit answers:

> What did the company attempt, what happened, who or what caused it, and which
> business document changed?

The private control plane answers:

> Why did the model or hidden market actually choose to cause it?

The public audit must never expose unrestricted model payloads, private
reasoning, or hidden market information.

## Causal model

The fabric distinguishes three kinds of input.

### Policy

An effective-dated operating rule that influences future execution.

Examples:

- target days of supply;
- marketing budget;
- return leniency;
- approval authority;
- staffing envelope.

A policy is not repeatedly converted into commands. Its causal identity is
referenced by later events when it materially explains an outcome.

### Business command

An actor's discrete intent to change the business.

Examples:

- request or approve a purchase;
- approve a launch;
- approve a hire;
- pay a supplier bill;
- draw a loan.

A command receives an accepted or rejected result. The result must be available
to the actor's next briefing.

### Physical or scheduled event

An event generated by deterministic simulation physics or the calendar.

Examples:

- production completes;
- a container arrives;
- a customer returns an item;
- inventory shrinks;
- depreciation accrues;
- an invoice becomes payable.

These events can advance documents and create journals directly through the
owning workflow. They do not require fabricated commands.

## Target execution model

```mermaid
flowchart LR
    P["Effective-dated policy"] --> W["Owning workflow"]
    C["Agent business command"] --> W
    X["Physical or scheduled event"] --> W
    W --> V{"Validate"}
    V -->|reject command| R["Agent-visible outcome"]
    V -->|accept| D["Transition owned document(s)"]
    D --> A["Append material causal event"]
    D --> I["Inventory / capacity effect"]
    D --> L["Balanced ledger posting"]
    R --> B["Next role briefing"]
    A --> B
    I --> B
    L --> B
    B --> M["MotherDuck projection"]
```

All accepted effects remain inside the existing simulated-day DuckDB
transaction. Normal business rejection is data. Programming, database,
accounting, or structural invariant failure rolls back the day.

## Core invariants

### 1. Commands are not facts

An intent becomes an operational fact only after the owning workflow accepts
it.

### 2. Documents, not departments, own state

Each document type has one workflow owner. Other departments may request or
authorize transitions, but they do not assign lifecycle fields directly.

### 3. A workflow is a document graph

Purchase requests, POs, containers, receipts, bills, and payments are separate
documents with explicit relationships and cardinalities. They do not share one
synthetic status.

### 4. State enforcement ships with the workflow

Every migrated document receives:

- typed states;
- explicit legal transitions;
- stable rejection reasons;
- pre-mutation validation;
- tests for every legal edge and representative illegal edges.

Constraint enforcement cannot be deferred to a final cleanup phase.

### 5. Operational and financial effects are atomic

If receiving goods creates inventory and an AP liability, the receipt,
inventory movement, bill, audit event, and journal either commit together or
none do.

### 6. Financial reports come from the ledger

No workflow directly edits P&L, cash, or balance-sheet summaries.

### 7. Journals record real provenance

A material journal references:

- the business document that owns the economic event;
- the proximate causal source: command, policy, physical event, or schedule;
- a deterministic journal identity.

Not every journal requires a command.

### 8. Replay is idempotent

Replaying a day or resubmitting a command must not duplicate documents,
inventory effects, material audit events, or journals.

### 9. Command outcomes close the decision loop

Accepted, rejected, and pending results appear in the responsible role's next
briefing with enough context to change the next decision.

### 10. Projections cannot become authority

Dashboards, analytical snapshots, KPIs, and MotherDuck are read models.
Workflows and physics read master data, operational documents, declared
operational state, the ledger, and the control plane.

### 11. Structural failures are fatal; business rejections are data

- Insufficient liquidity or authority is a rejected business command.
- Orphan references, duplicate effects, illegal transitions, negative physical
  quantities, and unbalanced journals abort the day.
- Broad plausibility checks remain warnings.

### 12. Timeline provenance is explicit

Every material audit event includes `run_id` and `sim_date`. Published branch
targets remain separate.

## Material audit boundary

Begin with one append-only table, `workflow.events`, rather than a generic
command bus plus a second transition stream.

Suggested fields:

- `event_id`
- `run_id`
- `sim_date`
- `workflow`
- `event_type`
- `actor_type`
- `actor_id`
- `causation_type`
- `causation_id`
- `correlation_id`
- `document_type`
- `document_id`
- `from_status`
- `to_status`
- `outcome`
- `reason_code`
- `detail`
- `created_at`

The table records:

- agent commands and their accepted/rejected outcomes;
- approvals and denials;
- exceptions requiring a future decision;
- cross-domain handoffs;
- material lifecycle transitions needed to explain business outcomes.

It does not duplicate:

- every routine DTC order;
- every ordinary shipment update;
- every daily depreciation or shrinkage calculation;
- facts already fully explained by an authoritative operational row.

Before adding an event type, its owner must provide one concrete causal or
decision query that requires it.

## Document ownership map

| Document or fact | Sole transition owner | Participants |
| --- | --- | --- |
| Product proposal and approval | Product lifecycle | Product, CEO |
| Tooling commitment and launch | Product lifecycle | Product, CEO, Supply Chain, Finance |
| SKU current state | Product lifecycle | Product, Supply Chain |
| Retail placement and line-review award | Commercial lifecycle | Sales, buyer/DM |
| DTC order, shipment, return, refund | Order-to-cash | DTC physics, Warehouse, CX |
| Wholesale order, shipment, chargeback | Order-to-cash | Sales, buyer/DM, Warehouse |
| AR invoice and customer receipt | Order-to-cash | Finance policy, payment physics |
| Purchase request | Procure-to-pay | Supply Chain, Finance |
| Purchase order | Procure-to-pay | Supply Chain, supplier/DM |
| Container and receipt | Procure-to-pay | Supplier/DM, Warehouse |
| AP bill and supplier payment | Procure-to-pay | Finance policy, payment physics |
| Hiring requisition and hire | Hire-to-pay | CEO, Finance, HR physics |
| Payroll obligation and payment | Hire-to-pay | HR calendar, Finance |
| Campaign and committed spend | Campaign operations | Marketing, Finance policy |
| Support ticket and resolution | Case operations | CX physics, refund policy |
| Debt facility, draw, and repayment | Treasury | Finance, bank/DM |
| Capex asset and depreciation | Capital asset lifecycle | Product, Finance, calendar |
| General ledger entry | Posting service | Every workflow |
| Inventory and retailer shelf balances | Inventory / order-to-cash | Engine close and fulfillment |
| Daily analytical snapshots and KPIs | Projection owners | Engine close |
| End-state verdict and wind-down schedule | Governance | Board/CEO, Finance, DM |

The first migration program covers procure-to-pay and order-to-cash. Other
owners are documented now so “every material mutation” does not silently imply
that every domain must be rebuilt in the first program.

## Reference workflow 1: procure-to-pay

Procure-to-pay is first because it crosses agent authority, supplier physics,
inventory, warehouse capacity, liquidity, AP, cash, and the ledger.

### Document graph

```mermaid
flowchart LR
    PR["Purchase request"] -->|approved and released| PO["Purchase order"]
    PO -->|production completes| C["Container(s)"]
    C -->|warehouse receives| R["Receipt(s)"]
    PO --> B1["Goods bill(s)"]
    C --> B2["Freight bill(s)"]
    B1 --> PAY["Payment(s)"]
    B2 --> PAY
```

Required cardinalities:

- one request may release at most one PO;
- one PO may produce zero or more containers;
- one container may produce one or more receipts;
- one PO may produce separate goods and freight bills;
- one bill may receive one or more payments up to its open balance.

### Document states

Purchase request:

```text
pending -> approved | denied
approved -> released
```

Purchase order:

```text
in_production -> in_transit | cancelled
in_transit -> received
```

Container:

```text
in_transit -> arrived -> discharged
```

Bill:

```text
open -> partially_paid -> paid
```

### Decision-bearing commands

- `RequestPurchase`
- `ApprovePurchaseRequest`
- `DenyPurchaseRequest`
- `PaySupplierBill`

### Physical or scheduled events

- `ProductionCompleted`
- `ContainerArrived`
- `GoodsReceived`
- `BillBecameDue`

The first implementation should not create a universal registry for these
types. Procure-to-pay owns and dispatches them directly.

### Hard invariants

- referenced supplier and SKU exist and are active;
- quantities, balances, and costs are non-negative;
- one released PO per request;
- production respects its minimum window;
- receipts do not exceed shipped quantity without an explicit adjustment;
- payments do not exceed bill balance;
- paid bills cannot be paid again;
- inventory, deposits, AP, freight, cash, and journals reconcile;
- all checks execute before the simulated day commits.

### Agent feedback

The next Supply Chain and Finance briefings must show:

- request outcome and rejection reason;
- approved quantity and cash commitment;
- pending production, transit, and expected receipt;
- overdue or liquidity-blocked bills;
- exceptions that require a changed decision.

### Value proof

The slice is successful only if:

- an analyst can trace a stockout to the relevant request, approval or denial,
  supplier delay, PO, and receipt;
- an impossible duplicate release, over-receipt, or overpayment is rejected;
- a test agent changes its next purchase quantity, freight mode, or priority
  after seeing a rejection or delay.

## Reference workflow 2: order-to-cash

Order-to-cash is second because it proves whether the concepts extracted from
procure-to-pay are genuinely shared.

### Document graph

```mermaid
flowchart LR
    O["Order"] --> A["Allocation"]
    A --> S["Shipment(s)"]
    S --> INV["Invoice(s), when applicable"]
    INV --> REC["Customer receipt(s)"]
    S --> RET["Return(s) / chargeback(s)"]
    RET --> REF["Refund / credit effect"]
```

### Document states

Order:

```text
pending -> partially_shipped | shipped | cancelled
partially_shipped -> shipped | cancelled
```

Invoice:

```text
open -> partially_paid -> paid
```

Return:

```text
requested -> received -> refunded | rejected
```

### Hard invariants

- every item references a valid order and SKU;
- allocations do not exceed available inventory;
- cumulative shipments do not exceed ordered quantity;
- inventory decrements exactly once per shipment;
- invoices are issued once for each billable event;
- receipts do not exceed invoice balances;
- revenue, COGS, AR, fees, returns, chargebacks, cash, and journals reconcile.

### Agent feedback

The next relevant briefings must expose:

- unfilled and cancelled demand;
- inventory or capacity constraints;
- overdue AR and customer payment behavior;
- chargebacks, returns, and service consequences;
- the operational reason revenue or cash missed plan.

### Value proof

The slice is successful only if:

- an analyst can trace a revenue or cash miss through demand, allocation,
  shipment, invoice, and payment;
- duplicate shipment, invoice, inventory, and payment effects are rejected;
- Sales, Finance, Warehouse, or CX changes a subsequent decision in response to
  an observable exception.

## Agent decision contract

Each role briefing should distinguish:

1. **Current state** — what is true now.
2. **Open commitments** — accepted actions not yet completed.
3. **Recent outcomes** — what happened to the role's prior commands.
4. **Exceptions** — rejected, delayed, partially completed, or financially
   blocked actions.
5. **Decision consequences** — expected cash, inventory, service, or capacity
   effect.

For every agent command, the workflow returns:

- command identity;
- accepted, rejected, or pending outcome;
- stable reason code;
- affected document identity;
- material resource consequence;
- next date or condition that matters.

This contract ships with each migrated workflow, not as a later agent-layer
cleanup.

## Package evolution

### During procure-to-pay

Start with only the code the vertical slice earns:

```text
src/agentic_company/erp/
  procure_to_pay.py
  audit.py
```

Keep command types, transition rules, rejection reasons, mutations, and posting
instructions close together.

### During order-to-cash

Implement order-to-cash with the same discipline, but do not force it through
procure-to-pay abstractions.

```text
src/agentic_company/erp/
  procure_to_pay.py
  order_to_cash.py
  audit.py
```

### After both workflows

Extract only repeated concepts that materially reduce the reader's mental
model. Possible modules include deterministic IDs, shared result shapes, or a
posting protocol. Do not add a registry, command bus, or generic transition
engine unless multiple real workflows need it.

No workflow or role module should exceed 1,000 lines.

## Migration plan

Each phase is independently mergeable. A phase that replaces a transition path
must delete the old path in the same PR.

### Phase 0 — ratify the contract and document graphs

Deliverables:

- Convert the approved plan into `docs/architecture/erp-fabric.md`.
- Classify every current table as master, document, operational state, material
  audit, private causality, or projection.
- Assign one transition owner to every lifecycle document.
- Document procure-to-pay and order-to-cash graphs, cardinalities, states,
  posting matrices, and agent feedback requirements.
- Identify the top causal questions each role and analyst must be able to
  answer.
- Update README terminology and publishing behavior.

Exit criteria:

- no document has two owners;
- the two reference workflows contain no synthetic cross-document state;
- every proposed audit event answers a named causal or decision question;
- every migrated structural invariant has a planned pre-commit enforcement
  point.

### Phase 1 — procure-to-pay vertical slice

Deliverables:

- Add `procure_to_pay.py` with its local typed commands, physical events,
  results, transition rules, and posting instructions.
- Add the minimal `workflow.events` table using only event types required by
  the reference slice.
- Migrate request approval/denial, PO release, production completion, container
  movement, receiving, goods/freight bills, and payment.
- Translate Supply Chain and Finance decisions into workflow commands.
- Put command outcomes and exceptions into the next role briefings.
- Enforce all procure-to-pay structural invariants before commit.
- Delete replaced direct SQL status and mutation paths.

Exit criteria:

- the procure-to-pay causal query, impossible-state tests, and agent adaptation
  scenario all pass;
- operational rows, audit events, inventory, AP, cash, and GL are atomic;
- replay produces no duplicate PO, receipt, bill, payment, event, or journal;
- the deterministic 90-day business results remain within approved parity
  bounds;
- runtime remains within the agreed budget.

### Phase 2 — evaluate the first slice

Before adding infrastructure, review:

- Which audit rows made a real causal question easier to answer?
- Which invariants prevented states the current sanity suite would only detect
  later?
- Which command outcomes changed an agent's next decision?
- Which proposed abstractions were unnecessary?
- What complexity moved rather than disappeared?

Delete audit fields, command shapes, or helpers that failed the value gate.

Exit criteria:

- evidence supports continuing to order-to-cash;
- no generic framework is approved solely because it may be useful later.

### Phase 3 — order-to-cash vertical slice

Deliverables:

- Add `order_to_cash.py` with workflow-local types and transition rules.
- Migrate allocation, shipment, invoicing, receipt, return/refund, and
  chargeback effects.
- Add agent-visible exceptions and consequences to Sales, Finance, Warehouse,
  and CX briefings.
- Enforce order-to-cash invariants before commit.
- Delete replaced mutation paths.
- Reuse procure-to-pay code only where the same concept and semantics have now
  been demonstrated twice.

Exit criteria:

- the order-to-cash causal query, impossible-state tests, and agent adaptation
  scenario all pass;
- operational rows, inventory, AR, cash, and GL reconcile atomically;
- replay and branch tests remain deterministic;
- no universal dispatcher or event engine was introduced without two concrete
  consumers.

### Phase 4 — extract proven shared ERP primitives

Candidate extractions:

- deterministic causal IDs;
- accepted/rejected/pending result shape;
- journal provenance protocol;
- audit append helper;
- pre-commit invariant runner.

Each extraction must delete more workflow-specific complexity than it adds.

Exit criteria:

- shared primitives have at least two real workflow consumers;
- workflow behavior remains locally understandable;
- no thin forwarding layer or generic status engine is introduced.

### Phase 5 — prioritize remaining domains by decision value

Evaluate each remaining owner against the value gate:

- product and capital-asset lifecycle;
- hire-to-pay;
- treasury and financing;
- commercial placements and line reviews;
- campaign operations;
- case operations;
- governance and wind-down.

Migrate a domain only when there is a concrete causal ambiguity, invalid state,
or agent decision it will improve. “ERP completeness” alone is not sufficient.

Each migrated domain must ship with immediate feedback and hard invariants.

### Phase 6 — formalize projections and publishing

Deliverables:

- derive publish mode from the authoritative table classification;
- version role-facing projections and enforce data surfaces;
- publish only sanitized material workflow events;
- prove genuine projections can be rebuilt from authoritative data, and do not
  label carried balances as projections until their movement source exists;
- align README, schema comments, and operator documentation.

Exit criteria:

- lifecycle records converge in MotherDuck;
- no private causal fields are published;
- role dashboards read only declared projections or permitted operational
  facts;
- published events improve at least one analyst-facing causal query.

### Phase 7 — cleanup and database hardening

Deliverables:

- remove unused helpers and compatibility paths;
- add selective `CHECK`, uniqueness, and reference constraints where DuckDB
  semantics are suitable;
- retain structural validation in workflow owners even when mirrored by
  database constraints;
- add architecture conformance tests.

This phase hardens invariants already enforced by migrated workflows. It does
not introduce them for the first time.

## Test strategy

### Workflow contract tests

For every migrated command or physical event:

- valid acceptance;
- normal business rejection, where applicable;
- illegal transition;
- missing or invalid reference;
- duplicate/idempotent submission;
- rollback after an injected persistence or posting failure;
- exact document cardinality and balance constraints.

### Accounting tests

For each economic transition:

- journals balance;
- expected accounts are touched;
- the business document and causal source are present;
- cash buckets reconcile;
- retries do not duplicate journals.

### Causal explanation tests

The test should answer a business question from public operational data without
reading private rationale.

Required reference questions:

- Why did this SKU stock out?
- Why was this purchase not placed or received?
- Why did revenue differ from cash?
- Why did a customer or retailer remain unpaid or unfulfilled?
- Which prior decision or external event materially caused the outcome?

Tests should assert the causal chain, not merely that audit rows exist.

### Impossible-state tests

At minimum:

- duplicate PO release;
- receipt beyond shipped quantity;
- payment beyond open balance;
- shipment beyond ordered or available quantity;
- duplicate invoice or journal effect;
- product approval bound to the wrong proposal;
- negative inventory or cash movement without a valid financing path;
- orphan document references.

Each must fail before the simulated day commits.

### Agent decision-loop tests

Offline test agents should consume the same briefing surfaces as production
agents and demonstrate that:

- a rejected PO changes the next quantity, timing, supplier, or freight mode;
- a supplier delay changes prioritization or expected availability;
- an AR delay changes Finance's subsequent liquidity or spending decision;
- an unfilled order changes Sales, Warehouse, or CX action.

These tests prove information sufficiency and feedback timing. They should not
try to score subjective model intelligence.

### Replay, projection, parity, and performance tests

- replay produces stable document, causal event, and journal identities;
- branch history is identical through `diverged_at`;
- only causally downstream records diverge after a changed decision;
- genuine projections rebuild from authoritative records;
- source and MotherDuck lifecycle records converge after mutation or deletion;
- private fields never cross the publish boundary;
- behavior-preserving phases retain approved 90-day business parity;
- runtime regression stays below the agreed threshold, recommended 10%.

## Pull-request sequence

1. Architecture contract, ownership map, document graphs, and causal questions.
2. Procure-to-pay vertical slice, including feedback and hard invariants.
3. Procure-to-pay value review and deletion of unearned machinery.
4. Order-to-cash vertical slice.
5. Extraction of shared primitives proven by both workflows.
6. Remaining workflows selected by decision value.
7. Projection and publishing formalization.
8. Cleanup and database hardening.

Every implementation PR must remove the direct mutation path it replaces.

## Risks and controls

| Risk | Control |
| --- | --- |
| Generic ERP framework adds more concepts than it removes | Start with workflow-local code; extract only after two workflows |
| Audit volume obscures causality | Log only material decisions, exceptions, and transitions tied to named questions |
| A workflow recreates one giant cross-document status | Model document graphs, states, and cardinalities separately |
| Agents learn about rejected actions too late | Ship briefing feedback with each command path |
| Invalid states survive until end-of-tick sanity checks | Validate inside the workflow before mutation and before commit |
| Old and new paths diverge | No production dual writes; delete replaced paths in the same PR |
| Accounting changes silently | Posting matrices, causal provenance, and parity tests |
| Private market causality leaks | Publish sanitized operational events only |
| Abstraction hurts performance | Keep in-process calls and benchmark the 90-day fixture |

## Definition of done

The first ERP-fabric program is complete when procure-to-pay and order-to-cash
demonstrate all three value outcomes:

### Clearer causality

- analysts can answer the reference causal questions from public operational
  data;
- material financial outcomes trace to business documents and real causal
  sources;
- audit rows add explanation rather than duplicate routine facts.

### Impossible states prevented

- each migrated document has one transition owner;
- document states and relationships are explicit;
- structural invariants execute before commit;
- operational, inventory, audit, and accounting effects are atomic;
- replay cannot duplicate effects.

### Better agent decisions

- command outcomes and exceptions appear in the next responsible briefing;
- offline agents demonstrably adapt to rejection, delay, liquidity, and
  fulfillment information;
- role projections expose consequences without leaking private causality.

The broader ERP program expands only when another domain passes the same value
gate.

## Decisions requested from review

The revised plan assumes:

1. **Start with vertical slices, not infrastructure.**
   Procure-to-pay comes first. Shared abstractions wait until order-to-cash
   proves them.

2. **Model document graphs.**
   Requests, orders, shipments, receipts, invoices, bills, and payments keep
   separate states and explicit relationships.

3. **Audit material causality only.**
   A single `workflow.events` table records decisions, outcomes, exceptions,
   and consequential transitions—not every physics step.

4. **Ship feedback and invariants immediately.**
   Agent-visible outcomes and hard state enforcement are part of each workflow
   migration.

5. **Allow multiple causal-source types.**
   Journals and transitions may be caused by commands, policies, physical
   events, or schedules.

6. **Scope the first program deliberately.**
   Procure-to-pay and order-to-cash must prove value before other domains are
   migrated.

7. **Keep one process and one database per timeline.**
   No service boundary or message bus is introduced.
