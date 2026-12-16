# Agentic Company DABstep question catalog

Gold-answer catalog generated from the public company snapshot through 2026-07-31.

## T01 — Product portfolio and unit economics

### AC-001 · Easy

**Question:** As of 2026-07-31, how many SKUs had launched and were active?

**Guidelines:** Answer must be just a whole number with no decimal places. If the question does not have a relevant or applicable answer, respond with 'Not Applicable'.

**Answer criteria:** `{"comparison": "numeric", "decimals": 0, "shape": "integer", "tolerance": 0, "type": "number"}`

**Gold answer:** `13`

**Source tables:** `catalog.skus`

### AC-002 · Hard

**Question:** As of 2026-07-31, which product produced the most net realized contribution from commerce initiated during 2026 H1? Break ties alphabetically by product name.

**Guidelines:** Answer must be just {product_name}:{value}, with value rounded to 2 decimals; do not include a currency or percent sign. If the question does not have a relevant or applicable answer, respond with 'Not Applicable'.

**Answer criteria:** `{"comparison": "normalized left component and numeric right component", "decimals": 2, "delimiter": ":", "shape": "{left}:{number}", "tolerance": 0.01, "type": "label:number"}`

**Gold answer:** `Foldflat Camp Kitchen:2922657.73`

**Source tables:** `catalog.products`, `catalog.skus`, `dtc.orders`, `dtc.order_items`, `dtc.returns`, `finance.customer_credits`, `wholesale.wholesale_shipments`, `wholesale.wholesale_orders`, `wholesale.wholesale_order_items`, `wholesale.chargebacks`

### AC-003 · Hard

**Question:** If every active primary supplier with reliability below 0.90 stopped accepting new business after 2026-07-31, which SKU would put the most August–September 2026 forecast list gross profit at risk? Break ties by SKU.

**Guidelines:** Answer must be just {sku}:{value}, with value rounded to 2 decimals; do not include a currency or percent sign. If the question does not have a relevant or applicable answer, respond with 'Not Applicable'.

**Answer criteria:** `{"comparison": "normalized left component and numeric right component", "decimals": 2, "delimiter": ":", "shape": "{left}:{number}", "tolerance": 0.01, "type": "label:number"}`

**Gold answer:** `SKU-96F0D84081:196680.00`

**Source tables:** `catalog.skus`, `catalog.suppliers`, `comms.forecasts`

### AC-004 · Hard

**Question:** Among SKUs scheduled to launch after 2026-07-31 but before year-end, which had the greatest remaining tooling net book value per unit in the latest forecast for its launch month? Break ties by SKU.

**Guidelines:** Answer must be just {sku}:{value}, with value rounded to 2 decimals; do not include a currency or percent sign. If the question does not have a relevant or applicable answer, respond with 'Not Applicable'.

**Answer criteria:** `{"comparison": "normalized left component and numeric right component", "decimals": 2, "delimiter": ":", "shape": "{left}:{number}", "tolerance": 0.01, "type": "label:number"}`

**Gold answer:** `SKU-D6550CEDC6:29.70`

**Source tables:** `catalog.skus`, `comms.forecasts`, `ops.supplier_quote_commitments`, `finance.capex`

## T02 — DTC customers and realized revenue

### AC-005 · Easy

**Question:** Which acquisition channel produced the most DTC orders placed in June 2026 that ultimately shipped?

**Guidelines:** Answer must be just the channel name, with no explanation. If the question does not have a relevant or applicable answer, respond with 'Not Applicable'.

**Answer criteria:** `{"comparison": "case-insensitive normalized string; punctuation and extra whitespace ignored; fuzzy similarity > 0.95", "shape": "one concise label", "type": "string"}`

**Gold answer:** `organic_search`

**Source tables:** `dtc.orders`

### AC-006 · Hard

**Question:** For the 2026 Q1 customer cohort, which acquisition channel produced the highest average 90-day net merchandise revenue per acquired customer? Break ties alphabetically.

**Guidelines:** Answer must be just {channel}:{value}, with value rounded to 2 decimals; do not include a currency or percent sign. If the question does not have a relevant or applicable answer, respond with 'Not Applicable'.

**Answer criteria:** `{"comparison": "normalized left component and numeric right component", "decimals": 2, "delimiter": ":", "shape": "{left}:{number}", "tolerance": 0.01, "type": "label:number"}`

**Gold answer:** `email:251.44`

