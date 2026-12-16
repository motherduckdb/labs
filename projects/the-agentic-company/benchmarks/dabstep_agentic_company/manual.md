# Agentic Company analyst field manual

## Purpose and audience

This manual is the shared operating context for analysts working with the Agentic Company data
snapshot. It explains how the company runs, what the major records mean, and which records should
be trusted when several systems describe the same activity. It is intentionally a field manual,
not a catalog of benchmark questions or a collection of ready-made SQL recipes.

Most management questions at the company cross functional boundaries. A commercial event may
begin as an order, become a shipment, generate a return or chargeback, and settle later in cash.
A purchase request can appear in the workflow log before it becomes a purchase order, a receipt,
and an accounts-payable bill. Analysts are expected to reconstruct those lifecycles rather than
assume that similarly named columns are interchangeable.

The snapshot supplied with the benchmark contains public operating records through 2026-07-31.
The `ground_truth` and `sim` schemas are not part of the analyst information boundary. Do not use
them, even as a cross-check.

## Evidence hierarchy

The database is an operational fabric rather than a single ledger. Use the record closest to the
business event being measured:

- Catalog records establish product, SKU, supplier, launch, and standard commercial attributes.
- DTC and wholesale documents establish customer demand. Shipment records establish fulfillment.
- Return, chargeback, credit, receipt, bill, and cash records establish realized consequences.
- Daily snapshots describe state on a date; they do not replace the transactions that led there.
- Workflow events establish approvals, rejections, transitions, and evidence available to a
  control at the time. Their JSON detail is useful audit evidence, but referenced source documents
  remain authoritative for quantities and dollars.
- Communications records, including forecasts and planning reviews, are versioned assertions.
  They should not silently overwrite realized operational records.

When a question asks what was known "as of" a date, exclude later records even if they refer to an
earlier business event. When it asks what an earlier cohort "ultimately" did by the snapshot
cutoff, the cohort is fixed using the earlier date but its allowed outcomes can extend to the stated
cutoff.

## Time, grain, and revision discipline

Date ranges are inclusive unless the question says otherwise. Calendar quarters follow ordinary
calendar boundaries; H1 is January through June. A window described as the "next N days" or as
"N days after" an anchor starts on the next calendar day and covers days 1 through N. A window
that includes its anchor is described explicitly as beginning on that date. These are calendar-day
windows, not counts of rows or business days.

The meaning of `sim_date` depends on the table. For a DTC order it is the placement date. On a
daily snapshot it is the state date. On a workflow event it is the event date. Tables with more
specific dates—such as `ship_date`, `requested_date`, `received_date`, `invoice_date`,
`paid_date`, or `actual_start_date`—should be filtered on the date that matches the event named in
the question.

Do not join facts merely because they share a date. Preserve the native grain first, aggregate to
the join key where necessary, and then combine the results. Common accidental fan-outs include:

- joining order-level totals directly to item-level rows;
- joining several returns to an item before aggregating the returns;
- joining a purchase order to both bills and receipts in one unaggregated relation;
- joining a product-level ticket to every item of a multi-item order; and
- joining a daily P&L row to a non-daily operational table before the latter is summarized.

Planning and communications tables can contain multiple statements for the same future period.
For an as-of analysis, use only statements published by the cutoff and select the most recent
applicable version at the business grain. A later forecast is a revision, not additional demand.

Round only the final reported value. Ratios should be calculated from aggregated numerators and
denominators at the requested grain unless the wording explicitly asks for an average of entity
rates. Exclude undefined ratios rather than treating a zero denominator as a zero result.

## Catalog, products, and launches

`catalog.products` is the product-family layer used in management reporting. `catalog.skus` is the
sellable and procureable variant layer. Commercial, inventory, and procurement activity normally
occurs at SKU grain and must be rolled through the catalog to answer product questions.

A SKU can exist before it launches. For an as-of catalog population, a normal active SKU has been
launched, has `is_active` set, and has not reached its discontinuation date. A future-dated launch
is still relevant to launch planning, forecasts, tooling, and supplier commitments, but it is not
part of the live assortment.

The SKU's list price and unit cost are reference economics. They support planning and replacement
cost analyses. They should not replace the price and cost recorded on an actual DTC item or the
contract price on a wholesale order item when measuring realized commerce.

Supplier relationships exist at more than one level. `primary_supplier_id` is the catalog's main
relationship. Supplier terms and quote commitments describe qualified or proposed sourcing paths.
A supplier's reliability score is a planning signal, not a statement that every shipment from that
supplier failed or succeeded.

