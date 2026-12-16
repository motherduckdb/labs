"""The three loops a company needs to grow: renewals, development, prospects.

Each of these stalled silently in a long run — wholesale revenue fell to zero
because renewals could not be labelled coherently, development slots ratcheted
shut once the portfolio outgrew the team, and the new-account pipeline only ever
filled from a discretionary DM boon.
"""

from __future__ import annotations

import json
from datetime import date, timedelta

import pytest
from fixtures import seed_fixture_world
from test_agents import START_DATE, build_world
from test_marketing_product_capacity import _context, _product_with_sibling

from agentic_company.agents import (
    account_acquisition,
    hiring_signals,
    negotiation,
)
from agentic_company.agents.dm_schemas import NewAccountOutcome
from agentic_company.agents.negotiation import (
    LineReviewCompanyResponse,
    LineReviewDMCounter,
    LineReviewRuling,
    LineReviewTerms,
)
from agentic_company.db.migrate import init_db
from agentic_company.engine import (
    backoffice_capacity,
    product_capacity,
    warehouse,
    wholesale,
    wholesale_yield,
)
from agentic_company.erp import account_prospects, line_review, product_development

pytestmark = pytest.mark.action_surface_acceptance


# ============================================================ renewal baseline


ACCOUNT = "ACC-001"


def _expired_contract(conn, sim_date: date) -> tuple[list[str], int]:
    """Age ACC-001 into the state a renewal review actually finds it in.

    A prior review dates the placements to the contract end but leaves them
    'active'; nothing sweeps them when the term lapses. So on renewal day the
    incumbent shelf is entirely in the past.
    """
    yesterday = sim_date - timedelta(days=1)
    conn.execute(
        "UPDATE wholesale.placements SET end_date = ? WHERE account_id = ?",
        [yesterday, ACCOUNT],
    )
    conn.execute(
        "UPDATE wholesale.retail_accounts "
        "SET contract_start_date = ?, contract_end_date = ? "
        "WHERE account_id = ?",
        [yesterday - timedelta(days=365), yesterday, ACCOUNT],
    )
    rows = conn.execute(
        "SELECT sku, doors FROM wholesale.placements "
        "WHERE account_id = ? ORDER BY sku",
        [ACCOUNT],
    ).fetchall()
    return [str(sku) for sku, _doors in rows], sum(int(d) for _s, d in rows)


def _terms(skus: list[str], doors: int) -> LineReviewTerms:
    """Spread `doors` over `skus`, remainder on the first, no price concession."""
    per_sku = doors // len(skus)
    awards = [{"sku": sku, "doors": per_sku} for sku in skus]
    awards[0]["doors"] += doors - per_sku * len(skus)
    return LineReviewTerms(
        skus=skus,
        doors_awarded=doors,
        sku_door_awards=awards,
        price_concession_pct=0.0,
        fill_rate_requirement=0.95,
        chargeback_rate=0.02,
        term_months=12,
    )


def _rule(conn, sim_date: date, terms: LineReviewTerms):
    """Resolve a review the way `run_line_reviews` does when the company agrees."""
    return negotiation._resolve_line_review_ruling(
        conn,
        sim_date,
        ACCOUNT,
        LineReviewDMCounter(terms=terms, private_reasoning="fixture"),
        LineReviewCompanyResponse(accept=True),
        LineReviewRuling(accept_company_counter=False),
    )


def test_expired_contract_does_not_zero_the_renewal_baseline(tmp_path) -> None:
    conn = build_world(tmp_path, "renewal-baseline.duckdb")
    sim_date = START_DATE + timedelta(days=1)
    _skus, prior_doors = _expired_contract(conn, sim_date)
    assert prior_doors == 5500

    date_scoped = conn.execute(
        "SELECT coalesce(sum(doors), 0) FROM wholesale.placements "
        "WHERE account_id = ? AND coalesce(status, 'active') = 'active' "
        "AND (end_date IS NULL OR end_date >= ?)",
        [ACCOUNT, sim_date],
    ).fetchone()[0]
    assert date_scoped == 0, "the expired shelf must look empty by date"

    # The baseline both sides measure against is the placement set the review
    # replaces, which a date predicate would have thrown away.
    assert line_review.prior_placement_doors(conn, ACCOUNT) == prior_doors
    conn.close()


@pytest.mark.parametrize(
    ("delta", "expected"),
    [(0, "kept"), (-500, "reduced"), (600, "won")],
)
def test_every_renewal_outcome_is_reachable_and_the_erp_accepts_it(
    tmp_path, delta: int, expected: str
) -> None:
    conn = build_world(tmp_path, f"renewal-{expected}.duckdb")
    sim_date = START_DATE + timedelta(days=1)
    skus, prior_doors = _expired_contract(conn, sim_date)

    outcome = _rule(conn, sim_date, _terms(skus, prior_doors + delta))
    assert outcome.outcome == expected

    command = line_review.ApplyLineReview(
        sim_date=sim_date,
        account_id=ACCOUNT,
        outcome=outcome,
        causation_id=f"NEG-{sim_date:%Y%m%d}-line_review-{ACCOUNT}",
    )
    result = line_review.apply_line_review(conn, command)
    assert result.applied, result.reason_code
    assert result.reason_code == line_review.LineReviewReasonCode.APPLIED
    assert conn.execute(
        "SELECT coalesce(sum(doors), 0) FROM wholesale.placements "
        "WHERE account_id = ? AND line_review_id = ?",
        [ACCOUNT, command.review_id],
    ).fetchone()[0] == prior_doors + delta
    conn.close()


