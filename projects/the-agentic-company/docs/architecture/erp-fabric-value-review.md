# ERP Fabric Value Review

Status: procure-to-pay and order-to-cash accepted

Reviewed: 2026-07-28

This review applies the ERP fabric's only three value tests:

1. Does it make business causality clearer?
2. Does it prevent an impossible world state?
3. Does it create better decisions for the agents?

Procure-to-pay and order-to-cash pass the causality, state-integrity,
agent-decision, parity, performance, ownership, publication, abstraction, and
maintainability gates below.

## Procure-to-pay decision

### 1. Business causality is clearer

The public document chain now joins a purchase request to its purchase order,
container, receipt, supplier bill, payment, material workflow events, and
balanced journals without reading private model rationale.

The deterministic 90-day fixture produced:

- 12 purchase requests, 12 purchase orders, 12 containers, 12 receipts,
  31 AP bills, and 11 immutable payment records;
- 104 `procure_to_pay` workflow events;
- 66 P2P journals across 156 GL lines;
- 12 accepted request, approval, PO creation, release, production, and receipt
  outcomes;
- 11 bill-due and payment outcomes; and
- 7 explicit capacity-blocked receipt outcomes.

The graph answers why a buy existed, who authorized it, where its goods are,
why a receipt was blocked, what became payable, and which cash movement settled
it. `correlation_id` connects the end-to-end chain; document and causal
identifiers connect each economic effect to its authoritative source.

### 2. Impossible states are prevented

Procure-to-pay is the sole mutation owner for purchase requests, purchase
orders, inbound containers, receipts, AP bills, and AP payments. Participants
submit commands or physical observations instead of assigning lifecycle fields.

Before the simulated day commits, structural checks reject illegal states,
orphan or contradictory relationships, over-receipt, overpayment, invalid
quantities, duplicate effects, aggregate/child payment drift, missing causal
provenance, and journal/document reconciliation failures. Document, inventory,
capacity, audit, and accounting effects share the day's transaction. Focused
tests also prove rollback and exact replay rather than relying on repair after
commit.

The 90-day run completed with zero sanity errors and zero warnings.

### 3. Agents make better decisions

The responsible roles receive document outcomes and stable reason codes in
their next briefing. A deterministic two-turn test demonstrates decision
change, not merely data availability: after Finance denies a 20,000-unit air
expedite, Supply Chain sees the denial and supplier-delay evidence, then changes
its next request to 5,000 units by ocean. Private supplier reasoning does not
leak into the briefing.

This closes the decision loop from attempted commitment, through observable
outcome, to a materially different quantity and freight-mode choice.

## 90-day parity and performance gate

The batched structural validator was measured when the P2P slice was accepted,
using that acceptance commit's deterministic 90-day fixture. This historical
fixture establishes the P2P performance decision; it is not the later
pre-O2C comparator reported in the O2C parity section.

| Measure | Accepted result |
| --- | ---: |
| Runtime baseline | 20.720 s |
| P2P fabric runtime | 19.429 s |
| Runtime change | 6.2% faster |
| Allowed regression | no more than 10% |
| DTC orders | 26,588 |
| Wholesale orders | 87 |
| DTC revenue | $2,995,027.00 |
| Wholesale revenue | $3,655,047.00 |
| Net revenue | $6,406,243.21 |
| Net income | $350,120.06 |
| Closing cash | $3,201,117.65 |
| Ending inventory | 66,095 units |
| Ending inventory value | $1,224,732.36 |
| Purchase orders / receipts | 12 / 12 |
| Units received | 32,604 |

Orders, revenue, net income, cash, inventory, purchase orders, and receipts
retain business parity with the baseline. The one intentional financial
correction is a **$1,995 open demurrage payable**: the operational demurrage
cost now creates the explicit liability that the prior model omitted. This is
an accounting correction with clearer causality, not unexplained simulation
drift.

## Abstraction review

After comparing both concrete workflows, the following mechanisms earned their
place:

- a concrete, domain-local procure-to-pay owner with typed commands, physical
  events, legal states, and stable rejection reasons;
- one append-only `workflow.events` causal spine for material outcomes and
  exceptions;
- first-class immutable payment children with the AP bill as their reconciled
  current-state aggregate;
- the existing posting service with document and causal provenance;
- the shared bulk insert/update helper used by workflow and engine batches;
- pre-commit structural validation and deterministic replay restoration; and
- one process and one DuckDB transaction boundary per simulated timeline.

The following abstractions remain rejected:

- a generic command bus, workflow registry, or universal event vocabulary;
- a generic state-machine, invariant registry, or transition framework;
- full event sourcing or a duplicate stream of routine generated facts;
- a synthetic status spanning request, PO, container, receipt, bill, and
  payment;