New-product development can connect a quote commitment, a future SKU, and a capital asset. Tooling
economics belong to the recorded capital asset; launch demand belongs to the applicable forecast
version. The connection should be established through document identifiers rather than inferred
from similar names.

## DTC order-to-cash and customer behavior

### Orders and items

`dtc.orders` is the order header. It carries the customer, acquisition channel, placement date,
status, shipping dates, and order total. `dtc.order_items` carries SKU quantities and merchandise
economics. Use the item table when attribution to SKU or product matters.

Company reporting distinguishes merchandise revenue from total recognized DTC revenue. Merchandise
revenue is the order subtotal, supported at SKU grain by item `line_total`; it excludes shipping and
tax. Once an order ships, recognized DTC revenue includes that merchandise subtotal plus the order's
`shipping_revenue`, while tax remains a liability rather than revenue. Use the narrower merchandise
definition only when the question names merchandise revenue or requires item-level attribution.

An order that was placed is not necessarily fulfilled. Realized merchandise analyses generally
require a shipped order. Placement-date cohorts and shipment-date activity are different views:
the former asks what happened to demand initiated in a period; the latter asks what the operation
fulfilled in a period.

The order header total can include amounts that are not SKU merchandise. Item `line_total` is the
appropriate starting point for merchandise revenue. Item unit cost is the realized cost basis
captured with the sale. Keep those distinctions explicit when combining channel economics.

### Returns and refunds

`dtc.returns` is a later event tied to both the order and the order item. The return request date
controls when the issue became observable. Accepted units and refund dollars answer different
questions; do not substitute one for the other.

The return record describes the operational case; the posted customer-credit document describes
the accounting consequence. A requested return can exist before any money is refunded, and a
later reversal can compensate an earlier credit. For realized economics, use credit date and the
signed credit lifecycle rather than assuming the request date or the return's summary amount is a
posting date. Ordinary refunds add to the refund total; compensating credits whose `credit_type`
is `reversal` subtract from it.

The amount on a customer credit is the amount returned to the customer and can include tax. Item
`line_total` is merchandise-only, so a merchandise-revenue analysis removes the credit's
`tax_amount` before netting the refund. A contribution analysis has a second consequence: accepted
units that were actually restocked restore inventory and reverse their recorded item cost. Units
not restocked do not reverse cost. These revenue and cost effects arise from the same return but
must not be collapsed into a single tax-inclusive number.

Aggregate eligible return and credit consequences at the order-item grain before joining them to
merchandise. This avoids multiplying the original item revenue when an item has more than one
return record or credit event.

### Customers, cohorts, and sequences

`dtc.customers.first_order_date` and `acquisition_channel` establish the acquisition cohort. Once
a cohort has been selected, include all eligible customers in its denominator, including customers
with no later qualifying activity, when the question asks for an average per acquired customer.

Order sequence is based on shipped orders when the question concerns realized repeat behavior.
Use deterministic ordering—shipment date, then order identifier—because multiple orders can share
a date. "After the first order" excludes the first order itself. A first-to-second interval is the
calendar difference between those two ordered events.

Customer windows are anchored on the named event, such as first order or first return. Keep each
customer's anchor before joining subsequent activity. Otherwise customers with several qualifying
anchors can have the same revenue or ticket counted repeatedly.

## Marketing planning and attribution

`marketing.ad_spend_daily` records daily spend and attributed revenue by channel. Attributed
revenue is a marketing measurement and should not be assumed to equal DTC order revenue. Use the
marketing series for campaign and attribution questions; use DTC orders and returns for realized
customer-value questions.

Paid-channel cohort analysis therefore usually has two sides: investment during the acquisition
period and customer outcomes observed by a later cutoff. A customer belongs to the channel recorded
on the customer or acquisition order even if later orders arrive through another touchpoint.

`marketing.spend_planning_reviews` represents decisions made with the information available on the
review date. Modeled marginal results are incremental expectations, not forecasts of total channel
revenue. A fair outcome comparison uses adjacent, like-for-like channel windows and asks whether
the revenue after the intervention improved relative to an appropriate prior baseline.

When comparing quarters, aggregate each period before calculating change. Summing daily ratios or
averaging channel-level ratios can give a different and usually misleading result. For newly
acquired-customer value, first build the customer cohort, observe each customer's allowed window,
net eligible refunds, and only then average within channel.

### Published communications

