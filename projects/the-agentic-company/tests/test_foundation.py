from __future__ import annotations

import io
import json
import urllib.request
from datetime import date

import pytest
from pydantic import ValidationError

from agentic_company.agents.schemas import (
    CEODecision,
    DemandShift,
    DMWeeklyTurn,
    LaunchReception,
    SeasonalityProfile,
    SupplierDisruption,
    SupplyPlan,
)
from agentic_company.agents.base import verify_model_slugs
from agentic_company.config import MODEL_ROLES, ModelSettings, load_settings
from agentic_company.db.migrate import connect, init_db
from agentic_company.engine.rng import day_rng
from agentic_company.state import (
    advance_state_date,
    append_run_log,
    init_state,
    read_state,
    set_phase,
)

EXPECTED_SCHEMAS = {
    "dtc",
    "wholesale",
    "catalog",
    "ops",
    "marketing",
    "cx",
    "hr",
    "finance",
    "comms",
    "ground_truth",
    "sim",
}

REPRESENTATIVE_TABLES = [
    ("dtc", "orders"),
    ("dtc", "order_items"),
    ("wholesale", "wholesale_orders"),
    ("wholesale", "retail_sellthrough_weekly"),
    ("catalog", "skus"),
    ("ops", "purchase_orders"),
    ("ops", "inventory_snapshots"),
    ("marketing", "ad_spend_daily"),
    ("cx", "support_tickets"),
    ("hr", "requisitions"),
    ("finance", "gl_entries"),
    ("finance", "cash_daily"),
    ("comms", "forecasts"),
    ("ground_truth", "dm_events"),
    ("ground_truth", "params_daily"),
    ("ground_truth", "llm_calls"),
    ("sim", "state"),
    ("sim", "run_log"),
]


@pytest.fixture
def conn(tmp_path):
    c = init_db(tmp_path / "company.duckdb")
    yield c
    c.close()


def test_all_schemas_created(conn):
    found = {
        row[0]
        for row in conn.execute("SELECT DISTINCT schema_name FROM duckdb_tables()").fetchall()
    }
    assert EXPECTED_SCHEMAS <= found


@pytest.mark.parametrize(("schema", "table"), REPRESENTATIVE_TABLES)
def test_representative_tables_exist(conn, schema, table):
    count = conn.execute(
        "SELECT count(*) FROM duckdb_tables() WHERE schema_name = ? AND table_name = ?",
        [schema, table],
    ).fetchone()[0]
    assert count == 1


def test_time_series_tables_have_sim_date(conn):
    for schema, table in [
        ("dtc", "orders"),
        ("wholesale", "wholesale_orders"),
        ("ops", "purchase_orders"),
        ("marketing", "ad_spend_daily"),
        ("finance", "gl_entries"),
        ("ground_truth", "dm_events"),
    ]:
        cols = {
            row[0]
            for row in conn.execute(
                "SELECT column_name FROM duckdb_columns() "
                "WHERE schema_name = ? AND table_name = ?",
                [schema, table],
            ).fetchall()
        }
        assert "sim_date" in cols, f"{schema}.{table} is missing sim_date"


def test_init_db_is_idempotent(tmp_path):
    path = tmp_path / "company.duckdb"
    first = init_db(path)
    before = first.execute("SELECT count(*) FROM duckdb_tables()").fetchone()[0]
    first.close()

    second = init_db(path)
    after = second.execute("SELECT count(*) FROM duckdb_tables()").fetchone()[0]
    second.close()

    assert before == after


def test_project_connections_keep_durable_wal_until_256mb_checkpoint(tmp_path):
    path = tmp_path / "checkpoint.duckdb"
    conn = connect(path)
    assert conn.execute(
        "SELECT current_setting('checkpoint_threshold')"
    ).fetchone()[0] == "244.1 MiB"
    assert conn.execute("SELECT current_setting('threads')").fetchone()[0] == 1
    conn.execute("CREATE TABLE parity (id INTEGER PRIMARY KEY, value VARCHAR)")
    conn.execute("INSERT INTO parity VALUES (1, 'one'), (2, 'two')")
    before = conn.execute(
        "SELECT count(*),bit_xor(hash(id,value)) FROM parity"
    ).fetchone()
    wal_path = path.with_name(f"{path.name}.wal")
    assert wal_path.exists()
    assert wal_path.stat().st_size > 0

    conn.execute("CHECKPOINT")

    assert conn.execute(
        "SELECT count(*),bit_xor(hash(id,value)) FROM parity"
    ).fetchone() == before
    assert not wal_path.exists() or wal_path.stat().st_size == 0
    conn.close()

    reopened = connect(path)
    assert reopened.execute(
        "SELECT current_setting('checkpoint_threshold')"
    ).fetchone()[0] == "244.1 MiB"
    assert reopened.execute("SELECT current_setting('threads')").fetchone()[0] == 1
    assert reopened.execute(
        "SELECT count(*),bit_xor(hash(id,value)) FROM parity"
    ).fetchone() == before
    reopened.close()


