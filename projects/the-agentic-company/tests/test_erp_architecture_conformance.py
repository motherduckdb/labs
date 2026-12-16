"""Executable boundaries from the ERP fabric architecture contract."""

from __future__ import annotations

import re
from pathlib import Path


PACKAGE_ROOT = Path(__file__).resolve().parents[1] / "src" / "agentic_company"
ARCHITECTURE_CONTRACT = (
    Path(__file__).resolve().parents[1] / "docs" / "architecture" / "erp-fabric.md"
)

P2P_OWNED_TABLES = frozenset(
    {
        "ops.po_requests",
        "ops.purchase_orders",
        "ops.inbound_containers",
        "ops.po_receipts",
        "finance.ap_bills",
        "finance.ap_payments",
    }
)
P2P_OWNER_MODULES = frozenset(
    {
        Path("erp/procure_to_pay.py"),
        Path("erp/procure_to_pay_arrival.py"),
        Path("erp/procure_to_pay_carrier.py"),
        Path("erp/procure_to_pay_controls.py"),
        Path("erp/procure_to_pay_daily.py"),
        Path("erp/procure_to_pay_receiving.py"),
        Path("erp/procure_to_pay_integrity.py"),
        Path("erp/procure_to_pay_release_policy.py"),
        Path("erp/procure_to_pay_terms.py"),
    }
)
P2P_WORKFLOW_MODULES = P2P_OWNER_MODULES
O2C_OWNED_TABLES = frozenset(
    {
        "dtc.orders",
        "dtc.order_items",
        "dtc.returns",
        "dtc.customer_experience_effects",
        "wholesale.wholesale_orders",
        "wholesale.wholesale_order_items",
        "wholesale.wholesale_shipments",
        "wholesale.chargebacks",
        "ops.order_allocations",
        "ops.outbound_shipments",
        "finance.ar_invoices",
        "finance.customer_receipts",
        "finance.customer_credits",
        "finance.o2c_journal_links",
    }
)
O2C_OWNER_MODULES = frozenset(
    {
        Path("erp/commitment_changes.py"),
        Path("erp/order_to_cash.py"),
        Path("erp/order_to_cash_accounting.py"),
        Path("erp/order_to_cash_cancellations.py"),
        Path("erp/order_to_cash_chargebacks.py"),
        Path("erp/order_to_cash_commands.py"),
        Path("erp/order_to_cash_customer_effects.py"),
        Path("erp/order_to_cash_daily.py"),
        Path("erp/order_to_cash_fulfillment.py"),
        Path("erp/order_to_cash_integrity.py"),
        Path("erp/order_to_cash_integrity_commit.py"),
        Path("erp/order_to_cash_integrity_journal_rules.py"),
        Path("erp/order_to_cash_integrity_rules.py"),
        Path("erp/order_to_cash_resolution_accounting.py"),
        Path("erp/order_to_cash_returns.py"),
    }
)
O2C_WORKFLOW_MODULES = O2C_OWNER_MODULES
PRODUCT_DEVELOPMENT_OWNED_TABLES = frozenset(
    {"ops.product_development_queue"}
)
PRODUCT_DEVELOPMENT_OWNER_MODULES = frozenset(
    {Path("erp/product_development.py")}
)
ERP_ROLE_SURFACE_MODULES = frozenset(
    {
        Path("agents/dashboard_finance.py"),
        Path("agents/dashboard_marketing.py"),
        Path("agents/dashboard_product.py"),
        Path("agents/dashboard_sales.py"),
        Path("agents/dashboard_supply_chain.py"),
        Path("agents/dashboard_supply_chain_template.py"),
        Path("agents/dashboard_warehouse.py"),
        Path("agents/cadence_nudges.py"),
        Path("agents/ceo_actions.py"),
        Path("agents/ceo_schemas.py"),
        Path("agents/department_plans.py"),
        Path("agents/department_apply.py"),
        Path("agents/department_drafts.py"),
        Path("agents/department_preflight.py"),
        Path("agents/department_replay.py"),
        Path("agents/department_recording.py"),
        Path("agents/departments.py"),
        Path("agents/supply_purchasing.py"),
    }
)
MAX_WORKFLOW_MODULE_LINES = 1_000


def _normalized_source(path: Path) -> str:
    return re.sub(r"\s+", " ", path.read_text()).lower()


def _mutates_table(source: str, table: str) -> bool:
    statement = rf"\b(?:insert\s+into|update|delete\s+from)\s+{re.escape(table)}\b"
    bulk_helper = (
        rf"\b(?:insert_rows|update_rows)\s*\([^,]+,\s*"
        rf"[\"']{re.escape(table)}[\"']"
    )
    return (
        re.search(statement, source) is not None
        or re.search(bulk_helper, source) is not None
    )