`comms.memos` is the company's public business-communication and decision-summary record. Every
memo row is part of that published record. Its `audience` field identifies the roles for whom the
message is most relevant; it is routing metadata, not an access-control or public/private flag.
Audience-specific analysis should filter that field only when the question explicitly names an
audience.

## Wholesale demand, service, and deductions

### Accounts, orders, items, and shipments

`wholesale.retail_accounts` stores the account master and default commercial expectations.
`wholesale.wholesale_orders` stores order-level demand and summarized quantities.
`wholesale.wholesale_order_items` stores SKU, quantity, and contract unit price.
`wholesale.wholesale_shipments` is the fulfillment record and can contain multiple shipments for
one order item.

Use order dates to identify demand cohorts and shipment dates to identify realized fulfillment.
For SKU revenue, quantity comes from shipment records and price comes from the linked order item.
For outstanding demand, compare ordered item quantity with cumulative linked shipments, never with
an unrelated current inventory field.

### Terms that change over time

Account master values are current defaults. `wholesale.line_reviews` records negotiated changes
and their effective dates. For an account created through the prospect lifecycle,
`wholesale.account_prospects.lifecycle_payload` preserves the original won terms. Historical order
analysis must use the terms in force when each order was placed: the applicable applied line review,
or the won acquisition term when no review yet applied. Do not apply a July account-master value
retrospectively to January orders.

Service performance is evaluated on aggregate eligible quantities for the account and period.
The required level is a contractual threshold. The size of a miss is often communicated in basis
points so small differences remain legible.

### Chargebacks, credits, and receivables

Chargebacks are wholesale deduction claims associated with an account or order. The claim amount
records what was asserted; it is not automatically a realized loss. When an accepted or upheld
chargeback receives a posted customer credit, that ordinary AR credit or cash refund is the
realized loss: it reduces receivables or cash and posts the chargeback expense. Do not subtract
that credit from the claim and call the remainder the loss. A compensating customer credit with
`credit_type='reversal'` has the opposite sign and offsets the earlier realized loss.

Keep cohort and consequence dates distinct. A shipment or order date normally establishes which
commerce belongs to a commercial period. `credit_date` establishes when its deduction became
realized. A loss observed through a cutoff can therefore be posted after the shipment period. Use
the order, shipment, chargeback, invoice, and credit links to preserve that lifecycle.

Invoices belong to accounts receivable. `amount_paid` and `amount_credited` reduce the open balance.
An invoice contributes overdue exposure only after its due date and only to the extent that a
positive balance remains. Dollar-days intentionally combines balance size and the length of time
overdue; it is not the same as average days past due.

## Inventory state and demand coverage

`ops.inventory_snapshots` is a daily SKU state table. `on_hand_units`, reserved units,
`available_units`, and `on_order_units` answer different questions. Available inventory is what can
be promised after reservations. On-order inventory is inbound and should not be added again from
purchase orders unless the question explicitly calls for a document-level reconstruction.

Inventory capital also has two distinct layers. Snapshot `inventory_value` is the recorded cost of
stock the company already owns. Units still on order are purchase commitments and are not included
in that owned-stock value. When management refers to total capital committed to a SKU's inventory,
combine owned inventory value with the on-order commitment valued at the snapshot's `unit_cost`.
Allocated or reserved units remain part of owned inventory and therefore are not an additional
capital layer.

`is_stocked_out` is the operational stockout indicator for the snapshot date. Missing snapshot rows
are not stockout days. For a consecutive streak, adjacency in calendar dates matters; two stockout
rows separated by a date with no stockout are separate episodes.

Demand coverage uses realized shipped units, not placed units, unless the question explicitly asks
about backlog. Omnichannel demand joins DTC item quantities from shipped orders with wholesale
shipment quantities. Align both channels to the same SKU and date window before combining them.

Trailing demand is a run rate, not a forecast. It can be projected across a future interval for a
simple scenario, but the projection should retain the requested trailing window and state date.
Forecast records are a separate planning source and should be used when the question explicitly
calls for forecast demand.

A stockout-opportunity estimate is counterfactual. A reasonable internal approach uses realized
unit contribution observed while the SKU was available to value days when it was unavailable.
This is a planning estimate, not booked revenue, and it should keep channel economics distinct
until the SKU-day evidence has been assembled.

## Procurement, inbound logistics, and obligations

### Purchase-order lifecycle

`ops.purchase_orders` is authoritative for SKU, supplier, quantity, cost, payment terms, expected
dates, and current status. A purchase request in the workflow log is not an order until the
correlated creation event and PO document exist.