def test_renewal_keeps_the_contract_alive_instead_of_expiring_it(
    tmp_path,
) -> None:
    """The revenue-to-zero symptom: a rejected renewal leaves nothing on shelf."""
    conn = build_world(tmp_path, "renewal-revenue.duckdb")
    sim_date = START_DATE + timedelta(days=1)
    skus, prior_doors = _expired_contract(conn, sim_date)

    outcome = _rule(conn, sim_date, _terms(skus, prior_doors))
    line_review.apply_line_review(
        conn,
        line_review.ApplyLineReview(
            sim_date=sim_date,
            account_id=ACCOUNT,
            outcome=outcome,
            causation_id=f"NEG-{sim_date:%Y%m%d}-line_review-{ACCOUNT}",
        ),
    )

    # The demand engine only ships against placements whose term covers today.
    live_doors = conn.execute(
        "SELECT coalesce(sum(doors), 0) FROM wholesale.placements "
        "WHERE account_id = ? AND coalesce(status, 'active') = 'active' "
        "AND (start_date IS NULL OR start_date <= ?) "
        "AND (end_date IS NULL OR end_date >= ?)",
        [ACCOUNT, sim_date, sim_date],
    ).fetchone()[0]
    assert live_doors == prior_doors
    contract_end = conn.execute(
        "SELECT contract_end_date FROM wholesale.retail_accounts "
        "WHERE account_id = ?",
        [ACCOUNT],
    ).fetchone()[0]
    assert contract_end > sim_date
    conn.close()


def _incumbent_doors(conn) -> dict[str, int]:
    return _by_sku(
        conn,
        "SELECT sku, sum(doors) FROM wholesale.placements "
        "WHERE account_id = ? AND coalesce(status, 'active') = 'active' "
        "GROUP BY sku",
        [ACCOUNT],
    )


def _award_terms(awards: dict[str, int]) -> LineReviewTerms:
    """Terms that award each SKU exactly the doors named, nothing else moving."""
    return LineReviewTerms(
        skus=sorted(awards),
        doors_awarded=sum(awards.values()),
        sku_door_awards=[
            {"sku": sku, "doors": awards[sku]} for sku in sorted(awards)
        ],
        price_concession_pct=0.0,
        fill_rate_requirement=0.95,
        chargeback_rate=0.02,
        term_months=12,
    )


def _apply(conn, sim_date: date, terms: LineReviewTerms) -> str:
    outcome = _rule(conn, sim_date, terms)
    command = line_review.ApplyLineReview(
        sim_date=sim_date,
        account_id=ACCOUNT,
        outcome=outcome,
        causation_id=f"NEG-{sim_date:%Y%m%d}-line_review-{ACCOUNT}",
    )
    result = line_review.apply_line_review(conn, command)
    assert result.applied, result.reason_code
    return command.review_id


def _calibrate_targets(conn, per_door: float) -> dict[str, int]:
    """Give the incumbent shelf a proven weekly rate below the door formula.

    The fixture seeds every target at 0, which is the engine's "never measured"
    sentinel; a shelf that has been trading for a year has a real number here.
    """
    conn.execute(
        "UPDATE wholesale.placements "
        "SET weekly_sellthrough_target = greatest(1, round(doors * ?)) "
        "WHERE account_id = ?",
        [per_door, ACCOUNT],
    )
    return _by_sku(
        conn,
        "SELECT sku, weekly_sellthrough_target FROM wholesale.placements "
        "WHERE account_id = ?",
        [ACCOUNT],
    )


def _by_sku(conn, sql: str, params: list) -> dict[str, int]:
    return {
        str(sku): int(value or 0)
        for sku, value in conn.execute(sql, params).fetchall()
    }


def _awarded_targets(conn, review_id: str) -> dict[str, int]:
    return _by_sku(
        conn,
        "SELECT sku, weekly_sellthrough_target FROM wholesale.placements "
        "WHERE line_review_id = ?",
        [review_id],
    )


def test_a_kept_renewal_preserves_each_calibrated_sellthrough_target(
    tmp_path,
) -> None:
    """A renewal at the same doors must not re-rate the shelf.

    The engine treats target 0 as "prime from doors x 1.35". Writing that
    sentinel onto a renewed placement hands an account trading at 0.30/door a
    4.5x demand step the Monday after its review.
    """
    conn = build_world(tmp_path, "renewal-target-kept.duckdb")
    review_day = START_DATE + timedelta(days=1)
    _expired_contract(conn, review_day)
    before = _calibrate_targets(conn, 0.30)
    assert before and all(target > 0 for target in before.values())

    review_id = _apply(conn, review_day, _award_terms(_incumbent_doors(conn)))
    assert _awarded_targets(conn, review_id) == before
    conn.close()


