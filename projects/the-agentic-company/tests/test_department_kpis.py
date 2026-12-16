"""The quarterly accountability loop: targets, verdicts, bonuses, and memory.

The verdict tests fabricate a quarter of daily rows rather than simulating one.
That is the point: what is under test is the arithmetic that decides whether a
department hit its number, not the engine's ability to produce that number.

The bonus test does run the engine, because the claim being tested is that the
award reaches real cash through the ordinary payroll path — that cannot be
asserted against a hand-written payroll row.
"""

from __future__ import annotations

import json
from datetime import date, timedelta

import pytest
from fixtures import seed_fixture_world
from test_agents import FakeLLM, settings
from test_dm import CANNED_BOARD_FEEDBACK, CANNED_BOARD_MEMO, dm_payloads, runner_with

from agentic_company import department_kpis as kpis
from agentic_company import endstates
from agentic_company.agents import dashboards
from agentic_company.agents import dm as dm_agent
from agentic_company.agents import financial_review
from agentic_company.agents.base import AgentRunner
from agentic_company.config import Settings
from agentic_company.db.migrate import init_db
from agentic_company.engine.simtime import fiscal_quarter
from agentic_company.simulation import run_tick
from agentic_company.state import init_state

FIXTURE_START = date(2026, 3, 2)

# The board day used by the fabricated-history tests: Q2 opens, so Q1 is the
# quarter being graded.
BOARD_DAY = date(2026, 4, 1)
Q1 = fiscal_quarter(date(2026, 1, 1))
Q2 = fiscal_quarter(BOARD_DAY)


# ---------------------------------------------------------------- scaffolding


def fabricated_world(tmp_path, name: str):
    """Departments, cash, and nothing else. Enough for a board meeting."""
    conn = init_db(tmp_path / name)
    conn.executemany(
        "INSERT OR REPLACE INTO hr.departments (department_id, name, cost_center, "
        "throughput_unit, throughput_per_head, current_headcount, avg_salary) "
        "VALUES (?, ?, 'CC', 'units', 1.0, ?, ?)",
        [
            ("DEPT-SUPPLYCHAIN", "Supply Chain", 4, 96_000.0),
            ("DEPT-FINANCE", "Finance", 3, 108_000.0),
            ("DEPT-WAREHOUSE", "Warehouse", 28, 48_000.0),
            ("DEPT-GA", "G&A", 3, 125_000.0),
        ],
    )
    conn.execute(
        "INSERT OR REPLACE INTO finance.cash_daily (sim_date, opening_cash, cash_in_dtc, "
        "cash_in_wholesale_ar, cash_in_financing, cash_out_ap, cash_out_payroll, "
        "cash_out_marketing, cash_out_deposits, cash_out_debt_service, cash_out_capex, "
        "net_change, closing_cash, credit_line_limit, credit_line_drawn, "
        "available_liquidity) VALUES (?, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, ?, ?, 0, ?)",
        [BOARD_DAY - timedelta(days=1), 5_000_000.0, 4_000_000.0, 9_000_000.0],
    )
    init_state(conn, BOARD_DAY - timedelta(days=1), seed=7, phase="live")
    return conn


def seed_target(
    conn,
    *,
    department_id: str,
    metric_key: str,
    target: float,
    quarter_start: date = date(2026, 1, 1),
    source: str = kpis.SOURCE_CEO,
) -> str:
    """A target the board set at the *previous* meeting, still pending."""
    quarter = fiscal_quarter(quarter_start)
    kpi_id = f"KPI-{quarter}-{department_id}"
    conn.execute(
        "INSERT OR REPLACE INTO comms.department_kpis (kpi_id, sim_date, "
        "fiscal_quarter, department_id, metric_key, target, target_source, "
        "actual, verdict, graded_date, bonus_amount, bonus_due_date) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, NULL, 'pending', NULL, NULL, NULL)",
        [kpi_id, quarter_start, quarter, department_id, metric_key, target, source],
    )
    return kpi_id


def seed_dio(conn, *, start: date, end: date, dio: float) -> None:
    day = start
    while day < end:
        conn.execute(
            "INSERT OR REPLACE INTO finance.kpi_daily (sim_date, dio, runway_weeks) "
            "VALUES (?, ?, NULL)",
            [day, dio],
        )
        day += timedelta(days=1)


def board_memo_payload(targets: list[dict]) -> dict:
    return {**CANNED_BOARD_MEMO, "department_kpis": targets}


def board_runner(memo: dict):
    return runner_with({**dm_payloads(), "BoardMemo": memo})


# ---------------------------------------------------------------- the registry


def test_the_proposal_schema_offers_exactly_the_computable_metrics():
    """The CEO cannot name a metric the company has no evaluator for."""
    schema = kpis.DepartmentKPITarget.model_json_schema()
    assert set(schema["properties"]["metric_key"]["enum"]) == set(kpis.METRICS)
    assert set(schema["properties"]["department_id"]["enum"]) == set(
        kpis.DEPARTMENT_METRICS
    )
    for key, metric in kpis.METRICS.items():
        assert key in kpis.DEPARTMENT_METRICS[metric.department_id]
        assert metric.direction in (
            kpis.HIGHER_IS_BETTER,
            kpis.LOWER_IS_BETTER,
            kpis.WITHIN_BAND,
        )


def test_a_metric_must_belong_to_the_department_it_is_set_for():
    with pytest.raises(ValueError):
        kpis.DepartmentKPITarget(
            department_id="DEPT-SALES",
            metric_key="marketing_roas",
            target=3.0,
        )


def test_a_target_nobody_could_miss_is_not_a_target():
    """The bonus is real cash, so the number has to be worth paying for.

    Zero launches is met by a quarter in which Product does nothing, and an
    infinite inventory target is met by any warehouse at all — both would turn
    the accountability loop into a payroll bonus the CEO can mint for free.
    """
    for target in (0.0, -5.0, float("inf"), float("nan")):
        with pytest.raises(ValueError):
            kpis.DepartmentKPITarget(
                department_id="DEPT-PRODUCT",
                metric_key="launches_per_quarter",
                target=target,
            )
    with pytest.raises(ValueError):
        kpis.DepartmentKPITarget(
            department_id="DEPT-SUPPLYCHAIN",
            metric_key="inventory_days_on_hand",
            target=1e9,
        )

    # Modesty is still allowed: the floor is well under every default.
    assert (
        kpis.DepartmentKPITarget(
            department_id="DEPT-MARKETING",
            metric_key="marketing_roas",
            target=1.8,
        ).target
        == 1.8
    )


