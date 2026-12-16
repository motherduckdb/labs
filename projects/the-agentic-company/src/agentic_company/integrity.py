"""Exhaustive source-of-truth checks shared by tick, audit, and publish."""

from __future__ import annotations

import duckdb

from agentic_company.engine import finance
from agentic_company.erp import financing, procure_to_pay_integrity
from agentic_company.erp.order_to_cash_integrity import assert_consistent as assert_o2c


def assert_world_consistent(conn: duckdb.DuckDBPyConnection) -> None:
    """Refuse to operate on an orphaned document graph or unbacked cash."""
    procure_to_pay_integrity.assert_consistent(conn)
    assert_o2c(conn)
    financing.assert_consistent(conn)
    finance.assert_cash_history_consistent(conn)


__all__ = ["assert_world_consistent"]