- services, queues, distributed transactions, or a network event bus; and
- projections, KPIs, or MotherDuck replicas acting as workflow authority.

The shared audit append semantics and the existing ledger/posting protocol
proved identical across P2P and O2C and remain shared. Deterministic command
fingerprints, result types, transition rules, and structural SQL remain local
because their semantics differ materially. O2C's signed journal-link bridge is
also domain-local; P2P does not need it. No forwarding facade, command bus,
workflow registry, generic status engine, or generic invariant runner survived
the review.

The P2P and O2C owners are split into focused command, daily-physics,
fulfillment/resolution, accounting, carrier-accrual, and integrity modules.
Every workflow and role-facing module remains at or below the architecture's
1,000-line ceiling.

## Order-to-cash decision

### 1. Business causality is clearer

Three executable public-only queries prove the document graph rather than the
presence of disconnected rows:

- DTC order and line -> allocation -> shipment -> captured customer receipt ->
  signed journal links -> exact GL accounts;
- delivered shipment -> return request -> physical receipt -> restock and
  refund credit -> signed journal links -> exact GL accounts; and
- wholesale order and line -> allocation -> shipment -> invoice -> customer
  receipt -> signed journal links -> exact GL accounts.

Each query carries the proximate cause and correlation identity without reading
`ground_truth`. Purging and replaying the relevant day regenerates the same
document, link, journal, GL-entry, and customer-effect identities and amounts.
Routine orders are not duplicated into `workflow.events`; its O2C vocabulary is
limited to checkout rejection, allocation shortfall, shipment-promise miss,
and cancellation.

### 2. Impossible states are prevented

Order-to-cash is the sole steady-state mutation owner for DTC and wholesale
orders and lines, allocations, outbound shipments, invoices, customer receipts,
returns, chargebacks, customer credits, experience effects, and accounting
links. Simulation rewind/reset is the explicit control-plane exception.

Handlers reject invalid references, illegal transitions, replay collisions,
over-allocation, over-shipment, over-receipt, over-return, over-credit, duplicate
invoices/effects, and invalid cancellation or reversal paths. After those
sole-owner checks, one pre-commit reconciler validates the cross-handler facts:
affected wholesale and invoice derivations, receipt/credit aggregates, global
reservations, customer advances, accounting-link cardinality, supported GL
accounts, and exact signed-link-to-GL equality. Both layers run before the same
transaction commits; the exhaustive scoped diagnostic and full-history
operator scan remain available through `assert_consistent`. Injected
persistence/posting failures prove document, inventory, customer, audit, and
accounting rollback together.

The deterministic 90-day run completes with zero sanity errors and zero
warnings, and every journal balances.

### 3. Agents make better decisions

A single deterministic Warehouse agent now runs two real weekly turns. On the
first turn it sees an executable wholesale backlog but no missed-promise
exception and chooses one shift. Intervening `run_tick` physics ships the
already-late reservation and records the public `shipment_promise_missed /
promise_missed` outcome. On its next turn the same agent sees that evidence and
chooses two shifts. The resulting real warehouse record has higher capacity
and throughput. The backend changes only because the briefing evidence changed.

This is a closed decision loop: observable fulfillment outcome -> next role
briefing -> changed capacity decision -> changed physical result.

## Order-to-cash 90-day parity

This comparison uses a newly reconstructed deterministic P2P world at the final
pre-O2C migration boundary and the completed ERP world. It is intentionally
paired within this table; it is not the earlier P2P acceptance fixture reported
in the historical performance section above.

| Measure | P2P world | ERP world | Delta |
| --- | ---: | ---: | ---: |
| DTC orders / items / units | 26,461 / 37,074 / 51,846 | 26,461 / 37,074 / 51,858 | 0 / 0 / +12 |
| Pre-shipment cancellations | 0 | 323 | +323 intentional lifecycle activation |
| Wholesale orders | 87 | 87 | 0 |
| DTC revenue | $2,986,777.75 | $2,949,797.30 | -$36,980.45 |
| Wholesale revenue | $3,655,047.00 | $3,655,047.00 | $0 |
| Net revenue | $6,397,851.37 | $6,369,419.52 | -$28,431.85 |
| Net income | $345,840.93 | $218,492.69 | -$127,348.24 |
| Closing cash | $3,192,963.51 | $2,933,045.14 | -$259,918.37 |
| Ending inventory units / value | 66,354 / $1,227,523.76 | 66,930 / $1,238,348.68 | +576 / +$10,824.92 |
| POs / receipts / units received | 12 / 12 / 32,604 | 12 / 12 / 32,604 | 0 |
| Shipments / units | 37,210 / 176,066 | 36,759 / 175,438 | -451 / -628 |
| AR invoices / value | 136 / $3,655,047.00 | 138 / $3,655,047.00 | +2 / $0 |
| Returns / units | 3,787 / 3,878 | 3,639 / 3,730 | -148 / -148 |
| Chargebacks | 0 | 49 / $112,977.10 | +49 intentional lifecycle activation |