def test_sim_state_round_trip(conn):
    assert read_state(conn) is None
    init_state(conn, date(2026, 1, 1), 42, company_profile={"brand": "Northwind"})

    state = read_state(conn)
    assert state is not None
    assert state.sim_date == date(2026, 1, 1)
    assert state.seed == 42
    assert state.phase == "genesis"
    assert state.company_profile["brand"] == "Northwind"

    set_phase(conn, "live")
    assert read_state(conn).phase == "live"


def test_sim_state_is_single_row(conn):
    init_state(conn, date(2026, 1, 1), 1)
    init_state(conn, date(2026, 2, 1), 2)
    rows = conn.execute("SELECT count(*) FROM sim.state").fetchone()[0]
    assert rows == 1


def test_advance_state_date_preserves_hook_owned_state(conn):
    before = init_state(
        conn,
        date(2026, 1, 1),
        42,
        phase="winding_down",
        company_profile={"brand": "Northwind", "endgame": {"ending": "sale"}},
    )

    advance_state_date(conn, date(2026, 1, 2))
    after = read_state(conn)

    assert after is not None
    assert after.sim_date == date(2026, 1, 2)
    assert after.seed == before.seed
    assert after.phase == before.phase
    assert after.company_profile == before.company_profile
    assert after.run_id == before.run_id
    assert after.updated_at is not None
    assert before.updated_at is not None
    assert after.updated_at >= before.updated_at


def test_run_log_append(conn):
    append_run_log(conn, date(2026, 1, 1), "INFO", "test", "hello", {"k": "v"})
    rows = conn.execute("SELECT count(*) FROM sim.run_log").fetchone()[0]
    assert rows == 1


# ---------------------------------------------------------------- schemas


def test_ceo_decision_validates():
    d = CEODecision(
        quarterly_goal="Hold gross margin above 42% while landing a third account.",
        budget_envelopes={"marketing": 450_000.0, "product": 120_000.0},
        launch_approvals=["PROP-014"],
        cx_refund_leniency=0.35,
        rationale="Cash is tight into Q3; marketing gets a flat envelope.",
        memo_summary="Margin discipline this quarter. One launch approved.",
    )
    assert d.cx_refund_leniency == 0.35
    assert d.budget_envelopes["marketing"] == 450_000.0


def test_supply_plan_validates():
    p = SupplyPlan(
        purchase_orders=[
            {"sku": "SKU-0142", "qty": 5000, "supplier_id": "SUP-003", "freight": "air"}
        ],
        reorder_point_updates=[
            {"sku": "SKU-0142", "reorder_point_units": 800, "safety_stock_units": 300}
        ],
        liquidation_proposals=[
            {
                "sku": "SKU-0009",
                "qty": 1200,
                "discount_pct": 0.55,
                "rationale": "Dead stock eating 3 pallets since March.",
            }
        ],
        rationale="Expediting the hot SKU; clearing pallet space for the Q4 buy.",
        memo_summary="One air-freight PO, one liquidation.",
    )
    assert p.purchase_orders[0].freight == "air"
    assert p.liquidation_proposals[0].discount_pct == 0.55


def test_dm_weekly_turn_resolves_discriminated_union():
    turn = DMWeeklyTurn(
        events=[
            {
                "event_type": "demand_shift",
                "scope": "dtc",
                "demand_multiplier": 0.8,
                "start_date": "2026-03-02",
                "duration_days": 21,
                "narrative": "Post-holiday hangover runs longer than usual.",
                "observable_trace": "Category-wide search interest down in the trend report.",
            },
            {
                "event_type": "supplier_disruption",
                "supplier_id": "SUP-003",
                "severity": 0.6,
                "capacity_multiplier": 0.4,
                "lead_time_delta_days": 35,
                "start_date": "2026-03-09",
                "duration_days": 60,
                "narrative": "Second-tier resin shortage at the injection molder.",
            },
        ],
        market_commentary="Softening demand meets a supply squeeze.",
    )
    assert isinstance(turn.events[0], DemandShift)
    assert isinstance(turn.events[1], SupplierDisruption)
    assert turn.events[1].lead_time_delta_days == 35


def test_launch_reception_validates():
    r = LaunchReception(
        sku="SKU-0210",
        base_weekly_demand=900,
        incremental_share=0.4,
        seasonality_profile=SeasonalityProfile.HOLIDAY_Q4,
        growth_rate_weekly=0.04,
        decay_half_life_weeks=40,
        peak_week=12,
        narrative="Slow burn, then a gifting spike.",
    )
    assert r.seasonality_profile is SeasonalityProfile.HOLIDAY_Q4
    assert r.incremental_share == 0.4


@pytest.mark.parametrize(
    ("field", "value"),
    [("cx_refund_leniency", 1.4), ("cx_refund_leniency", -0.1)],
)
def test_out_of_range_bound_rejected(field, value):
    payload = {
        "quarterly_goal": "g",
        "rationale": "r",
        "memo_summary": "m",
        "cx_refund_leniency": 0.5,
    }
    payload[field] = value
    with pytest.raises(ValidationError):
        CEODecision(**payload)