def test_a_reduced_renewal_scales_targets_by_the_door_ratio(tmp_path) -> None:
    conn = build_world(tmp_path, "renewal-target-reduced.duckdb")
    review_day = START_DATE + timedelta(days=1)
    _skus, prior_total = _expired_contract(conn, review_day)
    before = _calibrate_targets(conn, 0.30)

    old_doors = _incumbent_doors(conn)
    halved = {sku: doors // 2 for sku, doors in old_doors.items()}
    terms = _award_terms(halved)
    assert terms.doors_awarded < prior_total

    review_id = _apply(conn, review_day, terms)
    after = _awarded_targets(conn, review_id)
    for sku, doors in halved.items():
        expected = max(1, round(before[sku] * doors / old_doors[sku]))
        assert after[sku] == expected, sku
        assert after[sku] > 0
    conn.close()


def test_a_renewal_without_a_prior_target_inherits_the_trailing_shelf_rate(
    tmp_path,
) -> None:
    """No negotiated rate, but a year of shelf history is still a rate."""
    conn = build_world(tmp_path, "renewal-target-trailing.duckdb")
    review_day = START_DATE + timedelta(days=1)
    _expired_contract(conn, review_day)
    doors = _by_sku(
        conn,
        "SELECT sku, doors FROM wholesale.placements WHERE account_id = ?",
        [ACCOUNT],
    )
    conn.execute(
        "UPDATE wholesale.retail_sellthrough_weekly "
        "SET units_sold = round(doors_reporting * 0.40) WHERE account_id = ?",
        [ACCOUNT],
    )

    review_id = _apply(conn, review_day, _award_terms(_incumbent_doors(conn)))

    after = _awarded_targets(conn, review_id)
    # Doors are unchanged, so the inherited rate is the trailing rate exactly —
    # and 0.40/door is nothing like the 1.35 the sentinel would have primed.
    assert after == {sku: round(count * 0.40) for sku, count in doors.items()}
    conn.close()


def test_a_newly_awarded_sku_still_primes_from_its_doors(tmp_path) -> None:
    """The sentinel is right when there is genuinely no rate to carry."""
    conn = build_world(tmp_path, "renewal-target-greenfield.duckdb")
    review_day = START_DATE + timedelta(days=1)
    _skus, prior_total = _expired_contract(conn, review_day)
    conn.execute(
        "DELETE FROM wholesale.retail_sellthrough_weekly WHERE account_id = ?",
        [ACCOUNT],
    )

    awards = _incumbent_doors(conn)
    assert "SKU-0103" not in awards
    awards["SKU-0103"] = 300
    terms = _award_terms(awards)
    assert terms.doors_awarded > prior_total

    review_id = _apply(conn, review_day, terms)
    after = _awarded_targets(conn, review_id)
    assert after["SKU-0103"] == 0
    assert set(after.values()) == {0}
    conn.close()


def _booked_after_renewal(
    tmp_path, name: str, *, zero_targets: bool
) -> tuple[int, int]:
    """Renew at unchanged doors, run the first order Monday, count the units.

    `zero_targets` reproduces the sentinel the ERP used to write onto every
    renewed placement, so the two worlds differ only in that one column. Both
    draw from the same seed on the same date in the same placement order, so
    their booked quantities are comparable.
    """
    conn = build_world(tmp_path, name)
    review_day = START_DATE + timedelta(days=1)
    order_day = START_DATE + timedelta(days=7)
    _skus, prior_doors = _expired_contract(conn, review_day)
    _calibrate_targets(conn, 0.30)
    review_id = _apply(conn, review_day, _award_terms(_incumbent_doors(conn)))
    if zero_targets:
        conn.execute(
            "UPDATE wholesale.placements SET weekly_sellthrough_target = 0 "
            "WHERE line_review_id = ?",
            [review_id],
        )
    # An empty shelf makes the whole order the pipeline-fill quantity, which is
    # the number that blew out.
    conn.execute(
        "UPDATE wholesale.retail_sellthrough_weekly SET units_on_hand = 0"
    )

    ctx = _context(conn, order_day)
    warehouse.plan_day(ctx)
    wholesale.run_day(ctx)
    # Scoped by SQL, not ctx.metrics: ACC-002 books on the same cycle.
    booked = conn.execute(
        "SELECT coalesce(sum(qty_ordered), 0) FROM wholesale.wholesale_orders "
        "WHERE account_id = ? AND sim_date = ?",
        [ACCOUNT, order_day],
    ).fetchone()[0]
    conn.close()
    return int(booked), prior_doors


def test_the_first_week_after_a_kept_renewal_does_not_re_rate_the_shelf(
    tmp_path,
) -> None:
    """The blowout, end to end: same world twice, only the target differs."""
    inherited, prior_doors = _booked_after_renewal(
        tmp_path, "renewal-replay-inherited.duckdb", zero_targets=False
    )
    sentinel, _doors = _booked_after_renewal(
        tmp_path, "renewal-replay-sentinel.duckdb", zero_targets=True
    )

    assert sentinel > 0
    assert sentinel > inherited * 3
    # The absolute check, not just the ratio: a shelf trading at 0.30/door must
    # not order as if it traded at the 1.35 the door formula assumes.
    assert inherited < prior_doors * 1.35


# ========================================================== development slots


def _queue_variant(conn, sim_date: date, product_id: str, name: str) -> None:
    result = product_development.queue_variant(
        conn,
        sim_date=sim_date,
        command_id=name,
        decision_id="DEC-PRODUCT-RATCHET",
        product_id=product_id,
        variant_name=name,
        target_price=None,
    )
    assert result.status == "queued"


def _product_load(conn, sim_date: date) -> backoffice_capacity.DepartmentLoad:
    load = backoffice_capacity.load_for(
        conn, sim_date, product_capacity.DEPARTMENT_ID
    )
    assert load is not None
    return load


def test_a_starved_development_queue_makes_the_product_load_binding(
    tmp_path,
) -> None:
    """The dead zone: maintenance fits, a development program does not.

    Two heads at six SKUs per head cover a ten-SKU portfolio with room to spare,
    so the published load used to read comfortable — while the scheduler had zero
    whole spare heads and the queue sat still. Nobody was told, which is why no
    requisition was ever opened.
    """
    conn = build_world(tmp_path, "slot-deadzone.duckdb")
    product_id = _product_with_sibling(conn)
    day = START_DATE
    _queue_variant(conn, day, product_id, "Starved")

    ctx = _context(conn, day, product_heads=2, variant_days=3,
                   minimum_lead_factor=1.0)
    product_capacity.run_day(ctx)

    load = _product_load(conn, day)
    assert load.workload_detail["active_skus"] == 10
    assert load.workload_detail["development_queued"] == 1
    assert load.workload_detail["development_slots"] == 0
    # Maintenance alone (10) sits under the 12 of capacity; the queued program
    # is what pushes the department over it.
    assert load.workload == 16.0 and load.capacity == 12.0
    assert load.binding

    assert ctx.metrics["product_development_slots"] == 0
    assert ctx.metrics["product_developments_started"] == 0
    assert conn.execute(
        "SELECT status FROM ops.product_development_queue "
        "WHERE development_id = 'DEV-Starved'"
    ).fetchone() == ("queued",)
    conn.close()


def test_hiring_a_product_head_opens_a_development_slot(tmp_path) -> None:
    """The formula responds to heads — that is what the nudge is asking for."""
    conn = build_world(tmp_path, "slot-hire.duckdb")
    product_id = _product_with_sibling(conn)
    day = START_DATE
    _queue_variant(conn, day, product_id, "Waiting")

    starved = _context(conn, day, product_heads=2, variant_days=3,
                       minimum_lead_factor=1.0)
    product_capacity.run_day(starved)
    assert starved.metrics["product_developments_started"] == 0

    hired = day + timedelta(days=1)
    ctx = _context(conn, hired, product_heads=3, variant_days=3,
                   minimum_lead_factor=1.0)
    product_capacity.run_day(ctx)

    assert ctx.metrics["product_development_slots"] == 1
    assert ctx.metrics["product_developments_started"] == 1
    assert conn.execute(
        "SELECT status, slots_at_start FROM ops.product_development_queue "
        "WHERE development_id = 'DEV-Waiting'"
    ).fetchone() == ("developing", 1)
    # And the load stops complaining once the work it was flagging has started.
    assert not _product_load(conn, hired).binding
    conn.close()


def test_an_idle_product_team_is_not_reported_as_short_of_heads(
    tmp_path,
) -> None:
    """No queue, no in-flight work: nothing for a hire to unblock."""
    conn = build_world(tmp_path, "slot-empty.duckdb")
    ctx = _context(conn, START_DATE, product_heads=2, variant_days=3,
                   minimum_lead_factor=1.0)
    product_capacity.run_day(ctx)

    load = _product_load(conn, START_DATE)
    assert load.workload == 10.0 and not load.binding
    assert ctx.metrics["product_development_slots"] == 0
    assert not product_capacity.slot_outlook(conn, START_DATE).starved
    conn.close()


def test_slot_outlook_reports_the_wait_the_scheduler_imposed(tmp_path) -> None:
    conn = build_world(tmp_path, "slot-outlook.duckdb")
    product_id = _product_with_sibling(conn)
    _queue_variant(conn, START_DATE, product_id, "Waiting")
    ctx = _context(conn, START_DATE, product_heads=2)
    product_capacity.run_day(ctx)

    later = START_DATE + timedelta(days=240)
    outlook = product_capacity.slot_outlook(conn, later)
    assert outlook.as_of_date == START_DATE
    assert (outlook.headcount, outlook.active_skus) == (2, 10)
    assert (outlook.slots, outlook.queued, outlook.developing) == (0, 1, 0)
    assert outlook.binding and outlook.starved
    assert outlook.oldest_queued_date == START_DATE
    assert outlook.oldest_queued_days == 240
    conn.close()


def test_slot_outlook_matches_the_scheduler_when_heads_are_spare(
    tmp_path,
) -> None:
    """Four heads at six SKUs per head carry a ten-SKU portfolio with room."""
    conn = build_world(tmp_path, "slot-outlook-spare.duckdb")
    ctx = _context(conn, START_DATE, product_heads=4)
    product_capacity.run_day(ctx)

    outlook = product_capacity.slot_outlook(conn, START_DATE)
    assert (outlook.headcount, outlook.slots) == (4, 2)
    assert not outlook.binding and not outlook.starved
    assert ctx.metrics["product_development_slots"] == outlook.slots
    conn.close()


# ========================================================== prospect ignition


def _prospect_world(tmp_path, name: str, *, spare_heads: int):
    conn = init_db(tmp_path / name)
    opening = seed_fixture_world(conn, date(2026, 4, 1))
    sim_date = opening + timedelta(days=1)
    headcount = 5
    conn.execute(
        "UPDATE hr.departments SET current_headcount = ? "
        "WHERE department_id = 'DEPT-SALES'",
        [headcount],
    )
    backoffice_capacity.publish_department_load(
        conn,
        sim_date=sim_date,
        department_id="DEPT-SALES",
        workload=float(headcount - spare_heads),
        capacity=float(headcount),
    )
    capacity = backoffice_capacity.sales_capacity_for(conn, sim_date)
    assert capacity.whole_spare_heads == spare_heads
    return conn, sim_date


def test_cadence_offers_a_prospect_when_nothing_else_has(tmp_path) -> None:
    conn, sim_date = _prospect_world(tmp_path, "cadence-on.duckdb",
                                     spare_heads=2)
    result = account_acquisition.run_prospect_cadence(conn, sim_date)

    assert result is not None and result.applied
    row = conn.execute(
        "SELECT prospect_id, name, account_type, doors_hint, status "
        "FROM wholesale.account_prospects"
    ).fetchall()
    assert len(row) == 1
    assert row[0][0] == f"PRO-CADENCE-{sim_date:%Y%m%d}"
    assert row[0][4] == "offered"
    assert conn.execute(
        "SELECT outcome, reason_code FROM workflow.events "
        "WHERE event_type = ?",
        [account_acquisition.CADENCE_EVENT],
    ).fetchone() == ("accepted", account_acquisition.CADENCE_OFFERED_REASON)
    conn.close()


def test_cadence_defers_to_an_open_prospect(tmp_path) -> None:
    conn, sim_date = _prospect_world(tmp_path, "cadence-open.duckdb",
                                     spare_heads=2)
    assert account_prospects.offer_prospect(
        conn,
        account_prospects.OfferProspect(
            prospect_id="PRO-DM-001",
            sim_date=sim_date,
            name="A DM opportunity",
            account_type="specialty",
            doors_hint=80,
            buyer_intent="Discretionary boon.",
        ),
    ).applied

    assert account_acquisition.run_prospect_cadence(conn, sim_date) is None
    assert conn.execute(
        "SELECT count(*) FROM wholesale.account_prospects"
    ).fetchone()[0] == 1
    assert conn.execute(
        "SELECT reason_code FROM workflow.events WHERE event_type = ?",
        [account_acquisition.CADENCE_EVENT],
    ).fetchone()[0] == account_acquisition.CADENCE_PIPELINE_REASON
    conn.close()


def test_cooldown_since_the_last_resolution_suppresses_the_cadence(
    tmp_path,
) -> None:
    conn, sim_date = _prospect_world(tmp_path, "cadence-cooldown.duckdb",
                                     spare_heads=2)
    cooldown = account_prospects.effective_cooldown_days(conn, sim_date)
    assert cooldown > 1
    conn.execute(
        "INSERT INTO wholesale.account_prospects "
        "(prospect_id, name, account_type, doors_hint, buyer_intent, "
        " offered_date, expiry_date, status) "
        "VALUES ('PRO-LAPSED', 'Lapsed Buyer', 'specialty', 60, 'Went cold.', "
        "        ?, ?, 'offered')",
        [sim_date - timedelta(days=70), sim_date - timedelta(days=1)],
    )

    assert account_acquisition.run_prospect_cadence(conn, sim_date) is None
    cadence = conn.execute(
        "SELECT reason_code, detail FROM workflow.events WHERE event_type = ?",
        [account_acquisition.CADENCE_EVENT],
    ).fetchone()
    assert cadence[0] == account_acquisition.CADENCE_LAPSED_REASON
    detail = json.loads(cadence[1])
    assert detail["blocking_prospect_id"] == "PRO-LAPSED"
    assert detail["cooldown_days"] == cooldown
    assert detail["eligible_date"] == str(
        sim_date - timedelta(days=1) + timedelta(days=cooldown)
    )
    assert detail["next_cadence_date"] != detail["eligible_date"]
    briefing = "\n".join(
        account_acquisition.render_dm_pipeline(
            conn, sim_date + timedelta(days=1)
        )
    )
    assert account_acquisition.CADENCE_LAPSED_REASON in briefing
    assert "blocker PRO-LAPSED" in briefing
    assert f"next cadence {detail['next_cadence_date']}" in briefing

    ready = sim_date + timedelta(days=cooldown - 1)
    backoffice_capacity.publish_department_load(
        conn, sim_date=ready, department_id="DEPT-SALES",
        workload=3.0, capacity=5.0,
    )
    result = account_acquisition.run_prospect_cadence(conn, ready)
    assert result is not None and result.applied
    conn.close()


def test_post_win_cooldown_still_suppresses_the_cadence(tmp_path) -> None:
    conn, sim_date = _prospect_world(
        tmp_path, "cadence-post-win.duckdb", spare_heads=2
    )
    won_date = sim_date - timedelta(days=1)
    conn.execute(
        "INSERT INTO wholesale.account_prospects "
        "(prospect_id, name, account_type, doors_hint, buyer_intent, "
        " offered_date, expiry_date, status, decided_date) "
        "VALUES ('PRO-WON', 'Won Buyer', 'specialty', 60, 'Signed.', "
        "        ?, ?, 'won', ?)",
        [won_date - timedelta(days=28), won_date, won_date],
    )

    assert account_acquisition.run_prospect_cadence(conn, sim_date) is None
    event = conn.execute(
        "SELECT reason_code, detail FROM workflow.events WHERE event_type = ?",
        [account_acquisition.CADENCE_EVENT],
    ).fetchone()
    assert event[0] == account_acquisition.CADENCE_POST_WIN_REASON
    detail = json.loads(event[1])
    assert detail["blocking_prospect_id"] == "PRO-WON"
    assert detail["eligible_date"] == str(
        won_date
        + timedelta(
            days=account_prospects.effective_cooldown_days(conn, sim_date)
        )
    )
    conn.close()


def test_no_whole_spare_sales_head_suppresses_the_cadence(tmp_path) -> None:
    conn, sim_date = _prospect_world(tmp_path, "cadence-capacity.duckdb",
                                     spare_heads=0)
    assert account_acquisition.run_prospect_cadence(conn, sim_date) is None
    assert conn.execute(
        "SELECT count(*) FROM wholesale.account_prospects"
    ).fetchone()[0] == 0
    conn.close()


def test_replaying_the_cadence_day_does_not_duplicate_the_prospect(
    tmp_path,
) -> None:
    conn, sim_date = _prospect_world(tmp_path, "cadence-replay.duckdb",
                                     spare_heads=2)
    first = account_acquisition.run_prospect_cadence(conn, sim_date)
    assert first is not None and first.applied

    replay = account_acquisition.run_prospect_cadence(conn, sim_date)
    assert replay is None, "the open prospect it just offered is the gate"

    # And the ERP-level replay path, which drops the day's un-pursued offers
    # before the phase runs again, lands on the identical row.
    account_acquisition.reset_opportunities(conn, sim_date)
    again = account_acquisition.run_prospect_cadence(conn, sim_date)
    assert again is not None and again.applied
    assert again.prospect_id == first.prospect_id
    assert conn.execute(
        "SELECT count(*) FROM wholesale.account_prospects"
    ).fetchone()[0] == 1
    assert conn.execute(
        "SELECT count(*) FROM workflow.events WHERE event_type = ?",
        [account_acquisition.CADENCE_EVENT],
    ).fetchone()[0] == 1
    conn.close()


def test_a_suppressed_cadence_is_recorded_once_per_day(tmp_path) -> None:
    """The nudge needs evidence, and a replayed day must not double-count it."""
    conn, sim_date = _prospect_world(tmp_path, "cadence-event.duckdb",
                                     spare_heads=0)
    assert account_acquisition.run_prospect_cadence(conn, sim_date) is None
    assert account_acquisition.run_prospect_cadence(conn, sim_date) is None

    rows = conn.execute(
        "SELECT event_id, outcome, reason_code, detail FROM workflow.events "
        "WHERE event_type = ?",
        [account_acquisition.CADENCE_EVENT],
    ).fetchall()
    assert len(rows) == 1
    assert rows[0][:3] == (
        f"EVT-ACCOUNT-CADENCE-{sim_date:%Y%m%d}",
        "skipped",
        account_acquisition.CADENCE_SUPPRESSED_REASON,
    )
    detail = json.loads(rows[0][3])
    assert detail == {
        "sales_capacity": 5.0,
        "sales_headcount": 5,
        "sales_workload": 5.0,
        "whole_spare_heads": 0,
    }
    conn.close()


def _win_the_prospect(conn, sim_date: date, prospect_id: str) -> str:
    """Sign the offered prospect, the way an accepted pitch leaves the book."""
    name = conn.execute(
        "SELECT name FROM wholesale.account_prospects WHERE prospect_id = ?",
        [prospect_id],
    ).fetchone()[0]
    conn.execute(
        "UPDATE wholesale.account_prospects SET status = 'won', "
        "decided_date = ?, resulting_account_id = ? WHERE prospect_id = ?",
        [sim_date, f"ACC-{prospect_id[-6:]}", prospect_id],
    )
    conn.execute(
        "INSERT INTO wholesale.retail_accounts (account_id, name, "
        "account_type, relationship_start_date, status) "
        "VALUES (?, ?, 'specialty', ?, 'active')",
        [f"ACC-{prospect_id[-6:]}", name, sim_date],
    )
    return str(name)


def test_the_cadence_never_offers_a_retailer_it_already_won(tmp_path) -> None:
    """A signed retailer is not an opportunity, and its doors are not growth twice.

    Selecting on the date alone drew from six fixed entries with no reference to
    the book, so a long enough run of cadence offers had to repeat one — the
    seventh by pigeonhole, and in practice much earlier because the hash can
    land on the same entry twice. `apply_account_pitch` mints a fresh account for
    every win and nothing about the name is unique, so the same storefront could
    be acquired twice and both sets of doors counted.
    """
    conn, sim_date = _prospect_world(tmp_path, "cadence-unique.duckdb",
                                     spare_heads=2)
    roster = len(account_acquisition._CADENCE_ROSTER)
    day = sim_date
    offered: list[str] = []
    for _ in range(roster + 2):
        backoffice_capacity.publish_department_load(
            conn, sim_date=day, department_id="DEPT-SALES",
            workload=3.0, capacity=5.0,
        )
        result = account_acquisition.run_prospect_cadence(conn, day)
        assert result is not None and result.applied, day
        offered.append(_win_the_prospect(conn, day, result.prospect_id))
        day += timedelta(
            days=account_prospects.effective_cooldown_days(conn, day)
        )

    assert len(set(offered)) == len(offered), offered
    # The roster is used up first, and only then does a further banner of a
    # retailer already carrying the line become the offer.
    assert set(offered[:roster]) == {
        entry[0] for entry in account_acquisition._CADENCE_ROSTER
    }
    assert all("Banner" in name for name in offered[roster:])
    conn.close()


def test_a_declined_buyer_may_be_offered_again(tmp_path) -> None:
    """Only a retailer the company actually sells to is off the roster."""
    conn, sim_date = _prospect_world(tmp_path, "cadence-declined.duckdb",
                                     spare_heads=2)
    first = account_acquisition.run_prospect_cadence(conn, sim_date)
    assert first is not None and first.applied
    name = conn.execute(
        "SELECT name FROM wholesale.account_prospects WHERE prospect_id = ?",
        [first.prospect_id],
    ).fetchone()[0]
    conn.execute(
        "UPDATE wholesale.account_prospects SET status = 'declined', "
        "decided_date = ? WHERE prospect_id = ?",
        [sim_date, first.prospect_id],
    )

    assert account_acquisition._cadence_prospect(conn, sim_date)[0] == name
    next_monday = sim_date + timedelta(days=(7 - sim_date.weekday()) % 7 or 7)
    backoffice_capacity.publish_department_load(
        conn,
        sim_date=next_monday,
        department_id="DEPT-SALES",
        workload=3.0,
        capacity=5.0,
    )
    result = account_acquisition.run_prospect_cadence(conn, next_monday)
    assert result is not None and result.applied
    assert conn.execute(
        "SELECT reason_code FROM workflow.events WHERE event_id = ?",
        [f"EVT-ACCOUNT-CADENCE-{next_monday:%Y%m%d}"],
    ).fetchone()[0] == account_acquisition.CADENCE_OFFERED_REASON
    conn.close()


def test_a_won_account_self_primes_its_first_wholesale_order(tmp_path) -> None:
    day = date(2026, 4, 6)  # Monday, the retailer replenishment cadence.
    conn = init_db(tmp_path / "won-account-pipeline-fill.duckdb")
    seed_fixture_world(conn, day)
    prospect_id = "PRO-PIPELINE-FILL"
    offered = account_prospects.offer_prospect(
        conn,
        account_prospects.OfferProspect(
            prospect_id=prospect_id,
            sim_date=day,
            name="Pipeline Fill Outfitters",
            account_type="specialty",
            doors_hint=80,
            buyer_intent="Opening an eighty-door pilot.",
        ),
    )
    assert offered.applied
    pursued = account_prospects.pursue_prospect(
        conn,
        account_prospects.PursueProspect(
            prospect_id=prospect_id,
            sim_date=day,
            decision_id="DEC-PIPELINE-FILL",
            starter_skus=("SKU-0101",),
            doors_asked=80,
        ),
    )
    assert pursued.applied
    acquired = account_prospects.apply_account_pitch(
        conn,
        account_prospects.ApplyAccountPitch(
            prospect_id=prospect_id,
            sim_date=day,
            negotiation_id="NEG-PIPELINE-FILL",
            outcome=NewAccountOutcome(
                prospect_id=prospect_id,
                outcome="won",
                skus=["SKU-0101"],
                doors_awarded=80,
                sku_door_awards=[{"sku": "SKU-0101", "doors": 80}],
                price_concession_pct=0.0,
                payment_terms_days=60,
                fill_rate_requirement=0.95,
                chargeback_rate=0.02,
                term_months=6,
            ),
        ),
    )
    assert acquired.applied and acquired.resulting_account_id is not None
    account_id = acquired.resulting_account_id
    assert conn.execute(
        "SELECT start_date, status, weekly_sellthrough_target "
        "FROM wholesale.placements WHERE account_id = ?",
        [account_id],
    ).fetchone() == (day, "active", 0)

    ctx = _context(conn, day)
    warehouse.plan_day(ctx)
    wholesale.run_day(ctx)

    order = conn.execute(
        "SELECT wholesale_order_id, qty_ordered, qty_shipped, status "
        "FROM wholesale.wholesale_orders WHERE account_id = ?",
        [account_id],
    ).fetchone()
    assert order is not None and int(order[1]) >= ctx.params.wholesale.min_order_units
    item_qty = conn.execute(
        "SELECT sum(qty) FROM wholesale.wholesale_order_items "
        "WHERE wholesale_order_id = ?",
        [order[0]],
    ).fetchone()[0]
    allocated = conn.execute(
        "SELECT sum(qty) FROM ops.order_allocations "
        "WHERE channel = 'wholesale' AND order_id = ? "
        "AND status IN ('reserved', 'consumed')",
        [order[0]],
    ).fetchone()[0]
    shipped = conn.execute(
        "SELECT coalesce(sum(qty_shipped), 0) "
        "FROM wholesale.wholesale_shipments WHERE wholesale_order_id = ?",
        [order[0]],
    ).fetchone()[0]
    assert (item_qty, allocated, shipped) == (order[1], order[1], order[2])
    assert conn.execute(
        "SELECT count(*) FROM wholesale.retail_sellthrough_weekly "
        "WHERE account_id = ? AND week_start_date = ?",
        [account_id, day],
    ).fetchone()[0] == 1
    conn.close()


def test_a_full_pipeline_records_its_actual_blocker(tmp_path) -> None:
    conn, sim_date = _prospect_world(tmp_path, "cadence-quiet.duckdb",
                                     spare_heads=0)
    assert account_prospects.offer_prospect(
        conn,
        account_prospects.OfferProspect(
            prospect_id="PRO-DM-002",
            sim_date=sim_date,
            name="Already in play",
            account_type="specialty",
            doors_hint=80,
            buyer_intent="Discretionary boon.",
        ),
    ).applied
    assert account_acquisition.run_prospect_cadence(conn, sim_date) is None
    event = conn.execute(
        "SELECT reason_code, detail FROM workflow.events WHERE event_type = ?",
        [account_acquisition.CADENCE_EVENT],
    ).fetchone()
    assert event[0] == account_acquisition.CADENCE_PIPELINE_REASON
    assert json.loads(event[1])["blocking_prospect_id"] == "PRO-DM-002"
    conn.close()


# ============================================================== hiring signals


def _publish_product_history(
    conn,
    *,
    last_day: date,
    days: int,
    binding: bool = True,
    queued: int = 1,
) -> None:
    """Publish consecutive Product loads, starved or comfortable."""
    for offset in range(days):
        backoffice_capacity.publish_department_load(
            conn,
            sim_date=last_day - timedelta(days=days - 1 - offset),
            department_id=product_capacity.DEPARTMENT_ID,
            workload=16.0 if binding else 10.0,
            capacity=12.0,
            detail={
                "active_skus": 10,
                "development_in_progress": 0,
                "development_queued": queued,
                "development_slots": 0,
                "skus_per_head": 6.0,
            },
        )


def _product_proposals(conn, day: date) -> list:
    return [
        proposal
        for proposal in hiring_signals.proposals(conn, day)
        if proposal.department_id == product_capacity.DEPARTMENT_ID
    ]


def _product_lines(lines: list[str]) -> list[str]:
    return [line for line in lines if "DEPT-PRODUCT" in line]


def test_a_fortnight_of_starved_development_asks_for_a_product_head(
    tmp_path,
) -> None:
    conn = build_world(tmp_path, "nudge-product.duckdb")
    day = START_DATE + timedelta(days=60)
    _publish_product_history(
        conn, last_day=day, days=hiring_signals.SUSTAINED_DAYS
    )

    found = _product_proposals(conn, day)
    assert len(found) == 1
    assert found[0].kind == "requisition"
    assert found[0].proposed_count >= 1
    assert "0 development slot(s)" in found[0].rationale
    assert "1 waiting" in found[0].rationale

    lines = _product_lines(hiring_signals.hiring_nudges(conn, day))
    assert len(lines) == 1, "the department hears its own shortage too"
    conn.close()


def test_a_week_of_starved_development_is_not_yet_a_requisition(
    tmp_path,
) -> None:
    conn = build_world(tmp_path, "nudge-product-short.duckdb")
    day = START_DATE + timedelta(days=60)
    _publish_product_history(conn, last_day=day, days=7)
    assert _product_lines(hiring_signals.hiring_nudges(conn, day)) == []
    conn.close()


def test_one_clear_day_does_not_undo_a_month_of_starvation(tmp_path) -> None:
    """A single comfortable day inside the window is noise, not a recovery.

    The signal used to reset on any clear day, which meant a queue that stopped
    moving for a month never reached the CEO if one Sunday happened to be quiet.
    The control loop reads the window instead: the mean and three days in four
    have to be above the line.
    """
    conn = build_world(tmp_path, "nudge-product-reset.duckdb")
    day = START_DATE + timedelta(days=60)
    _publish_product_history(conn, last_day=day, days=30)
    _publish_product_history(
        conn, last_day=day - timedelta(days=5), days=1, binding=False
    )
    assert len(_product_proposals(conn, day)) == 1

    # A fortnight of comfortable days is a recovery, and does end it.
    _publish_product_history(
        conn, last_day=day, days=hiring_signals.SUSTAINED_DAYS, binding=False
    )
    assert _product_proposals(conn, day) == []
    conn.close()


def test_an_idle_product_team_over_capacity_is_not_a_hiring_signal(
    tmp_path,
) -> None:
    """Binding on maintenance alone is a portfolio problem, not a hire."""
    conn = build_world(tmp_path, "nudge-product-idle.duckdb")
    day = START_DATE + timedelta(days=60)
    _publish_product_history(
        conn, last_day=day, days=hiring_signals.SUSTAINED_DAYS, queued=0
    )
    assert _product_lines(hiring_signals.hiring_nudges(conn, day)) == []
    conn.close()


def _sales_proposals(conn, day: date) -> list:
    return [
        proposal
        for proposal in hiring_signals.proposals(conn, day)
        if proposal.department_id == "DEPT-SALES"
    ]


def test_two_suppressed_cadences_ask_for_a_sales_head(tmp_path) -> None:
    conn, sim_date = _prospect_world(tmp_path, "nudge-sales.duckdb",
                                     spare_heads=0)
    assert account_acquisition.run_prospect_cadence(conn, sim_date) is None

    assert _sales_proposals(conn, sim_date) == [], (
        "one quiet week is not evidence"
    )

    week_later = sim_date + timedelta(days=7)
    backoffice_capacity.publish_department_load(
        conn, sim_date=week_later, department_id="DEPT-SALES",
        workload=5.0, capacity=5.0,
    )
    assert account_acquisition.run_prospect_cadence(conn, week_later) is None

    found = _sales_proposals(conn, week_later)
    assert len(found) == 1
    assert found[0].kind == "requisition"
    assert found[0].basis == "suppressed new-account cadences"
    assert "2 time(s)" in found[0].rationale
    conn.close()


def test_product_is_proposed_before_sales_when_both_are_short(tmp_path) -> None:
    conn, sim_date = _prospect_world(tmp_path, "nudge-order.duckdb",
                                     spare_heads=0)
    for offset in (0, 7):
        day = sim_date + timedelta(days=offset)
        backoffice_capacity.publish_department_load(
            conn, sim_date=day, department_id="DEPT-SALES",
            workload=5.0, capacity=5.0,
        )
        assert account_acquisition.run_prospect_cadence(conn, day) is None
    day = sim_date + timedelta(days=7)
    _publish_product_history(
        conn, last_day=day, days=hiring_signals.SUSTAINED_DAYS
    )

    ordered = [
        proposal.department_id for proposal in hiring_signals.proposals(conn, day)
    ]
    assert ordered.index("DEPT-PRODUCT") < ordered.index("DEPT-SALES")

    lines = hiring_signals.hiring_nudges(conn, day)
    assert "Product first" in lines[-1], "the order is stated once, at the end"
    conn.close()


# ======================================================= per-door yield factors


def test_sales_coverage_scales_the_door_between_narrow_bounds(
    tmp_path,
) -> None:
    conn = build_world(tmp_path, "yield-coverage.duckdb")
    low, high = wholesale_yield.SALES_COVERAGE_BAND

    for workload, expected in (
        (5.0, low),                 # fully loaded: the shelf is served badly
        (2.5, (low + high) / 2),
        (0.0, high),                # every head is spare
    ):
        backoffice_capacity.publish_department_load(
            conn, sim_date=START_DATE, department_id="DEPT-SALES",
            workload=workload, capacity=5.0,
        )
        factors = wholesale_yield.sellthrough_factors(conn, START_DATE)
        assert factors.coverage == pytest.approx(expected, abs=1e-4)
    conn.close()


def test_an_overloaded_sales_team_cannot_push_the_door_below_the_floor(
    tmp_path,
) -> None:
    conn = build_world(tmp_path, "yield-floor.duckdb")
    backoffice_capacity.publish_department_load(
        conn, sim_date=START_DATE, department_id="DEPT-SALES",
        workload=500.0, capacity=5.0,
    )
    factors = wholesale_yield.sellthrough_factors(conn, START_DATE)
    assert factors.coverage == wholesale_yield.SALES_COVERAGE_BAND[0]
    conn.close()


def test_marketing_spend_gives_wholesale_a_bounded_halo(tmp_path) -> None:
    conn = build_world(tmp_path, "yield-halo.duckdb")
    low, high = wholesale_yield.MARKETING_HALO_BAND

    dark = wholesale_yield.sellthrough_factors(conn, START_DATE)
    assert dark.halo == low, "no spend is the bottom of the band"

    for offset in range(1, 15):
        for channel in ("paid_search", "paid_social"):
            conn.execute(
                "INSERT INTO marketing.ad_spend_daily "
                "(sim_date, channel, spend) VALUES (?, ?, ?)",
                [START_DATE - timedelta(days=offset), channel, 40_000.0],
            )
    lit = wholesale_yield.sellthrough_factors(conn, START_DATE)
    assert low < lit.halo <= high
    conn.close()


def test_a_wholesale_booking_week_publishes_both_factors(tmp_path) -> None:
    conn = build_world(tmp_path, "yield-metrics.duckdb")
    ctx = _context(conn, START_DATE)
    wholesale.run_day(ctx)
    factors = wholesale_yield.sellthrough_factors(conn, START_DATE, ctx.params)

    assert ctx.metrics["wholesale_sales_coverage_factor"] == factors.coverage
    assert ctx.metrics["wholesale_marketing_halo_factor"] == factors.halo
    conn.close()


def test_sales_coverage_moves_the_units_a_door_books(tmp_path) -> None:
    """The point of the factor: heads reach wholesale revenue, not just doors."""
    booked = {}
    for label, heads in (("thin", 1), ("staffed", 40)):
        conn = build_world(tmp_path, f"yield-booking-{label}.duckdb")
        conn.execute(
            "UPDATE hr.departments SET current_headcount = ? "
            "WHERE department_id = 'DEPT-SALES'",
            [heads],
        )
        ctx = _context(conn, START_DATE)
        wholesale.run_day(ctx)
        booked[label] = ctx.metrics.get("wholesale_units_ordered", 0)
        conn.close()

    assert booked["thin"] > 0
    assert booked["staffed"] > booked["thin"]


def test_the_line_review_context_explains_what_a_door_is_worth(
    tmp_path,
) -> None:
    conn = build_world(tmp_path, "yield-brief.duckdb")
    brief = negotiation._account_brief(
        conn, START_DATE, ACCOUNT, "Fixture Retail"
    )
    assert "Sales coverage factor" in brief
    assert "marketing halo" in brief
    conn.close()