def test_every_default_target_is_one_the_board_could_have_set():
    """The registry fills a skipped seat, so its own number has to be legal."""
    for metric in kpis.METRICS.values():
        assert metric.min_target < metric.max_target
        assert metric.target_error(metric.default_target) is None
        assert metric.target_error(metric.min_target) is None
        assert metric.target_error(metric.max_target) is None


# ---------------------------------------------------------------- proposal


def test_every_seat_is_measured_even_when_the_board_names_only_some(tmp_path):
    """A partial slate cannot leave departments ungraded for a whole quarter.

    Every persona is told the board sets its department one number a quarter, and
    HR consequences ride on the verdict. A memo that names two departments used
    to delete the quarter's rows and write only those two, so the other five
    spent the quarter unmeasured and unaccountable. The CEO's explicit choices
    win; the seats it skipped fall back to the registry's default target.
    """
    conn = fabricated_world(tmp_path, "kpi-partial-slate.duckdb")
    runner, _backend = board_runner(
        board_memo_payload(
            [
                {
                    "department_id": "DEPT-SUPPLYCHAIN",
                    "metric_key": "inventory_days_on_hand",
                    "target": 55.0,
                },
            ]
        )
    )

    endstates.write_board_memo(
        conn, settings(), BOARD_DAY, runner,
        verdict=endstates.Verdict(reason="continuing"),
        quarterly=True,
    )

    rows = {
        row[0]: (row[1], float(row[2]))
        for row in conn.execute(
            "SELECT department_id, metric_key, target FROM comms.department_kpis "
            "WHERE fiscal_quarter = ?",
            [Q2],
        ).fetchall()
    }
    assert set(rows) == set(kpis.DEPARTMENT_METRICS), "a seat went unmeasured"
    assert rows["DEPT-SUPPLYCHAIN"] == ("inventory_days_on_hand", 55.0)
    for department_id, (metric_key, target) in rows.items():
        if department_id == "DEPT-SUPPLYCHAIN":
            continue
        metric = kpis.METRICS[metric_key]
        assert metric.department_id == department_id
        assert target == pytest.approx(metric.default_target)
    conn.close()


def test_a_filled_seat_records_who_actually_chose_its_number(tmp_path):
    """A default is measured, but the record has to say nobody chose it.

    The fallback wrote its rows exactly as if the CEO had named them, and those
    rows drive bonuses, HR consequences and a briefing line that reads "targets
    you set". A seat the memo skipped could therefore be paid a cash bonus
    against a number no one proposed, with nothing on the row to say so.
    """
    conn = fabricated_world(tmp_path, "kpi-provenance.duckdb")
    runner, _backend = board_runner(
        board_memo_payload(
            [
                {
                    "department_id": "DEPT-SUPPLYCHAIN",
                    "metric_key": "inventory_days_on_hand",
                    "target": 55.0,
                },
            ]
        )
    )

    endstates.write_board_memo(
        conn, settings(), BOARD_DAY, runner,
        verdict=endstates.Verdict(reason="continuing"),
        quarterly=True,
    )

    sources = dict(
        conn.execute(
            "SELECT department_id, target_source FROM comms.department_kpis "
            "WHERE fiscal_quarter = ?",
            [Q2],
        ).fetchall()
    )
    assert sources["DEPT-SUPPLYCHAIN"] == kpis.SOURCE_CEO
    assert set(sources) == set(kpis.DEPARTMENT_METRICS)
    assert {
        department_id
        for department_id, source in sources.items()
        if source == kpis.SOURCE_DEFAULT
    } == set(kpis.DEPARTMENT_METRICS) - {"DEPT-SUPPLYCHAIN"}
    conn.close()


def test_a_default_target_is_graded_but_pays_no_bonus(tmp_path):
    """Hitting a number nobody set is not an achievement to buy with cash.

    The verdict still stands — the seat is measured, and the HR consequences that
    ride on a miss are exactly why the fallback exists — but a bonus is payment
    against a commitment, and there was no commitment.
    """
    conn = fabricated_world(tmp_path, "kpi-default-no-bonus.duckdb")
    seed_target(
        conn,
        department_id="DEPT-SUPPLYCHAIN",
        metric_key="inventory_days_on_hand",
        target=60.0,
        source=kpis.SOURCE_DEFAULT,
    )
    seed_dio(conn, start=date(2026, 1, 1), end=BOARD_DAY, dio=60.0)

    graded = kpis.grade_previous_quarter(conn, BOARD_DAY)

    assert graded[0]["verdict"] == "hit"
    assert float(graded[0]["bonus_amount"] or 0.0) == 0.0
    assert graded[0]["bonus_due_date"] is None
    conn.close()


def test_a_target_the_board_set_and_hit_still_pays(tmp_path):
    """The other side: provenance must not quietly switch bonuses off."""
    conn = fabricated_world(tmp_path, "kpi-ceo-still-pays.duckdb")
    seed_target(
        conn,
        department_id="DEPT-SUPPLYCHAIN",
        metric_key="inventory_days_on_hand",
        target=60.0,
        source=kpis.SOURCE_CEO,
    )
    seed_dio(conn, start=date(2026, 1, 1), end=BOARD_DAY, dio=60.0)

    graded = kpis.grade_previous_quarter(conn, BOARD_DAY)

    assert graded[0]["verdict"] == "hit"
    assert float(graded[0]["bonus_amount"] or 0.0) > 0.0
    conn.close()


def test_the_ceo_is_not_told_it_set_a_target_it_never_set(tmp_path):
    conn = fabricated_world(tmp_path, "kpi-provenance-render.duckdb")
    kpis.set_targets(
        conn,
        BOARD_DAY,
        [
            kpis.DepartmentKPITarget(
                department_id="DEPT-SUPPLYCHAIN",
                metric_key="inventory_days_on_hand",
                target=55.0,
            )
        ],
    )

    lines = "\n".join(kpis.board_accountability_lines(conn, BOARD_DAY))

    assert "DEPT-SUPPLYCHAIN inventory days on hand 55.0 days" in lines
    assert "Targets you set" in lines
    # And the seats it skipped are named as the board's standing default.
    assert "standing default" in lines
    assert "DEPT-FINANCE" in lines.split("standing default", 1)[1]
    assert "DEPT-SUPPLYCHAIN" not in lines.split("standing default", 1)[1]
    conn.close()


