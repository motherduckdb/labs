from src.run import summarize_rows


def test_summarize_rows():
    rows = [
        {"is_correct": True, "cost_usd": 0.10, "elapsed_s": 10, "prompt_tokens": 1000,
         "cached_tokens": 500, "completion_tokens": 100, "reasoning_tokens": 50,
         "mcp_calls": 4, "mcp_response_bytes": 2_000_000},
        {"is_correct": False, "cost_usd": 0.30, "elapsed_s": 30, "mcp_calls": 6,
         "mcp_response_bytes": 1_000_000, "flaky": True},
        {"is_correct": True, "cost_usd": 0.20, "elapsed_s": 20},
    ]
    s = summarize_rows(rows)
    assert (s["n"], s["correct"]) == (3, 2)
    assert abs(s["spend_usd"] - 0.6) < 1e-9 and abs(s["per_correct_usd"] - 0.3) < 1e-9
    assert s["mcp_calls"] == 10 and s["response_mb"] == 3.0
    assert s["median_s"] == 20 and s["flaky"] == 1
    assert summarize_rows([{"is_correct": False, "cost_usd": 1}])["per_correct_usd"] is None


def test_evaluate_rejects_invalid_database_up_front():
    from click.testing import CliRunner

    from src.run import cli

    result = CliRunner().invoke(cli, ["evaluate", "--arm", "baseline", "--database", "bad-name; drop"])
    assert result.exit_code != 0
    assert "Invalid database" in result.output