def _assert_exclusive_mutation_owner(
    *,
    workflow: str,
    tables: frozenset[str],
    owner_modules: frozenset[Path],
) -> None:
    missing_owner_modules = [
        str(path)
        for path in sorted(owner_modules)
        if not (PACKAGE_ROOT / path).is_file()
    ]
    assert not missing_owner_modules, (
        f"declared {workflow} owner modules do not exist: "
        + ", ".join(missing_owner_modules)
    )

    mutations: dict[str, set[Path]] = {table: set() for table in tables}
    for module in PACKAGE_ROOT.rglob("*.py"):
        relative_module = module.relative_to(PACKAGE_ROOT)
        source = _normalized_source(module)
        for table in tables:
            if _mutates_table(source, table):
                mutations[table].add(relative_module)

    missing_mutation_owner = sorted(
        table for table, modules in mutations.items() if not modules
    )
    assert not missing_mutation_owner, (
        f"{workflow} documents have no executable mutation owner: "
        + ", ".join(missing_mutation_owner)
    )

    offenders = {
        table: sorted(str(module) for module in modules - owner_modules)
        for table, modules in mutations.items()
        if modules - owner_modules
    }
    assert not offenders, (
        f"{workflow} document mutation escaped its sole workflow owner: "
        + repr(offenders)
    )


def test_p2p_document_mutations_stay_inside_the_workflow_owner() -> None:
    """Participants may read P2P documents but cannot mutate their lifecycle."""
    _assert_exclusive_mutation_owner(
        workflow="P2P",
        tables=P2P_OWNED_TABLES,
        owner_modules=P2P_OWNER_MODULES,
    )


def test_o2c_document_mutations_stay_inside_the_workflow_owner() -> None:
    """Demand, Warehouse, Finance, and CX participate without owning O2C state."""
    _assert_exclusive_mutation_owner(
        workflow="O2C",
        tables=O2C_OWNED_TABLES,
        owner_modules=O2C_OWNER_MODULES,
    )


def test_product_development_queue_stays_inside_its_workflow_owner() -> None:
    _assert_exclusive_mutation_owner(
        workflow="Product development",
        tables=PRODUCT_DEVELOPMENT_OWNED_TABLES,
        owner_modules=PRODUCT_DEVELOPMENT_OWNER_MODULES,
    )


def test_agents_do_not_mutate_erp_master_data_directly() -> None:
    """Agent adapters call typed ERP commands for authoritative master state."""
    owned_tables = frozenset(
        {
            "catalog.skus",
            "hr.requisitions",
            "marketing.campaigns",
            "wholesale.placements",
        }
    )
    offenders: dict[str, list[str]] = {}
    for relative_module in (
        Path("agents/department_preflight.py"),
        Path("agents/departments.py"),
        Path("agents/dm.py"),
        Path("agents/sales_actions.py"),
        Path("agents/weekly_actions.py"),
    ):
        source = _normalized_source(PACKAGE_ROOT / relative_module)
        mutated = sorted(
            table for table in owned_tables if _mutates_table(source, table)
        )
        if mutated:
            offenders[str(relative_module)] = mutated
    assert not offenders, (
        "agent code bypassed typed ERP master-data commands: "
        + repr(offenders)
    )


def test_p2p_workflow_modules_respect_the_size_ceiling() -> None:
    """Concrete workflows stay readable instead of becoming hidden frameworks."""
    oversized = {}
    for relative_module in sorted(P2P_WORKFLOW_MODULES):
        module = PACKAGE_ROOT / relative_module
        line_count = len(module.read_text().splitlines())
        if line_count > MAX_WORKFLOW_MODULE_LINES:
            oversized[str(relative_module)] = line_count

    assert not oversized, (
        f"workflow modules exceed {MAX_WORKFLOW_MODULE_LINES} lines: {oversized!r}"
    )


def test_o2c_workflow_and_role_surfaces_respect_the_size_ceiling() -> None:
    """Concrete workflow behavior and its decision surfaces stay reviewable."""
    oversized = {}
    for relative_module in sorted(
        O2C_WORKFLOW_MODULES | ERP_ROLE_SURFACE_MODULES
    ):
        module = PACKAGE_ROOT / relative_module
        line_count = len(module.read_text().splitlines())
        if line_count > MAX_WORKFLOW_MODULE_LINES:
            oversized[str(relative_module)] = line_count

    assert not oversized, (
        f"workflow modules exceed {MAX_WORKFLOW_MODULE_LINES} lines: {oversized!r}"
    )


def test_commercial_workflow_respects_the_size_ceiling() -> None:
    module = PACKAGE_ROOT / "erp" / "commercial.py"
    assert len(module.read_text().splitlines()) <= MAX_WORKFLOW_MODULE_LINES


def test_carried_balances_are_not_misclassified_as_rebuildable_projections() -> None:
    """A next-period input is operational state until movements can rebuild it."""
    contract = ARCHITECTURE_CONTRACT.read_text()
    for table in (
        "ops.inventory_snapshots",
        "wholesale.retail_sellthrough_weekly",
    ):
        row = next(
            line for line in contract.splitlines() if f"`{table}`" in line
        )
        assert "| Operational state |" in row