def test_a_department_head_is_told_when_its_target_was_a_default(tmp_path):
    conn = fabricated_world(tmp_path, "kpi-provenance-role.duckdb")
    kpis.set_targets(conn, BOARD_DAY, [])

    lines = "\n".join(
        kpis.role_accountability_lines(conn, BOARD_DAY, "supply_chain")
    )

    assert "board target" in lines
    assert "default" in lines, "a default target was presented as the board's own"
    conn.close()


def test_an_empty_slate_still_measures_the_whole_company(tmp_path):
    """The field defaults to empty, so this is the shape a quiet memo produces."""
    conn = fabricated_world(tmp_path, "kpi-empty-slate.duckdb")
    runner, _backend = board_runner(board_memo_payload([]))

    endstates.write_board_memo(
        conn, settings(), BOARD_DAY, runner,
        verdict=endstates.Verdict(reason="continuing"),
        quarterly=True,
    )

    measured = {
        row[0]
        for row in conn.execute(
            "SELECT department_id FROM comms.department_kpis WHERE fiscal_quarter = ?",
            [Q2],
        ).fetchall()
    }
    assert measured == set(kpis.DEPARTMENT_METRICS)
    conn.close()


def test_the_ceo_proposal_persists_as_a_pending_target(tmp_path):
    conn = fabricated_world(tmp_path, "kpi-propose.duckdb")
    runner, _backend = board_runner(
        board_memo_payload(
            [
                {
                    "department_id": "DEPT-SUPPLYCHAIN",
                    "metric_key": "inventory_days_on_hand",
                    "target": 55.0,
                },
                {
                    "department_id": "DEPT-FINANCE",
                    "metric_key": "operating_runway_weeks",
                    "target": 30.0,
                },
            ]
        )
    )

    endstates.write_board_memo(
        conn, settings(), BOARD_DAY, runner,
        verdict=endstates.Verdict(reason="continuing"),
        quarterly=True,
    )

    rows = conn.execute(
        "SELECT kpi_id, fiscal_quarter, department_id, metric_key, target, actual, "
        "verdict, bonus_amount FROM comms.department_kpis ORDER BY department_id"
    ).fetchall()
    named = {
        row[2]: (row[0], row[3], float(row[4]))
        for row in rows
        if row[2] in ("DEPT-FINANCE", "DEPT-SUPPLYCHAIN")
    }
    assert named == {
        "DEPT-FINANCE": (
            f"KPI-{Q2}-DEPT-FINANCE", "operating_runway_weeks", 30.0,
        ),
        "DEPT-SUPPLYCHAIN": (
            f"KPI-{Q2}-DEPT-SUPPLYCHAIN", "inventory_days_on_hand", 55.0,
        ),
    }
    assert all(row[1] == Q2 for row in rows)
    assert all(row[5] is None and row[6] == "pending" for row in rows)
    conn.close()


def test_replaying_a_board_day_rewrites_the_quarter_rather_than_doubling_it(tmp_path):
    conn = fabricated_world(tmp_path, "kpi-replay.duckdb")
    first = board_memo_payload(
        [
            {
                "department_id": "DEPT-SUPPLYCHAIN",
                "metric_key": "inventory_days_on_hand",
                "target": 55.0,
            }
        ]
    )
    second = board_memo_payload(
        [
            {
                "department_id": "DEPT-FINANCE",
                "metric_key": "operating_runway_weeks",
                "target": 30.0,
            }
        ]
    )
    for memo in (first, second):
        runner, _backend = board_runner(memo)
        endstates.write_board_memo(
            conn, settings(), BOARD_DAY, runner,
            verdict=endstates.Verdict(reason="continuing"),
            quarterly=True,
        )

    rows = conn.execute(
        "SELECT department_id, metric_key, target FROM comms.department_kpis "
        "WHERE fiscal_quarter = ?",
        [Q2],
    ).fetchall()
    # One row per department, not two: the replay rewrote the quarter. The second
    # memo's number stands, and the seat only the first memo named falls back to
    # its default rather than keeping a target the current board never set.
    assert len(rows) == len(kpis.DEPARTMENT_METRICS)
    by_department = {row[0]: (row[1], float(row[2])) for row in rows}
    assert by_department["DEPT-FINANCE"] == ("operating_runway_weeks", 30.0)
    supply_default = kpis.METRICS["inventory_days_on_hand"].default_target
    assert by_department["DEPT-SUPPLYCHAIN"] == (
        "inventory_days_on_hand",
        supply_default,
    )
    minutes = conn.execute("SELECT count(*) FROM comms.board_minutes").fetchone()[0]
    assert minutes == 1
    conn.close()


# ---------------------------------------------------------------- verdicts


def test_finance_is_graded_on_the_runway_that_reacts_to_revenue(tmp_path):
    """The bonus must ride on operating runway, not the fixed-cost measure.

    `runway_weeks` divides liquidity by a cost-only basis, so it reads
    comfortable for a company collecting nothing — `engine/finance.py` keeps it
    that way on purpose for the distress cadence. Grading the metric labelled
    "operating runway" against it would pay Finance a cash bonus for a dying
    business, so this pins the two measures apart and asserts the miss.
    """
    conn = fabricated_world(tmp_path, "kpi-runway-divergence.duckdb")
    seed_target(
        conn,
        department_id="DEPT-FINANCE",
        metric_key="operating_runway_weeks",
        target=26.0,
    )
    day = date(2026, 1, 1)
    while day < BOARD_DAY:
        conn.execute(
            "INSERT OR REPLACE INTO finance.kpi_daily "
            "(sim_date, runway_weeks, operating_runway_weeks) VALUES (?, ?, ?)",
            [day, 97.0, 2.0],
        )
        day += timedelta(days=1)

    graded = kpis.grade_previous_quarter(conn, BOARD_DAY)

    assert float(graded[0]["actual"]) == pytest.approx(2.0)
    assert graded[0]["verdict"] == "miss"
    assert graded[0]["bonus_amount"] in (None, 0.0)
    conn.close()


