"""Who owns the inventory operating budget when two people write to it.

`finance.otb_daily.budget_source` was observed alternating weekly between a
formula-backed Finance number of $1.3M and a CEO departmental envelope of $125K,
because the CEO envelope was reachable whenever the *latest* Finance policy pass
happened to leave `inventory_otb` null. Every other week the small figure closed
the buying. These pin the ranking that fixes it: Finance's published number owns
the month, the CEO envelope is a fallback for the case where Finance has not
spoken, and neither route escapes the band around the derived baseline.
"""

from __future__ import annotations

import json
from datetime import date, timedelta

import pytest

from agentic_company.agents import otb
from agentic_company.config import Settings
from agentic_company.db.migrate import init_db
from agentic_company.engine.simtime import month_start

# Mid-month, so both the month before and the month after are reachable.
MONDAY = date(2026, 6, 15)
CEO_ENVELOPE = 125_000.0
FINANCE_OTB = 1_300_000.0


@pytest.fixture
def conn(tmp_path):
    connection = init_db(tmp_path / "otb-authority.duckdb")
    yield connection
    connection.close()


def settings() -> Settings:
    return Settings()


def _finance_policy(
    conn, sim_date: date, inventory_otb: float | None, suffix: str = ""
) -> None:
    conn.execute(
        "INSERT INTO ground_truth.decisions (decision_id, sim_date, agent_role, "
        "decision_type, payload, rationale, memo_summary) "
        "VALUES (?, ?, 'finance', 'finance_policy_plan', ?, '', '')",
        [
            f"DEC-{sim_date:%Y%m%d}-finance-policy{suffix}",
            sim_date,
            json.dumps({"inventory_otb": inventory_otb}),
        ],
    )


def _ceo_envelope(conn, sim_date: date, amount: float) -> None:
    conn.execute(
        "INSERT INTO ground_truth.decisions (decision_id, sim_date, agent_role, "
        "decision_type, payload, rationale, memo_summary) "
        "VALUES (?, ?, 'ceo', 'ceo_decision', ?, '', '')",
        [
            f"DEC-{sim_date:%Y%m%d}-ceo",
            sim_date,
            json.dumps({"budget_envelopes": {"supply_chain": amount}}),
        ],
    )


def test_with_nobody_speaking_the_formula_sets_the_month(conn):
    budget, source = otb.budget_in_force(conn, settings(), MONDAY)

    assert source == "formula"
    assert budget == pytest.approx(
        otb.inventory_otb_baseline(conn, settings(), MONDAY)
    )


def test_a_finance_number_outranks_a_ceo_envelope(conn):
    """Sizing the month against cash is the CFO's job, so the CFO's figure wins."""
    _ceo_envelope(conn, MONDAY - timedelta(days=3), CEO_ENVELOPE)
    _finance_policy(conn, MONDAY, FINANCE_OTB)

    current = otb.envelope(conn, settings(), MONDAY)

    assert current.source == "finance"
    assert current.standing == pytest.approx(FINANCE_OTB)
    assert current.ceo_envelope_outranked == pytest.approx(CEO_ENVELOPE)
    assert otb.budget_in_force(conn, settings(), MONDAY) == (
        current.budget,
        "finance",
    )


def test_the_ceo_envelope_stands_only_while_finance_is_silent(conn):
    """The generic budget lever is not ignored — it is a fallback, not a peer."""
    _ceo_envelope(conn, MONDAY - timedelta(days=3), CEO_ENVELOPE)

    current = otb.envelope(conn, settings(), MONDAY)

    assert current.source == "ceo"
    assert current.standing == pytest.approx(CEO_ENVELOPE)
    assert current.ceo_envelope_outranked is None


def test_the_finance_number_holds_when_a_later_pass_leaves_it_null(conn):
    """The weekly oscillation, pinned.

    Finance published the month's envelope on the 8th; the pass on the 15th says
    nothing about it. Silence is not a retraction, and it must not hand the
    budget to a CEO envelope an order of magnitude smaller.
    """
    _ceo_envelope(conn, MONDAY - timedelta(days=10), CEO_ENVELOPE)
    _finance_policy(conn, MONDAY - timedelta(days=7), FINANCE_OTB)
    _finance_policy(conn, MONDAY, None)

    current = otb.envelope(conn, settings(), MONDAY)

    assert current.source == "finance"
    assert current.standing == pytest.approx(FINANCE_OTB)
    assert current.ceo_envelope_outranked == pytest.approx(CEO_ENVELOPE)


def test_finance_retracts_by_publishing_a_different_figure(conn):
    _finance_policy(conn, MONDAY - timedelta(days=7), FINANCE_OTB)
    _finance_policy(conn, MONDAY, 900_000.0)

    current = otb.envelope(conn, settings(), MONDAY)

    assert current.source == "finance"
    assert current.standing == pytest.approx(900_000.0)


def test_a_new_month_starts_from_the_formula_again(conn):
    """The budget governs a calendar month; last month's figure is not this one's."""
    last_month = month_start(MONDAY) - timedelta(days=5)
    _finance_policy(conn, last_month, FINANCE_OTB)

    assert otb.envelope(conn, settings(), last_month).source == "finance"

    current = otb.envelope(conn, settings(), MONDAY)

    assert current.source == "formula"
    assert current.standing == pytest.approx(
        otb.inventory_otb_baseline(conn, settings(), MONDAY)
    )