**Source tables:** `dtc.customers`, `dtc.orders`, `dtc.order_items`, `dtc.returns`, `finance.customer_credits`

### AC-007 · Hard

**Question:** Among customers acquired in 2026 Q1 who placed at least two shipped orders by 2026-06-30, which product generated the most contribution after each customer's first shipped order, using refunds known by 2026-07-31? Break ties alphabetically by product name.

**Guidelines:** Answer must be just {product_name}:{value}, with value rounded to 2 decimals; do not include a currency or percent sign. If the question does not have a relevant or applicable answer, respond with 'Not Applicable'.

**Answer criteria:** `{"comparison": "normalized left component and numeric right component", "decimals": 2, "delimiter": ":", "shape": "{left}:{number}", "tolerance": 0.01, "type": "label:number"}`

**Gold answer:** `Foldflat Camp Kitchen:83207.00`

**Source tables:** `dtc.customers`, `dtc.orders`, `dtc.order_items`, `dtc.returns`, `finance.customer_credits`, `catalog.skus`, `catalog.products`

### AC-008 · Hard

**Question:** For customers acquired in 2026 Q1 who placed a second shipped order by 2026-07-31, which acquisition channel had the longest median interval between the first and second shipped orders? Break ties alphabetically.

**Guidelines:** Answer must be just {channel}:{value}, with value rounded to 2 decimals; do not include a currency or percent sign. If the question does not have a relevant or applicable answer, respond with 'Not Applicable'.

**Answer criteria:** `{"comparison": "normalized left component and numeric right component", "decimals": 2, "delimiter": ":", "shape": "{left}:{number}", "tolerance": 0.01, "type": "label:number"}`

**Gold answer:** `paid_search:77.00`

**Source tables:** `dtc.customers`, `dtc.orders`

## T03 — Marketing efficiency and planning

### AC-009 · Easy

**Question:** Which paid marketing channel had the highest total ad spend during 2026 H1?

**Guidelines:** Answer must be just the channel name, with no explanation. If the question does not have a relevant or applicable answer, respond with 'Not Applicable'.

**Answer criteria:** `{"comparison": "case-insensitive normalized string; punctuation and extra whitespace ignored; fuzzy similarity > 0.95", "shape": "one concise label", "type": "string"}`

**Gold answer:** `paid_social`

**Source tables:** `marketing.ad_spend_daily`

### AC-010 · Hard

**Question:** Among affiliate, paid_search, and paid_social, which channel had the highest net merchandise revenue multiple on H1 acquisition spend by 2026-07-31? Break ties alphabetically.

**Guidelines:** Answer must be just {channel}:{value}, with value rounded to 4 decimals; do not include a currency or percent sign. If the question does not have a relevant or applicable answer, respond with 'Not Applicable'.

**Answer criteria:** `{"comparison": "normalized left component and numeric right component", "decimals": 4, "delimiter": ":", "shape": "{left}:{number}", "tolerance": 0.0001, "type": "label:number"}`

**Gold answer:** `affiliate:10.1452`

**Source tables:** `marketing.ad_spend_daily`, `dtc.customers`, `dtc.orders`, `dtc.order_items`, `dtc.returns`, `finance.customer_credits`

### AC-011 · Hard

**Question:** Which paid channel increased spend from 2026 Q1 to Q2 by the greatest percentage despite a decline in average 30-day net merchandise revenue from newly acquired customers? Break ties alphabetically.

**Guidelines:** Answer must be just {channel}:{value}, with value rounded to 2 decimals; do not include a currency or percent sign. If the question does not have a relevant or applicable answer, respond with 'Not Applicable'.

**Answer criteria:** `{"comparison": "normalized left component and numeric right component", "decimals": 2, "delimiter": ":", "shape": "{left}:{number}", "tolerance": 0.01, "type": "label:number"}`

**Gold answer:** `paid_social:1.87`

**Source tables:** `marketing.ad_spend_daily`, `dtc.customers`, `dtc.orders`, `dtc.order_items`, `dtc.returns`, `finance.customer_credits`

### AC-012 · Hard

**Question:** Which 2026 H1 marketing spend-planning review had the largest absolute error between modeled incremental revenue and the following week's realized attributed-revenue lift over the preceding week? Break ties by review_id.

**Guidelines:** Answer must be just {review_id}:{value}, with value rounded to 2 decimals; do not include a currency or percent sign. If the question does not have a relevant or applicable answer, respond with 'Not Applicable'.

