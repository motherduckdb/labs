import asyncio
import json

import pytest

from src import agent
from src.agent import (
    ARM_TOOLS,
    GUIDES_END,
    GUIDES_START,
    RunState,
    accumulate_usage,
    build_system_prompt,
    build_user_prompt,
    guide_topics_markdown,
    load_skill,
    make_tools,
    parse_and_validate,
    submit,
)
from src.mcp_client import ARM_MCP_TOOLS

SCHEMA = {
    "type": "object",
    "properties": {
        "conversations": {"type": "integer"},
        "spend_usd": {"type": "number"},
        "most_expensive_trace_id": {"type": ["string", "null"]},
        "trace_ids": {"type": "array", "items": {"type": "string"}},
        "note": {"type": "string"},
    },
    "required": ["conversations", "spend_usd", "most_expensive_trace_id", "trace_ids", "note"],
    "additionalProperties": False,
}
TOPICS = guide_topics_markdown([("trace-query/overview", ["Start here"]),
                                ("trace-query/tools", ["Tool calls", "Retries"])])


def test_arm_tool_allowlists():
    for arm in ("baseline", "guides"):
        names = [t.name for t in make_tools(RunState(schema=SCHEMA), arm)]
        assert names == list(ARM_TOOLS[arm])
        assert set(names) - {"submit_answer"} == set(ARM_MCP_TOOLS[arm])
    baseline = {t.name for t in make_tools(RunState(schema=SCHEMA), "baseline")}
    assert baseline == {"list_tables", "list_columns", "query", "submit_answer"}
    assert not baseline & {"list_guides", "get_guide"}
    guides = {t.name for t in make_tools(RunState(schema=SCHEMA), "guides")}
    assert guides == baseline | {"list_guides", "get_guide"}
    with pytest.raises(ValueError):
        make_tools(RunState(schema=SCHEMA), "nope")


def test_real_skill_has_one_guides_block():
    text = agent.SKILL_PATH.read_text()
    assert text.count(GUIDES_START) == 1 and text.count(GUIDES_END) == 1
    assert text.index(GUIDES_START) < text.index(GUIDES_END)
    assert agent.GUIDE_TOPICS_PLACEHOLDER in text.split(GUIDES_START)[1].split(GUIDES_END)[0]
    # Guide tools are only mentioned inside the block.
    outside = text.split(GUIDES_START)[0] + text.split(GUIDES_END)[1]
    assert "list_guides" not in outside and "get_guide" not in outside


def test_baseline_strips_guides_block():
    baseline = load_skill("baseline")
    assert GUIDES_START not in baseline and GUIDES_END not in baseline
    assert "list_guides" not in baseline and "get_guide" not in baseline
    assert "trace-query" not in baseline and "{{" not in baseline
    guides = load_skill("guides", TOPICS)
    assert GUIDES_START not in guides and "{{GUIDE_TOPICS}}" not in guides
    assert "`trace-query/tools` — Tool calls; Retries" in guides
    assert "list_guides" in guides
    with pytest.raises(ValueError):
        load_skill("guides")  # needs the topic map


def test_system_prompts_differ_only_by_guides_block():
    synthetic = "intro\n" + GUIDES_START + "\nguides {{GUIDE_TOPICS}}\n" + GUIDES_END + "\noutro\n"
    base = build_system_prompt("db", load_skill("baseline", skill_text=synthetic))
    with_guides = build_system_prompt("db", load_skill("guides", "- t", skill_text=synthetic))
    assert base == build_system_prompt("db", "intro\noutro\n")
    assert with_guides == build_system_prompt("db", "intro\nguides - t\noutro\n")
    # Real skill: removing the rendered block from the guides prompt gives baseline.
    real = agent.SKILL_PATH.read_text()
    block = real.split(GUIDES_START)[1].split(GUIDES_END)[0]
    rendered_block = block.replace("{{GUIDE_TOPICS}}", TOPICS).lstrip("\n")
    g = build_system_prompt("tau2_traces", load_skill("guides", TOPICS))
    b = build_system_prompt("tau2_traces", load_skill("baseline"))
    # (the blank line after the block goes with it)
    assert g.replace(rendered_block + "\n", "", 1) == b


def test_user_prompt_appends_compact_schema():
    prompt = build_user_prompt("question text", SCHEMA)
    assert prompt.startswith("question text\n\n")
    assert prompt.endswith(json.dumps(SCHEMA, separators=(",", ":")))
    assert "submit_answer" in prompt


VALID = {"conversations": 3, "spend_usd": 1.25, "most_expensive_trace_id": None,
         "trace_ids": ["a", "b"], "note": ""}


