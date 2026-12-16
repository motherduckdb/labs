"""The CLI as a user actually invokes it.

The engine tests build their databases in-process from `tmp_path`, which meant
the command sequence in the README — `init`, then `dev-seed`, then `tick` —
was never executed end to end. It had a bug the whole suite passed straight
over, so it gets its own file.
"""

from __future__ import annotations

from datetime import date

import duckdb
import pytest
from typer.testing import CliRunner

from agentic_company.cli import _echo_leadership, app


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    """A config pointing at a scratch database, with the CWD moved alongside it."""
    db_path = tmp_path / "company.duckdb"
    config = tmp_path / "config.toml"
    config.write_text(f'seed = 20260727\n\n[db]\npath = "{db_path}"\n')
    monkeypatch.chdir(tmp_path)
    return config, db_path


def run(config, *args) -> object:
    result = CliRunner().invoke(app, [*args, "--config", str(config)])
    if result.exit_code != 0:
        raise AssertionError(
            f"`sim {' '.join(args)}` exited {result.exit_code}\n"
            f"{result.output}\n{result.exception!r}"
        )
    return result


def test_init_then_dev_seed_then_tick(workspace):
    """The README sequence, exactly as documented."""
    config, db_path = workspace
    run(config, "init")
    run(config, "dev-seed")
    result = run(config, "tick", "--days", "30", "--quiet")

    assert "0 error(s), 0 warning(s)" in result.output
    conn = duckdb.connect(str(db_path), read_only=True)
    try:
        assert conn.execute("SELECT count(*) FROM finance.pnl_daily").fetchone()[0] == 30
        assert conn.execute("SELECT count(*) FROM dtc.orders").fetchone()[0] > 0
    finally:
        conn.close()


def test_rules_only_tick_does_not_write_checkpoints(workspace):
    config, _db_path = workspace
    run(config, "init")
    run(config, "dev-seed")
    run(config, "tick", "--days", "30", "--quiet", "--no-agents")

    checkpoint_root = config.parent / "runs" / "checkpoints"
    assert not list(checkpoint_root.rglob("*.duckdb"))


def test_tick_twice_resumes_rather_than_replays(workspace):
    config, db_path = workspace
    run(config, "init")
    run(config, "dev-seed")
    run(config, "tick", "--days", "10", "--quiet")
    run(config, "tick", "--days", "10", "--quiet")

    conn = duckdb.connect(str(db_path), read_only=True)
    try:
        days, first, last = conn.execute(
            "SELECT count(*), min(sim_date), max(sim_date) FROM finance.pnl_daily"
        ).fetchone()
        state = conn.execute("SELECT sim_date FROM sim.state").fetchone()[0]
    finally:
        conn.close()

    assert days == 20
    assert (last - first).days == 19
    assert state == last


def test_leadership_feed_prints_committed_prose_in_full(workspace, capsys):
    config, db_path = workspace
    run(config, "init")
    sim_date = "2026-04-06"
    long_rationale = "CEO rationale " + ("without clipping " * 400)
    long_board_body = "# Full board memo\n\n" + ("board detail " * 500)
    long_feedback = "Board pressure " + ("kept verbatim " * 400)
    conn = duckdb.connect(str(db_path))
    try:
        conn.execute(
            "INSERT INTO ground_truth.llm_calls "
            "(llm_call_id, sim_date, agent_role, purpose, error) "
            "VALUES ('LLM-CEO', ?, 'ceo', 'monthly_sop', NULL), "
            "       ('LLM-BOARD-MEMO', ?, 'ceo', 'board_memo', NULL)",
            [sim_date, sim_date],
        )
        conn.execute(
            "INSERT INTO ground_truth.decisions "
            "(decision_id, sim_date, agent_role, decision_type, payload, "
            "rationale, memo_summary, llm_call_id) "
            "VALUES ('DEC-CEO', ?, 'ceo', 'ceo_decision', '{}', ?, ?, "
            "'LLM-CEO')",
            [sim_date, long_rationale, "CEO summary"],
        )
        conn.execute(
            "INSERT INTO comms.board_minutes "
            "(minutes_id, sim_date, fiscal_quarter, body, attendees, "
            "board_feedback, ceo_llm_call_id) VALUES "
            "('BM-TEST', ?, '2026-Q2', ?, '[]', ?, 'LLM-BOARD-MEMO')",
            [sim_date, long_board_body, long_feedback],
        )

        _echo_leadership(conn, date.fromisoformat(sim_date))
    finally:
        conn.close()

    output = capsys.readouterr().out
    assert "── CEO · 2026-04-06 ──" in output
    assert "CEO summary" in output
    assert long_rationale in output
    assert "── CEO → Board · 2026-04-06 ──" in output
    assert long_board_body in output
    assert "── Board → CEO · 2026-04-06 ──" in output
    assert long_feedback in output


