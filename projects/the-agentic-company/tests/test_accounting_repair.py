from __future__ import annotations

import duckdb
import pytest

from agentic_company.accounting_repair import AccountingRepairError, repair_checkpoint
from agentic_company.db.migrate import init_db
from fixtures import seed_fixture_world


pytestmark = pytest.mark.action_surface_acceptance


def _legacy_checkpoint(tmp_path):
    source = tmp_path / "legacy.duckdb"
    conn = init_db(source)
    opening = seed_fixture_world(conn)
    conn.execute(
        "UPDATE finance.debt_facilities SET outstanding_balance = 850000, "
        "drawn_amount = 8000000 WHERE facility_type = 'revolver'"
    )
    conn.executemany(
        """
        INSERT INTO finance.gl_entries
        (entry_id, sim_date, journal_id, account_code, account_name, account_type,
         debit, credit, memo, ref_type, ref_id)
        VALUES (?, ?, 'J-LEGACY-REVOLVER', ?, ?, ?, ?, ?, 'legacy draw',
                'opening_balance', 'LEGACY-REVOLVER')
        """,
        [
            ("J-LEGACY-REVOLVER-00", opening, "1000", "Cash", "asset", 850000, 0),
            (
                "J-LEGACY-REVOLVER-01",
                opening,
                "2400",
                "Revolving Credit Facility",
                "liability",
                0,
                850000,
            ),
        ],
    )
    conn.close()
    return source


def test_repair_copies_and_canonicalizes_legacy_revolver(tmp_path):
    source = _legacy_checkpoint(tmp_path)
    output = tmp_path / "repaired.duckdb"

    report, report_path = repair_checkpoint(source, output)

    assert source.exists()
    assert output.exists()
    assert report_path.exists()
    assert report.legacy_revolver_entries_reclassified == 1
    assert report.legacy_revolver_balance_reclassified == 850000
    assert len(report.revolvers_synchronized) == 1
    assert report.run_id.startswith("RUN-")
    assert report.parent_run_id
    assert report.branch_name == "accounting-repair-20260302"

    original = duckdb.connect(str(source), read_only=True)
    repaired = duckdb.connect(str(output), read_only=True)
    try:
        assert original.execute(
            "SELECT count(*) FROM finance.gl_entries WHERE account_code = '2400'"
        ).fetchone()[0] == 1
        assert repaired.execute(
            "SELECT count(*) FROM finance.gl_entries WHERE account_code = '2400'"
        ).fetchone()[0] == 0
        drawn, outstanding = repaired.execute(
            "SELECT drawn_amount, outstanding_balance FROM finance.debt_facilities "
            "WHERE facility_type = 'revolver'"
        ).fetchone()
        assert float(drawn) == pytest.approx(float(outstanding))
        run_id, parent_run_id, branch_name = repaired.execute(
            "SELECT run_id, parent_run_id, branch_name FROM sim.state"
        ).fetchone()
        assert run_id == report.run_id
        assert parent_run_id == report.parent_run_id
        assert branch_name == report.branch_name
        assert repaired.execute(
            "SELECT count(*) FROM finance.cash_daily "
            "WHERE cash_in_inventory_liquidation IS NULL"
        ).fetchone()[0] == 0
    finally:
        original.close()
        repaired.close()


def test_repair_refuses_a_timeline_after_gain_producing_liquidation(tmp_path):
    source = _legacy_checkpoint(tmp_path)
    conn = duckdb.connect(str(source))
    conn.executemany(
        """
        INSERT INTO finance.gl_entries
        (entry_id, sim_date, journal_id, account_code, account_name, account_type,
         debit, credit, memo, ref_type, ref_id)
        VALUES (?, DATE '2026-06-08', 'J-BAD-LIQUIDATION', ?, ?, ?, ?, ?,
                'bad disposal', 'inventory_disposition', 'LIQ-BAD')
        """,
        [
            ("J-BAD-LIQUIDATION-00", "1000", "Cash", "asset", 200, 0),
            ("J-BAD-LIQUIDATION-01", "1200", "Inventory", "asset", 0, 100),
            ("J-BAD-LIQUIDATION-02", "8000", "Other Income", "other_income", 0, 100),
        ],
    )
    conn.close()

    with pytest.raises(AccountingRepairError, match="replay"):
        repair_checkpoint(source, tmp_path / "must-not-exist.duckdb")


