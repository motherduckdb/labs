-- The Agentic Company — DuckDB schema.
-- Idempotent: every statement is IF NOT EXISTS, so init_db can run repeatedly.
--
-- Conventions:
--   * money            DECIMAL(18,2)
--   * rates / ratios   DOUBLE
--   * identifiers      VARCHAR, readable synthetic keys (SKU-0142, PO-2027-0031)
--   * sim_date         DATE on every time-series table; also the publish watermark
--   * FK relationships are implicit (by column name) rather than declared, so the
--     daily generators are not constrained by insert ordering.

CREATE SCHEMA IF NOT EXISTS dtc;
CREATE SCHEMA IF NOT EXISTS wholesale;
CREATE SCHEMA IF NOT EXISTS catalog;
CREATE SCHEMA IF NOT EXISTS ops;
CREATE SCHEMA IF NOT EXISTS marketing;
CREATE SCHEMA IF NOT EXISTS cx;
CREATE SCHEMA IF NOT EXISTS hr;
CREATE SCHEMA IF NOT EXISTS finance;
CREATE SCHEMA IF NOT EXISTS comms;
CREATE SCHEMA IF NOT EXISTS workflow;
CREATE SCHEMA IF NOT EXISTS ground_truth;
CREATE SCHEMA IF NOT EXISTS sim;


-- ============================================================ catalog

CREATE TABLE IF NOT EXISTS catalog.products (
    product_id          VARCHAR PRIMARY KEY,
    name                VARCHAR NOT NULL,
    category            VARCHAR,
    platform_id         VARCHAR,
    tooling_id          VARCHAR,
    launch_date         DATE,
    discontinued_date   DATE,
    status              VARCHAR,
    target_cost         DECIMAL(18,2),
    target_price        DECIMAL(18,2),
    rationale           VARCHAR,
    created_sim_date    DATE
);

CREATE TABLE IF NOT EXISTS catalog.skus (
    sku                 VARCHAR PRIMARY KEY,
    product_id          VARCHAR NOT NULL,
    colorway            VARCHAR,
    upc                 VARCHAR,
    unit_cost           DECIMAL(18,2),
    list_price          DECIMAL(18,2),
    weight_kg           DOUBLE,
    units_per_carton    INTEGER,
    cartons_per_pallet  INTEGER,
    is_active           BOOLEAN,
    launch_date         DATE,
    discontinued_date   DATE,
    created_sim_date    DATE,
    -- Relative share of DTC demand this SKU attracts. Genesis (and the DM at
    -- launch) sets it; the engine falls back to 1.0 when it is NULL.
    demand_index        DOUBLE,
    seasonality_profile VARCHAR,
    primary_supplier_id VARCHAR
);

CREATE TABLE IF NOT EXISTS catalog.suppliers (
    supplier_id             VARCHAR PRIMARY KEY,
    name                    VARCHAR NOT NULL,
    country                 VARCHAR,
    moq_units               INTEGER,
    lead_time_days          INTEGER,
    ocean_transit_days      INTEGER,
    air_transit_days        INTEGER,
    deposit_pct             DOUBLE,
    payment_terms_days      INTEGER,
    quality_score           DOUBLE,
    reliability_score       DOUBLE,
    relationship_start_date DATE,
    is_active               BOOLEAN,
    payment_standing        DOUBLE NOT NULL DEFAULT 1.0,
    credit_hold             BOOLEAN NOT NULL DEFAULT false,
    credit_hold_since       DATE,
    credit_hold_release_date DATE,
    credit_hold_reason      VARCHAR
);

CREATE TABLE IF NOT EXISTS catalog.sku_supplier_terms (
    sku                     VARCHAR NOT NULL,
    supplier_id             VARCHAR NOT NULL,
    quote_id                VARCHAR NOT NULL,
    moq_units               INTEGER NOT NULL,
    lead_time_days          INTEGER NOT NULL,
    deposit_pct             DOUBLE NOT NULL,
    payment_terms_days      INTEGER NOT NULL,
    effective_date          DATE NOT NULL,
    status                  VARCHAR NOT NULL,
    PRIMARY KEY (sku, supplier_id)
);

CREATE TABLE IF NOT EXISTS catalog.tooling_assets (
    tooling_id          VARCHAR PRIMARY KEY,
    product_platform    VARCHAR,
    supplier_id         VARCHAR,
    cost                DECIMAL(18,2),
    capitalized_date    DATE,
    useful_life_months  INTEGER,
    status              VARCHAR
);


-- ============================================================ dtc

CREATE TABLE IF NOT EXISTS dtc.customers (
    customer_id         VARCHAR PRIMARY KEY,
    first_order_date    DATE,
    segment             VARCHAR,
    acquisition_channel VARCHAR,
    state               VARCHAR,
    country             VARCHAR,
    lifetime_orders     INTEGER,
    lifetime_revenue    DECIMAL(18,2),
    repeat_propensity   DOUBLE,
    is_churned          BOOLEAN,
    churn_date          DATE,
    last_order_date     DATE
);

-- Observable customer-service consequences that change future repeat demand.
-- The before/after values make the customer projection exactly rewindable
-- without treating workflow.events as a recovery log.
CREATE TABLE IF NOT EXISTS dtc.customer_experience_effects (
    effect_id           VARCHAR PRIMARY KEY,
    sim_date            DATE NOT NULL,
    effect_ordinal      INTEGER NOT NULL,
    customer_id         VARCHAR NOT NULL,
    source_type         VARCHAR NOT NULL,
    source_id           VARCHAR NOT NULL,
    propensity_delta    DOUBLE NOT NULL,
    propensity_before   DOUBLE NOT NULL,
    propensity_after    DOUBLE NOT NULL,
    causation_type      VARCHAR,
    causation_id        VARCHAR,
    correlation_id      VARCHAR,
    UNIQUE (sim_date, customer_id, effect_ordinal)
);

CREATE TABLE IF NOT EXISTS dtc.orders (
    order_id            VARCHAR PRIMARY KEY,
    sim_date            DATE NOT NULL,
    customer_id         VARCHAR,
    channel             VARCHAR,
    subtotal            DECIMAL(18,2),
    discount_amount     DECIMAL(18,2),
    shipping_revenue    DECIMAL(18,2),
    tax                 DECIMAL(18,2),
    total               DECIMAL(18,2),
    promo_code          VARCHAR,
    status              VARCHAR,
    ship_date           DATE,
    cancel_date         DATE,
    capture_receipt_id  VARCHAR,
    acceptance_fingerprint VARCHAR
);

CREATE TABLE IF NOT EXISTS dtc.order_items (
    order_item_id       VARCHAR PRIMARY KEY,
    order_id            VARCHAR NOT NULL,
    sim_date            DATE NOT NULL,
    sku                 VARCHAR NOT NULL,
    qty                 INTEGER,
    unit_price          DECIMAL(18,2),
    discount_amount     DECIMAL(18,2),
    line_total          DECIMAL(18,2),
    unit_cost           DECIMAL(18,2),
    tax_amount          DECIMAL(18,2)
);

CREATE TABLE IF NOT EXISTS dtc.returns (
    return_id           VARCHAR PRIMARY KEY,
    sim_date            DATE NOT NULL,
    order_id            VARCHAR,
    order_item_id       VARCHAR,
    sku                 VARCHAR,
    qty                 INTEGER,
    reason              VARCHAR,
    refund_amount       DECIMAL(18,2),
    was_restocked       BOOLEAN,
    shipment_id         VARCHAR,
    requested_date      DATE,
    received_date       DATE,
    resolved_date       DATE,
    status              VARCHAR,
    accepted_qty        INTEGER,
    credit_id           VARCHAR,
    causation_type      VARCHAR,
    causation_id        VARCHAR,
    correlation_id      VARCHAR
);

CREATE TABLE IF NOT EXISTS dtc.web_sessions_daily (
    sim_date            DATE NOT NULL,
    channel             VARCHAR NOT NULL,
    sessions            INTEGER,
    new_sessions        INTEGER,
    bounce_rate         DOUBLE,
    conversion_rate     DOUBLE,
    orders              INTEGER,
    revenue             DECIMAL(18,2),
    PRIMARY KEY (sim_date, channel)
);


-- ============================================================ wholesale

CREATE TABLE IF NOT EXISTS wholesale.retail_accounts (
    account_id              VARCHAR PRIMARY KEY,
    name                    VARCHAR NOT NULL,
    account_type            VARCHAR,
    payment_terms_days      INTEGER,
    fill_rate_requirement   DOUBLE,
    chargeback_rate         DOUBLE,
    relationship_start_date DATE,
    contract_start_date     DATE,
    contract_end_date       DATE,
    status                  VARCHAR
);

CREATE TABLE IF NOT EXISTS wholesale.account_prospects (
    prospect_id             VARCHAR PRIMARY KEY,
    name                    VARCHAR NOT NULL,
    account_type            VARCHAR NOT NULL,
    doors_hint              INTEGER NOT NULL,
    buyer_intent            VARCHAR,
    offered_date            DATE NOT NULL,
    expiry_date             DATE NOT NULL,
    status                  VARCHAR NOT NULL,
    pursued_date            DATE,
    doors_asked             INTEGER,
    starter_skus            JSON,
    decided_date            DATE,
    negotiation_id          VARCHAR,
    resulting_account_id    VARCHAR,
    lifecycle_payload       JSON
);