@pytest.mark.parametrize(
    "dio,expected",
    [(1.0, "miss"), (30.0, "miss"), (52.0, "hit"), (60.0, "hit"), (95.0, "miss")],
)
def test_starving_the_shelf_is_not_a_days_of_inventory_hit(tmp_path, dio, expected):
    """Days of inventory is a band, not a race to zero.

    Graded lower-is-better, an empty warehouse scored perfectly: one day of
    cover beat a 60-day target outright. The briefing already calls anything
    under 45 days thin cover, so the bonus is paid for landing inside the same
    band the planner is told to hold.
    """
    conn = fabricated_world(tmp_path, f"kpi-dio-band-{dio:.0f}.duckdb")
    seed_target(
        conn,
        department_id="DEPT-SUPPLYCHAIN",
        metric_key="inventory_days_on_hand",
        target=60.0,
    )
    seed_dio(conn, start=date(2026, 1, 1), end=BOARD_DAY, dio=dio)

    graded = kpis.grade_previous_quarter(conn, BOARD_DAY)

    assert graded[0]["verdict"] == expected, f"{dio} days scored {graded[0]['verdict']}"
    conn.close()


def test_a_quarter_that_ran_dry_half_the_time_is_not_a_full_shelf(tmp_path):
    """A day with an empty warehouse is a day, and it has to count as one.

    Dropping non-positive rows from the average meant a stockout removed itself
    from the measure: a quarter alternating empty and 60 days of cover averaged
    the 60s alone and graded a clean hit, so running dry every other day scored
    better than holding the band. The mean of the whole quarter is 30, which is
    outside the band and a miss.
    """
    conn = fabricated_world(tmp_path, "kpi-dio-alternating.duckdb")
    seed_target(
        conn,
        department_id="DEPT-SUPPLYCHAIN",
        metric_key="inventory_days_on_hand",
        target=60.0,
    )
    day = date(2026, 1, 1)
    while day < BOARD_DAY:
        conn.execute(
            "INSERT OR REPLACE INTO finance.kpi_daily (sim_date, dio) VALUES (?, ?)",
            [day, 0.0 if day.toordinal() % 2 == 0 else 60.0],
        )
        day += timedelta(days=1)

    graded = kpis.grade_previous_quarter(conn, BOARD_DAY)

    assert float(graded[0]["actual"]) == pytest.approx(30.0, abs=0.5)
    assert graded[0]["verdict"] == "miss"
    assert graded[0]["bonus_amount"] in (None, 0.0)
    conn.close()


def test_a_quarter_with_nothing_on_the_shelf_is_a_miss_not_a_blank(tmp_path):
    """An all-empty quarter is the most measured outcome there is, not no data."""
    conn = fabricated_world(tmp_path, "kpi-dio-all-empty.duckdb")
    seed_target(
        conn,
        department_id="DEPT-SUPPLYCHAIN",
        metric_key="inventory_days_on_hand",
        target=60.0,
    )
    seed_dio(conn, start=date(2026, 1, 1), end=BOARD_DAY, dio=0.0)

    graded = kpis.grade_previous_quarter(conn, BOARD_DAY)

    assert float(graded[0]["actual"]) == pytest.approx(0.0)
    assert graded[0]["verdict"] == "miss"
    conn.close()


def test_a_quarter_that_could_not_compute_cover_still_reads_as_no_data(tmp_path):
    """The other side of the same coin: unmeasured is not the same as zero.

    `engine/finance.py` cannot divide inventory by a trailing COGS of nothing, so
    a pre-revenue quarter has no days-of-cover figure at all. That row is NULL,
    and grading it as an empty shelf would punish Supply Chain for a quarter the
    company had not started selling in.
    """
    conn = fabricated_world(tmp_path, "kpi-dio-uncomputable.duckdb")
    seed_target(
        conn,
        department_id="DEPT-SUPPLYCHAIN",
        metric_key="inventory_days_on_hand",
        target=60.0,
    )
    day = date(2026, 1, 1)
    while day < BOARD_DAY:
        conn.execute(
            "INSERT OR REPLACE INTO finance.kpi_daily (sim_date, dio) "
            "VALUES (?, NULL)",
            [day],
        )
        day += timedelta(days=1)

    graded = kpis.grade_previous_quarter(conn, BOARD_DAY)

    assert graded[0]["actual"] is None
    assert graded[0]["verdict"] == "no_data"
    conn.close()


@pytest.mark.parametrize(
    "target,expected",
    [(60.0, "hit"), (40.0, "miss")],
)
def test_a_lower_is_better_verdict_is_arithmetic(tmp_path, target, expected):
    conn = fabricated_world(tmp_path, f"kpi-dio-{expected}.duckdb")
    seed_target(
        conn,
        department_id="DEPT-SUPPLYCHAIN",
        metric_key="inventory_days_on_hand",
        target=target,
    )
    seed_dio(conn, start=date(2026, 1, 1), end=BOARD_DAY, dio=52.0)

    graded = kpis.grade_previous_quarter(conn, BOARD_DAY)

    assert len(graded) == 1
    assert graded[0]["verdict"] == expected
    assert float(graded[0]["actual"]) == pytest.approx(52.0)
    conn.close()


def test_a_higher_is_better_verdict_is_arithmetic(tmp_path):
    conn = fabricated_world(tmp_path, "kpi-runway.duckdb")
    seed_target(
        conn,
        department_id="DEPT-FINANCE",
        metric_key="operating_runway_weeks",
        target=26.0,
    )
    day = date(2026, 1, 1)
    while day < BOARD_DAY:
        conn.execute(
            "INSERT OR REPLACE INTO finance.kpi_daily "
            "(sim_date, operating_runway_weeks) VALUES (?, ?)",
            [day, 31.0],
        )
        day += timedelta(days=1)

    graded = kpis.grade_previous_quarter(conn, BOARD_DAY)

    assert graded[0]["verdict"] == "hit"
    assert float(graded[0]["actual"]) == pytest.approx(31.0)
    conn.close()


def test_an_empty_quarter_is_no_data_rather_than_a_miss(tmp_path):
    """A department cannot miss a target the company produced no data for."""
    conn = fabricated_world(tmp_path, "kpi-nodata.duckdb")
    seed_target(
        conn,
        department_id="DEPT-MARKETING",
        metric_key="marketing_roas",
        target=3.0,
    )

    graded = kpis.grade_previous_quarter(conn, BOARD_DAY)

    assert graded[0]["verdict"] == "no_data"
    assert graded[0]["actual"] is None
    assert float(graded[0]["bonus_amount"] or 0.0) == 0.0
    conn.close()