def test_tick_help_advertises_leadership_feed():
    result = CliRunner().invoke(app, ["tick", "--help"])

    assert result.exit_code == 0
    assert "--leadership" in result.output
    assert "committed CEO commentary" in result.output
    assert "Board responses in full" in result.output


def test_prune_checkpoints_is_a_dry_run_and_reports_each_file(workspace):
    config, _db_path = workspace
    root = config.parent / "runs" / "checkpoints" / "RUN-OLD"
    root.mkdir(parents=True)
    oldest = root / "2026-01-01.duckdb"
    second = root / "2026-01-08.duckdb"
    newest = root / "2026-01-15.duckdb"
    oldest.write_bytes(b"a")
    second.write_bytes(b"bb")
    newest.write_bytes(b"ccc")

    result = run(config, "prune-checkpoints")

    assert "DRY RUN" in result.output
    assert f"Would remove: {oldest} (1 bytes)" in result.output
    assert "Would remove 1 checkpoint file(s), 1 bytes total." in result.output
    assert oldest.exists()
    assert second.exists()
    assert newest.exists()


def test_prune_checkpoints_apply_deletes_only_the_eligible_file(workspace):
    config, _db_path = workspace
    root = config.parent / "runs" / "checkpoints" / "RUN-OLD"
    root.mkdir(parents=True)
    malformed = root / "oldest.duckdb"
    files = [root / f"2026-02-{day:02d}.duckdb" for day in (2, 9, 16)]
    malformed.write_bytes(b"preserve")
    for path in files:
        path.write_bytes(path.name.encode())

    result = run(config, "prune-checkpoints", "--apply")

    assert "DRY RUN" not in result.output
    assert f"Would remove: {files[0]}" in result.output
    assert "Removed 1 checkpoint file(s)" in result.output
    assert f"Preserved: {malformed}" in result.output
    assert not files[0].exists()
    assert files[1].exists()
    assert files[2].exists()
    assert malformed.read_bytes() == b"preserve"


def test_leadership_feed_does_not_label_a_factual_fallback_as_ceo(
    workspace,
    capsys,
):
    config, db_path = workspace
    run(config, "init")
    sim_date = date(2026, 4, 6)
    conn = duckdb.connect(str(db_path))
    try:
        conn.execute(
            "INSERT INTO comms.board_minutes "
            "(minutes_id, sim_date, fiscal_quarter, body, attendees, "
            "board_feedback, ceo_llm_call_id) VALUES "
            "('BM-FALLBACK', ?, '2026-Q2', '# Factual fallback', '[]', "
            "'Board pressure remains real.', NULL)",
            [sim_date],
        )

        _echo_leadership(conn, sim_date)
    finally:
        conn.close()

    output = capsys.readouterr().out
    assert "CEO → Board" not in output
    assert "# Factual fallback" not in output
    assert "Board → CEO" in output
    assert "Board pressure remains real." in output


def test_quiet_does_not_suppress_the_leadership_feed(workspace, monkeypatch):
    from agentic_company import cli, simulation
    from agentic_company.simulation import TickResult

    config, _db_path = workspace
    run(config, "init")
    run(config, "dev-seed")
    sim_date = date(2026, 4, 6)
    emitted = []

    def fake_run_tick(_conn, days, *, progress, **_kwargs):
        progress(sim_date, 1, days)
        return TickResult(days, sim_date, sim_date, [], [])

    monkeypatch.setattr(simulation, "run_tick", fake_run_tick)
    monkeypatch.setattr(
        cli,
        "_echo_leadership",
        lambda _conn, day: emitted.append(day),
    )
    monkeypatch.setattr(cli, "_echo_tick_summary", lambda *_args: None)

    result = CliRunner().invoke(
        app,
        [
            "tick",
            "--days",
            "1",
            "--quiet",
            "--leadership",
            "--no-agents",
            "--config",
            str(config),
        ],
    )

    assert result.exit_code == 0
    assert emitted == [sim_date]