def test_repair_reclassifies_legacy_liquidation_cash_without_changing_net_cash(
    tmp_path,
):
    source = _legacy_checkpoint(tmp_path)
    conn = duckdb.connect(str(source))
    conn.executemany(
        """
        INSERT INTO finance.gl_entries
        (entry_id, sim_date, journal_id, account_code, account_name, account_type,
         debit, credit, memo, ref_type, ref_id)
        VALUES (?, DATE '2026-03-02', 'J-LEGACY-LIQUIDATION', ?, ?, ?, ?, ?,
                'legacy loss disposal', 'inventory_disposition', 'LIQ-LEGACY-LOSS')
        """,
        [
            ("J-LEGACY-LIQUIDATION-00", "1000", "Cash", "asset", 25, 0),
            ("J-LEGACY-LIQUIDATION-01", "1200", "Inventory", "asset", 0, 100),
            (
                "J-LEGACY-LIQUIDATION-02",
                "5100",
                "Inventory Shrinkage",
                "cogs",
                75,
                0,
            ),
        ],
    )
    conn.execute(
        """
        INSERT INTO finance.cash_daily
        (sim_date, opening_cash, cash_in_dtc, cash_in_inventory_liquidation,
         net_change, closing_cash)
        VALUES (DATE '2026-03-02', 100, 35, NULL, 35, 135)
        """
    )
    conn.close()

    output = tmp_path / "reclassified.duckdb"
    repair_checkpoint(source, output)

    repaired = duckdb.connect(str(output), read_only=True)
    try:
        dtc, liquidation, net_change, closing = repaired.execute(
            "SELECT cash_in_dtc, cash_in_inventory_liquidation, net_change, closing_cash "
            "FROM finance.cash_daily WHERE sim_date = DATE '2026-03-02'"
        ).fetchone()
        assert float(dtc) == pytest.approx(10.0)
        assert float(liquidation) == pytest.approx(25.0)
        assert float(net_change) == pytest.approx(35.0)
        assert float(closing) == pytest.approx(135.0)
    finally:
        repaired.close()


def test_repair_refuses_existing_report_without_touching_any_artifact(
    tmp_path,
):
    source = _legacy_checkpoint(tmp_path)
    output = tmp_path / "protected.duckdb"
    report_path = output.with_suffix(".accounting-repair.json")
    sentinel = '{"owner":"preexisting"}\n'
    report_path.write_text(sentinel, encoding="utf-8")
    source_before = source.read_bytes()

    with pytest.raises(AccountingRepairError, match="report already exists"):
        repair_checkpoint(source, output)

    assert source.read_bytes() == source_before
    assert not output.exists()
    assert report_path.read_text(encoding="utf-8") == sentinel


def test_repair_closes_only_the_legacy_contra_opex_residual(tmp_path):
    source = _legacy_checkpoint(tmp_path)
    conn = duckdb.connect(str(source))
    conn.executemany(
        """
        INSERT INTO finance.gl_entries
        (entry_id, sim_date, journal_id, account_code, account_name, account_type,
         debit, credit, memo, ref_type, ref_id)
        VALUES (?, DATE '2026-03-01', ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                "J-LEGACY-REBATE-00",
                "J-LEGACY-REBATE",
                "1000",
                "Cash",
                "asset",
                135000,
                0,
                "legacy carrier recovery",
                "legacy_rebate",
                "REBATE-LEGACY",
            ),
            (
                "J-LEGACY-REBATE-01",
                "J-LEGACY-REBATE",
                "6321",
                "Freight & Demurrage Recoveries",
                "contra_opex",
                0,
                135000,
                "legacy carrier recovery",
                "legacy_rebate",
                "REBATE-LEGACY",
            ),
            (
                "J-LEGACY-CLOSE-00",
                "J-LEGACY-CLOSE",
                "3100",
                "Retained Earnings",
                "equity",
                1,
                0,
                "legacy month close marker",
                "month_close",
                "MONTH-CLOSE-202603",
            ),
            (
                "J-LEGACY-CLOSE-01",
                "J-LEGACY-CLOSE",
                "3100",
                "Retained Earnings",
                "equity",
                0,
                1,
                "legacy month close marker",
                "month_close",
                "MONTH-CLOSE-202603",
            ),
        ],
    )
    conn.close()

    output = tmp_path / "contra-repaired.duckdb"
    report, _ = repair_checkpoint(source, output)

    original = duckdb.connect(str(source), read_only=True)
    repaired = duckdb.connect(str(output), read_only=True)
    try:
        assert float(
            original.execute(
                "SELECT sum(credit - debit) FROM finance.gl_entries "
                "WHERE account_code = '6321'"
            ).fetchone()[0]
        ) == pytest.approx(135000)
        assert float(
            repaired.execute(
                "SELECT sum(credit - debit) FROM finance.gl_entries "
                "WHERE account_code = '6321'"
            ).fetchone()[0]
        ) == pytest.approx(0)
        debit, retained_credit = repaired.execute(
            """
            SELECT sum(debit) FILTER (WHERE account_code = '6321'),
                   sum(credit) FILTER (WHERE account_code = '3100')
            FROM finance.gl_entries
            WHERE ref_id = 'ACCOUNTING-REPAIR-MONTH-CLOSE-202603'
            """
        ).fetchone()
        assert float(debit) == pytest.approx(135000)
        assert float(retained_credit) == pytest.approx(135000)
        assert report.contra_opex_closes == [
            {
                "month": "2026-03-01",
                "accounts": [
                    {"account_code": "6321", "net_debit": -135000.0}
                ],
            }
        ]
    finally:
        original.close()
        repaired.close()