def test_only_the_closed_quarter_is_graded(tmp_path):
    """The quarter in progress stays pending; its data is not in yet."""
    conn = fabricated_world(tmp_path, "kpi-window.duckdb")
    seed_target(
        conn,
        department_id="DEPT-SUPPLYCHAIN",
        metric_key="inventory_days_on_hand",
        target=60.0,
        quarter_start=BOARD_DAY,
    )
    seed_dio(conn, start=date(2026, 1, 1), end=BOARD_DAY, dio=52.0)

    assert kpis.grade_previous_quarter(conn, BOARD_DAY) == []
    verdict = conn.execute(
        "SELECT verdict FROM comms.department_kpis WHERE fiscal_quarter = ?", [Q2]
    ).fetchone()[0]
    assert verdict == "pending"
    conn.close()


def test_grading_is_idempotent_so_a_replayed_board_day_cannot_reaward(tmp_path):
    conn = fabricated_world(tmp_path, "kpi-idempotent.duckdb")
    seed_target(
        conn,
        department_id="DEPT-SUPPLYCHAIN",
        metric_key="inventory_days_on_hand",
        target=60.0,
    )
    seed_dio(conn, start=date(2026, 1, 1), end=BOARD_DAY, dio=52.0)

    first = kpis.grade_previous_quarter(conn, BOARD_DAY)
    # A later distress memo inside the same quarter grades again; a hit already
    # awarded must not acquire a second due date.
    second = kpis.grade_previous_quarter(conn, BOARD_DAY + timedelta(days=40))

    assert first == second
    due = conn.execute(
        "SELECT bonus_due_date FROM comms.department_kpis WHERE fiscal_quarter = ?", [Q1]
    ).fetchone()[0]
    assert due == BOARD_DAY
    conn.close()


# ---------------------------------------------------------------- the bonus


def test_a_hit_is_sized_at_a_quarter_month_of_the_department_payroll(tmp_path):
    conn = fabricated_world(tmp_path, "kpi-bonus-size.duckdb")
    seed_target(
        conn,
        department_id="DEPT-SUPPLYCHAIN",
        metric_key="inventory_days_on_hand",
        target=60.0,
    )
    seed_dio(conn, start=date(2026, 1, 1), end=BOARD_DAY, dio=52.0)

    graded = kpis.grade_previous_quarter(conn, BOARD_DAY)

    expected = round(4 * 96_000.0 * kpis.BONUS_MONTHS_OF_PAYROLL / 12.0, 2)
    assert float(graded[0]["bonus_amount"]) == pytest.approx(expected)
    assert kpis.bonus_for(conn, "DEPT-SUPPLYCHAIN") == pytest.approx(expected)
    conn.close()


def test_a_missed_target_awards_nothing(tmp_path):
    conn = fabricated_world(tmp_path, "kpi-bonus-miss.duckdb")
    seed_target(
        conn,
        department_id="DEPT-SUPPLYCHAIN",
        metric_key="inventory_days_on_hand",
        target=40.0,
    )
    seed_dio(conn, start=date(2026, 1, 1), end=BOARD_DAY, dio=52.0)

    graded = kpis.grade_previous_quarter(conn, BOARD_DAY)

    assert graded[0]["verdict"] == "miss"
    assert float(graded[0]["bonus_amount"] or 0.0) == 0.0
    assert graded[0]["bonus_due_date"] is None
    assert kpis.due_bonuses(conn, BOARD_DAY, BOARD_DAY + timedelta(days=13)) == {}
    conn.close()


def _payroll_bonus_world(tmp_path, name: str, *, verdict: str, bonus: float):
    conn = init_db(tmp_path / name)
    seed_fixture_world(conn, FIXTURE_START)
    due = date(2026, 3, 5)  # inside the Feb 28 – Mar 13 payroll period
    conn.execute(
        "INSERT OR REPLACE INTO comms.department_kpis (kpi_id, sim_date, "
        "fiscal_quarter, department_id, metric_key, target, actual, verdict, "
        "graded_date, bonus_amount, bonus_due_date) "
        "VALUES ('KPI-2025-Q4-DEPT-SUPPLYCHAIN', ?, '2025-Q4', 'DEPT-SUPPLYCHAIN', "
        "'inventory_days_on_hand', 60.0, 52.0, ?, ?, ?, ?)",
        [due, verdict, due, bonus, due if bonus else None],
    )
    return conn


def test_a_hit_pays_real_cash_through_the_payroll_run(tmp_path):
    """The award is only real if it lands in payroll, the P&L, and cash."""
    bonus = 32_000.0
    conn = _payroll_bonus_world(
        tmp_path, "kpi-payroll-hit.duckdb", verdict="hit", bonus=bonus
    )
    control = _payroll_bonus_world(
        tmp_path, "kpi-payroll-miss.duckdb", verdict="miss", bonus=0.0
    )
    try:
        payroll_day = date(2026, 3, 13)
        days = (payroll_day - FIXTURE_START).days + 1
        run_tick(conn, days, echo_sanity=False)
        run_tick(control, days, echo_sanity=False)

        awarded = conn.execute(
            "SELECT bonus, gross_wages, benefits, taxes, total_cost "
            "FROM hr.payroll_runs WHERE sim_date = ? "
            "AND department_id = 'DEPT-SUPPLYCHAIN'",
            [payroll_day],
        ).fetchone()
        assert awarded is not None
        awarded = [float(value) for value in awarded]
        assert awarded[0] == pytest.approx(bonus)
        assert awarded[1] > 0.0  # recurring wages are still there
        assert awarded[4] == pytest.approx(sum(awarded[:4]))

        # Nothing was paid on any other payroll date, and the control run that
        # missed its target paid nothing at all.
        other = conn.execute(
            "SELECT coalesce(sum(bonus), 0) FROM hr.payroll_runs WHERE sim_date <> ?",
            [payroll_day],
        ).fetchone()[0]
        assert float(other or 0.0) == 0.0
        assert float(
            control.execute(
                "SELECT coalesce(sum(bonus), 0) FROM hr.payroll_runs"
            ).fetchone()[0]
            or 0.0
        ) == 0.0

        def total(connection, column: str, table: str) -> float:
            return float(
                connection.execute(
                    f"SELECT coalesce(sum({column}), 0) FROM {table} "
                    "WHERE sim_date = ?",
                    [payroll_day],
                ).fetchone()[0]
                or 0.0
            )

        assert total(conn, "payroll", "finance.pnl_daily") - total(
            control, "payroll", "finance.pnl_daily"
        ) == pytest.approx(bonus, rel=1e-6)
        # cash_daily records an outflow as a negative movement.
        assert total(conn, "cash_out_payroll", "finance.cash_daily") - total(
            control, "cash_out_payroll", "finance.cash_daily"
        ) == pytest.approx(-bonus, rel=1e-6)
        assert total(conn, "closing_cash", "finance.cash_daily") - total(
            control, "closing_cash", "finance.cash_daily"
        ) == pytest.approx(-bonus, rel=1e-6)
    finally:
        conn.close()
        control.close()