def test_tick_warns_but_continues_when_effective_runtime_config_changes(
    workspace,
):
    config, db_path = workspace
    run(config, "init")
    run(config, "dev-seed")
    first = run(config, "tick", "--days", "1", "--quiet")
    assert "runtime configuration changed" not in first.output
    conn = duckdb.connect(str(db_path), read_only=True)
    try:
        before = conn.execute(
            "SELECT json_extract_string("
            "company_profile, '$._runtime_config_fingerprint') FROM sim.state"
        ).fetchone()[0]
    finally:
        conn.close()

    config.write_text(
        config.read_text()
        + '\n[models.reasoning]\nfinance = "high"\n',
        encoding="utf-8",
    )
    second = run(config, "tick", "--days", "1", "--quiet")

    conn = duckdb.connect(str(db_path), read_only=True)
    try:
        after = conn.execute(
            "SELECT json_extract_string("
            "company_profile, '$._runtime_config_fingerprint') FROM sim.state"
        ).fetchone()[0]
        warning = conn.execute(
            """
            SELECT message, detail FROM sim.run_log
            WHERE component = 'cli.tick' AND level = 'WARN'
            ORDER BY ts DESC LIMIT 1
            """
        ).fetchone()
        days = conn.execute("SELECT count(*) FROM finance.pnl_daily").fetchone()[0]
    finally:
        conn.close()

    assert before and after and before != after
    assert "Warning: runtime configuration changed" in second.output
    assert warning is not None
    assert before in warning[1] and after in warning[1]
    assert days == 2, "config drift is audited, not blocked"


def test_erp_audit_is_available_to_operators(workspace):
    config, _db_path = workspace
    run(config, "init")
    run(config, "dev-seed")
    run(config, "tick", "--days", "10", "--quiet")

    result = run(config, "audit")

    assert "ERP audit passed" in result.output
    assert "P2P" in result.output
    assert "O2C" in result.output
    assert "financing" in result.output


def test_erp_audit_exits_nonzero_on_an_impossible_document_state(workspace):
    config, db_path = workspace
    run(config, "init")
    run(config, "dev-seed")
    run(config, "tick", "--days", "10", "--quiet")
    conn = duckdb.connect(str(db_path))
    try:
        conn.execute(
            "UPDATE dtc.orders SET status = 'teleported' "
            "WHERE order_id = (SELECT min(order_id) FROM dtc.orders)"
        )
    finally:
        conn.close()

    result = CliRunner().invoke(app, ["audit", "--config", str(config)])

    assert result.exit_code == 1
    assert "ERP audit failed" in result.output
    assert "illegal managed DTC order status" in result.output


def test_dev_seed_after_a_run_rewinds_cleanly(workspace):
    """Re-seeding a database that already holds a run must not collide."""
    config, db_path = workspace
    run(config, "init")
    run(config, "dev-seed")
    run(config, "tick", "--days", "20", "--quiet")
    run(config, "dev-seed")
    result = run(config, "tick", "--days", "10", "--quiet")

    assert "0 error(s), 0 warning(s)" in result.output
    conn = duckdb.connect(str(db_path), read_only=True)
    try:
        assert conn.execute("SELECT count(*) FROM finance.pnl_daily").fetchone()[0] == 10
        total, distinct = conn.execute(
            "SELECT count(*), count(DISTINCT shipment_id) FROM ops.outbound_shipments"
        ).fetchone()
    finally:
        conn.close()
    assert total == distinct


def test_tick_without_state_exits_with_guidance(workspace):
    config, _db_path = workspace
    result = CliRunner().invoke(app, ["tick", "--days", "1", "--config", str(config)])
    assert result.exit_code == 1
    assert "sim init" in result.output


def test_tick_reports_a_stopped_line_and_exits_non_zero(workspace, monkeypatch):
    """The operator-facing half of the halt policy.

    `run_tick` is patched rather than provoked, so this stays offline and tests
    the thing that is actually CLI logic: that a stopped line prints the cause,
    says which day to resume from, and exits 1 instead of dumping a traceback.
    """
    from datetime import date

    from agentic_company import simulation
    from agentic_company.agents.base import LineStopped

    config, _db_path = workspace
    run(config, "init")
    run(config, "dev-seed")

    stopped = LineStopped(
        date(2026, 4, 13), "dm", "weekly_turn", RuntimeError("provider said no")
    )

    def boom(*_args, **_kwargs):
        raise stopped

    monkeypatch.setattr(simulation, "run_tick", boom)
    result = CliRunner().invoke(app, ["tick", "--days", "5", "--config", str(config)])

    assert result.exit_code == 1
    assert "Line stopped on 2026-04-13" in result.output
    assert "dm/weekly_turn" in result.output
    assert "provider said no" in result.output
    assert "2026-04-12" in result.output, "the last completed day should be named"
    assert "Resumes from       : 2026-04-13" in result.output
    assert "degrade" in result.output, "the escape hatch should be discoverable"