The post-review run intentionally does not preserve the former zero/zero
chargeback comparator: that comparator was downstream of a dead lifecycle.
Forty-nine observable fill-rate or late-shipment failures now open and resolve
canonical chargebacks, credit the affected invoice, and post $112,977.10 to
Retailer Chargebacks (`6400`) against Accounts Receivable (`1100`). Likewise,
323 deterministic customer requests cancel accepted DTC orders before
shipment, release their reservations, and refund captured advances through
customer-credit documents. The lower DTC revenue, cash, shipments, and returns
are downstream of those newly live business events, not unexplained drift.

The current ERP run materializes 37,212 allocations, 26,518 customer receipts,
4,424 customer credits, and 69,549 signed O2C journal links. It records 678
material workflow events, 1,603 journals, and 4,003 GL lines. No GL line lacks
causation type, cause ID, or correlation ID.

## Final adjacent performance gate

The accepted measurement runs the committed pre-ERP revision and the completed
ERP fabric back-to-back on the same host, using fresh file-backed databases, the
same deterministic 90-day fixture, the same sanity boundary, and no concurrent
tests. This paired method applies the approved relative budget without treating
one historical laptop timing as a machine-independent constant.

| Measure | Accepted result |
| --- | ---: |
| Pre-ERP baseline (`76770da`) | 19.500617 s |
| Completed ERP fabric | 20.649561 s |
| Runtime change | 5.89184% slower |
| Allowed regression | no more than 10% |
| Paired runtime limit | 21.450678 s |
| Margin to paired limit | 0.801117 s |
| Historical absolute ceiling | 22.792 s |
| Margin to historical ceiling | 2.142439 s |
| Sanity findings / warnings | 0 / 0 |

The current run explicitly checkpointed after measurement: its durable WAL
fell from 66,090,530 bytes to zero, and reopening preserved the accepted state.
All 38 acceptance-table counts and the financial metrics reported above matched
the expected ERP fixture. All 62 normalized base-table fingerprints also match
the accepted pre-fix ERP artifact, and no DTC shipment identity violated its
write-date contract.

After the review fixes, a fresh isolated 90-day run completed in 16.894330 s,
still below both the 21.450678 s paired limit and the 22.792 s historical
ceiling. It produced the live chargeback and cancellation counts above with
zero sanity findings or warnings. The full integrated suite passed 441 tests
with 5 explicitly skipped.

## Final acceptance rubric

| Gate | Evidence required before acceptance | Status |
| --- | --- | --- |
| Clearer business causality | Public queries join DTC/wholesale order and line through allocation, shipment, invoice or captured advance, receipt, return/chargeback, credit/refund, and journal. Every material event answers a named causal question without private fields. | Accepted |
| Impossible-state prevention | Order-to-cash is the sole mutation owner after legacy paths are removed. Legal and illegal edges, cardinalities, over-allocation, over-shipment, over-receipt, over-return, over-credit, atomic rollback, and exact replay are tested before commit. | Accepted |
| Better agent decisions | At least one deterministic multi-turn test proves an agent changes a quantity, promise, allocation, campaign, service, or cash decision because it sees an O2C outcome or exception. Data presence alone does not pass. | Accepted |
| Business parity | A deterministic 90-day comparison reports orders, channel revenue, net income, cash, inventory, fulfillment, invoices, receipts, returns, and chargebacks. Every delta is either zero or explicitly justified as a business/accounting correction. | Accepted |
| Performance | The same 90-day fixture has zero sanity errors/warnings and stays within the approved 10% runtime regression budget. Event and journal volume is reported so audit detail cannot hide unbounded write amplification. | Accepted |
| Ownership and publication | A source scan proves migrated lifecycle tables have one mutation owner. Mutable documents full-refresh, append-only records incrementally publish, and private causality remains unpublished. | Accepted |
| Abstraction review | P2P and O2C implementations are compared after integration. Only repeated concepts that materially simplify both are extracted; speculative forwarding layers and registries are deleted or rejected. | Accepted |
| Maintainability | Workflow/role modules remain at or below 1,000 lines, focused conformance and integration suites pass, and the legacy mutation path is removed in the same change that replaces it. | Accepted |

The completed ERP fabric passes every acceptance gate.