def test_an_hourly_department_still_receives_its_bonus_without_double_wages(tmp_path):
    """Warehouse wages are costed daily; only the bonus rides payroll."""
    conn = init_db(tmp_path / "kpi-payroll-warehouse.duckdb")
    seed_fixture_world(conn, FIXTURE_START)
    due = date(2026, 3, 5)
    conn.execute(
        "INSERT OR REPLACE INTO comms.department_kpis (kpi_id, sim_date, "
        "fiscal_quarter, department_id, metric_key, target, actual, verdict, "
        "graded_date, bonus_amount, bonus_due_date) "
        "VALUES ('KPI-2025-Q4-DEPT-WAREHOUSE', ?, '2025-Q4', 'DEPT-WAREHOUSE', "
        "'units_shipped_per_head', 150.0, 171.0, 'hit', ?, 112000.0, ?)",
        [due, due, due],
    )
    try:
        payroll_day = date(2026, 3, 13)
        run_tick(conn, (payroll_day - FIXTURE_START).days + 1, echo_sanity=False)
        row = conn.execute(
            "SELECT gross_wages, benefits, taxes, bonus, total_cost "
            "FROM hr.payroll_runs WHERE sim_date = ? "
            "AND department_id = 'DEPT-WAREHOUSE'",
            [payroll_day],
        ).fetchone()
        assert row is not None
        assert [float(value) for value in row[:3]] == [0.0, 0.0, 0.0]
        assert float(row[3]) == pytest.approx(112_000.0)
        assert float(row[4]) == pytest.approx(112_000.0)
    finally:
        conn.close()


# ---------------------------------------------------------------- the memory loop


def test_the_board_reaction_is_persisted_with_the_minute(tmp_path):
    conn = fabricated_world(tmp_path, "kpi-feedback.duckdb")
    runner, backend = board_runner(board_memo_payload([]))

    endstates.write_board_memo(
        conn, settings(), BOARD_DAY, runner,
        verdict=endstates.Verdict(reason="continuing"),
        quarterly=True,
    )

    body, feedback, ceo_llm_call_id = conn.execute(
        "SELECT body, board_feedback, ceo_llm_call_id FROM comms.board_minutes"
    ).fetchone()
    assert CANNED_BOARD_MEMO["body"] in body
    assert feedback == CANNED_BOARD_FEEDBACK["pressure"]
    assert ceo_llm_call_id
    assert conn.execute(
        "SELECT agent_role, purpose, error FROM ground_truth.llm_calls "
        "WHERE llm_call_id = ?",
        [ceo_llm_call_id],
    ).fetchone() == ("ceo", "board_memo", None)
    # One DM call for the quarter, and it saw the memo it is reacting to.
    reactions = [content for name, content in backend.prompts if name == "BoardFeedback"]
    assert len(reactions) == 1
    assert CANNED_BOARD_MEMO["body"] in reactions[0]
    assert "trailing 90 days vs previous 90 days" in reactions[0]
    assert "| Change | Direction |" in reactions[0]
    assert "Trailing 28d:" not in reactions[0]
    conn.close()


def test_the_board_prompt_carries_last_quarters_verdicts(tmp_path):
    conn = fabricated_world(tmp_path, "kpi-prompt.duckdb")
    seed_target(
        conn,
        department_id="DEPT-SUPPLYCHAIN",
        metric_key="inventory_days_on_hand",
        target=40.0,
    )
    seed_dio(conn, start=date(2026, 1, 1), end=BOARD_DAY, dio=52.0)
    runner, backend = board_runner(board_memo_payload([]))

    endstates.write_board_memo(
        conn, settings(), BOARD_DAY, runner,
        verdict=endstates.Verdict(reason="continuing"),
        quarterly=True,
    )

    memo_prompt = [c for name, c in backend.prompts if name == "BoardMemo"][0]
    assert "Last quarter's department targets, graded" in memo_prompt
    assert "MISS" in memo_prompt
    assert "DEPT-SUPPLYCHAIN" in memo_prompt
    assert "`inventory_days_on_hand`" in memo_prompt  # the menu for next quarter
    conn.close()


