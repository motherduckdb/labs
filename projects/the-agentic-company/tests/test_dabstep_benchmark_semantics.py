from __future__ import annotations

import importlib.util
import sys
from functools import lru_cache
from pathlib import Path

import duckdb


ROOT = Path(__file__).resolve().parents[1]
GENERATOR_PATH = ROOT / "benchmarks" / "dabstep_agentic_company" / "generate.py"


@lru_cache(maxsize=1)
def _generator():
    spec = importlib.util.spec_from_file_location("dabstep_agentic_company_generate", GENERATOR_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _answer(connection: duckdb.DuckDBPyConnection, task_id: str) -> str:
    task = next(task for task in _generator().TASKS if task.task_id == task_id)
    rows = connection.execute(task.answer_sql).fetchall()
    assert len(rows) == 1 and len(rows[0]) == 1
    return str(rows[0][0])


def test_every_task_has_a_complete_private_contract() -> None:
    module = _generator()
    records = [
        {
            "task_id": task.task_id,
            "source_tables": list(task.source_tables),
            "answer_criteria": task.answer_criteria,
            "answer": module.load_contracts()[task.task_id]["gold"]["answer"],
        }
        for task in module.TASKS
    ]
    module.validate_contracts(records, module.load_contracts())


def test_ac002_uses_placement_cohorts_posted_credits_tax_and_restock_cogs() -> None:
    connection = duckdb.connect()
    connection.execute(
        """
        CREATE SCHEMA catalog; CREATE SCHEMA dtc; CREATE SCHEMA finance; CREATE SCHEMA wholesale;
        CREATE TABLE catalog.products(product_id VARCHAR, name VARCHAR);
        CREATE TABLE catalog.skus(sku VARCHAR, product_id VARCHAR, unit_cost DOUBLE);
        CREATE TABLE dtc.orders(order_id VARCHAR, sim_date DATE, ship_date DATE, status VARCHAR);
        CREATE TABLE dtc.order_items(
            order_item_id VARCHAR, order_id VARCHAR, sku VARCHAR, line_total DOUBLE,
            qty INTEGER, unit_cost DOUBLE
        );
        CREATE TABLE dtc.returns(
            return_id VARCHAR, order_item_id VARCHAR, was_restocked BOOLEAN, status VARCHAR,
            resolved_date DATE, accepted_qty INTEGER
        );
        CREATE TABLE finance.customer_credits(
            source_type VARCHAR, source_id VARCHAR, credit_type VARCHAR, amount DOUBLE,
            tax_amount DOUBLE, credit_date DATE
        );
        CREATE TABLE wholesale.wholesale_orders(
            wholesale_order_id VARCHAR, order_date DATE
        );
        CREATE TABLE wholesale.wholesale_order_items(
            wholesale_order_item_id VARCHAR, wholesale_order_id VARCHAR, unit_price DOUBLE
        );
        CREATE TABLE wholesale.wholesale_shipments(
            wholesale_order_item_id VARCHAR, wholesale_order_id VARCHAR, sku VARCHAR,
            qty_shipped INTEGER, ship_date DATE
        );
        CREATE TABLE wholesale.chargebacks(
            chargeback_id VARCHAR, wholesale_order_id VARCHAR, sku VARCHAR, amount DOUBLE
        );

        INSERT INTO catalog.products VALUES ('P1', 'DTC Product'), ('P2', 'Wholesale Product');
        INSERT INTO catalog.skus VALUES ('DTC-SKU', 'P1', 40), ('WS-SKU', 'P2', 50);
        INSERT INTO dtc.orders VALUES ('D1', DATE '2026-06-30', DATE '2026-07-02', 'shipped');
        INSERT INTO dtc.order_items VALUES ('DI1', 'D1', 'DTC-SKU', 200, 2, 40);
        INSERT INTO dtc.returns VALUES
            ('R1', 'DI1', true, 'refunded', DATE '2026-07-15', 1),
            ('R2', 'DI1', true, 'refunded', DATE '2026-07-16', 1);
        INSERT INTO finance.customer_credits VALUES
            ('return', 'R1', 'cash_refund', 110, 10, DATE '2026-07-15'),
            ('return', 'R2', 'cash_refund', 110, 10, DATE '2026-07-16'),
            ('chargeback', 'CB1', 'ar_credit', 30, 0, DATE '2026-07-10'),
            ('chargeback', 'CB1', 'reversal', 10, 0, DATE '2026-07-20');
        INSERT INTO wholesale.wholesale_orders VALUES ('W1', DATE '2026-06-30');
        INSERT INTO wholesale.wholesale_order_items VALUES ('WI1', 'W1', 200);
        INSERT INTO wholesale.wholesale_shipments
            VALUES ('WI1', 'W1', 'WS-SKU', 1, DATE '2026-07-03');
        INSERT INTO wholesale.chargebacks VALUES ('CB1', 'W1', 'WS-SKU', 90);
        """
    )

    # DTC nets to zero across two returns on one item: 200 - 80 - 200 + 80.
    # Wholesale contributes 150 less a net posted chargeback loss of 20.
    assert _answer(connection, "AC-002") == "Wholesale Product:130.00"


def test_ac012_excludes_hold_reviews_with_shadow_scale_counterfactuals() -> None:
    connection = duckdb.connect()
    connection.execute(
        """
        CREATE SCHEMA marketing;
        CREATE TABLE marketing.spend_planning_reviews(
            review_id VARCHAR, sim_date DATE, action VARCHAR, disposition_supported BOOLEAN,
            applied_weekly_spend DOUBLE, scale_candidate_weekly DOUBLE,
            modeled_incremental_revenue DOUBLE
        );
        CREATE TABLE marketing.ad_spend_daily(sim_date DATE, attributed_revenue DOUBLE);
        INSERT INTO marketing.spend_planning_reviews VALUES
            ('SCALE', DATE '2026-01-15', 'scale', true, 120, 120.25, 100),
            ('HOLD', DATE '2026-03-15', 'hold', true, 100, 200, 10000);
        INSERT INTO marketing.ad_spend_daily
            SELECT day, CASE WHEN day < DATE '2026-01-15' THEN 10 ELSE 20 END
            FROM generate_series(DATE '2026-01-08', DATE '2026-01-21', INTERVAL 1 DAY) t(day);
        INSERT INTO marketing.ad_spend_daily
            SELECT day, 10
            FROM generate_series(DATE '2026-03-08', DATE '2026-03-21', INTERVAL 1 DAY) t(day);
        """
    )

    assert _answer(connection, "AC-012") == "SCALE:30.00"


def test_ac014_uses_immutable_acquisition_terms_before_any_line_review() -> None:
    connection = duckdb.connect()
    connection.execute(
        """
        CREATE SCHEMA wholesale;
        CREATE TABLE wholesale.retail_accounts(
            account_id VARCHAR, name VARCHAR, fill_rate_requirement DOUBLE
        );
        CREATE TABLE wholesale.account_prospects(
            resulting_account_id VARCHAR, lifecycle_payload JSON, status VARCHAR
        );
        CREATE TABLE wholesale.line_reviews(
            account_id VARCHAR, application_outcome VARCHAR, fill_rate_requirement DOUBLE,
            contract_start_date DATE, contract_end_date DATE, sim_date DATE
        );
        CREATE TABLE wholesale.wholesale_orders(
            wholesale_order_id VARCHAR, account_id VARCHAR, qty_ordered INTEGER,
            qty_shipped INTEGER, order_date DATE
        );
        INSERT INTO wholesale.retail_accounts VALUES ('A1','Account One',0.99);
        INSERT INTO wholesale.account_prospects VALUES
            ('A1','{"outcome":{"fill_rate_requirement":0.80}}','won');
        INSERT INTO wholesale.wholesale_orders
            VALUES ('W1','A1',100,70,DATE '2026-02-01');
        """
    )

    assert _answer(connection, "AC-014") == "Account One:1000.00"


def test_ac014_public_answer_contract_requires_decimal_precision_per_pair() -> None:
    task = next(task for task in _generator().TASKS if task.task_id == "AC-014")

    assert task.answer_criteria["element_type"] == "label:number"
    assert task.answer_criteria["decimals"] == 2
    assert task.answer_criteria["tolerance"] == 0.005
    assert "every value rounded to 2 decimals" in task.guidelines


def test_ac027_public_time_contract_starts_on_the_next_calendar_day() -> None:
    task = next(task for task in _generator().TASKS if task.task_id == "AC-027")

    assert "calendar days 1 through 30" in task.question
    assert "starting on the next calendar day" in task.question


def test_ac028_anchors_on_lifetime_first_return_and_uses_shipped_recognized_revenue() -> None:
    connection = duckdb.connect()
    connection.execute(
        """
        CREATE SCHEMA dtc;
        CREATE TABLE dtc.customers(customer_id VARCHAR, acquisition_channel VARCHAR);
        CREATE TABLE dtc.orders(
            order_id VARCHAR, customer_id VARCHAR, status VARCHAR, sim_date DATE, ship_date DATE,
            subtotal DOUBLE, shipping_revenue DOUBLE, total DOUBLE
        );
        CREATE TABLE dtc.returns(order_id VARCHAR, requested_date DATE);
        INSERT INTO dtc.customers VALUES ('OLD', 'A'), ('A1', 'A'), ('B1', 'B');
        INSERT INTO dtc.orders VALUES
            ('OLD-R0','OLD','shipped',DATE '2025-12-01',DATE '2025-12-01',0,0,0),
            ('OLD-R1','OLD','shipped',DATE '2026-01-10',DATE '2026-01-10',0,0,0),
            ('A-R','A1','shipped',DATE '2026-02-01',DATE '2026-02-01',0,0,0),
            ('A-BEFORE','A1','shipped',DATE '2026-02-20',DATE '2026-01-20',100,0,200),
            ('A-AFTER','A1','shipped',DATE '2026-01-20',DATE '2026-02-10',50,0,50),
            ('B-R','B1','shipped',DATE '2026-03-01',DATE '2026-03-01',0,0,0),
            ('B-BEFORE','B1','shipped',DATE '2026-03-10',DATE '2026-02-10',100,0,100),
            ('B-AFTER','B1','shipped',DATE '2026-02-10',DATE '2026-03-10',10,10,200);
        INSERT INTO dtc.returns VALUES
            ('OLD-R0', DATE '2025-12-01'), ('OLD-R1', DATE '2026-01-10'),
            ('A-R', DATE '2026-02-01'), ('B-R', DATE '2026-03-01');
        """
    )

    assert _answer(connection, "AC-028") == "B:20.0000"


def test_ac019_combines_owned_inventory_value_and_on_order_commitment() -> None:
    connection = duckdb.connect()
    connection.execute(
        """
        CREATE SCHEMA catalog; CREATE SCHEMA ops; CREATE SCHEMA dtc; CREATE SCHEMA wholesale;
        CREATE TABLE catalog.skus(
            sku VARCHAR, is_active BOOLEAN, launch_date DATE, discontinued_date DATE
        );
        CREATE TABLE ops.inventory_snapshots(
            sim_date DATE, sku VARCHAR, inventory_value DOUBLE,
            on_order_units INTEGER, unit_cost DOUBLE
        );
        CREATE TABLE dtc.orders(order_id VARCHAR, status VARCHAR, ship_date DATE);
        CREATE TABLE dtc.order_items(order_id VARCHAR, sku VARCHAR, qty INTEGER);
        CREATE TABLE wholesale.wholesale_shipments(sku VARCHAR, qty_shipped INTEGER, ship_date DATE);

        INSERT INTO catalog.skus VALUES
            ('OWNED', true, DATE '2025-01-01', NULL),
            ('ON-ORDER', true, DATE '2025-01-01', NULL);
        INSERT INTO ops.inventory_snapshots VALUES
            (DATE '2026-07-31', 'OWNED', 1000, 0, 10),
            (DATE '2026-07-31', 'ON-ORDER', 0, 50, 10);
        INSERT INTO dtc.orders VALUES
            ('O1', 'shipped', DATE '2026-07-31'),
            ('O2', 'shipped', DATE '2026-07-31');
        INSERT INTO dtc.order_items VALUES
            ('O1', 'OWNED', 10),
            ('O2', 'ON-ORDER', 10);
        """
    )

    # Looking only at on-order capital would incorrectly select ON-ORDER.
    assert _answer(connection, "AC-019") == "OWNED:100.00"


def test_ac024_reports_inventory_share_on_the_percentage_scale() -> None:
    connection = duckdb.connect()
    connection.execute(
        """
        CREATE SCHEMA workflow; CREATE SCHEMA ops; CREATE SCHEMA dtc; CREATE SCHEMA wholesale;
        CREATE TABLE workflow.events(
            document_id VARCHAR, detail JSON, event_type VARCHAR, workflow VARCHAR,
            document_type VARCHAR, outcome VARCHAR, reason_code VARCHAR, sim_date DATE
        );
        CREATE TABLE ops.purchase_orders(po_id VARCHAR, sku VARCHAR);
        CREATE TABLE ops.inventory_snapshots(sku VARCHAR, sim_date DATE, available_units INTEGER);
        CREATE TABLE dtc.orders(order_id VARCHAR, status VARCHAR, ship_date DATE);
        CREATE TABLE dtc.order_items(order_id VARCHAR, sku VARCHAR, qty INTEGER);
        CREATE TABLE wholesale.wholesale_shipments(sku VARCHAR, qty_shipped INTEGER, ship_date DATE);

        INSERT INTO workflow.events VALUES
            ('PO-1', '{"prior_arrival_date":"2026-02-01","new_arrival_date":"2026-02-15"}',
             'supplier_schedule_changed', 'procure_to_pay', 'purchase_order', 'accepted',
             'supplier_delay', DATE '2026-01-20');
        INSERT INTO ops.purchase_orders VALUES ('PO-1', 'SKU-1');
        INSERT INTO ops.inventory_snapshots VALUES ('SKU-1', DATE '2026-02-01', 100);
        INSERT INTO dtc.orders VALUES ('O1', 'shipped', DATE '2026-01-31');
        INSERT INTO dtc.order_items VALUES ('O1', 'SKU-1', 28);
        """
    )

    # 28 units / 28 days * 14 delayed days / 100 available units = 14 percent.
    assert _answer(connection, "AC-024") == "PO-1:14.00"


def test_ac033_uses_the_published_companywide_headcount_kpi() -> None:
    connection = duckdb.connect()
    connection.execute(
        """
        CREATE SCHEMA finance; CREATE SCHEMA hr;
        CREATE TABLE finance.kpi_daily(sim_date DATE, headcount_total INTEGER);
        CREATE TABLE hr.department_load_daily(sim_date DATE, headcount INTEGER);
        INSERT INTO finance.kpi_daily VALUES (DATE '2026-07-31', 60);
        INSERT INTO hr.department_load_daily VALUES
            (DATE '2026-07-31', 20),
            (DATE '2026-07-31', 30);
        """
    )

    assert _answer(connection, "AC-033") == "60"


def test_ac037_counts_every_memo_in_the_public_record_regardless_of_audience() -> None:
    connection = duckdb.connect()
    connection.execute(
        """
        CREATE SCHEMA comms;
        CREATE TABLE comms.memos(sim_date DATE, audience VARCHAR);
        INSERT INTO comms.memos VALUES
            (DATE '2026-07-01', 'all'),
            (DATE '2026-07-15', 'sales'),
            (DATE '2026-07-31', 'supply_chain,finance'),
            (DATE '2026-08-01', 'all');
        """
    )

    assert _answer(connection, "AC-037") == "3"


def test_ac032_uses_payment_due_date_and_only_supplier_goods_bills_suppress_balance() -> None:
    connection = duckdb.connect()
    connection.execute(
        """
        CREATE SCHEMA finance; CREATE SCHEMA ops; CREATE SCHEMA catalog;
        CREATE TABLE finance.cash_daily(sim_date DATE, available_liquidity DOUBLE);
        CREATE TABLE finance.ap_bills(
            status VARCHAR, due_date DATE, amount DOUBLE, amount_paid DOUBLE,
            vendor_type VARCHAR, ref_type VARCHAR, ref_id VARCHAR
        );
        CREATE TABLE ops.purchase_orders(
            po_id VARCHAR, sku VARCHAR, supplier_id VARCHAR, status VARCHAR,
            deposit_paid_date DATE, deposit_amount DOUBLE, balance_paid_date DATE,
            balance_amount DOUBLE, expected_ship_date DATE, expected_arrival_date DATE
        );
        CREATE TABLE catalog.sku_supplier_terms(
            sku VARCHAR, supplier_id VARCHAR, payment_terms_days INTEGER,
            status VARCHAR, effective_date DATE, quote_id VARCHAR
        );
        INSERT INTO finance.cash_daily VALUES (DATE '2026-07-31', 1000);
        INSERT INTO finance.ap_bills VALUES
            ('open', DATE '2026-08-15', 100, 0, 'supplier', 'other', 'B1'),
            ('open', DATE '2026-08-15', 50, 0, 'freight', 'purchase_order', 'PO-DUE');
        INSERT INTO ops.purchase_orders VALUES
            ('PO-DUE','S1','V1','in_production',DATE '2026-07-01',0,NULL,200,
             DATE '2026-08-01',DATE '2026-09-15'),
            ('PO-LATE','S2','V2','in_production',DATE '2026-07-01',0,NULL,300,
             DATE '2026-09-01',DATE '2026-08-15');
        INSERT INTO catalog.sku_supplier_terms VALUES
            ('S1','V1',10,'active',DATE '2026-01-01','Q1'),
            ('S2','V2',10,'active',DATE '2026-01-01','Q2');
        """
    )

    assert _answer(connection, "AC-032") == "2.8571"


def test_ac034_converts_ratio_change_to_points_and_requires_complete_windows() -> None:
    connection = duckdb.connect()
    connection.execute(
        """
        CREATE SCHEMA hr;
        CREATE TABLE hr.requisitions(
            req_id VARCHAR, department_id VARCHAR, status VARCHAR, actual_start_date DATE
        );
        CREATE TABLE hr.department_load_daily(
            department_id VARCHAR, sim_date DATE, utilization_pct DOUBLE
        );
        INSERT INTO hr.requisitions VALUES
            ('COMPLETE','D1','filled',DATE '2026-03-01'),
            ('INCOMPLETE','D2','filled',DATE '2026-03-01');
        INSERT INTO hr.department_load_daily
            SELECT 'D1', day, CASE WHEN day < DATE '2026-03-01' THEN 2.5 ELSE 0.5 END
            FROM generate_series(DATE '2026-01-30', DATE '2026-03-30', INTERVAL 1 DAY) t(day);
        INSERT INTO hr.department_load_daily
            SELECT 'D2', day, CASE WHEN day < DATE '2026-03-01' THEN 10 ELSE 0 END
            FROM generate_series(DATE '2026-01-30', DATE '2026-03-29', INTERVAL 1 DAY) t(day);
        """
    )

    assert _answer(connection, "AC-034") == "COMPLETE:200.00"


def test_ac036_allocates_payroll_by_service_day_across_quarter_and_payday_boundaries() -> None:
    connection = duckdb.connect()
    connection.execute(
        """
        CREATE SCHEMA hr;
        CREATE TABLE hr.payroll_runs(
            department_id VARCHAR, sim_date DATE, period_start DATE, period_end DATE,
            total_cost DOUBLE
        );
        CREATE TABLE hr.department_load_daily(
            department_id VARCHAR, sim_date DATE, headcount INTEGER
        );
        CREATE TABLE hr.departments(department_id VARCHAR, name VARCHAR);
        INSERT INTO hr.departments VALUES ('M','Marketing'), ('S','Sales');
        INSERT INTO hr.department_load_daily
            SELECT d, day, 1 FROM (VALUES ('M'),('S')) x(d),
            generate_series(DATE '2026-01-01', DATE '2026-06-30', INTERVAL 1 DAY) t(day);
        INSERT INTO hr.payroll_runs VALUES
            ('M',DATE '2026-01-02',DATE '2025-12-20',DATE '2026-01-02',140),
            ('M',DATE '2026-03-31',DATE '2026-01-03',DATE '2026-03-31',880),
            ('M',DATE '2026-07-03',DATE '2026-04-01',DATE '2026-06-30',1820),
            ('S',DATE '2026-03-31',DATE '2026-01-01',DATE '2026-03-31',900),
            ('S',DATE '2026-07-03',DATE '2026-04-01',DATE '2026-06-30',1365);
        """
    )

    assert _answer(connection, "AC-036") == "Marketing:100.00"


def test_ac039_returns_request_document_id_not_lifecycle_correlation_id() -> None:
    connection = duckdb.connect()
    connection.execute(
        """
        CREATE SCHEMA workflow;
        CREATE TABLE workflow.events(
            event_id VARCHAR, workflow VARCHAR, document_type VARCHAR, event_type VARCHAR,
            outcome VARCHAR, sim_date DATE, correlation_id VARCHAR, document_id VARCHAR
        );
        INSERT INTO workflow.events VALUES
            ('E1','procure_to_pay','purchase_request','request_purchase','accepted',
             DATE '2026-01-01','CORR-9','REQ-9'),
            ('E2','procure_to_pay','purchase_order','purchase_order_created','accepted',
             DATE '2026-01-06','CORR-9','PO-9');
        """
    )

    assert _answer(connection, "AC-039") == "REQ-9:5"


def test_ac040_reconstructs_first_citation_event_time_sku_specific_remaining_units() -> None:
    connection = duckdb.connect()
    connection.execute(
        """
        CREATE SCHEMA workflow; CREATE SCHEMA ops; CREATE SCHEMA comms;
        CREATE SCHEMA wholesale; CREATE SCHEMA dtc;
        CREATE TABLE workflow.events(
            event_id VARCHAR, sim_date DATE, workflow VARCHAR, event_type VARCHAR,
            outcome VARCHAR, reason_code VARCHAR, detail JSON
        );
        CREATE TABLE ops.purchase_orders(po_id VARCHAR, sku VARCHAR, qty INTEGER);
        CREATE TABLE ops.po_receipts(
            po_id VARCHAR, sku VARCHAR, received_date DATE, qty_received INTEGER, qty_damaged INTEGER
        );
        CREATE TABLE comms.forecasts(forecast_id VARCHAR, sku VARCHAR, forecast_units INTEGER);
        CREATE TABLE wholesale.wholesale_orders(
            wholesale_order_id VARCHAR, sku VARCHAR, qty_ordered INTEGER
        );
        CREATE TABLE wholesale.wholesale_order_items(
            wholesale_order_id VARCHAR, sku VARCHAR, qty INTEGER
        );
        CREATE TABLE wholesale.wholesale_shipments(dummy INTEGER);
        CREATE TABLE dtc.orders(order_id VARCHAR);
        CREATE TABLE dtc.order_items(order_id VARCHAR, sku VARCHAR, qty INTEGER);
        CREATE TABLE ops.outbound_shipments(
            order_id VARCHAR, sku VARCHAR, channel VARCHAR, ship_date DATE, qty INTEGER
        );
        INSERT INTO workflow.events VALUES
            ('E1',DATE '2026-01-10','product_lifecycle','sku_discontinuation','rejected',
             'operational_commitments_open',
             '{"sku":"SKU-A","nonterminal_inbound_po_ids":["PO1"],"positive_forecast_ids":["F1"],"open_wholesale_order_ids":["W1"],"open_dtc_order_ids":["D1"]}'),
            ('E2',DATE '2026-01-20','product_lifecycle','sku_discontinuation','rejected',
             'operational_commitments_open',
             '{"sku":"SKU-A","nonterminal_inbound_po_ids":["PO1"],"positive_forecast_ids":["F1"],"open_wholesale_order_ids":["W1"],"open_dtc_order_ids":["D1"]}'),
            ('E3',DATE '2026-01-12','product_lifecycle','sku_discontinuation','rejected',
             'operational_commitments_open',
             '{"sku":"SKU-B","nonterminal_inbound_po_ids":[],"positive_forecast_ids":["F2"],"open_wholesale_order_ids":[],"open_dtc_order_ids":[]}');
        INSERT INTO ops.purchase_orders VALUES ('PO1','SKU-A',100);
        INSERT INTO ops.po_receipts VALUES
            ('PO1','SKU-A',DATE '2026-01-05',20,0),
            ('PO1','SKU-A',DATE '2026-01-15',30,0);
        INSERT INTO comms.forecasts VALUES ('F1','SKU-A',30), ('F2','SKU-B',180);
        INSERT INTO wholesale.wholesale_orders VALUES ('W1','SKU-A',60);
        INSERT INTO wholesale.wholesale_order_items VALUES ('W1','SKU-A',60), ('W1','SKU-B',100);
        INSERT INTO dtc.orders VALUES ('D1');
        INSERT INTO dtc.order_items VALUES ('D1','SKU-A',40), ('D1','SKU-B',100);
        INSERT INTO ops.outbound_shipments VALUES
            ('W1','SKU-A','wholesale',DATE '2026-01-09',10),
            ('W1','SKU-B','wholesale',DATE '2026-01-09',50),
            ('D1','SKU-A','dtc',DATE '2026-01-09',15);
        """
    )

    # SKU-A = 80 remaining PO + 30 forecast + 50 wholesale + 25 DTC = 185.
    assert _answer(connection, "AC-040") == "SKU-A:185"