Expected dates can change. Supplier schedule-change events preserve prior and revised dates in
their detail. Those event fields establish the delay window; the PO identifies the affected SKU.
When assessing the operational risk of a delay, relate the length of that window to inventory and
recent demand rather than treating every delayed day as a stockout.

`ops.inbound_containers` and `ops.po_receipts` describe different stages of inbound execution.
Container demurrage is a landed logistics cost. Its container field is cumulative state, whereas a
demurrage AP bill records the dated accrual. Use the bill date for period expense and the container
link for supplier attribution. Damaged receipt units are a quality loss that can be valued using
the linked PO's unit cost. Receipt expected quantities should not be mistaken for PO ordered
quantities when measuring receiving quality.

### Supplier exposure

Supplier cash exposure can appear both in purchase-order payment fields and in `finance.ap_bills`.
AP is authoritative once an obligation has been billed. For unbilled open orders, unpaid deposit
or balance fields can supply the remaining obligation. Exclude PO obligations already represented
by a linked AP bill before combining the two populations.

Due-date and arrival-date filters serve different purposes. A cash-requirement question uses bill
due dates and the dates on which unbilled order payments are expected to become necessary. Supplier
goods AP is created when production ships, not when inventory arrives. Its due date is the ship
date plus the active SKU-supplier payment terms; where no effective term row exists, company policy
uses a 30-day fallback. An unpaid deposit on an open PO is already a cash requirement. An unbilled
balance becomes due on expected ship date plus those terms. An inventory question instead uses
expected arrival or receipt dates.

Bill exclusion must also respect what the bill represents. A supplier-goods bill linked to a PO
can replace its unbilled balance in an obligations calculation. A freight or demurrage bill that
happens to reference related inbound activity does not represent the supplier-goods balance and
must not suppress it.

Supplier names and reliability come from the catalog master. Group procurement and inbound facts
by supplier identifier first, then join the display name. This prevents name variations from
splitting one supplier.

## Customer support and product quality

`cx.support_tickets` records the issue category, customer and order links, opening and resolution
timing, and any support-issued refund. `dtc.returns` is a separate operational return record. A
support refund should not be assumed to have a matching return, and a return refund should not be
assumed to have a support ticket.

Defect and damage are the company's core product-quality ticket categories. Other categories can
still be relevant as follow-on contacts after a quality incident. Resolution hours measure service
effort and elapsed handling; ticket counts measure contact volume.

Product attribution begins with the ticket's order. If the order contains one product, attribution
is direct. If an order contains several products and the record does not identify the responsible
item, do not assign the entire ticket value to every product. Use an explicit neutral allocation
when the question permits it, or restrict the analysis to single-product orders.

For incident-follow-up analysis, anchor each customer on the first qualifying incident and exclude
the anchor from subsequent-contact totals. A customer with several issues should not be allowed to
open several overlapping follow-up windows unless the question explicitly requests incident-level
rather than customer-level measurement.

Return refunds and support refunds can both represent observable quality cash cost. They remain
separate evidence streams until product attribution is resolved. Multi-product allocations should
conserve the original ticket amount.

## Finance, cash, and liquidity

`finance.pnl_daily` is accrual performance. `finance.cash_daily` is cash movement and balance.
Revenue, EBITDA, net income, cash net change, and closing cash are not interchangeable. The gap
between an accrual measure and cash is meaningful precisely because collections, supplier
payments, deposits, financing, debt service, and capital expenditure occur on different schedules.

When diagnosing a monthly EBITDA-to-cash divergence, first identify the month from complete daily
P&L and cash series. Then inspect the cash-flow components for that month. Operating revenue and a
working-capital cash inflow should not be counted as the same measure merely because both relate to
sales.

Cash-flow component columns retain ledger sign: cash inflows are positive and cash outflows are
negative. Reports should preserve the published column name when they ask which line drove a
movement. Working-capital and non-operating candidates include wholesale collections, inventory
liquidation, supplier AP, deposits, financing, debt service, and capital expenditure. DTC customer
receipts, payroll, and marketing are operating lines rather than members of that candidate set.

Available liquidity is the amount accessible on the snapshot date, not just closing cash. A
near-term coverage analysis should compare that point-in-time resource with obligations due in the
specified horizon. As in supplier analysis, billed AP and unbilled purchase-order requirements
must be kept mutually exclusive.

Capital assets in `finance.capex` carry gross and net book values. Net book value represents the
remaining capitalized amount at the snapshot. It is appropriate for remaining-capital-intensity
questions, while the original purchase price may be appropriate for historical cash-spend
questions.

## People, hiring, and capacity