def test_quarterly_board_scorecard_compares_flows_and_stock_snapshots(tmp_path):
    conn = fabricated_world(tmp_path, "quarterly-scorecard.duckdb")
    prior_day = BOARD_DAY - timedelta(days=91)
    current_day = BOARD_DAY - timedelta(days=1)

    def seed_pnl(day, *, revenue, margin, ebitda, net_income):
        gross_profit = revenue * margin
        conn.execute(
            "INSERT OR REPLACE INTO finance.pnl_daily (sim_date, net_revenue, "
            "gross_profit, marketing_spend, payroll, warehouse_cost, freight_cost, "
            "chargebacks, ebitda, net_income) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                day, revenue, gross_profit, revenue * 0.10, revenue * 0.20,
                revenue * 0.05, revenue * 0.04, revenue * 0.01, ebitda, net_income,
            ],
        )

    seed_pnl(prior_day, revenue=1_000.0, margin=0.40, ebitda=100.0, net_income=-50.0)
    seed_pnl(current_day, revenue=1_200.0, margin=0.50, ebitda=120.0, net_income=10.0)
    boundary_day = BOARD_DAY - timedelta(days=90)
    conn.execute(
        "INSERT OR REPLACE INTO finance.cash_daily (sim_date, closing_cash, "
        "credit_line_limit, credit_line_drawn, available_liquidity, cash_in_dtc, "
        "cash_out_ap, net_change) VALUES (?, 9999, 9999, 9999, 9999, 0, 0, 0)",
        [boundary_day],
    )
    conn.execute(
        "INSERT OR REPLACE INTO finance.cash_daily (sim_date, closing_cash, "
        "credit_line_limit, credit_line_drawn, available_liquidity, cash_in_dtc, "
        "cash_out_ap, net_change) VALUES (?, 1000, 2000, 400, 2600, 500, -300, 200)",
        [prior_day],
    )
    conn.execute(
        "INSERT OR REPLACE INTO finance.cash_daily (sim_date, closing_cash, "
        "credit_line_limit, credit_line_drawn, available_liquidity, cash_in_dtc, "
        "cash_out_ap, net_change) VALUES (?, 1200, 2000, 200, 3000, 650, -350, 300)",
        [current_day],
    )
    conn.executemany(
        "INSERT INTO ops.inventory_snapshots (sim_date, sku, inventory_value, "
        "is_dead_stock) VALUES (?, ?, ?, ?)",
        [
            (prior_day, "SKU-TEST", 900.0, True),
            (boundary_day, "SKU-TEST", 9_999.0, True),
            (current_day, "SKU-TEST", 600.0, False),
        ],
    )
    conn.executemany(
        "INSERT OR REPLACE INTO finance.kpi_daily "
        "(sim_date, dio, headcount_total) VALUES (?, ?, ?)",
        [(prior_day, 60.0, 4), (boundary_day, 999.0, 999), (current_day, 50.0, 3)],
    )
    conn.executemany(
        "INSERT INTO finance.gl_entries (entry_id, sim_date, account_code, debit, credit) "
        "VALUES (?, ?, '2500', ?, ?)",
        [
            ("GL-DEBT-OPEN", prior_day, 0.0, 800.0),
            ("GL-DEBT-BOUNDARY-CREDIT", boundary_day, 0.0, 500.0),
            ("GL-DEBT-BOUNDARY-DEBIT", boundary_day, 500.0, 0.0),
            ("GL-DEBT-PAYDOWN", current_day, 200.0, 0.0),
        ],
    )

    scorecard = financial_review.render_quarterly_board_briefing(conn, BOARD_DAY)

    assert "Trailing days 1–90" in scorecard
    assert "Previous days 91–180" in scorecard
    assert "| Change | Direction |" in scorecard
    assert "| Net revenue | $1,200 | $1,000 | +20.0% | Improving |" in scorecard
    assert "| Gross margin | 50.0% | 40.0% | +10.0pp | Improving |" in scorecard
    # Signed values use abs(prior) as the denominator, preserving the transition.
    assert "| Net income | $10 | $-50 | +120.0% | Improving |" in scorecard
    assert "| Operating cash flow | $300 | $200 | +50.0% | Improving |" in scorecard
    assert "Balance-sheet snapshots" in scorecard
    assert "| Cash | $1,200" in scorecard and "+20.0% | Improving |" in scorecard
    assert "| Revolver drawn | $200" in scorecard and "-50.0% | Improving |" in scorecard
    assert "| Debt | $600" in scorecard and "-25.0% | Improving |" in scorecard
    assert "| Inventory | $600" in scorecard and "-33.3% | Improving |" in scorecard
    assert "| Headcount | 3" in scorecard and "-25.0% | Improving |" in scorecard
    assert f"$1,000 ({prior_day})" in scorecard
    assert f"4 ({prior_day})" in scorecard
    assert f"| Inventory | $600 ({current_day}) | $900 ({prior_day})" in scorecard
    conn.close()


def test_weekly_dm_briefing_keeps_its_28_day_pacing(tmp_path):
    conn = fabricated_world(tmp_path, "weekly-pacing.duckdb")
    briefing = dm_agent.render_dm_briefing(conn, BOARD_DAY, settings())
    assert "Trailing 28d:" in briefing
    assert "trailing 90 days vs previous 90 days" not in briefing
    conn.close()


def test_minutes_and_verdicts_reach_the_ceo_briefing(tmp_path):
    conn = init_db(tmp_path / "kpi-ceo-briefing.duckdb")
    seed_fixture_world(conn, FIXTURE_START)
    run_tick(conn, 10, echo_sanity=False)
    today = FIXTURE_START + timedelta(days=10)
    before = dashboards.render_briefing("ceo", conn, today, settings=settings())
    assert "Board accountability" not in before

    conn.execute(
        "INSERT INTO comms.board_minutes (minutes_id, sim_date, fiscal_quarter, body, "
        "attendees, board_feedback) VALUES ('BM-TEST', ?, '2026-Q1', "
        "'# Quarterly review\n\nMargin did not hold.', ?, "
        "'The board is out of patience with Supply Chain.')",
        [FIXTURE_START, json.dumps(["CEO", "Chair"])],
    )
    conn.execute(
        "INSERT INTO comms.department_kpis (kpi_id, sim_date, fiscal_quarter, "
        "department_id, metric_key, target, actual, verdict, graded_date, "
        "bonus_amount, bonus_due_date) VALUES "
        "('KPI-2025-Q4-DEPT-SUPPLYCHAIN', ?, '2025-Q4', 'DEPT-SUPPLYCHAIN', "
        "'inventory_days_on_hand', 40.0, 71.0, 'miss', ?, 0, NULL)",
        [FIXTURE_START, FIXTURE_START],
    )
    conn.execute(
        "INSERT INTO comms.department_kpis (kpi_id, sim_date, fiscal_quarter, "
        "department_id, metric_key, target, actual, verdict, graded_date, "
        "bonus_amount, bonus_due_date) VALUES "
        "('KPI-2026-Q1-DEPT-SUPPLYCHAIN', ?, '2026-Q1', 'DEPT-SUPPLYCHAIN', "
        "'inventory_days_on_hand', 60.0, NULL, 'pending', NULL, NULL, NULL)",
        [FIXTURE_START],
    )

    after = dashboards.render_briefing("ceo", conn, today, settings=settings())
    assert "Board accountability" in after
    assert "Margin did not hold" in after
    assert "out of patience" in after
    assert "MISS" in after
    assert "Targets you set for 2026-Q1" in after
    assert len(after) < 10_000, len(after)
    conn.close()