CREATE TABLE IF NOT EXISTS wholesale.line_reviews (
    line_review_id      VARCHAR PRIMARY KEY,
    sim_date            DATE NOT NULL,
    account_id          VARCHAR NOT NULL,
    fiscal_quarter      VARCHAR,
    skus_presented      INTEGER,
    skus_awarded        INTEGER,
    doors_awarded       INTEGER,
    outcome             VARCHAR,
    price_concession_pct DOUBLE,
    fill_rate_requirement DOUBLE,
    chargeback_rate     DOUBLE,
    term_months         INTEGER,
    contract_start_date DATE,
    contract_end_date   DATE,
    application_outcome VARCHAR,
    reason_code         VARCHAR,
    ruling_payload      JSON,
    notes               VARCHAR
);

CREATE TABLE IF NOT EXISTS wholesale.placements (
    placement_id                VARCHAR PRIMARY KEY,
    account_id                  VARCHAR NOT NULL,
    sku                         VARCHAR NOT NULL,
    start_date                  DATE,
    end_date                    DATE,
    doors                       INTEGER,
    wholesale_price             DECIMAL(18,2),
    base_wholesale_price        DECIMAL(18,2),
    weekly_sellthrough_target   INTEGER,
    line_review_id              VARCHAR,
    status                      VARCHAR
);

CREATE TABLE IF NOT EXISTS wholesale.wholesale_orders (
    wholesale_order_id  VARCHAR PRIMARY KEY,
    sim_date            DATE NOT NULL,
    account_id          VARCHAR NOT NULL,
    sku                 VARCHAR NOT NULL,
    qty_ordered         INTEGER,
    qty_shipped         INTEGER,
    unit_price          DECIMAL(18,2),
    order_date          DATE,
    requested_ship_date DATE,
    actual_ship_date    DATE,
    cancel_date         DATE,
    status              VARCHAR,
    acceptance_fingerprint VARCHAR
);

CREATE TABLE IF NOT EXISTS wholesale.wholesale_order_items (
    wholesale_order_item_id VARCHAR PRIMARY KEY,
    wholesale_order_id      VARCHAR NOT NULL,
    sim_date                 DATE NOT NULL,
    sku                      VARCHAR NOT NULL,
    qty                      INTEGER NOT NULL CHECK (qty > 0),
    unit_price               DECIMAL(18,2) NOT NULL CHECK (unit_price >= 0)
);

CREATE TABLE IF NOT EXISTS wholesale.wholesale_shipments (
    shipment_id         VARCHAR PRIMARY KEY,
    sim_date            DATE NOT NULL,
    wholesale_order_id  VARCHAR,
    account_id          VARCHAR,
    sku                 VARCHAR,
    qty_shipped         INTEGER,
    ship_date           DATE,
    carrier             VARCHAR,
    tracking_number     VARCHAR,
    fill_rate           DOUBLE,
    was_on_time         BOOLEAN,
    outbound_shipment_id VARCHAR,
    wholesale_order_item_id VARCHAR
);

CREATE TABLE IF NOT EXISTS wholesale.chargebacks (
    chargeback_id       VARCHAR PRIMARY KEY,
    sim_date            DATE NOT NULL,
    account_id          VARCHAR,
    wholesale_order_id  VARCHAR,
    reason              VARCHAR,
    amount              DECIMAL(18,2),
    was_disputed        BOOLEAN,
    resolved_date       DATE,
    invoice_id          VARCHAR,
    status              VARCHAR,
    opened_date         DATE,
    disputed_date       DATE,
    resolution          VARCHAR,
    resolution_amount   DECIMAL(18,2),
    credit_id           VARCHAR,
    causation_type      VARCHAR,
    causation_id        VARCHAR,
    correlation_id      VARCHAR
);

CREATE TABLE IF NOT EXISTS wholesale.retail_sellthrough_weekly (
    week_start_date     DATE NOT NULL,
    account_id          VARCHAR NOT NULL,
    sku                 VARCHAR NOT NULL,
    units_sold          INTEGER,
    units_on_hand       INTEGER,
    weeks_of_supply     DOUBLE,
    sell_through_pct    DOUBLE,
    doors_reporting     INTEGER,
    PRIMARY KEY (week_start_date, account_id, sku)
);

CREATE TABLE IF NOT EXISTS wholesale.commitment_changes (
    change_id               VARCHAR PRIMARY KEY,
    sim_date                DATE NOT NULL,
    negotiation_id          VARCHAR NOT NULL,
    account_id              VARCHAR NOT NULL,
    sku                     VARCHAR,
    previous_weekly_units   INTEGER NOT NULL,
    new_weekly_units        INTEGER NOT NULL,
    shorted_units           INTEGER NOT NULL,
    chargeback_pct          DOUBLE NOT NULL,
    chargeback_amount       DECIMAL(18,2) NOT NULL,
    price_concession_pct    DOUBLE NOT NULL,
    lost_doors              INTEGER NOT NULL,
    status                  VARCHAR NOT NULL,
    reason                  VARCHAR,
    command_fingerprint     VARCHAR
);


-- ============================================================ ops

CREATE TABLE IF NOT EXISTS ops.purchase_orders (
    po_id                   VARCHAR PRIMARY KEY,
    sim_date                DATE NOT NULL,
    supplier_id             VARCHAR NOT NULL,
    sku                     VARCHAR NOT NULL,
    qty                     INTEGER,
    unit_cost               DECIMAL(18,2),
    total_cost              DECIMAL(18,2),
    freight_mode            VARCHAR,
    freight_cost            DECIMAL(18,2),
    deposit_amount          DECIMAL(18,2),
    deposit_paid_date       DATE,
    balance_amount          DECIMAL(18,2),
    balance_paid_date       DATE,
    order_date              DATE,
    expected_ship_date      DATE,
    expected_arrival_date   DATE,
    status                  VARCHAR,
    approved_by             VARCHAR,
    -- Keep additive columns at the end so fresh and migrated DuckDB files have
    -- identical physical column order for external consumers.
    -- Supplier-event lead-time overlays are applied to this baseline once.
    base_ship_date          DATE
);

-- Every buy Supply Chain plans, and how it was cleared.
--
-- Most are cleared automatically against the month's open-to-buy budget
-- (`request_type = 'within_otb'`); the rest are exceptions that went to Finance
-- because they broke the budget, exceeded delegated authority, or carried an
-- expensive air-freight premium. The auto-cleared rows are here too, not
-- because Finance saw them, but because the agent phase runs before the day's
-- ledger exists and cannot pay a deposit — the engine picks these up and raises
-- the real PO. That makes this table the one place OTB consumption can be
-- measured, and `WHERE request_type <> 'within_otb'` is the auditor's list of
-- buys that needed a human.
CREATE TABLE IF NOT EXISTS ops.po_requests (
    po_request_id       VARCHAR PRIMARY KEY,
    sim_date            DATE NOT NULL,
    sku                 VARCHAR NOT NULL,
    qty                 INTEGER,
    supplier_id         VARCHAR,
    freight_mode        VARCHAR,
    needed_by           DATE,
    requested_by        VARCHAR,
    est_unit_cost       DECIMAL(18,2),
    est_freight_cost    DECIMAL(18,2),
    est_total_cost      DECIMAL(18,2),   -- landed: goods + freight
    -- within_otb | demand_backed | over_otb | over_authority | air_expedite
    request_type        VARCHAR,
    status              VARCHAR,          -- pending | approved | denied | released
    decided_by          VARCHAR,          -- otb_auto | finance
    decision_id         VARCHAR,
    approved_date       DATE,
    approved_by         VARCHAR,
    denied_reason       VARCHAR,
    released_date       DATE,
    po_id               VARCHAR,
    -- Classification is persisted on the request so release-time controls and
    -- later exposure reads agree with the planning-time split.
    demand_backed_qty   INTEGER DEFAULT 0,
    demand_backed_landed DECIMAL(18,2) DEFAULT 0
);

-- Daily purchasing envelopes and the liabilities competing for them. This is
-- materialized by the universal PO-release path, including days with no
-- release, so queue pressure and recovery starvation are directly observable.
CREATE TABLE IF NOT EXISTS finance.otb_daily (
    sim_date                    DATE PRIMARY KEY,
    standard_budget             DECIMAL(18,2) NOT NULL,
    standard_committed          DECIMAL(18,2) NOT NULL,
    standard_remaining          DECIMAL(18,2) NOT NULL,
    recovery_budget             DECIMAL(18,2) NOT NULL,
    recovery_committed          DECIMAL(18,2) NOT NULL,
    recovery_remaining          DECIMAL(18,2) NOT NULL,
    recovery_sku_allowlist      JSON,
    budget_source               VARCHAR NOT NULL,
    recovery_source             VARCHAR NOT NULL,
    legacy_auto_queue_count     INTEGER NOT NULL,
    legacy_auto_queue_value     DECIMAL(18,2) NOT NULL,
    max_legacy_auto_age_days    INTEGER NOT NULL,
    forward_balance_obligation  DECIMAL(18,2) NOT NULL,
    forward_freight_obligation  DECIMAL(18,2) NOT NULL,
    -- Keep additive columns at the end so fresh and migrated DuckDB files have
    -- identical physical column order for external consumers.
    --
    -- A CEO departmental envelope that did not set the budget because Finance
    -- had published one for the month. Null on every other day. Two roles
    -- writing `budget_source` is what made it alternate weekly between a
    -- formula-backed Finance number and a much smaller CEO figure, so the
    -- outranking is recorded rather than left as an absence an auditor would
    -- have to reconstruct from `ground_truth.decisions`.
    ceo_envelope_outranked      DECIMAL(18,2)
);