def test_parse_and_validate_accepts_valid_forms():
    for raw in (json.dumps(VALID), "```json\n" + json.dumps(VALID) + "\n```",
                json.dumps(json.dumps(VALID)), VALID):
        obj, errors = parse_and_validate(raw, SCHEMA)
        assert errors == [] and obj == VALID


@pytest.mark.parametrize("bad, fragment", [
    ("not json", "not valid JSON"),
    ("[1, 2]", "must be a JSON object"),
    (json.dumps({**VALID, "conversations": "3"}), "$.conversations"),
    (json.dumps({**VALID, "conversations": 2.5}), "$.conversations"),
    (json.dumps({k: v for k, v in VALID.items() if k != "note"}), "'note' is a required property"),
    (json.dumps({**VALID, "extra": 1}), "Additional properties"),
    (json.dumps({**VALID, "trace_ids": ["a", 3]}), "$.trace_ids[1]"),
    (json.dumps({**VALID, "spend_usd": None}), "$.spend_usd"),
])
def test_parse_and_validate_reports_errors(bad, fragment):
    obj, errors = parse_and_validate(bad, SCHEMA)
    assert obj is None
    assert any(fragment in e for e in errors), errors


def test_submit_rejects_then_latches_first_valid():
    state = RunState(schema=SCHEMA)
    out = asyncio.run(submit(state, json.dumps({**VALID, "conversations": "x"})))
    assert "NOT recorded" in out and "$.conversations" in out
    assert not state.submitted and state.answer is None
    assert asyncio.run(submit(state, json.dumps(VALID))) == "Submitted."
    assert state.submitted and state.answer == VALID
    again = asyncio.run(submit(state, json.dumps({**VALID, "conversations": 9})))
    assert again.startswith("ERROR") and state.answer == VALID
    assert state.submit_attempts == 2
    assert [bool(c.get("error")) for c in state.tool_calls] == [True, False]


def test_stop_after_submission_behavior():
    state = RunState(schema=SCHEMA)
    behavior = agent._stop_after_submission(state)
    assert behavior(None, []).is_final_output is False
    asyncio.run(submit(state, VALID))
    assert behavior(None, []).is_final_output is True


def test_mcp_stats_and_usage():
    state = RunState(schema=SCHEMA)
    state.record({"tool": "query", "mcp": True, "bytes": 100})
    state.record({"tool": "query", "mcp": True, "bytes": 50, "error": "bad sql"})
    state.record({"tool": "list_tables", "mcp": True, "error": "x", "transport_error": True})
    state.record({"tool": "submit_answer", "answer_json": "{}"})
    assert state.mcp_stats() == {
        "mcp_calls": 3, "mcp_calls_by_tool": {"query": 2, "list_tables": 1},
        "mcp_response_bytes": 150, "mcp_errors": 2, "mcp_transport_errors": 1,
    }

    class U:
        def __init__(self):
            self.cost = 0.01
            self.prompt_tokens = 100
            self.completion_tokens = 20
            self.prompt_tokens_details = {"cached_tokens": 40}
            self.completion_tokens_details = {"reasoning_tokens": 15}

    usage = agent.Usage()
    accumulate_usage(usage, U())
    accumulate_usage(usage, None)
    assert (usage.requests, usage.prompt_tokens, usage.cached_tokens,
            usage.completion_tokens, usage.reasoning_tokens) == (2, 100, 40, 20, 15)
    assert usage.cost_usd == pytest.approx(0.01)


def test_tool_output_cap():
    assert agent._cap("x" * 10, cap=20) == "x" * 10
    capped = agent._cap("x" * 50, cap=20)
    assert capped.startswith("x" * 20) and "truncated: 30 more characters" in capped


def test_turn_budget_counts_model_turns_not_tool_calls():
    from agents.exceptions import MaxTurnsExceeded

    from src.agent import Usage, _budget_suffix, _is_max_turns

    usage = Usage()
    usage.requests = 7  # requests from an earlier attempt are not this attempt's turns
    state = RunState(schema=SCHEMA, max_turns=40, usage_ref=usage, requests_base=7)
    for i in range(36):  # many tool calls in few model turns: no countdown yet
        state.record({"tool": "query", "i": i})
    usage.requests += 18
    assert state.turns_used() == 18
    assert _budget_suffix(state) == ""
    usage.requests += 19  # 37 turns used -> 3 left
    assert "3 turns remaining" in _budget_suffix(state)

    assert _is_max_turns(MaxTurnsExceeded("Max turns (40) exceeded"))
    assert not _is_max_turns(RuntimeError("Provider returned error: max_tokens is too large"))