def test_a_department_sees_its_own_target_and_last_verdict_only(tmp_path):
    conn = init_db(tmp_path / "kpi-dept-briefing.duckdb")
    seed_fixture_world(conn, FIXTURE_START)
    run_tick(conn, 10, echo_sanity=False)
    today = FIXTURE_START + timedelta(days=10)

    conn.execute(
        "INSERT INTO comms.department_kpis (kpi_id, sim_date, fiscal_quarter, "
        "department_id, metric_key, target, actual, verdict, graded_date, "
        "bonus_amount, bonus_due_date) VALUES "
        "('KPI-2026-Q1-DEPT-SUPPLYCHAIN', ?, '2026-Q1', 'DEPT-SUPPLYCHAIN', "
        "'inventory_days_on_hand', 60.0, NULL, 'pending', NULL, NULL, NULL)",
        [FIXTURE_START],
    )
    conn.execute(
        "INSERT INTO comms.department_kpis (kpi_id, sim_date, fiscal_quarter, "
        "department_id, metric_key, target, actual, verdict, graded_date, "
        "bonus_amount, bonus_due_date) VALUES "
        "('KPI-2025-Q4-DEPT-SUPPLYCHAIN', ?, '2025-Q4', 'DEPT-SUPPLYCHAIN', "
        "'inventory_days_on_hand', 55.0, 49.0, 'hit', ?, 32000, ?)",
        [FIXTURE_START, FIXTURE_START, FIXTURE_START],
    )
    conn.execute(
        "INSERT INTO comms.department_kpis (kpi_id, sim_date, fiscal_quarter, "
        "department_id, metric_key, target, actual, verdict, graded_date, "
        "bonus_amount, bonus_due_date) VALUES "
        "('KPI-2026-Q1-DEPT-MARKETING', ?, '2026-Q1', 'DEPT-MARKETING', "
        "'marketing_roas', 3.5, NULL, 'pending', NULL, NULL, NULL)",
        [FIXTURE_START],
    )

    supply = dashboards.render_briefing(
        "supply_chain", conn, today, settings=settings()
    )
    assert "Your 2026-Q1 board target" in supply
    # Banded, so the briefing states the range rather than a ceiling: holding
    # 60 days is the target and starving the shelf misses it just as surely.
    assert (
        "inventory days on hand 60.0 days, and a hit is anywhere from "
        "45.0 days to 75.0 days" in supply
    )
    assert "Quarter to date:" in supply
    assert "Last quarter (2025-Q4)" in supply and "HIT" in supply
    # Nothing about anybody else's number.
    assert "DEPT-MARKETING" not in supply
    assert "marketing" not in supply.lower().split("board accountability")[1]

    marketing = dashboards.render_briefing("marketing", conn, today)
    assert "blended ROAS at least 3.50x" in marketing
    assert "DEPT-SUPPLYCHAIN" not in marketing
    assert "Last quarter" not in marketing.split("Board accountability")[1]
    conn.close()


def test_the_accountability_block_costs_a_department_two_lines(tmp_path):
    """Briefing ceilings are hard; the loop has to earn its space."""
    conn = init_db(tmp_path / "kpi-budget.duckdb")
    seed_fixture_world(conn, FIXTURE_START)
    run_tick(conn, 10, echo_sanity=False)
    today = FIXTURE_START + timedelta(days=10)
    before = {
        role: len(dashboards.render_briefing(role, conn, today, settings=settings()))
        for role in dashboards.ROLES
    }

    for department_id, metric_key, target in (
        ("DEPT-SALES", "wholesale_revenue_per_account", 900_000.0),
        ("DEPT-PRODUCT", "launches_per_quarter", 2.0),
        ("DEPT-MARKETING", "marketing_roas", 3.5),
        ("DEPT-SUPPLYCHAIN", "inventory_days_on_hand", 60.0),
        ("DEPT-WAREHOUSE", "units_shipped_per_head", 150.0),
        ("DEPT-FINANCE", "operating_runway_weeks", 26.0),
        ("DEPT-CX", "csat", 4.3),
    ):
        conn.execute(
            "INSERT INTO comms.department_kpis (kpi_id, sim_date, fiscal_quarter, "
            "department_id, metric_key, target, actual, verdict, graded_date, "
            "bonus_amount, bonus_due_date) VALUES "
            "(?, ?, '2026-Q1', ?, ?, ?, NULL, 'pending', NULL, NULL, NULL)",
            [f"KPI-2026-Q1-{department_id}", FIXTURE_START, department_id,
             metric_key, target],
        )
        conn.execute(
            "INSERT INTO comms.department_kpis (kpi_id, sim_date, fiscal_quarter, "
            "department_id, metric_key, target, actual, verdict, graded_date, "
            "bonus_amount, bonus_due_date) VALUES "
            "(?, ?, '2025-Q4', ?, ?, ?, ?, 'hit', ?, 0, NULL)",
            [f"KPI-2025-Q4-{department_id}", FIXTURE_START, department_id,
             metric_key, target, target, FIXTURE_START],
        )

    for role in dashboards.ROLES:
        text = dashboards.render_briefing(role, conn, today, settings=settings())
        delta = len(text) - before[role]
        assert len(text) < 10_000, (role, len(text))
        limit = 1_400 if role == "ceo" else 400
        assert delta < limit, (role, delta)
    conn.close()


def test_a_full_quarter_boundary_closes_the_loop(tmp_path):
    """One cadence, end to end: grade, propose, react, and remember."""
    conn = init_db(tmp_path / "kpi-boundary.duckdb")
    seed_fixture_world(conn, FIXTURE_START)
    seed_target(
        conn,
        department_id="DEPT-WAREHOUSE",
        metric_key="units_shipped_per_head",
        target=1.0,
        quarter_start=date(2026, 1, 1),
    )
    run_tick(conn, 20, echo_sanity=False)
    board_day = date(2026, 4, 1)
    runner, _backend = board_runner(
        board_memo_payload(
            [
                {
                    "department_id": "DEPT-WAREHOUSE",
                    "metric_key": "units_shipped_per_head",
                    "target": 160.0,
                }
            ]
        )
    )

    endstates.run_quarterly_check(conn, Settings(), board_day, runner)

    graded = conn.execute(
        "SELECT verdict, actual, bonus_amount, bonus_due_date "
        "FROM comms.department_kpis WHERE fiscal_quarter = '2026-Q1'"
    ).fetchone()
    assert graded[0] == "hit"
    assert float(graded[1]) > 1.0
    assert float(graded[2]) > 0.0
    assert graded[3] == board_day
    live = conn.execute(
        "SELECT metric_key, target, verdict FROM comms.department_kpis "
        "WHERE fiscal_quarter = '2026-Q2'"
    ).fetchone()
    assert live == ("units_shipped_per_head", 160.0, "pending")
    assert conn.execute(
        "SELECT board_feedback FROM comms.board_minutes WHERE sim_date = ?",
        [board_day],
    ).fetchone()[0] == CANNED_BOARD_FEEDBACK["pressure"]
    conn.close()
