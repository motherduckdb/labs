import json

import duckdb
import pytest

from src import load as L

TRACES = [
    {
        "traceId": "a" * 32,
        "name": "retail-support-conversation",
        "created": "2026-12-14T10:00:00.000Z",
        "durationMs": 5000,
        "input": {"content": "hi"},
        "output": {"content": "bye"},
        "metadata": {"domain": "retail", "task_id": "7", "trial": 1, "agent_cost_usd": 0.03},
        "children": [
            {"spanId": "1" * 16, "offsetMs": 10, "durationMs": 0, "name": "assistant-message",
             "type": "llm", "input": {}, "output": {"content": "Hello", "tool_calls": None},
             "metadata": {"domain": "retail", "message_index": 0, "role": "assistant",
                          "model": "m-1"},
             "usage": {"input": 100, "output": 7, "cost": 0.03}},
            {"spanId": "2" * 16, "offsetMs": 1500, "durationMs": 0, "name": "get_order",
             "type": "tool", "input": {"order_id": "#W1"},
             "output": {"content": "not found", "is_error": True},
             "metadata": {"domain": "retail", "message_index": 1, "role": "tool",
                          "requestor": "assistant"},
             "error": "not found"},
            {"spanId": "3" * 16, "offsetMs": 2000, "durationMs": 0, "name": "user-message",
             "type": "task", "input": {"content": "ok"}, "output": {},
             "metadata": {"domain": "retail", "message_index": 2, "role": "user"}},
        ],
    },
    {
        "traceId": "b" * 32,
        "created": "2026-12-14T11:00:00.000Z",
        "input": {"content": None},
        "output": {"content": None},
        "metadata": {"domain": "telecom", "task_id": "x", "trial": 0, "agent_cost_usd": 0},
        "children": [],
    },
]


@pytest.fixture
def fixture_dir(tmp_path):
    d = tmp_path / "fixture"
    d.mkdir()
    (d / "fixture.jsonl").write_text("".join(json.dumps(t) + "\n" for t in TRACES))
    return d


def test_trace_rows_match_snowflake_derivation():
    rows = list(L.trace_rows(TRACES[0]))
    root, llm, tool, user = rows
    assert root["span_id"] == "a" * 16 and root["parent_span_id"] is None
    assert root["span_type"] == "DEFAULT" and root["status"] == "OK"
    assert root["end_time"] == "2026-12-14 10:00:05.000000"
    assert root["attributes"]["agent_cost_usd"] == 0.03 and root["cost_usd"] is None
    assert llm["parent_span_id"] == "a" * 16 and llm["span_type"] == "LLM"
    assert llm["model"] == "m-1" and "model" not in llm["attributes"]
    assert (llm["input_tokens"], llm["output_tokens"], llm["cost_usd"]) == (100, 7, 0.03)
    assert llm["start_time"] == "2026-12-14 10:00:00.010000"
    assert tool["span_type"] == "TOOL" and tool["status"] == "ERROR"
    assert tool["status_message"] == "not found" and tool["model"] is None
    assert user["span_type"] == "DEFAULT" and user["input_tokens"] is None
    # Missing name / duration fall back like the Snowflake seed.
    (root_b,) = L.trace_rows(TRACES[1])
    assert root_b["name"] == "support-conversation"
    assert root_b["end_time"] == "2026-12-14 11:00:00.800000"


def test_load_into_local_duckdb(fixture_dir, tmp_path):
    db = tmp_path / "spans.duckdb"
    totals = L.load(fixture_dir=fixture_dir, local=db, expect=(5, 2))
    assert totals["rows"] == 5 and totals["traces"] == 2 and totals["rows_written"] == 5
    assert (totals["llm_spans"], totals["tool_spans"], totals["error_spans"]) == (1, 1, 1)
    assert totals["cost_usd"] == pytest.approx(0.03)
    con = duckdb.connect(str(db), read_only=True)
    types = dict(con.execute(
        "SELECT column_name, data_type FROM duckdb_columns() WHERE table_name = 'spans'"
    ).fetchall())
    assert types == {k: v for k, v in L.COLUMNS.items()}
    comments = dict(con.execute(
        "SELECT column_name, comment FROM duckdb_columns() WHERE table_name = 'spans'"
    ).fetchall())
    assert comments == L.COLUMN_COMMENTS
    assert con.execute(
        "SELECT comment FROM duckdb_tables() WHERE table_name = 'spans'"
    ).fetchone()[0] == L.TABLE_COMMENT
    row = con.execute(
        "SELECT input->>'$.order_id', (output->>'$.is_error')::BOOLEAN, attributes->>'$.requestor' "
        "FROM spans WHERE name = 'get_order'"
    ).fetchone()
    assert row == ("#W1", True, "assistant")
    con.close()


def test_load_checks_expected_counts(fixture_dir, tmp_path):
    with pytest.raises(RuntimeError, match="expected"):
        L.load(fixture_dir=fixture_dir, local=tmp_path / "x.duckdb", expect=(133_062, 4000))