CREATE TABLE IF NOT EXISTS ops.supplier_quote_commitments (
    quote_id                    VARCHAR PRIMARY KEY,
    proposal_id                 VARCHAR NOT NULL UNIQUE,
    proposal_decision_id        VARCHAR NOT NULL,
    negotiation_id              VARCHAR,
    quote_date                  DATE NOT NULL,
    supplier_id                 VARCHAR NOT NULL,
    proposed_sku                VARCHAR NOT NULL,
    unit_cost                   DECIMAL(18,2) NOT NULL,
    tooling_cost                DECIMAL(18,2) NOT NULL,
    moq_units                   INTEGER NOT NULL,
    lead_time_days              INTEGER NOT NULL,
    deposit_pct                 DOUBLE NOT NULL,
    payment_terms_days          INTEGER NOT NULL,
    target_price                DECIMAL(18,2) NOT NULL,
    proposal_payload            JSON NOT NULL,
    status                      VARCHAR NOT NULL,
    reason_code                 VARCHAR NOT NULL,
    authorized_max_amount       DECIMAL(18,2),
    authority_decision_id       VARCHAR,
    authority_date              DATE,
    resolved_date               DATE,
    product_id                  VARCHAR,
    materialized_sku            VARCHAR,
    capex_id                    VARCHAR,
    supplier_created_by_quote   BOOLEAN NOT NULL DEFAULT false
);

CREATE TABLE IF NOT EXISTS ops.product_development_queue (
    development_id              VARCHAR PRIMARY KEY,
    source_type                 VARCHAR NOT NULL,
    source_id                   VARCHAR NOT NULL UNIQUE,
    decision_id                 VARCHAR NOT NULL,
    proposed_name               VARCHAR NOT NULL,
    product_id                  VARCHAR,
    target_price                DECIMAL(18,2),
    queued_date                 DATE NOT NULL,
    started_date                DATE,
    planned_completion_date     DATE,
    completed_date              DATE,
    last_updated_date           DATE NOT NULL,
    status                      VARCHAR NOT NULL,
    base_lead_time_days         INTEGER NOT NULL,
    applied_lead_time_days      INTEGER,
    slots_at_start              INTEGER,
    materialized_sku            VARCHAR,
    failure_reason_code         VARCHAR
);

CREATE TABLE IF NOT EXISTS ops.supplier_qualifications (
    qualification_id        VARCHAR PRIMARY KEY,
    request_date            DATE NOT NULL,
    negotiation_id          VARCHAR NOT NULL,
    decision_id             VARCHAR NOT NULL,
    sku                     VARCHAR NOT NULL,
    supplier_id             VARCHAR NOT NULL,
    unit_cost               DECIMAL(18,2) NOT NULL,
    moq_units               INTEGER NOT NULL,
    lead_time_days          INTEGER NOT NULL,
    deposit_pct             DOUBLE NOT NULL,
    payment_terms_days      INTEGER NOT NULL,
    sampling_fee            DECIMAL(18,2) NOT NULL,
    tooling_transfer_cost   DECIMAL(18,2) NOT NULL,
    completion_date         DATE NOT NULL,
    completed_date          DATE,
    status                  VARCHAR NOT NULL
);

CREATE TABLE IF NOT EXISTS ops.po_receipts (
    receipt_id          VARCHAR PRIMARY KEY,
    sim_date            DATE NOT NULL,
    po_id               VARCHAR,
    container_id        VARCHAR,
    sku                 VARCHAR,
    qty_expected        INTEGER,
    qty_received        INTEGER,
    qty_damaged         INTEGER,
    received_date       DATE
);

CREATE TABLE IF NOT EXISTS ops.inbound_containers (
    container_id        VARCHAR PRIMARY KEY,
    po_id               VARCHAR,
    supplier_id         VARCHAR,
    freight_mode        VARCHAR,
    shipped_qty         INTEGER,
    depart_date         DATE,
    eta_date            DATE,
    arrival_date        DATE,
    discharge_date      DATE,
    demurrage_days      INTEGER,
    demurrage_cost      DECIMAL(18,2),
    status              VARCHAR
);

CREATE TABLE IF NOT EXISTS ops.inventory_snapshots (
    sim_date            DATE NOT NULL,
    sku                 VARCHAR NOT NULL,
    on_hand_units       INTEGER,
    on_order_units      INTEGER,
    allocated_units     INTEGER,
    available_units     INTEGER,
    pallets_occupied    DOUBLE,
    unit_cost           DECIMAL(18,2),
    inventory_value     DECIMAL(18,2),
    days_of_supply      DOUBLE,
    is_stocked_out      BOOLEAN,
    is_dead_stock       BOOLEAN,
    PRIMARY KEY (sim_date, sku)
);

CREATE TABLE IF NOT EXISTS ops.warehouse_shifts (
    sim_date                DATE PRIMARY KEY,
    shifts                  INTEGER,
    headcount_scheduled     INTEGER,
    units_ship_capacity     INTEGER,
    units_shipped_actual    INTEGER,
    units_receive_capacity  INTEGER,
    units_received_actual   INTEGER,
    pallet_capacity         INTEGER,
    pallets_used            DOUBLE,
    utilization_pct         DOUBLE,
    overtime_hours          DOUBLE,
    labor_cost              DECIMAL(18,2),
    backlog_executable_units INTEGER,
    backlog_stock_blocked_units INTEGER,
    -- Pallets physically away at the 3PL at this close.  Handling is charged on
    -- the day-over-day change, so the prior close is the opening position.
    pallets_at_3pl          DOUBLE
);

-- Daily, replayable supplier exposure.  This is intentionally materialized
-- from the same operational facts used in the Supply Chain briefing so a
-- dashboard, the DM, and an audit query cannot disagree about concentration.
CREATE TABLE IF NOT EXISTS ops.supplier_risk_daily (
    sim_date                DATE NOT NULL,
    supplier_id             VARCHAR NOT NULL,
    volume_share            DOUBLE,
    open_po_count           INTEGER,
    open_po_value           DECIMAL(18,2),
    slip_events_60d         INTEGER,
    avg_slip_days           DOUBLE,
    payment_standing        DOUBLE,
    credit_hold             BOOLEAN,
    qualified_skus          INTEGER,
    single_sourced_skus     INTEGER,
    PRIMARY KEY (sim_date, supplier_id)
);

CREATE TABLE IF NOT EXISTS ops.order_allocations (
    allocation_id       VARCHAR PRIMARY KEY,
    sim_date            DATE NOT NULL,
    channel             VARCHAR NOT NULL,
    order_id            VARCHAR NOT NULL,
    order_line_id       VARCHAR NOT NULL,
    sku                 VARCHAR NOT NULL,
    location_id         VARCHAR NOT NULL DEFAULT 'MAIN',
    qty                 INTEGER NOT NULL CHECK (qty > 0),
    status              VARCHAR NOT NULL DEFAULT 'reserved',
    reserved_date       DATE NOT NULL,
    consumed_date       DATE,
    released_date       DATE,
    shipment_id         VARCHAR,
    parent_allocation_id VARCHAR,
    priority_rank       INTEGER,
    causation_type      VARCHAR,
    causation_id        VARCHAR,
    correlation_id      VARCHAR
);

CREATE TABLE IF NOT EXISTS ops.outbound_shipments (
    shipment_id         VARCHAR PRIMARY KEY,
    sim_date            DATE NOT NULL,
    order_id            VARCHAR,
    channel             VARCHAR,
    sku                 VARCHAR,
    qty                 INTEGER,
    ship_date           DATE,
    carrier             VARCHAR,
    shipping_cost       DECIMAL(18,2),
    carrier_manifest_id VARCHAR,
    expected_delivery_date DATE,
    delivered_date      DATE,
    order_line_id       VARCHAR,
    allocation_id       VARCHAR,
    status              VARCHAR,
    planned_ship_date   DATE,
    cancelled_date      DATE,
    causation_type      VARCHAR,
    causation_id        VARCHAR,
    correlation_id      VARCHAR
);


-- ============================================================ marketing

CREATE TABLE IF NOT EXISTS marketing.ad_spend_daily (
    sim_date            DATE NOT NULL,
    channel             VARCHAR NOT NULL,
    spend               DECIMAL(18,2),
    impressions         BIGINT,
    clicks              BIGINT,
    cpm                 DOUBLE,
    cpc                 DOUBLE,
    ctr                 DOUBLE,
    attributed_orders   INTEGER,
    attributed_revenue  DECIMAL(18,2),
    roas                DOUBLE,
    PRIMARY KEY (sim_date, channel)
);

CREATE TABLE IF NOT EXISTS marketing.campaigns (
    campaign_id         VARCHAR PRIMARY KEY,
    name                VARCHAR,
    channel             VARCHAR,
    start_date          DATE,
    end_date            DATE,
    budget              DECIMAL(18,2),
    spend_to_date       DECIMAL(18,2),
    objective           VARCHAR,
    sku_scope           JSON,
    discount_pct        DOUBLE,
    status              VARCHAR
);