def test_the_two_routes_share_one_horizon(conn):
    """The oscillation must not come back through the calendar.

    With the CEO envelope standing indefinitely and Finance's scoped to the
    month, the first days of every month handed the budget to last month's CEO
    figure over a Finance number published days earlier. Both are month-scoped,
    so the turn of the month resets them together.
    """
    first = month_start(MONDAY)
    _ceo_envelope(conn, first - timedelta(days=3), CEO_ENVELOPE)
    _finance_policy(conn, first - timedelta(days=2), FINANCE_OTB)

    # Inside the earlier month both are on file and Finance owns the number.
    previous = otb.envelope(conn, settings(), first - timedelta(days=1))
    assert previous.source == "finance"
    assert previous.standing == pytest.approx(FINANCE_OTB)

    # On the first of the new month neither carries over.
    current = otb.envelope(conn, settings(), first)
    assert current.source == "formula"
    assert current.ceo_envelope_outranked is None


def test_a_legacy_one_pass_row_still_carries_the_month(conn):
    """A checkpoint written before the cadence split kept both passes on one row."""
    conn.execute(
        "INSERT INTO ground_truth.decisions (decision_id, sim_date, agent_role, "
        "decision_type, payload, rationale, memo_summary) "
        "VALUES (?, ?, 'finance', 'finance_plan', ?, '', '')",
        [
            f"DEC-{MONDAY:%Y%m%d}-finance",
            MONDAY - timedelta(days=7),
            json.dumps({"inventory_otb": FINANCE_OTB, "approved_po_ids": []}),
        ],
    )
    _ceo_envelope(conn, MONDAY, CEO_ENVELOPE)

    current = otb.envelope(conn, settings(), MONDAY)

    assert current.source == "finance"
    assert current.standing == pytest.approx(FINANCE_OTB)


# --------------------------------------------------------------- the band


def test_a_ceo_envelope_is_bounded_by_the_derived_baseline(conn):
    """The fallback route does not escape the clamp the Finance route obeys."""
    baseline = otb.inventory_otb_baseline(conn, settings(), MONDAY)
    _ceo_envelope(conn, MONDAY, 10 * baseline)

    current = otb.envelope(conn, settings(), MONDAY)

    assert current.source == "ceo"
    assert current.standing == pytest.approx(otb.OTB_OVERRIDE_HIGH * baseline)
    assert current.standing == pytest.approx(
        otb.clamp_inventory_otb(10 * baseline, baseline)
    )


def test_a_finance_number_is_bounded_the_same_way(conn):
    baseline = otb.inventory_otb_baseline(conn, settings(), MONDAY)
    _finance_policy(conn, MONDAY, 10 * baseline)

    current = otb.envelope(conn, settings(), MONDAY)

    assert current.source == "finance"
    assert current.standing == pytest.approx(otb.OTB_OVERRIDE_HIGH * baseline)


def test_the_outranked_envelope_is_recorded_in_the_dataset(conn):
    """`finance.otb_daily` is where the weekly alternation was found, so it says.

    An auditor reading `budget_source = 'finance'` cannot otherwise tell whether
    the CEO also had a figure on the table that month.
    """
    from types import SimpleNamespace

    from agentic_company.erp import procure_to_pay_release_policy as release_policy

    _ceo_envelope(conn, MONDAY - timedelta(days=3), CEO_ENVELOPE)
    _finance_policy(conn, MONDAY - timedelta(days=1), FINANCE_OTB)

    release_policy.write_otb_daily(
        SimpleNamespace(conn=conn, sim_date=MONDAY),
        settings(),
        available_liquidity=0.0,
    )

    assert conn.execute(
        "SELECT budget_source, ceo_envelope_outranked FROM finance.otb_daily "
        "WHERE sim_date = ?",
        [MONDAY],
    ).fetchone() == ("finance", CEO_ENVELOPE)


def test_a_ceo_envelope_in_force_is_not_recorded_as_outranked(conn):
    """The column means "overruled", not "on file"."""
    from types import SimpleNamespace

    from agentic_company.erp import procure_to_pay_release_policy as release_policy

    _ceo_envelope(conn, MONDAY, CEO_ENVELOPE)

    release_policy.write_otb_daily(
        SimpleNamespace(conn=conn, sim_date=MONDAY),
        settings(),
        available_liquidity=0.0,
    )

    assert conn.execute(
        "SELECT budget_source, ceo_envelope_outranked FROM finance.otb_daily "
        "WHERE sim_date = ?",
        [MONDAY],
    ).fetchone() == ("ceo", None)


def test_the_outranked_envelope_survives_onto_the_position(conn):
    """`otb.position` is what the briefings and `finance.otb_daily` read."""
    _ceo_envelope(conn, MONDAY - timedelta(days=3), CEO_ENVELOPE)
    _finance_policy(conn, MONDAY - timedelta(days=1), FINANCE_OTB)

    position = otb.position(conn, settings(), MONDAY)

    assert position.source == "finance"
    assert position.ceo_envelope_outranked == pytest.approx(CEO_ENVELOPE)

    _finance_policy(conn, MONDAY, None, suffix="-later")
    assert otb.position(conn, settings(), MONDAY).source == "finance"