**Answer criteria:** `{"comparison": "normalized left component and numeric right component", "decimals": 2, "delimiter": ":", "shape": "{left}:{number}", "tolerance": 0.01, "type": "label:number"}`

**Gold answer:** `MKT-SPEND-REVIEW-20260105:2919.56`

**Source tables:** `marketing.spend_planning_reviews`, `marketing.ad_spend_daily`

## T04 — Wholesale account performance

### AC-013 · Easy

**Question:** Which active retail account had the longest contractual payment terms on 2026-07-31? Break ties alphabetically by account name.

**Guidelines:** Answer must be just the account name, with no explanation. If the question does not have a relevant or applicable answer, respond with 'Not Applicable'.

**Answer criteria:** `{"comparison": "case-insensitive normalized string; punctuation and extra whitespace ignored; fuzzy similarity > 0.95", "shape": "one concise label", "type": "string"}`

**Gold answer:** `Cedarpoint Outfitters`

**Source tables:** `wholesale.retail_accounts`

### AC-014 · Hard

**Question:** Which retail accounts breached the service commitment in force for wholesale orders placed during 2026 H1, and by how many basis points? Return account:shortfall pairs from largest to smallest shortfall, rounding each shortfall to two decimal places.

**Guidelines:** Answer must be a comma-separated list of {account_name}:{value} pairs, with every value rounded to 2 decimals; for example: A:12.34, B:5.67. Do not include brackets or a currency or percent sign. If the answer is an empty list, reply with an empty string. Keep the requested order. If the question does not have a relevant or applicable answer, respond with 'Not Applicable'.

**Answer criteria:** `{"comparison": "case-insensitive normalized label components and numeric value components; exact element count", "decimals": 2, "delimiter": ",", "element_type": "label:number", "empty_answer": "", "order_sensitive": true, "shape": "comma-separated {label}:{number} pairs without brackets", "tolerance": 0.005, "type": "list[string]"}`

**Gold answer:** `Cedarpoint Outfitters:406.67, ParcelPeak Marketplace:45.69`

**Source tables:** `wholesale.retail_accounts`, `wholesale.account_prospects`, `wholesale.line_reviews`, `wholesale.wholesale_orders`

### AC-015 · Hard

**Question:** Which retail account suffered the highest net chargeback loss as a percentage of 2026 H1 shipped revenue, using losses posted through 2026-07-31? Break ties alphabetically.

**Guidelines:** Answer must be just {account_name}:{value}, with value rounded to 4 decimals; do not include a currency or percent sign. If the question does not have a relevant or applicable answer, respond with 'Not Applicable'.

**Answer criteria:** `{"comparison": "normalized left component and numeric right component", "decimals": 4, "delimiter": ":", "shape": "{left}:{number}", "tolerance": 0.0001, "type": "label:number"}`

**Gold answer:** `ParcelPeak Marketplace:1.9320`

**Source tables:** `wholesale.retail_accounts`, `wholesale.chargebacks`, `wholesale.wholesale_shipments`, `wholesale.wholesale_order_items`, `finance.customer_credits`

### AC-016 · Hard

**Question:** Among line reviews applied on 2026-01-01, which account experienced the largest deterioration in wholesale order fill rate from the preceding 60 days to the following 60 days? Break ties alphabetically.

**Guidelines:** Answer must be just {account_name}:{value}, with value rounded to 2 decimals; do not include a currency or percent sign. If the question does not have a relevant or applicable answer, respond with 'Not Applicable'.

**Answer criteria:** `{"comparison": "normalized left component and numeric right component", "decimals": 2, "delimiter": ":", "shape": "{left}:{number}", "tolerance": 0.01, "type": "label:number"}`

**Gold answer:** `ParcelPeak Marketplace:14.31`

**Source tables:** `wholesale.retail_accounts`, `wholesale.line_reviews`, `wholesale.wholesale_orders`

## T05 — Inventory availability and demand cover

### AC-017 · Easy

**Question:** How many SKUs were marked stocked out in the inventory snapshot on 2026-07-31?

**Guidelines:** Answer must be just a whole number with no decimal places. If the question does not have a relevant or applicable answer, respond with 'Not Applicable'.

**Answer criteria:** `{"comparison": "numeric", "decimals": 0, "shape": "integer", "tolerance": 0, "type": "number"}`

