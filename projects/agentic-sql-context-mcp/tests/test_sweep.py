import json
from pathlib import Path

import pytest

from src import sweep as sw


def _write(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


def _row(tid, ok, ans, cost=0.01, s=10.0):
    return {"task_id": tid, "is_correct": ok, "correctness": "correct" if ok else "incorrect",
            "predicted_answer": ans, "cost_usd": cost, "elapsed_s": s, "n_tool_calls": 4,
            "prompt_tokens": 1000, "completion_tokens": 100}


def test_registry_ids_are_pinned_and_unique():
    ids = [m.model_id for m in sw.MODELS]
    assert len(ids) == len(set(ids))
    assert not any(i.startswith("~") or "latest" in i for i in ids)


def test_select_models_rejects_unknown():
    with pytest.raises(ValueError):
        sw.select_models("anthropic/not-a-model", None)
    assert {m.lineage for m in sw.select_models(None, "open")} == {"open"}


def test_plan_and_completion(tmp_path):
    m = sw.BY_ID["anthropic/claude-opus-4.8"]
    runs = sw.plan_runs(tmp_path, [m], test_reps=1, template_reps=2)
    assert [(r.split, r.rep) for r in runs] == [("test", 1), ("templates", 1), ("templates", 2)]
    smoke = sw.plan_runs(tmp_path, [m], test_reps=1, template_reps=5, smoke=True)
    assert len(smoke) == 1 and smoke[0].expected_rows == 1
    _write(smoke[0].out, [{**_row("1", False, None), "error": "NotFoundError: 404"}])
    assert not sw.is_complete(smoke[0])  # every row errored: rerun, not a result
    _write(smoke[0].out, [_row("1", True, "a")])
    assert sw.is_complete(smoke[0])


def test_summarize_model(tmp_path):
    mdir = tmp_path / "anthropic__claude-opus-4.8"
    _write(mdir / "test_r1.jsonl", [_row("1", True, "a", s=10), _row("2", False, "b", s=30)])
    # task 1: right and identical both reps; task 2: same wrong answer; task 3: answers differ
    _write(mdir / "templates_r1.jsonl",
           [_row("1", True, "a"), _row("2", False, "x"), _row("3", True, "c")])
    _write(mdir / "templates_r2.jsonl",
           [_row("1", True, "a"), _row("2", False, "x"), _row("3", False, "d")])
    s = sw.summarize_model(mdir)
    assert s["label"] == "Opus 4.8"
    assert s["test_accuracy"] == 0.5
    assert s["test_cost_usd"] == 0.02
    assert s["cost_per_correct"] == 0.02
    assert s["median_s_per_question"] == 20.0
    assert s["template_accuracy_mean"] == pytest.approx(0.5)
    assert s["template_same_answer"] == pytest.approx(2 / 3, abs=1e-4)
    assert s["template_always_correct"] == pytest.approx(1 / 3, abs=1e-4)


def test_repair_merges_only_clean_reruns(tmp_path, monkeypatch):
    m = sw.BY_ID["anthropic/claude-opus-4.8"]
    run = sw.RunSpec(m, "templates", 1, tmp_path / m.slug / "templates_r1.jsonl")
    err = "APIStatusError: Error code: 402"
    _write(run.out, [_row("1", True, "a"), {**_row("2", False, None), "error": err},
                     {**_row("3", False, None), "error": err}])

    def fake_run(cmd, **kw):
        assert cmd[cmd.index("--task-ids") + 1] == "2,3"
        out = Path(cmd[cmd.index("--out") + 1])
        _write(out, [_row("2", True, "b"), {**_row("3", False, None), "error": err}])
    monkeypatch.setattr(sw.subprocess, "run", fake_run)

    assert sw.repair_one(run, reasoning="low", concurrency=1) == (2, 1)
    rows = [json.loads(line) for line in run.out.read_text().splitlines()]
    assert [r["task_id"] for r in rows] == ["1", "2", "3"]
    assert rows[1]["is_correct"] and rows[1]["repaired_from_error"].startswith("APIStatusError")
    assert rows[1]["split"] == "templates"
    assert rows[2]["error"]  # still failing: left visible as an error


def test_summarize_model_ignores_repair_and_part_files(tmp_path):
    from src.sweep import summarize_model

    def write(name, rows):
        (tmp_path / name).write_text("".join(json.dumps(r) + "\n" for r in rows))

    base = {"model": "x/y", "cost_usd": 0.01, "elapsed_s": 1.0, "n_tool_calls": 1, "error": None}
    write("templates_r1.jsonl", [dict(base, task_id="1", is_correct=False), dict(base, task_id="2", is_correct=True)])
    write("templates_r2.jsonl", [dict(base, task_id="1", is_correct=True), dict(base, task_id="2", is_correct=True)])
    write("templates_r1.repair.jsonl", [dict(base, task_id="1", is_correct=True)])
    write("test_r1.part1.jsonl", [dict(base, task_id="9", is_correct=True)])
    s = summarize_model(tmp_path)
    assert s["template_reps"] == 2
    assert s["template_always_correct"] == 0.5