CREATE TABLE IF NOT EXISTS marketing.spend_planning_reviews (
    review_id                   VARCHAR PRIMARY KEY,
    sim_date                    DATE NOT NULL,
    decision_id                 VARCHAR NOT NULL,
    action                      VARCHAR NOT NULL,
    reason_code                 VARCHAR,
    explanation                 VARCHAR,
    current_weekly_spend        DECIMAL(18,2) NOT NULL,
    requested_weekly_spend      DECIMAL(18,2) NOT NULL,
    applied_weekly_spend        DECIMAL(18,2) NOT NULL,
    weekly_ceiling              DECIMAL(18,2),
    managed_capacity_monthly    DECIMAL(18,2),
    scale_candidate_weekly      DECIMAL(18,2),
    modeled_incremental_revenue DECIMAL(18,2),
    modeled_marginal_roas       DOUBLE,
    limiting_constraint         VARCHAR,
    scale_opportunity           BOOLEAN NOT NULL,
    disposition_supported       BOOLEAN NOT NULL,
    detail                      JSON
);

CREATE TABLE IF NOT EXISTS marketing.email_sends (
    send_id             VARCHAR PRIMARY KEY,
    sim_date            DATE NOT NULL,
    campaign_id         VARCHAR,
    segment             VARCHAR,
    recipients          INTEGER,
    opens               INTEGER,
    clicks              INTEGER,
    unsubscribes        INTEGER,
    attributed_orders   INTEGER,
    attributed_revenue  DECIMAL(18,2)
);


-- ============================================================ cx

CREATE TABLE IF NOT EXISTS cx.support_tickets (
    ticket_id               VARCHAR PRIMARY KEY,
    sim_date                DATE NOT NULL,
    customer_id             VARCHAR,
    order_id                VARCHAR,
    category                VARCHAR,
    channel                 VARCHAR,
    opened_date             DATE,
    first_response_hours    DOUBLE,
    resolved_date           DATE,
    resolution_hours        DOUBLE,
    status                  VARCHAR,
    refund_issued           BOOLEAN,
    refund_amount           DECIMAL(18,2)
);

CREATE TABLE IF NOT EXISTS cx.csat_responses (
    response_id         VARCHAR PRIMARY KEY,
    sim_date            DATE NOT NULL,
    ticket_id           VARCHAR,
    customer_id         VARCHAR,
    score               INTEGER,
    comment             VARCHAR
);


-- ============================================================ hr

CREATE TABLE IF NOT EXISTS hr.departments (
    department_id       VARCHAR PRIMARY KEY,
    name                VARCHAR NOT NULL,
    cost_center         VARCHAR,
    throughput_unit     VARCHAR,
    throughput_per_head DOUBLE,
    -- headcount_monthly is the published month-end record; the engine needs a
    -- live figure between month boundaries to size daily capacity and payroll.
    current_headcount   INTEGER,
    avg_salary          DECIMAL(18,2)
);

CREATE TABLE IF NOT EXISTS hr.department_load_daily (
    sim_date             DATE NOT NULL,
    department_id        VARCHAR NOT NULL,
    headcount            INTEGER NOT NULL,
    workload             DOUBLE NOT NULL,
    capacity             DOUBLE NOT NULL,
    utilization_pct      DOUBLE NOT NULL,
    binding              BOOLEAN NOT NULL,
    workload_detail      JSON,
    PRIMARY KEY (sim_date, department_id)
);

CREATE TABLE IF NOT EXISTS hr.headcount_monthly (
    month_start_date    DATE NOT NULL,
    department_id       VARCHAR NOT NULL,
    headcount_start     INTEGER,
    hires               INTEGER,
    attrition           INTEGER,
    layoffs             INTEGER,
    headcount_end       INTEGER,
    open_reqs           INTEGER,
    avg_salary          DECIMAL(18,2),
    fully_loaded_cost   DECIMAL(18,2),
    PRIMARY KEY (month_start_date, department_id)
);

CREATE TABLE IF NOT EXISTS hr.requisitions (
    req_id                  VARCHAR PRIMARY KEY,
    sim_date                DATE NOT NULL,
    department_id           VARCHAR,
    role_title              VARCHAR,
    requested_date          DATE,
    requested_by            VARCHAR,
    salary                  DECIMAL(18,2),
    justification           VARCHAR,
    status                  VARCHAR,
    approved_date           DATE,
    approved_by             VARCHAR,
    denied_reason           VARCHAR,
    expected_start_date     DATE,
    actual_start_date       DATE
);

CREATE TABLE IF NOT EXISTS hr.payroll_runs (
    payroll_id          VARCHAR PRIMARY KEY,
    sim_date            DATE NOT NULL,
    period_start        DATE,
    period_end          DATE,
    department_id       VARCHAR,
    headcount           INTEGER,
    gross_wages         DECIMAL(18,2),
    benefits            DECIMAL(18,2),
    taxes               DECIMAL(18,2),
    total_cost          DECIMAL(18,2)
);

-- A reduction is requested by the CEO, ruled by Finance, and executed by the
-- daily engine. Keeping the request and its realized severance together makes
-- the cash/capacity trade-off replayable and auditable.
CREATE TABLE IF NOT EXISTS hr.headcount_reductions (
    reduction_id        VARCHAR PRIMARY KEY,
    request_date        DATE NOT NULL,
    department_id       VARCHAR NOT NULL,
    requested_heads     INTEGER NOT NULL,
    rationale           VARCHAR,
    status              VARCHAR NOT NULL,
    requested_by        VARCHAR NOT NULL,
    decision_id         VARCHAR NOT NULL,
    ruled_date          DATE,
    ruled_by            VARCHAR,
    denial_reason       VARCHAR,
    executed_date       DATE,
    actual_heads        INTEGER,
    average_salary      DECIMAL(18,2),
    severance_cost      DECIMAL(18,2),
    morale_effect_end   DATE
);


-- ============================================================ finance

CREATE TABLE IF NOT EXISTS finance.gl_entries (
    entry_id            VARCHAR PRIMARY KEY,
    sim_date            DATE NOT NULL,
    journal_id          VARCHAR,
    account_code        VARCHAR,
    account_name        VARCHAR,
    account_type        VARCHAR,
    debit               DECIMAL(18,2),
    credit              DECIMAL(18,2),
    memo                VARCHAR,
    ref_type            VARCHAR,
    ref_id              VARCHAR,
    -- The owning document remains ref_type/ref_id. These fields identify the
    -- proximate command, policy, physical event, or schedule and group every
    -- effect produced by the same workflow instance.
    causation_type      VARCHAR,
    causation_id        VARCHAR,
    correlation_id      VARCHAR
);

CREATE TABLE IF NOT EXISTS finance.pnl_daily (
    sim_date            DATE PRIMARY KEY,
    dtc_revenue         DECIMAL(18,2),
    wholesale_revenue   DECIMAL(18,2),
    gross_revenue       DECIMAL(18,2),
    discounts           DECIMAL(18,2),
    returns_allowance   DECIMAL(18,2),
    net_revenue         DECIMAL(18,2),
    cogs                DECIMAL(18,2),
    gross_profit        DECIMAL(18,2),
    marketing_spend     DECIMAL(18,2),
    payroll             DECIMAL(18,2),
    warehouse_cost      DECIMAL(18,2),
    freight_cost        DECIMAL(18,2),
    chargebacks         DECIMAL(18,2),
    other_opex          DECIMAL(18,2),
    ebitda              DECIMAL(18,2),
    depreciation        DECIMAL(18,2),
    interest_expense    DECIMAL(18,2),
    -- Below-the-line income. Without it the EBITDA -> net income bridge does not
    -- close: a windfall moved net_income with no visible line explaining it.
    other_income        DECIMAL(18,2),
    net_income          DECIMAL(18,2)
);

CREATE TABLE IF NOT EXISTS finance.cash_daily (
    sim_date                DATE PRIMARY KEY,
    opening_cash            DECIMAL(18,2),
    cash_in_dtc             DECIMAL(18,2),
    cash_in_inventory_liquidation DECIMAL(18,2),
    cash_in_wholesale_ar    DECIMAL(18,2),
    cash_in_financing       DECIMAL(18,2),
    cash_in_windfall        DECIMAL(18,2),
    cash_out_ap             DECIMAL(18,2),
    cash_out_opex           DECIMAL(18,2),
    cash_out_tax            DECIMAL(18,2),
    cash_out_payroll        DECIMAL(18,2),
    cash_out_marketing      DECIMAL(18,2),
    cash_out_deposits       DECIMAL(18,2),
    cash_out_debt_service   DECIMAL(18,2),
    cash_out_capex          DECIMAL(18,2),
    net_change              DECIMAL(18,2),
    closing_cash            DECIMAL(18,2),
    credit_line_limit       DECIMAL(18,2),
    credit_line_drawn       DECIMAL(18,2),
    available_liquidity     DECIMAL(18,2)
);