**Gold answer:** `0`

**Source tables:** `ops.inventory_snapshots`

### AC-018 · Hard

**Question:** Which SKU had the greatest estimated contribution opportunity lost to stockout days during 2026 H1? Break ties by SKU.

**Guidelines:** Answer must be just {sku}:{value}, with value rounded to 2 decimals; do not include a currency or percent sign. If the question does not have a relevant or applicable answer, respond with 'Not Applicable'.

**Answer criteria:** `{"comparison": "normalized left component and numeric right component", "decimals": 2, "delimiter": ":", "shape": "{left}:{number}", "tolerance": 0.01, "type": "label:number"}`

**Gold answer:** `SKU-0102:129910.07`

**Source tables:** `ops.inventory_snapshots`, `dtc.orders`, `dtc.order_items`, `wholesale.wholesale_shipments`, `wholesale.wholesale_order_items`, `catalog.skus`

### AC-019 · Hard

**Question:** On 2026-07-31, which active launched SKU had the highest total committed inventory capital per unit shipped across both channels during the preceding 90 days? Break ties by SKU.

**Guidelines:** Answer must be just {sku}:{value}, with value rounded to 2 decimals; do not include a currency or percent sign. If the question does not have a relevant or applicable answer, respond with 'Not Applicable'.

**Answer criteria:** `{"comparison": "normalized left component and numeric right component", "decimals": 2, "delimiter": ":", "shape": "{left}:{number}", "tolerance": 0.01, "type": "label:number"}`

**Gold answer:** `SKU-0103:215.10`

**Source tables:** `ops.inventory_snapshots`, `catalog.skus`, `dtc.orders`, `dtc.order_items`, `wholesale.wholesale_shipments`

### AC-020 · Hard

**Question:** Using the inventory position on 2026-07-31, inbound purchase orders expected by 2026-08-31, and the trailing 28-day omnichannel run rate, which active launched SKU had the lowest projected ending units on 2026-08-31? Break ties by SKU.

**Guidelines:** Answer must be just {sku}:{value}, with value rounded to 2 decimals; do not include a currency or percent sign. If the question does not have a relevant or applicable answer, respond with 'Not Applicable'.

**Answer criteria:** `{"comparison": "normalized left component and numeric right component", "decimals": 2, "delimiter": ":", "shape": "{left}:{number}", "tolerance": 0.01, "type": "label:number"}`

**Gold answer:** `SKU-0203:505.71`

**Source tables:** `catalog.skus`, `ops.inventory_snapshots`, `ops.purchase_orders`, `ops.inbound_containers`, `ops.po_receipts`, `dtc.orders`, `dtc.order_items`, `wholesale.wholesale_shipments`

## T06 — Procurement and supplier risk

### AC-021 · Easy

**Question:** Which active supplier had the highest reliability_score on 2026-07-31? Break ties alphabetically by supplier name.

**Guidelines:** Answer must be just the supplier name, with no explanation. If the question does not have a relevant or applicable answer, respond with 'Not Applicable'.

**Answer criteria:** `{"comparison": "case-insensitive normalized string; punctuation and extra whitespace ignored; fuzzy similarity > 0.95", "shape": "one concise label", "type": "string"}`

**Gold answer:** `Haneul Mobility Works`

**Source tables:** `catalog.suppliers`

### AC-022 · Hard

**Question:** Which supplier was associated with the most inbound landed-quality leakage during 2026 H1 when accrued demurrage and the purchase cost of damaged receipt units are considered together? Break ties alphabetically.

**Guidelines:** Answer must be just {supplier_name}:{value}, with value rounded to 2 decimals; do not include a currency or percent sign. If the question does not have a relevant or applicable answer, respond with 'Not Applicable'.

**Answer criteria:** `{"comparison": "normalized left component and numeric right component", "decimals": 2, "delimiter": ":", "shape": "{left}:{number}", "tolerance": 0.01, "type": "label:number"}`

**Gold answer:** `Mekong Form & Pack:85131.00`

**Source tables:** `ops.inbound_containers`, `ops.po_receipts`, `ops.purchase_orders`, `finance.ap_bills`, `catalog.suppliers`

### AC-023 · Hard

**Question:** As of 2026-07-31, which supplier represented the largest cash requirement due by 2026-08-30 after avoiding double-counting purchase-order obligations already represented by AP bills? Break ties alphabetically.