`hr.departments` is the department master. `hr.department_load_daily` records daily headcount,
workload, capacity, utilization, and whether capacity was binding. It is the preferred source for
day-level operating capacity. Utilization is stored as a ratio even though management displays it
as a percentage; a difference between two utilization ratios must be multiplied by 100 when the
answer is requested in percentage points. `hr.headcount_monthly` explains monthly movement through
hires, attrition, and layoffs. A row dated at the start of a month summarizes the preceding month's
flows and ending state, so the July 1 row captures June activity and the January 1 row captures
December activity.

The capacity surface does not necessarily contain every department or role represented in company
headcount. For a published companywide total on a specific day, use `finance.kpi_daily.headcount_total`.
Do not reconstruct that KPI by summing the departments that happen to have daily workload and
capacity rows.

`hr.requisitions` follows a role request through approval and hiring. The requested date,
expected start, and actual start describe different stages. Capacity impact should be anchored on
actual start for filled roles; an approved but unfilled requisition has not added operating
capacity.

Comparing conditions before and after a hire requires complete, non-overlapping calendar windows
for the same department. Use daily utilization rather than a monthly headcount table for that
comparison. A lower post-start utilization indicates that the department had more capacity
relative to workload, though other simultaneous changes can contribute.

Net additions describe aggregate headcount flow over a period. To evaluate whether pressure
persisted after hiring, identify the department's last relevant start and inspect binding days from
that point forward. Counting all H1 binding days would mix the problem that motivated hiring with
the residual condition after hiring.

`hr.payroll_runs` records payroll cost for a department and pay period. Daily load rows provide
head-days. A run's `sim_date` is its payday, while `period_start` and `period_end` identify the
inclusive service period that earned the cost. For calendar-quarter comparisons, allocate the run
cost evenly over its service days, including days from runs paid just outside the quarter, then
combine it with daily head-days. Require complete daily coverage in both comparison periods.
Payroll-run headcount is not a substitute for daily head-days across a quarter. Departments absent
from either published surface do not have a comparable payroll-cost-per-head-day series.

## Workflow controls and audit reconstruction

`workflow.events` is an append-only audit surface. The important identifiers have distinct roles:

- `event_id` identifies one logged event.
- `document_type` and `document_id` identify the business document being acted on.
- `correlation_id` links events belonging to one lifecycle.
- `causation_type` and `causation_id` identify the initiating action.
- `outcome` states what happened, while `reason_code` classifies why.

Retries are separate events. They may be legitimate repeated control attempts rather than duplicate
rows. Count attempts when evaluating control friction, but deduplicate document evidence when the
question asks for the underlying commitments. Never deduplicate solely on date: several distinct
documents can move on the same day.

The `detail` JSON contains event-specific evidence. Numeric fields such as a ceiling and aggregate
exposure describe the control's calculation for that attempt. Arrays of PO, forecast, or customer
order identifiers are pointers to the records that caused a decision. For an independent audit,
expand those arrays, deduplicate references at the relevant entity grain, and retrieve quantities
from the referenced operational documents.

Purchase-request lifecycles are joined by correlation identifier. Use the first accepted request
event and the first accepted PO-creation event when measuring elapsed conversion. Rejected release
attempts between them remain part of the same lifecycle and explain delay or escalation.

SKU-discontinuation controls may reject an attempt because inbound supply, positive forecasts,
open customer demand, or active commercial placements still exist. Placement records signal a
commercial commitment but do not necessarily carry a unit quantity. A unit reconstruction should
therefore total only evidence that resolves to units and should not treat counts of references as
quantities. If a reference is cited on several rejected attempts, establish an explicit observation
point before deduplicating it. For a first-citation reconstruction, retain the first rejection date
and reconstruct quantities immediately before that day's action: subtract earlier receipts from
POs and earlier SKU-specific outbound shipments from customer orders. A cutoff-state remainder is
not interchangeable with that event-time remainder.

## Reporting and answer conventions

Use the exact entity label requested: product name, account name, supplier name, department name,
SKU, request ID, or purchase-order ID. Apply the question's explicit tie-break after the metric is
calculated at the requested grain.

Percentages are expressed on a 0-to-100 scale. Basis points are percentage-point differences
multiplied by 100. Currency symbols and percent signs are omitted from benchmark answers because
the answer criteria carry the unit.

For compound answers, a colon separates components. Lists are comma-separated without brackets.
Keep requested ordering for ranked lists. Return `Not Applicable` only when the requested
population or denominator truly does not exist; do not use it to hide an uncertain derivation.