CREATE TABLE IF NOT EXISTS finance.kpi_daily (
    sim_date            DATE PRIMARY KEY,
    orders              INTEGER,
    aov                 DECIMAL(18,2),
    sessions            INTEGER,
    conversion_rate     DOUBLE,
    return_rate         DOUBLE,
    cac                 DECIMAL(18,2),
    ltv                 DECIMAL(18,2),
    fill_rate           DOUBLE,
    dso                 DOUBLE,
    dpo                 DOUBLE,
    dio                 DOUBLE,
    inventory_turns     DOUBLE,
    stockout_sku_count  INTEGER,
    csat_avg            DOUBLE,
    headcount_total     INTEGER,
    run_rate_revenue    DECIMAL(18,2),
    runway_weeks        DOUBLE,
    fixed_burn_28d      DECIMAL(18,2),
    fixed_burn_weekly   DECIMAL(18,2),
    payroll_burn_weekly DECIMAL(18,2),
    warehouse_burn_weekly DECIMAL(18,2),
    other_opex_burn_weekly DECIMAL(18,2),
    interest_burn_weekly DECIMAL(18,2),
    -- Trailing-28d operating cash burn (all cash movement except financing
    -- draws and inventory liquidation) restated per week, and the liquidity it
    -- covers. `runway_weeks` is the cost-only basis the distress cadence gates
    -- on; `operating_runway_weeks` is the reported truth, and it collapses when
    -- the revenue engine does. NULL means the company is not burning cash.
    operating_burn_weekly DECIMAL(18,2),
    operating_runway_weeks DOUBLE
);

CREATE TABLE IF NOT EXISTS finance.ar_invoices (
    invoice_id          VARCHAR PRIMARY KEY,
    sim_date            DATE NOT NULL,
    account_id          VARCHAR,
    wholesale_order_id  VARCHAR,
    invoice_date        DATE,
    due_date            DATE,
    terms_days          INTEGER,
    amount              DECIMAL(18,2),
    amount_paid         DECIMAL(18,2),
    amount_credited     DECIMAL(18,2),
    paid_date           DATE,
    days_outstanding    INTEGER,
    status              VARCHAR,
    shipment_id         VARCHAR
);

-- DTC capture and wholesale collections remain separate immutable cash
-- documents even when their accounting is posted in a daily batch.
CREATE TABLE IF NOT EXISTS finance.customer_receipts (
    receipt_id          VARCHAR PRIMARY KEY,
    sim_date            DATE NOT NULL,
    receipt_date        DATE NOT NULL,
    receipt_type        VARCHAR NOT NULL,
    customer_id         VARCHAR,
    account_id          VARCHAR,
    order_id            VARCHAR,
    invoice_id          VARCHAR,
    amount              DECIMAL(18,2) NOT NULL CHECK (amount > 0),
    processing_fee      DECIMAL(18,2) NOT NULL DEFAULT 0 CHECK (processing_fee >= 0),
    status              VARCHAR NOT NULL DEFAULT 'posted',
    reverses_receipt_id VARCHAR,
    journal_id          VARCHAR,
    causation_type      VARCHAR,
    causation_id        VARCHAR,
    correlation_id      VARCHAR
);

-- Refunds and AR credits are explicit compensating documents. They reference
-- the accepted return, chargeback, or support ruling that authorized them.
CREATE TABLE IF NOT EXISTS finance.customer_credits (
    credit_id           VARCHAR PRIMARY KEY,
    sim_date            DATE NOT NULL,
    credit_date         DATE NOT NULL,
    source_type         VARCHAR NOT NULL,
    source_id           VARCHAR NOT NULL,
    source_from_status  VARCHAR,
    source_to_status    VARCHAR,
    customer_id         VARCHAR,
    account_id          VARCHAR,
    order_id            VARCHAR,
    invoice_id          VARCHAR,
    credit_type         VARCHAR NOT NULL,
    amount              DECIMAL(18,2) NOT NULL CHECK (amount > 0),
    tax_amount          DECIMAL(18,2) NOT NULL DEFAULT 0 CHECK (tax_amount >= 0),
    status              VARCHAR NOT NULL DEFAULT 'posted',
    reverses_credit_id  VARCHAR,
    journal_id          VARCHAR,
    causation_type      VARCHAR,
    causation_id        VARCHAR,
    correlation_id      VARCHAR
);

-- One compact bridge row per business-document transition preserves causal
-- accounting detail while daily batch journals keep GL volume proportional to
-- simulated days rather than tens of thousands of DTC orders. Deltas use the
-- ledger convention: debit positive, credit negative.
CREATE TABLE IF NOT EXISTS finance.o2c_journal_links (
    link_id                    VARCHAR PRIMARY KEY,
    sim_date                   DATE NOT NULL,
    journal_id                 VARCHAR NOT NULL,
    transition_type            VARCHAR NOT NULL,
    document_type              VARCHAR NOT NULL,
    document_id                VARCHAR NOT NULL,
    cash_delta                 DECIMAL(18,2) NOT NULL DEFAULT 0,
    ar_delta                   DECIMAL(18,2) NOT NULL DEFAULT 0,
    inventory_delta            DECIMAL(18,2) NOT NULL DEFAULT 0,
    customer_advance_delta     DECIMAL(18,2) NOT NULL DEFAULT 0,
    tax_payable_delta          DECIMAL(18,2) NOT NULL DEFAULT 0,
    dtc_revenue_delta          DECIMAL(18,2) NOT NULL DEFAULT 0,
    wholesale_revenue_delta    DECIMAL(18,2) NOT NULL DEFAULT 0,
    shipping_revenue_delta     DECIMAL(18,2) NOT NULL DEFAULT 0,
    discount_delta             DECIMAL(18,2) NOT NULL DEFAULT 0,
    returns_delta              DECIMAL(18,2) NOT NULL DEFAULT 0,
    cogs_delta                 DECIMAL(18,2) NOT NULL DEFAULT 0,
    fee_delta                  DECIMAL(18,2) NOT NULL DEFAULT 0,
    chargeback_delta           DECIMAL(18,2) NOT NULL DEFAULT 0,
    freight_delta              DECIMAL(18,2) NOT NULL DEFAULT 0,
    causation_type             VARCHAR,
    causation_id               VARCHAR,
    correlation_id             VARCHAR,
    UNIQUE (transition_type, document_type, document_id)
);

CREATE TABLE IF NOT EXISTS finance.ap_bills (
    bill_id             VARCHAR PRIMARY KEY,
    sim_date            DATE NOT NULL,
    vendor_type         VARCHAR,
    supplier_id         VARCHAR,
    ref_type            VARCHAR,
    ref_id              VARCHAR,
    bill_date           DATE,
    due_date            DATE,
    amount              DECIMAL(18,2),
    amount_paid         DECIMAL(18,2),
    paid_date           DATE,
    status              VARCHAR
);

-- A bill can be settled in installments. Keep each cash movement as its own
-- immutable child document instead of overwriting the aggregate fields on the
-- bill and losing the history that explains them.
CREATE TABLE IF NOT EXISTS finance.ap_payments (
    payment_id          VARCHAR PRIMARY KEY,
    sim_date            DATE NOT NULL,
    bill_id             VARCHAR NOT NULL,
    payment_date        DATE NOT NULL,
    amount              DECIMAL(18,2) NOT NULL CHECK (amount > 0),
    status              VARCHAR NOT NULL DEFAULT 'posted',
    journal_id          VARCHAR,
    causation_type      VARCHAR,
    causation_id        VARCHAR,
    correlation_id      VARCHAR
);

CREATE TABLE IF NOT EXISTS finance.debt_facilities (
    facility_id         VARCHAR PRIMARY KEY,
    lender              VARCHAR,
    facility_type       VARCHAR,
    principal           DECIMAL(18,2),
    interest_rate       DOUBLE,
    origination_date    DATE,
    maturity_date       DATE,
    drawn_amount        DECIMAL(18,2),
    outstanding_balance DECIMAL(18,2),
    covenant_notes      VARCHAR,
    status              VARCHAR
);

-- A voluntary early paydown Finance authorized against a facility. The row is
-- the authorization; the cash movement is the general-ledger entry the engine
-- posts against `prepayment_id` on the same day, which is also what makes the
-- payment idempotent under replay.
CREATE TABLE IF NOT EXISTS finance.debt_prepayments (
    prepayment_id       VARCHAR PRIMARY KEY,
    sim_date            DATE NOT NULL,
    facility_id         VARCHAR,
    amount              DECIMAL(18,2),
    decision_id         VARCHAR,
    status              VARCHAR NOT NULL DEFAULT 'authorized'
);

CREATE TABLE IF NOT EXISTS finance.capex (
    capex_id                    VARCHAR PRIMARY KEY,
    sim_date                    DATE NOT NULL,
    asset_type                  VARCHAR,
    description                 VARCHAR,
    ref_id                      VARCHAR,
    amount                      DECIMAL(18,2),
    capitalized_date            DATE,
    useful_life_months          INTEGER,
    accumulated_depreciation    DECIMAL(18,2),
    net_book_value              DECIMAL(18,2)
);

CREATE TABLE IF NOT EXISTS finance.payables_terms_agreements (
    agreement_id        VARCHAR PRIMARY KEY,
    sim_date            DATE NOT NULL,
    supplier_id         VARCHAR NOT NULL,
    negotiation_id      VARCHAR NOT NULL,
    requested_extra_days INTEGER NOT NULL,
    granted_extra_days  INTEGER NOT NULL,
    bill_ids            JSON,
    extension_fee       DECIMAL(18,2) NOT NULL,
    deposit_pct_delta   DOUBLE NOT NULL,
    effective_date      DATE,
    validity_end_date   DATE,
    prior_supplier_deposit_pct DOUBLE,
    command_fingerprint VARCHAR,
    status              VARCHAR NOT NULL
);