**Guidelines:** Answer must be just {supplier_name}:{value}, with value rounded to 2 decimals; do not include a currency or percent sign. If the question does not have a relevant or applicable answer, respond with 'Not Applicable'.

**Answer criteria:** `{"comparison": "normalized left component and numeric right component", "decimals": 2, "delimiter": ":", "shape": "{left}:{number}", "tolerance": 0.01, "type": "label:number"}`

**Gold answer:** `Haneul Mobility Works:151470.00`

**Source tables:** `finance.ap_bills`, `ops.purchase_orders`, `catalog.sku_supplier_terms`, `catalog.suppliers`

### AC-024 · Hard

**Question:** For purchase orders delayed by a supplier during 2026 H1, which delay window would consume the largest percentage of the SKU's available inventory on the original arrival date if trailing 28-day omnichannel shipped demand continued? Break ties by purchase-order ID.

**Guidelines:** Answer must be just {purchase_order_id}:{value}, with value rounded to 2 decimals; do not include a currency or percent sign. If the question does not have a relevant or applicable answer, respond with 'Not Applicable'.

**Answer criteria:** `{"comparison": "normalized left component and numeric right component", "decimals": 2, "delimiter": ":", "shape": "{left}:{number}", "tolerance": 0.01, "type": "label:number"}`

**Gold answer:** `PO-20251124-0002:65.25`

**Source tables:** `workflow.events`, `ops.purchase_orders`, `ops.inventory_snapshots`, `dtc.orders`, `dtc.order_items`, `wholesale.wholesale_shipments`

## T07 — Customer experience and product quality

### AC-025 · Easy

**Question:** What was the most common support-ticket category opened during 2026 Q2? Break ties alphabetically.

**Guidelines:** Answer must be just the category, with no explanation. If the question does not have a relevant or applicable answer, respond with 'Not Applicable'.

**Answer criteria:** `{"comparison": "case-insensitive normalized string; punctuation and extra whitespace ignored; fuzzy similarity > 0.95", "shape": "one concise label", "type": "string"}`

**Gold answer:** `return`

**Source tables:** `cx.support_tickets`

### AC-026 · Hard

**Question:** Which product generated the largest observable customer-quality cash cost during 2026 H1 when return refunds and defect-or-damage support refunds are combined without over-allocating multi-product tickets? Break ties alphabetically.

**Guidelines:** Answer must be just {product_name}:{value}, with value rounded to 2 decimals; do not include a currency or percent sign. If the question does not have a relevant or applicable answer, respond with 'Not Applicable'.

**Answer criteria:** `{"comparison": "normalized left component and numeric right component", "decimals": 2, "delimiter": ":", "shape": "{left}:{number}", "tolerance": 0.01, "type": "label:number"}`

**Gold answer:** `Foldflat Camp Kitchen:192662.83`

**Source tables:** `dtc.returns`, `finance.customer_credits`, `dtc.order_items`, `cx.support_tickets`, `catalog.skus`, `catalog.products`

### AC-027 · Hard

**Question:** For customers whose first 2026 H1 defect-or-damage ticket concerned a single-product order, which product generated the most follow-on support resolution hours from additional tickets opened for those customers during calendar days 1 through 30 after the triggering ticket date, starting on the next calendar day? Exclude the triggering ticket, count each customer once, and break ties alphabetically.

**Guidelines:** Answer must be just {product_name}:{value}, with value rounded to 2 decimals; do not include a currency or percent sign. If the question does not have a relevant or applicable answer, respond with 'Not Applicable'.

**Answer criteria:** `{"comparison": "normalized left component and numeric right component", "decimals": 2, "delimiter": ":", "shape": "{left}:{number}", "tolerance": 0.01, "type": "label:number"}`

**Gold answer:** `Foldflat Camp Kitchen:183.67`

**Source tables:** `cx.support_tickets`, `dtc.order_items`, `catalog.skus`, `catalog.products`

### AC-028 · Hard

**Question:** Among acquisition channels whose customers recorded a first return during 2026 H1, which had the lowest percentage recovery in shipped recognized revenue during the 30 days after that return versus the preceding 30 days? Break ties alphabetically.

**Guidelines:** Answer must be just {channel}:{value}, with value rounded to 4 decimals; do not include a currency or percent sign. If the question does not have a relevant or applicable answer, respond with 'Not Applicable'.

