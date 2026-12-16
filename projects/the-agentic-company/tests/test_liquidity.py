"""Owning-boundary tests for shared liquidity reservations."""

from __future__ import annotations

from datetime import date

import pytest

from agentic_company.db.migrate import init_db
from agentic_company.erp.liquidity import evaluate_liquidity_reservation


def test_negative_available_liquidity_is_a_valid_unaffordable_state(
    tmp_path,
):
    conn = init_db(tmp_path / "negative-liquidity.duckdb")

    reservation = evaluate_liquidity_reservation(
        conn,
        date(2027, 5, 22),
        250.0,
        available_liquidity=-100.0,
        minimum_cash_buffer=750.0,
    )

    assert reservation.available_liquidity == -100.0
    assert reservation.remaining_liquidity == -350.0
    assert reservation.available_above_buffer == 0.0
    assert reservation.affordable is False
    conn.close()


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -float("inf")])
def test_available_liquidity_still_rejects_non_finite_values(
    tmp_path,
    value,
):
    conn = init_db(tmp_path / "non-finite-liquidity.duckdb")

    with pytest.raises(
        ValueError,
        match="available_liquidity must be a finite number",
    ):
        evaluate_liquidity_reservation(
            conn,
            date(2027, 5, 22),
            0.0,
            available_liquidity=value,
            minimum_cash_buffer=750.0,
        )
    conn.close()
