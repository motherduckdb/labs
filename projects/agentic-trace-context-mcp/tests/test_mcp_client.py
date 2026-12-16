import asyncio
import json

import pytest

from src.mcp_client import ARM_MCP_TOOLS, MCPSession


class FakeResult:
    def __init__(self, structured):
        self.isError = False
        self.structuredContent = structured
        # Real servers send a text block alongside structured content.
        self.content = [{"type": "text", "text": json.dumps(structured)}]


class FakeSession:
    def __init__(self):
        self.calls = []

    async def call_tool(self, name, args):
        self.calls.append((name, args))
        if name == "list_guides":
            return FakeResult({"success": True, "guides": [
                {"uuid": "u-1", "topic": "trace-query/tools", "title": "t"},
                {"uuid": "u-other", "topic": "elsewhere/x", "title": "o"},
            ]})
        if name == "query":
            return FakeResult({"columns": ["n"], "rows": [[1]]})
        return FakeResult({"ok": True})


def run(coro):
    return asyncio.run(coro)


def test_baseline_session_refuses_guide_tools():
    s = MCPSession(FakeSession(), database="tau2_traces", agent_tools=ARM_MCP_TOOLS["baseline"])
    for name, args in (("list_guides", {"topic": "trace-query/tools"}), ("get_guide", {"uuid": "u"})):
        with pytest.raises(ValueError):
            run(s.call_tool(name, args))
    with pytest.raises(ValueError):
        run(s.call_tool("create_guide", {"title": "x", "content": "y"}))


def test_query_injects_database_and_blocks_writes():
    fake = FakeSession()
    s = MCPSession(fake, database="tau2_traces", agent_tools=ARM_MCP_TOOLS["baseline"])
    r = run(s.call_tool("query", {"sql": "SELECT 1", "database": "other"}))
    assert not r.is_error and r.rows == [[1]] and not r.local
    assert r.nbytes == len(json.dumps({"columns": ["n"], "rows": [[1]]}).encode())
    assert fake.calls[-1] == ("query", {"sql": "SELECT 1", "database": "tau2_traces"})
    for sql in ("DROP TABLE spans", "SELECT 1; DELETE FROM spans", "EXPLAIN ANALYZE SELECT 1"):
        r = run(s.call_tool("query", {"sql": sql}))
        assert r.is_error and r.text.startswith("Refused") and r.local and r.nbytes == 0
    assert len(fake.calls) == 1


def test_list_columns_normalization():
    fake = FakeSession()
    s = MCPSession(fake, database="tau2_traces", agent_tools=ARM_MCP_TOOLS["baseline"])
    run(s.call_tool("list_columns", {"table": "tau2_traces.main.spans"}))
    run(s.call_tool("list_columns", {"table": "spans"}))
    assert [c[1] for c in fake.calls] == [
        {"table": "spans", "database": "tau2_traces", "schema": "main"},
        {"table": "spans", "database": "tau2_traces", "schema": "main"},
    ]
    r = run(s.call_tool("list_columns", {"table": "other_db.main.spans"}))
    assert r.is_error


def test_guides_confined_to_prefix():
    fake = FakeSession()
    s = MCPSession(fake, database="tau2_traces", agent_tools=ARM_MCP_TOOLS["guides"],
                   guide_prefix="trace-query")
    assert run(s.call_tool("list_guides", {"topic": "dabstep/fees"})).is_error
    assert run(s.call_tool("list_guides", {"topic": "trace-queryX"})).is_error
    assert run(s.call_tool("list_guides", {})).is_error
    assert run(s.call_tool("get_guide", {"uuid": "u-1"})).is_error  # not listed yet
    listing = run(s.call_tool("list_guides", {"topic": "trace-query/tools", "extra": ""}))
    assert not listing.is_error and json.loads(listing.text)["guides"][0]["uuid"] == "u-1"
    assert fake.calls[-1] == ("list_guides", {"topic": "trace-query/tools"})
    assert not run(s.call_tool("get_guide", {"uuid": "u-1"})).is_error
    assert run(s.call_tool("get_guide", {"uuid": "u-other"})).is_error


def test_payload_bytes_matches_upstream_measure():
    from src.mcp_client import payload_bytes

    assert payload_bytes(None) == 0
    assert payload_bytes([{"type": "text", "text": "héllo"}, {"type": "text", "text": "ab"}]) == 8
    assert payload_bytes({"a": "é", "b": [1, 2]}) == len('{"a":"é","b":[1,2]}'.encode())