**Answer criteria:** `{"comparison": "normalized left component and numeric right component", "decimals": 4, "delimiter": ":", "shape": "{left}:{number}", "tolerance": 0.0001, "type": "label:number"}`

**Gold answer:** `paid_search:3.2900`

**Source tables:** `dtc.customers`, `dtc.orders`, `dtc.returns`

## T08 — Financial health and cash conversion

### AC-029 · Easy

**Question:** What was closing cash on 2026-07-31?

**Guidelines:** Answer must be just a number rounded to 2 decimals. Do not include a currency or percent sign. If the question does not have a relevant or applicable answer, respond with 'Not Applicable'.

**Answer criteria:** `{"comparison": "numeric", "decimals": 2, "shape": "fixed-point with 2 decimals", "tolerance": 0.01, "type": "number"}`

**Gold answer:** `10497833.21`

**Source tables:** `finance.cash_daily`

### AC-030 · Hard

**Question:** Which month in 2026 H1 had the largest EBITDA-to-cash divergence, and which non-operating or working-capital cash-flow line had the largest absolute movement in that month?

**Guidelines:** Answer must be just {YYYY-MM}:{cash_flow_line}:{value}, with value rounded to 2 decimals; do not include a currency or percent sign. If the question does not have a relevant or applicable answer, respond with 'Not Applicable'.

**Answer criteria:** `{"comparison": "normalized label components and numeric final component", "decimals": 2, "delimiter": ":", "shape": "{label}:{label}:{number}", "tolerance": 0.01, "type": "label:label:number"}`

**Gold answer:** `2026-02:cash_out_ap:-2952349.09`

**Source tables:** `finance.cash_daily`, `finance.pnl_daily`

### AC-031 · Hard

**Question:** For wholesale invoices issued during 2026 H1, which retail account carried the greatest overdue receivable dollar-days as of 2026-07-31? Break ties alphabetically.

**Guidelines:** Answer must be just {account_name}:{value}, with value rounded to 2 decimals; do not include a currency or percent sign. If the question does not have a relevant or applicable answer, respond with 'Not Applicable'.

**Answer criteria:** `{"comparison": "normalized left component and numeric right component", "decimals": 2, "delimiter": ":", "shape": "{left}:{number}", "tolerance": 0.01, "type": "label:number"}`

**Gold answer:** `ParcelPeak Marketplace:7296.00`

**Source tables:** `finance.ar_invoices`, `wholesale.retail_accounts`

### AC-032 · Hard

**Question:** On 2026-07-31, how many times could available liquidity cover all unpaid AP due by 2026-08-30 plus unbilled cash obligations on open purchase orders whose payments were due by that date?

**Guidelines:** Answer must be just a number rounded to 4 decimals. Do not include a currency or percent sign. If the question does not have a relevant or applicable answer, respond with 'Not Applicable'.

**Answer criteria:** `{"comparison": "numeric", "decimals": 4, "shape": "fixed-point with 4 decimals", "tolerance": 0.0001, "type": "number"}`

**Gold answer:** `64.6994`

**Source tables:** `finance.cash_daily`, `finance.ap_bills`, `ops.purchase_orders`, `catalog.sku_supplier_terms`

## T09 — Workforce and operating capacity

### AC-033 · Easy

**Question:** What was the published total-company headcount KPI on 2026-07-31?

**Guidelines:** Answer must be just a whole number with no decimal places. If the question does not have a relevant or applicable answer, respond with 'Not Applicable'.

**Answer criteria:** `{"comparison": "numeric", "decimals": 0, "shape": "integer", "tolerance": 0, "type": "number"}`

**Gold answer:** `60`

**Source tables:** `finance.kpi_daily`

### AC-034 · Hard

**Question:** For filled requisitions whose employee started during 2026 H1, which hire was followed by the largest improvement in its department's average utilization, in percentage points: the 30 calendar days before the start versus the 30 calendar days beginning on the start date? Break ties by requisition ID.

**Guidelines:** Answer must be just {requisition_id}:{value}, with value rounded to 2 decimals; do not include a currency or percent sign. If the question does not have a relevant or applicable answer, respond with 'Not Applicable'.

**Answer criteria:** `{"comparison": "normalized left component and numeric right component", "decimals": 2, "delimiter": ":", "shape": "{left}:{number}", "tolerance": 0.01, "type": "label:number"}`

**Gold answer:** `REQ-20260125-ANCE-0:206.33`

**Source tables:** `hr.requisitions`, `hr.department_load_daily`

