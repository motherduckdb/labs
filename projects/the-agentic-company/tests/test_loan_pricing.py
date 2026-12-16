"""A quoted spread is not the price of the loan.

Six of nine rulings in one run priced "SOFR plus 7.50%" and the facility row
recorded 0.075, so the company paid the spread as though it were the whole rate
and understated its interest by roughly a million dollars a year.
"""

from __future__ import annotations

import pytest

from agentic_company.erp.loan_pricing import BENCHMARK_RATE, all_in_rate


def test_a_spread_quote_picks_up_the_benchmark():
    assert all_in_rate(
        0.075, "Approved at SOFR plus 7.50% for 48 months."
    ) == pytest.approx(BENCHMARK_RATE + 0.075)


def test_a_spread_quoted_in_basis_points_still_resolves():
    assert all_in_rate(
        0.0625, "Prime plus 625 basis points, secured by the borrowing base."
    ) == pytest.approx(BENCHMARK_RATE + 0.0625)


def test_a_flat_quote_is_left_alone():
    assert all_in_rate(0.09, "Fixed at 9.00% for the term.") == pytest.approx(0.09)


def test_a_stated_floor_binds_when_it_is_higher():
    assert all_in_rate(
        0.075, "SOFR plus 7.50% with a 14.00% all-in floor."
    ) == pytest.approx(0.14)


def test_a_floor_below_the_resolved_rate_does_not_reduce_it():
    assert all_in_rate(
        0.075, "SOFR plus 7.50%, floor of 10.75%."
    ) == pytest.approx(BENCHMARK_RATE + 0.075)


def test_a_quote_that_already_states_the_all_in_rate_is_not_charged_twice():
    """The narrative names both halves and the field holds the total."""
    assert all_in_rate(
        0.13, "Priced at SOFR plus 7.50%, an all-in rate of 13.00%."
    ) == pytest.approx(0.13)


def test_a_compliant_all_in_field_is_not_charged_the_benchmark_again():
    """The rate field is documented as all-in, so a rate field is believed.

    `LoanTerms.interest_rate` and the negotiation prompt both require the all-in
    annual rate even when the narrative names the benchmark it was built from.
    Reading benchmark-plus prose as proof that the field holds only a spread
    punishes the counterparty for following its instructions: 13% plus a
    benchmark is 18.5%, and every accrual on the facility is then overstated.
    """
    assert all_in_rate(
        0.13, "Approved at SOFR plus 7.50% for 48 months."
    ) == pytest.approx(0.13)


def test_prose_that_names_no_arithmetic_leaves_the_field_alone():
    """"Prime plus four" names no spread this can check the field against."""
    assert all_in_rate(0.095, "Prime plus four, secured.") == pytest.approx(0.095)


def test_a_declined_ruling_prices_at_nothing():
    assert all_in_rate(0.0, "Declined. No facility is offered.") == 0.0


def test_resolution_never_exceeds_the_schema_bound():
    assert all_in_rate(0.49, "SOFR plus 49%, take it or leave it.") == 0.5