CREATE TABLE IF NOT EXISTS finance.equity_events (
    equity_event_id     VARCHAR PRIMARY KEY,
    sim_date            DATE NOT NULL,
    negotiation_id      VARCHAR NOT NULL,
    investor            VARCHAR NOT NULL,
    proceeds            DECIMAL(18,2) NOT NULL,
    dilution_pct        DOUBLE NOT NULL,
    ownership_retained_pct DOUBLE NOT NULL,
    use_of_proceeds     VARCHAR,
    facility_id         VARCHAR,
    status              VARCHAR NOT NULL
);


-- ============================================================ comms

CREATE TABLE IF NOT EXISTS comms.memos (
    memo_id             VARCHAR PRIMARY KEY,
    sim_date            DATE NOT NULL,
    author_role         VARCHAR,
    audience            VARCHAR,
    subject             VARCHAR,
    body                VARCHAR,
    decision_id         VARCHAR
);

-- Typed peer-to-peer coordination requests.  Memos remain the CEO/public
-- record; handoffs are a narrow, auditable channel for one role to ask
-- another role to review or reconcile a concrete subject.  Handoffs never
-- execute an ERP action and intentionally carry no private rationale.
CREATE TABLE IF NOT EXISTS comms.handoffs (
    handoff_id          VARCHAR PRIMARY KEY,
    sim_date            DATE NOT NULL,
    from_role           VARCHAR NOT NULL,
    to_role             VARCHAR NOT NULL,
    category            VARCHAR NOT NULL,
    subject_type        VARCHAR NOT NULL,
    subject_id          VARCHAR NOT NULL,
    requested_outcome   VARCHAR NOT NULL,
    requested_magnitude JSON,
    evidence_refs       JSON,
    due_date            DATE,
    status              VARCHAR NOT NULL,
    resolution_note     VARCHAR,
    originating_decision_id VARCHAR,
    resolving_decision_id   VARCHAR,
    created_at          TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at          TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS comms.negotiation_transcripts (
    transcript_id       VARCHAR PRIMARY KEY,
    sim_date            DATE NOT NULL,
    negotiation_id      VARCHAR,
    negotiation_type    VARCHAR,
    counterparty        VARCHAR,
    company_role        VARCHAR,
    turn_no             INTEGER,
    speaker             VARCHAR,
    message             VARCHAR,
    outcome_summary     VARCHAR
);

CREATE TABLE IF NOT EXISTS comms.board_minutes (
    minutes_id          VARCHAR PRIMARY KEY,
    sim_date            DATE NOT NULL,
    fiscal_quarter      VARCHAR,
    body                VARCHAR,
    attendees           JSON
);

-- The quarterly accountability loop. The CEO proposes one metric and a numeric
-- target per department at each board meeting; the *next* board meeting fills
-- in `actual` and `verdict` mechanically from the quarter's own data, with no
-- model judgment involved. A hit funds a real payroll bonus, which is why
-- `bonus_amount` and `bonus_due_date` live here: the payroll run that covers
-- the due date pays it, so the award is a pure function of persisted rows.
CREATE TABLE IF NOT EXISTS comms.department_kpis (
    kpi_id              VARCHAR PRIMARY KEY,
    sim_date            DATE NOT NULL,
    fiscal_quarter      VARCHAR NOT NULL,
    department_id       VARCHAR NOT NULL,
    metric_key          VARCHAR NOT NULL,
    target              DOUBLE,
    -- 'ceo' where the board memo named this department, 'default' where it was
    -- silent and the registry stood in. A default is graded but earns no bonus.
    target_source       VARCHAR,
    actual              DOUBLE,
    verdict             VARCHAR NOT NULL,
    graded_date         DATE,
    bonus_amount        DECIMAL(18,2),
    bonus_due_date      DATE
);

CREATE TABLE IF NOT EXISTS comms.forecasts (
    forecast_id         VARCHAR PRIMARY KEY,
    sim_date            DATE NOT NULL,
    forecast_month      DATE,
    sku                 VARCHAR,
    channel             VARCHAR,
    forecast_units      INTEGER,
    forecast_revenue    DECIMAL(18,2),
    author_role         VARCHAR,
    method              VARCHAR,
    confidence          DOUBLE
);


-- ============================================================ workflow

-- Sanitized, material business causality only. Operational documents remain
-- authoritative; this append-only ledger connects decisions, outcomes,
-- exceptions, handoffs, and consequential transitions across those documents.
-- Private model/DM/control-plane payloads stay in ground_truth and sim.
CREATE TABLE IF NOT EXISTS workflow.events (
    event_id            VARCHAR PRIMARY KEY,
    run_id              VARCHAR NOT NULL,
    sim_date            DATE NOT NULL,
    workflow            VARCHAR NOT NULL,
    event_type          VARCHAR NOT NULL,
    actor_type          VARCHAR NOT NULL,
    actor_id            VARCHAR NOT NULL,
    causation_type      VARCHAR NOT NULL,
    causation_id        VARCHAR NOT NULL,
    correlation_id      VARCHAR NOT NULL,
    document_type       VARCHAR NOT NULL,
    document_id         VARCHAR NOT NULL,
    from_status         VARCHAR,
    to_status           VARCHAR,
    outcome             VARCHAR NOT NULL,
    reason_code         VARCHAR,
    detail              JSON,
    created_at          TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);


-- ============================================================ ground_truth (never published)

CREATE TABLE IF NOT EXISTS ground_truth.decisions (
    decision_id         VARCHAR PRIMARY KEY,
    sim_date            DATE NOT NULL,
    agent_role          VARCHAR,
    decision_type       VARCHAR,
    payload             JSON,
    rationale           VARCHAR,
    memo_summary        VARCHAR,
    llm_call_id         VARCHAR
);

CREATE TABLE IF NOT EXISTS ground_truth.dm_events (
    event_id            VARCHAR PRIMARY KEY,
    sim_date            DATE NOT NULL,
    event_type          VARCHAR,
    payload             JSON,
    magnitude           DOUBLE,
    target_scope        VARCHAR,
    start_date          DATE,
    end_date            DATE,
    duration_days       INTEGER,
    narrative           VARCHAR,
    observable_trace    VARCHAR,
    llm_call_id         VARCHAR
);

CREATE TABLE IF NOT EXISTS ground_truth.dm_negotiations (
    negotiation_id      VARCHAR PRIMARY KEY,
    sim_date            DATE NOT NULL,
    negotiation_type    VARCHAR,
    counterparty        VARCHAR,
    private_reasoning   VARCHAR,
    -- The counterparty's walk-away number, denominated in whatever the
    -- negotiation was about. Dollars for an amount or a price; for a financing
    -- negotiation it is an annual interest rate as a decimal fraction, which is
    -- why the column reads like a price and sometimes holds 0.085. Rows written
    -- before that was stated may carry a rate as a percentage instead.
    reservation_price   DECIMAL(18,2),
    opening_position    VARCHAR,
    final_ruling        JSON,
    turns               INTEGER,
    llm_call_id         VARCHAR
);

CREATE TABLE IF NOT EXISTS ground_truth.dm_market_briefs (
    brief_id            VARCHAR PRIMARY KEY,
    sim_date            DATE NOT NULL,
    brief_month         DATE,
    body                VARCHAR,
    active_arcs         JSON,
    llm_call_id         VARCHAR
);

CREATE TABLE IF NOT EXISTS ground_truth.params_daily (
    sim_date            DATE NOT NULL,
    param_path          VARCHAR NOT NULL,
    value               DOUBLE,
    value_text          VARCHAR,
    source              VARCHAR,
    event_id            VARCHAR,
    PRIMARY KEY (sim_date, param_path)
);

CREATE TABLE IF NOT EXISTS ground_truth.forecast_calibration (
    calibration_id      VARCHAR PRIMARY KEY,
    sim_date            DATE NOT NULL,
    forecast_month      DATE,
    sku                 VARCHAR,
    cohort              VARCHAR,
    forecast_units      INTEGER,
    actual_units        INTEGER,
    bias_ratio          DOUBLE,
    target_band_low     DOUBLE,
    target_band_high    DOUBLE,
    is_in_band          BOOLEAN,
    nudge_applied       VARCHAR
);

CREATE TABLE IF NOT EXISTS ground_truth.llm_calls (
    llm_call_id         VARCHAR PRIMARY KEY,
    sim_date            DATE,
    agent_role          VARCHAR,
    model               VARCHAR,
    purpose             VARCHAR,
    request_json        JSON,
    response_json       JSON,
    finish_reason       VARCHAR,
    input_tokens        INTEGER,
    output_tokens       INTEGER,
    latency_ms          INTEGER,
    error               VARCHAR,
    created_at          TIMESTAMP
);


-- ============================================================ sim

CREATE TABLE IF NOT EXISTS sim.state (
    id                  INTEGER PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    sim_date            DATE,
    seed                BIGINT,
    phase               VARCHAR,
    company_profile     JSON,
    started_at          TIMESTAMP,
    updated_at          TIMESTAMP
);

-- (model, response schema) pairs the provider refused to compile a decoding
-- grammar for. Learned by probing once and remembered here so the probe is not
-- repeated: the memo has to outlive the process, because live pacing runs each
-- tick as its own `sim tick` invocation and an in-process set is lost between
-- them. See `agents/base.py`.
CREATE TABLE IF NOT EXISTS sim.schema_fallbacks (
    model               VARCHAR NOT NULL,
    schema_name         VARCHAR NOT NULL,
    reason              VARCHAR,
    first_seen          TIMESTAMP,
    PRIMARY KEY (model, schema_name)
);

-- The completion budget a (model, response schema) pair actually needs. A
-- reasoning model spends hidden thinking tokens against the same cap, so a
-- large schema can truncate before it emits a closing brace. The first
-- truncation raises the floor and records it here, so later calls open at the
-- working budget instead of re-paying the truncated round trip. Durable for the
-- same reason as `sim.schema_fallbacks`. See `agents/base.py`.
CREATE TABLE IF NOT EXISTS sim.output_token_floors (
    model               VARCHAR NOT NULL,
    schema_name         VARCHAR NOT NULL,
    max_output_tokens   BIGINT NOT NULL,
    reason              VARCHAR,
    updated_at          TIMESTAMP,
    PRIMARY KEY (model, schema_name)
);

CREATE TABLE IF NOT EXISTS sim.run_log (
    log_id              VARCHAR PRIMARY KEY,
    sim_date            DATE,
    ts                  TIMESTAMP,
    level               VARCHAR,
    component           VARCHAR,
    message             VARCHAR,
    detail              JSON
);

CREATE TABLE IF NOT EXISTS sim.distress_state (
    id                      INTEGER PRIMARY KEY,
    in_distress             BOOLEAN NOT NULL,
    entered_date            DATE,
    exited_date             DATE,
    consecutive_exit_weeks  INTEGER NOT NULL,
    last_check_date         DATE,
    runway_days             DOUBLE,
    daily_fixed_burn        DOUBLE,
    available_liquidity     DECIMAL(18,2),
    min_cash_buffer         DECIMAL(18,2)
);

-- Exact pre-day images of the small mutable parent tables that the daily
-- engine updates in place. Dated child rows can be deleted for replay, but an
-- overwritten balance, status, or headcount cannot be reconstructed reliably
-- from those children (attrition without auto-backfill is the simplest
-- counterexample). The simulation captures these rows in the same transaction
-- as the day and restores them before regenerating a completed day.
CREATE TABLE IF NOT EXISTS sim.replay_state_snapshots (
    snapshot_date       DATE NOT NULL,
    table_name          VARCHAR NOT NULL,
    row_ordinal         BIGINT NOT NULL,
    row_data            JSON,
    PRIMARY KEY (snapshot_date, table_name, row_ordinal)
);


-- ============================================================ additive migrations
-- CREATE TABLE IF NOT EXISTS leaves pre-existing tables untouched, so columns
-- added after a database was first created need an explicit ALTER. Every
-- statement below is idempotent and strictly additive.

ALTER TABLE catalog.skus     ADD COLUMN IF NOT EXISTS demand_index        DOUBLE;
ALTER TABLE catalog.skus     ADD COLUMN IF NOT EXISTS seasonality_profile VARCHAR;
ALTER TABLE catalog.skus     ADD COLUMN IF NOT EXISTS primary_supplier_id VARCHAR;
ALTER TABLE catalog.sku_supplier_terms
    ADD COLUMN IF NOT EXISTS unit_cost DECIMAL(18,2);
ALTER TABLE catalog.suppliers ADD COLUMN IF NOT EXISTS payment_standing DOUBLE DEFAULT 1.0;
ALTER TABLE catalog.suppliers ADD COLUMN IF NOT EXISTS credit_hold BOOLEAN DEFAULT false;
ALTER TABLE catalog.suppliers ADD COLUMN IF NOT EXISTS credit_hold_since DATE;
ALTER TABLE catalog.suppliers ADD COLUMN IF NOT EXISTS credit_hold_release_date DATE;
ALTER TABLE catalog.suppliers ADD COLUMN IF NOT EXISTS credit_hold_reason VARCHAR;
UPDATE catalog.suppliers SET payment_standing = 1.0 WHERE payment_standing IS NULL;
UPDATE catalog.suppliers SET credit_hold = false WHERE credit_hold IS NULL;
ALTER TABLE dtc.customers    ADD COLUMN IF NOT EXISTS last_order_date     DATE;
ALTER TABLE dtc.orders       ADD COLUMN IF NOT EXISTS cancel_date         DATE;
ALTER TABLE dtc.orders       ADD COLUMN IF NOT EXISTS capture_receipt_id  VARCHAR;
ALTER TABLE dtc.orders       ADD COLUMN IF NOT EXISTS acceptance_fingerprint VARCHAR;
ALTER TABLE dtc.order_items  ADD COLUMN IF NOT EXISTS tax_amount          DECIMAL(18,2);
ALTER TABLE dtc.returns      ADD COLUMN IF NOT EXISTS shipment_id         VARCHAR;
ALTER TABLE dtc.returns      ADD COLUMN IF NOT EXISTS requested_date      DATE;
ALTER TABLE dtc.returns      ADD COLUMN IF NOT EXISTS received_date       DATE;
ALTER TABLE dtc.returns      ADD COLUMN IF NOT EXISTS resolved_date       DATE;
ALTER TABLE dtc.returns      ADD COLUMN IF NOT EXISTS status              VARCHAR;
ALTER TABLE dtc.returns      ADD COLUMN IF NOT EXISTS accepted_qty        INTEGER;
ALTER TABLE dtc.returns      ADD COLUMN IF NOT EXISTS credit_id           VARCHAR;
ALTER TABLE dtc.returns      ADD COLUMN IF NOT EXISTS causation_type      VARCHAR;
ALTER TABLE dtc.returns      ADD COLUMN IF NOT EXISTS causation_id        VARCHAR;
ALTER TABLE dtc.returns      ADD COLUMN IF NOT EXISTS correlation_id      VARCHAR;
ALTER TABLE wholesale.wholesale_shipments
    ADD COLUMN IF NOT EXISTS outbound_shipment_id VARCHAR;
ALTER TABLE wholesale.wholesale_shipments
    ADD COLUMN IF NOT EXISTS wholesale_order_item_id VARCHAR;
ALTER TABLE wholesale.chargebacks ADD COLUMN IF NOT EXISTS invoice_id        VARCHAR;
ALTER TABLE wholesale.chargebacks ADD COLUMN IF NOT EXISTS status            VARCHAR;
ALTER TABLE wholesale.chargebacks ADD COLUMN IF NOT EXISTS opened_date       DATE;
ALTER TABLE wholesale.chargebacks ADD COLUMN IF NOT EXISTS disputed_date     DATE;
ALTER TABLE wholesale.chargebacks ADD COLUMN IF NOT EXISTS resolution        VARCHAR;
ALTER TABLE wholesale.chargebacks ADD COLUMN IF NOT EXISTS resolution_amount DECIMAL(18,2);
ALTER TABLE wholesale.chargebacks ADD COLUMN IF NOT EXISTS credit_id         VARCHAR;
ALTER TABLE wholesale.chargebacks ADD COLUMN IF NOT EXISTS causation_type    VARCHAR;
ALTER TABLE wholesale.chargebacks ADD COLUMN IF NOT EXISTS causation_id      VARCHAR;
ALTER TABLE wholesale.chargebacks ADD COLUMN IF NOT EXISTS correlation_id    VARCHAR;
ALTER TABLE wholesale.wholesale_orders
    ADD COLUMN IF NOT EXISTS acceptance_fingerprint VARCHAR;
ALTER TABLE wholesale.retail_accounts
    ADD COLUMN IF NOT EXISTS contract_start_date DATE;
ALTER TABLE wholesale.retail_accounts
    ADD COLUMN IF NOT EXISTS contract_end_date DATE;
ALTER TABLE wholesale.line_reviews
    ADD COLUMN IF NOT EXISTS fill_rate_requirement DOUBLE;
ALTER TABLE wholesale.line_reviews
    ADD COLUMN IF NOT EXISTS chargeback_rate DOUBLE;
ALTER TABLE wholesale.line_reviews
    ADD COLUMN IF NOT EXISTS term_months INTEGER;
ALTER TABLE wholesale.line_reviews
    ADD COLUMN IF NOT EXISTS contract_start_date DATE;
ALTER TABLE wholesale.line_reviews
    ADD COLUMN IF NOT EXISTS contract_end_date DATE;
ALTER TABLE wholesale.line_reviews
    ADD COLUMN IF NOT EXISTS application_outcome VARCHAR;
ALTER TABLE wholesale.line_reviews
    ADD COLUMN IF NOT EXISTS reason_code VARCHAR;
ALTER TABLE wholesale.line_reviews
    ADD COLUMN IF NOT EXISTS ruling_payload JSON;
ALTER TABLE wholesale.placements
    ADD COLUMN IF NOT EXISTS base_wholesale_price DECIMAL(18,2);
ALTER TABLE wholesale.placements
    ADD COLUMN IF NOT EXISTS line_review_id VARCHAR;
UPDATE wholesale.placements
SET base_wholesale_price = wholesale_price
WHERE base_wholesale_price IS NULL;
ALTER TABLE hr.departments   ADD COLUMN IF NOT EXISTS current_headcount   INTEGER;
ALTER TABLE hr.departments   ADD COLUMN IF NOT EXISTS avg_salary          DECIMAL(18,2);
-- KPI bonuses ride the ordinary payroll run, so they are visible in the P&L and
-- in cash_daily without a second cash path.
ALTER TABLE hr.payroll_runs  ADD COLUMN IF NOT EXISTS bonus               DECIMAL(18,2);
-- The board's own reaction to the memo and the graded verdicts, kept beside the
-- minute it answers.
ALTER TABLE comms.board_minutes
    ADD COLUMN IF NOT EXISTS board_feedback VARCHAR;
-- Provenance for the CEO-authored minute. A null value distinguishes the
-- factual fallback recorded when the CEO call degrades from actual CEO output.
ALTER TABLE comms.board_minutes
    ADD COLUMN IF NOT EXISTS ceo_llm_call_id VARCHAR;
-- Whether the CEO named this department's number or the registry filled a
-- silence. Rows written before the column existed were all explicit proposals.
ALTER TABLE comms.department_kpis
    ADD COLUMN IF NOT EXISTS target_source VARCHAR;
ALTER TABLE ops.po_requests  ADD COLUMN IF NOT EXISTS est_freight_cost    DECIMAL(18,2);
ALTER TABLE ops.po_requests  ADD COLUMN IF NOT EXISTS request_type        VARCHAR;
ALTER TABLE ops.po_requests  ADD COLUMN IF NOT EXISTS decided_by          VARCHAR;
ALTER TABLE ops.purchase_orders ADD COLUMN IF NOT EXISTS base_ship_date   DATE;
ALTER TABLE finance.otb_daily
    ADD COLUMN IF NOT EXISTS ceo_envelope_outranked DECIMAL(18,2);
ALTER TABLE ops.supplier_quote_commitments
    ADD COLUMN IF NOT EXISTS authority_date DATE;
ALTER TABLE ops.supplier_quote_commitments
    ADD COLUMN IF NOT EXISTS supplier_created_by_quote BOOLEAN DEFAULT false;
ALTER TABLE ops.product_development_queue
    ADD COLUMN IF NOT EXISTS failure_reason_code VARCHAR;
UPDATE ops.product_development_queue AS q
SET failure_reason_code = coalesce(
    (
        SELECT e.reason_code
        FROM workflow.events AS e
        WHERE e.workflow = 'product_lifecycle'
          AND e.event_type = 'catalog_variant_created'
          AND e.document_id = q.source_id
          AND e.outcome = 'rejected'
        ORDER BY e.sim_date DESC, e.created_at DESC, e.event_id DESC
        LIMIT 1
    ),
    'materialization_failed'
)
WHERE q.status = 'failed' AND q.failure_reason_code IS NULL;
ALTER TABLE ops.inbound_containers ADD COLUMN IF NOT EXISTS shipped_qty   INTEGER;
ALTER TABLE ops.outbound_shipments ADD COLUMN IF NOT EXISTS order_line_id     VARCHAR;
ALTER TABLE ops.outbound_shipments ADD COLUMN IF NOT EXISTS allocation_id     VARCHAR;
ALTER TABLE ops.outbound_shipments ADD COLUMN IF NOT EXISTS status            VARCHAR;
ALTER TABLE ops.outbound_shipments ADD COLUMN IF NOT EXISTS planned_ship_date DATE;
ALTER TABLE ops.outbound_shipments ADD COLUMN IF NOT EXISTS cancelled_date    DATE;
ALTER TABLE ops.outbound_shipments ADD COLUMN IF NOT EXISTS carrier_manifest_id VARCHAR;
ALTER TABLE ops.outbound_shipments ADD COLUMN IF NOT EXISTS expected_delivery_date DATE;
ALTER TABLE ops.outbound_shipments ADD COLUMN IF NOT EXISTS causation_type    VARCHAR;
ALTER TABLE ops.outbound_shipments ADD COLUMN IF NOT EXISTS causation_id      VARCHAR;
ALTER TABLE ops.outbound_shipments ADD COLUMN IF NOT EXISTS correlation_id    VARCHAR;
ALTER TABLE ops.order_allocations ADD COLUMN IF NOT EXISTS parent_allocation_id VARCHAR;
ALTER TABLE ops.warehouse_shifts
    ADD COLUMN IF NOT EXISTS backlog_executable_units INTEGER;
ALTER TABLE ops.warehouse_shifts
    ADD COLUMN IF NOT EXISTS backlog_stock_blocked_units INTEGER;
ALTER TABLE ops.warehouse_shifts
    ADD COLUMN IF NOT EXISTS pallets_at_3pl DOUBLE;
ALTER TABLE finance.ar_invoices ADD COLUMN IF NOT EXISTS amount_credited DECIMAL(18,2);
ALTER TABLE finance.ar_invoices ADD COLUMN IF NOT EXISTS shipment_id      VARCHAR;
ALTER TABLE finance.kpi_daily ADD COLUMN IF NOT EXISTS runway_weeks DOUBLE;
ALTER TABLE finance.kpi_daily
    ADD COLUMN IF NOT EXISTS fixed_burn_28d DECIMAL(18,2);
ALTER TABLE finance.kpi_daily
    ADD COLUMN IF NOT EXISTS fixed_burn_weekly DECIMAL(18,2);
ALTER TABLE finance.kpi_daily
    ADD COLUMN IF NOT EXISTS payroll_burn_weekly DECIMAL(18,2);
ALTER TABLE finance.kpi_daily
    ADD COLUMN IF NOT EXISTS warehouse_burn_weekly DECIMAL(18,2);
ALTER TABLE finance.kpi_daily
    ADD COLUMN IF NOT EXISTS other_opex_burn_weekly DECIMAL(18,2);
ALTER TABLE finance.kpi_daily
    ADD COLUMN IF NOT EXISTS interest_burn_weekly DECIMAL(18,2);
ALTER TABLE finance.kpi_daily
    ADD COLUMN IF NOT EXISTS operating_burn_weekly DECIMAL(18,2);
ALTER TABLE finance.kpi_daily
    ADD COLUMN IF NOT EXISTS operating_runway_weeks DOUBLE;
ALTER TABLE finance.payables_terms_agreements
    ADD COLUMN IF NOT EXISTS command_fingerprint VARCHAR;
-- An accepted facility is a commitment, not cash. `committed_amount` is what the
-- lender will lend; `drawn_amount` is what has actually been borrowed against it,
-- and `origination_fee` is the closing cost that is paid whether or not the
-- company ever draws. A NULL `committed_amount` is historical: those rows were
-- written when acceptance meant an immediate full drawdown, so their
-- `drawn_amount` remains the funded amount and nothing further may be drawn.
ALTER TABLE finance.debt_facilities
    ADD COLUMN IF NOT EXISTS committed_amount DECIMAL(18,2);
ALTER TABLE finance.debt_facilities
    ADD COLUMN IF NOT EXISTS origination_fee  DECIMAL(18,2);
ALTER TABLE wholesale.commitment_changes
    ADD COLUMN IF NOT EXISTS command_fingerprint VARCHAR;
-- Forecast bias is only meaningful where the company was actually trying to
-- sell the SKU all month and could. These record why a SKU-month was left out
-- of the cohort measurement, and what its demand would have been unconstrained.
ALTER TABLE ground_truth.forecast_calibration
    ADD COLUMN IF NOT EXISTS in_stock_days       INTEGER;
ALTER TABLE ground_truth.forecast_calibration
    ADD COLUMN IF NOT EXISTS measured_days       INTEGER;
ALTER TABLE ground_truth.forecast_calibration
    ADD COLUMN IF NOT EXISTS unconstrained_units INTEGER;
ALTER TABLE ground_truth.forecast_calibration
    ADD COLUMN IF NOT EXISTS excluded_reason     VARCHAR;

-- EBITDA -> net income has to reconcile from pnl_daily alone.
ALTER TABLE finance.pnl_daily ADD COLUMN IF NOT EXISTS other_income DECIMAL(18,2);

-- Inventory salvage is not a DTC customer receipt. Keep it visible without
-- changing net cash so cash reporting can separate operations from disposals.
ALTER TABLE finance.cash_daily
    ADD COLUMN IF NOT EXISTS cash_in_inventory_liquidation DECIMAL(18,2);

-- cash_out_ap must reconcile to finance.ap_payments, so costs paid with no
-- bill behind them get their own lines: directly paid operating costs
-- (G&A, warehouse occupancy, 3PL), remitted sales tax, and DM windfalls,
-- which are operating relief rather than financing.
ALTER TABLE finance.cash_daily ADD COLUMN IF NOT EXISTS cash_in_windfall DECIMAL(18,2);
ALTER TABLE finance.cash_daily ADD COLUMN IF NOT EXISTS cash_out_opex    DECIMAL(18,2);
ALTER TABLE finance.cash_daily ADD COLUMN IF NOT EXISTS cash_out_tax     DECIMAL(18,2);

-- Journal provenance is additive so existing timelines keep their ledger while
-- new workflow postings can expose an explicit causal chain.
ALTER TABLE finance.gl_entries ADD COLUMN IF NOT EXISTS causation_type VARCHAR;
ALTER TABLE finance.gl_entries ADD COLUMN IF NOT EXISTS causation_id   VARCHAR;
ALTER TABLE finance.gl_entries ADD COLUMN IF NOT EXISTS correlation_id VARCHAR;

-- Timeline lineage. A branch is a copy of a checkpoint file that then diverges,
-- so every database carries its own identity and, if it is a branch, a pointer
-- back to the run and the day it split from.
ALTER TABLE sim.state        ADD COLUMN IF NOT EXISTS run_id              VARCHAR;
ALTER TABLE sim.state        ADD COLUMN IF NOT EXISTS branch_name         VARCHAR;
ALTER TABLE sim.state        ADD COLUMN IF NOT EXISTS parent_run_id       VARCHAR;
ALTER TABLE sim.state        ADD COLUMN IF NOT EXISTS diverged_at         DATE;