### AC-035 · Hard

**Question:** Among departments with positive net headcount additions during 2026 H1, which department accumulated the most capacity-binding days after its last H1 employee start through 2026-07-31? Break ties alphabetically.

**Guidelines:** Answer must be just {department_name}:{value}, with value a whole number with no decimal places; do not include a currency or percent sign. If the question does not have a relevant or applicable answer, respond with 'Not Applicable'.

**Answer criteria:** `{"comparison": "normalized left component and numeric right component", "decimals": 0, "delimiter": ":", "shape": "{left}:{number}", "tolerance": 0, "type": "label:number"}`

**Gold answer:** `Warehouse & Fulfillment:34`

**Source tables:** `hr.headcount_monthly`, `hr.requisitions`, `hr.department_load_daily`, `hr.departments`

### AC-036 · Hard

**Question:** Which department had the largest percentage increase in payroll cost per head-day from 2026 Q1 to Q2? Break ties alphabetically.

**Guidelines:** Answer must be just {department_name}:{value}, with value rounded to 2 decimals; do not include a currency or percent sign. If the question does not have a relevant or applicable answer, respond with 'Not Applicable'.

**Answer criteria:** `{"comparison": "normalized left component and numeric right component", "decimals": 2, "delimiter": ":", "shape": "{left}:{number}", "tolerance": 0.01, "type": "label:number"}`

**Gold answer:** `Marketing:30.29`

**Source tables:** `hr.payroll_runs`, `hr.department_load_daily`, `hr.departments`

## T10 — ERP controls and auditability

### AC-037 · Easy

**Question:** How many memos were recorded in the public business-communications record during July 2026?

**Guidelines:** Answer must be just a whole number with no decimal places. If the question does not have a relevant or applicable answer, respond with 'Not Applicable'.

**Answer criteria:** `{"comparison": "numeric", "decimals": 0, "shape": "integer", "tolerance": 0, "type": "number"}`

**Gold answer:** `22`

**Source tables:** `comms.memos`

### AC-038 · Hard

**Question:** For purchase requests whose release was rejected for aggregate exposure during 2026 H1, which request accumulated the greatest total dollars above the applicable ceiling across its rejected attempts? Break ties by request ID.

**Guidelines:** Answer must be just {request_id}:{value}, with value rounded to 2 decimals; do not include a currency or percent sign. If the question does not have a relevant or applicable answer, respond with 'Not Applicable'.

**Answer criteria:** `{"comparison": "normalized left component and numeric right component", "decimals": 2, "delimiter": ":", "shape": "{left}:{number}", "tolerance": 0.01, "type": "label:number"}`

**Gold answer:** `POR-20260126-000:792392.02`

**Source tables:** `workflow.events`

### AC-039 · Hard

**Question:** Among purchase requests accepted during 2026 H1 that became purchase orders by 2026-07-31, which request had the longest request-to-order elapsed time? Break ties by request ID.

**Guidelines:** Answer must be just {request_id}:{value}, with value a whole number with no decimal places; do not include a currency or percent sign. If the question does not have a relevant or applicable answer, respond with 'Not Applicable'.

**Answer criteria:** `{"comparison": "normalized left component and numeric right component", "decimals": 0, "delimiter": ":", "shape": "{left}:{number}", "tolerance": 0, "type": "label:number"}`

**Gold answer:** `POR-20260126-000:3`

**Source tables:** `workflow.events`

### AC-040 · Hard

**Question:** Independently reconstruct the unit commitments cited by 2026 H1 SKU-discontinuation rejections at the time each reference was first cited for that SKU. Which SKU had the most deduplicated inbound, forecast, and still-open customer-demand units combined? Break ties by SKU.

**Guidelines:** Answer must be just {sku}:{value}, with value a whole number with no decimal places; do not include a currency or percent sign. If the question does not have a relevant or applicable answer, respond with 'Not Applicable'.

**Answer criteria:** `{"comparison": "normalized left component and numeric right component", "decimals": 0, "delimiter": ":", "shape": "{left}:{number}", "tolerance": 0, "type": "label:number"}`

**Gold answer:** `SKU-0301:105763`

**Source tables:** `workflow.events`, `ops.purchase_orders`, `ops.po_receipts`, `comms.forecasts`, `wholesale.wholesale_orders`, `wholesale.wholesale_order_items`, `dtc.order_items`, `ops.outbound_shipments`