def test_dm_event_magnitude_bound_rejected():
    with pytest.raises(ValidationError):
        DemandShift(
            demand_multiplier=9.9,  # ceiling is 3.0
            start_date=date(2026, 3, 2),
            duration_days=10,
            narrative="implausible",
        )


def test_marketing_channel_cap_rejected():
    from agentic_company.agents.schemas import MarketingPlan

    with pytest.raises(ValidationError):
        MarketingPlan(
            spend_by_channel={"meta": 9_000_000.0},
            rationale="r",
            memo_summary="m",
        )


def test_extra_fields_forbidden():
    with pytest.raises(ValidationError):
        CEODecision(
            quarterly_goal="g",
            cx_refund_leniency=0.5,
            rationale="r",
            memo_summary="m",
            undeclared_field="boom",
        )


# ---------------------------------------------------------------- rng


def test_day_rng_is_deterministic():
    a = day_rng(7, date(2026, 5, 1), "dtc_demand")
    b = day_rng(7, date(2026, 5, 1), "dtc_demand")
    assert [a.random() for _ in range(5)] == [b.random() for _ in range(5)]


def test_day_rng_varies_by_stream_date_and_seed():
    base = day_rng(7, date(2026, 5, 1), "dtc_demand").random()
    assert day_rng(7, date(2026, 5, 1), "returns").random() != base
    assert day_rng(7, date(2026, 5, 2), "dtc_demand").random() != base
    assert day_rng(8, date(2026, 5, 1), "dtc_demand").random() != base


# ---------------------------------------------------------------- config


def test_settings_defaults_when_file_missing(tmp_path):
    s = load_settings(tmp_path / "nope.toml")
    assert s.openrouter.base_url == "https://openrouter.ai/api/v1"
    assert s.openrouter.api_key_env == "OPENROUTER_API_KEY"
    # The missing-file defaults match the checked-in live model configuration.
    assert s.models.ceo == "openai/gpt-5.6-luna"
    assert s.models.dm == "openai/gpt-5.6-luna"
    assert s.models.marketing == "openai/gpt-5.6-luna"
    assert s.models.reasoning_for("ceo") == "high"
    assert s.models.reasoning_for("dm") == "high"
    assert s.models.reasoning_for("marketing") == "low"
    assert s.motherduck.database == "agentic_company"
    assert s.db.path == "data/company.duckdb"
    assert s.agents.enabled is False, "a plain `sim tick` must stay rules-only"
    assert s.purchasing.otb_mode == "binding", (
        "the open-to-buy has to refuse a buy unless a run opts out"
    )
    assert s.purchasing.exposure_revenue_multiple == 12.0


def test_repo_config_toml_parses():
    s = load_settings("config.toml")
    assert s.pacing.days_per_tick >= 1
    # This repo's runs let demand drive the buying; the code default does not.
    assert s.purchasing.otb_mode == "advisory"
    assert s.purchasing.exposure_revenue_multiple == 12.0
    assert s.bias.winners_low == 0.85
    assert s.bias.winners_high == 0.95
    assert s.bias.launches_low == 1.2
    assert s.bias.launches_high == 1.6
    assert s.openrouter.api_key_env == "OPENROUTER_API_KEY"
    assert {
        s.models.for_role(role)
        for role in (
            "ceo",
            "sales",
            "product",
            "marketing",
            "supply_chain",
            "warehouse",
            "finance",
            "dm",
        )
    } == {"openai/gpt-5.6-luna"}
    # The department roles run cheap; only the two world-arbitrating roles are
    # worth high effort.
    assert {
        s.models.reasoning_for(role)
        for role in (
            "sales",
            "product",
            "marketing",
            "supply_chain",
            "warehouse",
            "finance",
        )
    } == {"low"}
    assert s.models.reasoning_for("ceo") == "high"
    assert s.models.reasoning_for("dm") == "high"


def test_reasoning_overrides_reject_typos_and_preserve_role_defaults():
    partial = ModelSettings(reasoning={"finance": "high"})

    assert partial.reasoning_for("finance") == "high"
    assert partial.reasoning_for("ceo") == "high"
    assert partial.reasoning_for("marketing") == "low"
    assert set(partial.reasoning) == MODEL_ROLES
    with pytest.raises(ValidationError, match="unknown agent role"):
        ModelSettings(reasoning={"finacne": "high"})


def test_model_catalog_verification_ignores_reasoning_mapping(monkeypatch):
    payload = json.dumps(
        {"data": [{"id": "openai/gpt-5.6-luna"}]}
    ).encode()

    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda *_args, **_kwargs: io.BytesIO(payload),
    )

    verified = verify_model_slugs(load_settings("config.toml"))

    assert set(verified) == MODEL_ROLES
    assert all(verified.values())
