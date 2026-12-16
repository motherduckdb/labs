from src import scoring, upstream


def fake_scorer(case_id, found, key):
    return found == key[case_id]


def test_score_answer_labels():
    key = {"c": {"n": 1}}
    ok = scoring.score_answer("c", {"n": 1}, key, mcp_calls=2, scorer=fake_scorer)
    assert ok.is_correct and ok.correctness == scoring.CORRECT
    wrong = scoring.score_answer("c", {"n": 2}, key, mcp_calls=2, scorer=fake_scorer)
    assert not wrong.is_correct and wrong.correctness == scoring.INCORRECT
    none = scoring.score_answer("c", None, key, mcp_calls=2, scorer=fake_scorer)
    assert none.correctness == scoring.NO_SUBMISSION
    err = scoring.score_answer("c", None, key, mcp_calls=0, run_error="boom", scorer=fake_scorer)
    assert err.correctness == scoring.ERROR and err.reason == "boom"
    # Upstream runners also require at least one MCP call.
    no_calls = scoring.score_answer("c", {"n": 1}, key, mcp_calls=0, scorer=fake_scorer)
    assert not no_calls.is_correct and no_calls.correctness == scoring.NO_MCP_CALLS


def test_scorer_exception_is_incorrect():
    def raising(*_):
        raise RuntimeError("x")

    r = scoring.score_answer("c", {"n": 1}, {"c": {}}, mcp_calls=1, scorer=raising)
    assert not r.is_correct and r.correctness == scoring.INCORRECT


def test_upstream_score_on_synthetic_answer(upstream_available):
    # A synthetic key (not the real answers) for a case scored by upstream's generic check().
    case = "line-resume-outcomes"
    assert case in upstream.default_case_ids()
    want = {
        "recovered": {"conversations": 2, "spend_usd": 1.5, "most_expensive_trace_id": "ab" * 16},
        "escalated": {"conversations": 1, "spend_usd": 0.25, "most_expensive_trace_id": "cd" * 16},
        "unresolved": {"conversations": 0, "spend_usd": 0.0, "most_expensive_trace_id": None},
    }
    key = {case: want}
    found = {
        "recovered": {"conversations": 2, "spend_usd": 1.501,
                      "most_expensive_trace_id": "AB" * 16},  # case + 0.0051 tolerance
        "escalated": {"conversations": 1, "spend_usd": 0.25, "most_expensive_trace_id": "cd" * 16},
        "unresolved": {"conversations": 0, "spend_usd": 0.0, "most_expensive_trace_id": None},
        "note": "",
    }
    assert scoring.score_answer(case, found, key, mcp_calls=3).is_correct
    found["escalated"]["conversations"] = 2
    r = scoring.score_answer(case, found, key, mcp_calls=3)
    assert not r.is_correct and r.correctness == scoring.INCORRECT


def test_upstream_cases_and_prompt(upstream_available):
    ids = upstream.default_case_ids()
    assert len(ids) == 20 and len(set(ids)) == 20
    for case_id in ids:
        case = upstream.cases()[case_id]
        assert case["question"] and "note" in case["schema"]["required"]
    window = {"from": "2026-01-01T00:00:00.000Z", "to": "2026-01-01T08:00:00.000Z"}
    prompt = upstream.question_prompt("tau2_traces", window, "Q?")
    lines = prompt.split("\n")
    assert lines[0] == "The support data is in the MotherDuck table tau2_traces.main.spans."
    assert "[2026-01-01T00:00:00.000Z, 2026-01-01T08:00:00.000Z)" in lines[1]
    assert "Langfuse" not in prompt and prompt.endswith("\n\nQ?")
