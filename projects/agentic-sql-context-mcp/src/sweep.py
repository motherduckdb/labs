"""Model sweep: the same skill, guides, data and question set, run across many models.

Everything an `asm evaluate` run depends on except the model is held fixed: the
always-on skill (`skill/SKILL.md`), the semantic layer (the guides pinned in
`guides.lock.json`), the MotherDuck database, the scorer, the reasoning setting
and the question set. A sweep runs, for each model:

- the 419-question held-out test split `test_reps` times (accuracy, cost, speed), and
- the 26 template representatives `template_reps` times (answer consistency across
  repeated runs of the same question).

Each run is an ordinary `asm evaluate` subprocess, so a sweep is resumable: a
results file that already holds every question is skipped.

Layout: results/sweep/<sweep_id>/<model-slug>/{test_r1,templates_r1..rN}.jsonl
"""

from __future__ import annotations

import csv
import json
import re
import statistics
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SWEEP_ROOT = REPO_ROOT / "results" / "sweep"

SPLIT_SIZES = {"test": 419, "templates": 26}


@dataclass(frozen=True)
class SweepModel:
    model_id: str  # pinned OpenRouter id, never a floating ~…-latest alias
    label: str
    lineage: str  # anthropic | openai | open
    released: str  # OpenRouter listing date, YYYY-MM-DD
    model_class: str  # tier within the lineage; for open models, an active-parameter bucket
    active_b: float | None = None  # open models: active parameters per token, billions
    total_b: float | None = None  # open models: total parameters, billions (None = unpublished)

    @property
    def slug(self) -> str:
        return self.model_id.replace("/", "__")


# Open-model size classes by ACTIVE parameters per token (all of a dense model's,
# the routed + shared experts in use for a MoE): what drives serving cost and speed.
OPEN_CLASSES = (("XL", 35), ("L", 20), ("M", 10), ("S", 0))
CLASS_ORDER = {
    "anthropic": ("Fable", "Opus", "Sonnet", "Haiku"),
    "openai": ("Astra", "Sol", "Terra", "Luna"),
    "open": ("XL", "L", "M", "S"),
}


def open_class(active_b: float) -> str:
    return next(name for name, floor in OPEN_CLASSES if active_b >= floor)


def _open(model_id, label, released, active_b, total_b, model_class=None):
    return SweepModel(model_id, label, "open", released,
                      model_class or open_class(active_b), active_b, total_b)


# Pinned model ids. The release date is when OpenRouter listed the model, used to
# order the over-time charts. Everything listed since Opus 4.8 (2026-05-27).
MODELS: tuple[SweepModel, ...] = (
    # Anthropic: Fable / Opus / Sonnet / Haiku
    SweepModel("anthropic/claude-opus-4.8", "Opus 4.8", "anthropic", "2026-05-27", "Opus"),
    SweepModel("anthropic/claude-fable-5", "Fable 5", "anthropic", "2026-06-09", "Fable"),
    SweepModel("anthropic/claude-sonnet-5", "Sonnet 5", "anthropic", "2026-06-30", "Sonnet"),
    SweepModel("anthropic/claude-opus-5", "Opus 5", "anthropic", "2026-07-24", "Opus"),
    SweepModel("anthropic/claude-fable-5.1", "Fable 5.1", "anthropic", "2026-09-01", "Fable"),
    SweepModel("anthropic/claude-opus-5.5", "Opus 5.5", "anthropic", "2026-09-22", "Opus"),
    SweepModel("anthropic/claude-sonnet-5.5", "Sonnet 5.5", "anthropic", "2026-09-28", "Sonnet"),
    SweepModel("anthropic/claude-haiku-5.5", "Haiku 5.5", "anthropic", "2026-10-07", "Haiku"),
    SweepModel("anthropic/claude-fable-5.2", "Fable 5.2", "anthropic", "2026-11-09", "Fable"),
    # OpenAI: Astra / Sol / Terra / Luna (no -pro variants)
    SweepModel("openai/gpt-5.6-sol", "GPT-5.6 Sol", "openai", "2026-07-09", "Sol"),
    SweepModel("openai/gpt-5.6-terra", "GPT-5.6 Terra", "openai", "2026-07-09", "Terra"),
    SweepModel("openai/gpt-5.6-luna", "GPT-5.6 Luna", "openai", "2026-07-09", "Luna"),
    SweepModel("openai/gpt-6-astra", "GPT-6 Astra", "openai", "2026-09-04", "Astra"),
    SweepModel("openai/gpt-6-sol", "GPT-6 Sol", "openai", "2026-09-22", "Sol"),
    SweepModel("openai/gpt-6-luna", "GPT-6 Luna", "openai", "2026-09-22", "Luna"),
    SweepModel("openai/gpt-6.1-sol", "GPT-6.1 Sol", "openai", "2026-09-29", "Sol"),
    SweepModel("openai/gpt-6.1-terra", "GPT-6.1 Terra", "openai", "2026-10-26", "Terra"),
    SweepModel("openai/gpt-6.2-sol", "GPT-6.2 Sol", "openai", "2026-11-17", "Sol"),
    SweepModel("openai/gpt-6.2-astra", "GPT-6.2 Astra", "openai", "2026-11-17", "Astra"),
    SweepModel("openai/gpt-6.3-astra", "GPT-6.3 Astra", "openai", "2026-12-11", "Astra"),
    # Open-weight (Z.ai GLM, Thinking Machines Inkling, Qwen), by active parameters.
    # Active/total from the OpenRouter listing or the model name; GLM active counts are
    # computed from the Hugging Face config.json (attention + 8 routed + 1 shared expert
    # per MoE layer + dense layers + output head), which reproduces GLM's published
    # totals to within 1-3%.
    _open("z-ai/glm-5.2", "GLM-5.2", "2026-06-16", 41, 753),
    _open("thinkingmachines/inkling-small", "Inkling Small", "2026-07-30", 12, 266),
    _open("z-ai/glm-5.3", "GLM-5.3", "2026-08-18", 41, 753),
    _open("z-ai/glm-5.3-flash", "GLM-5.3 Flash", "2026-08-26", 16, 321),
    _open("qwen/qwen3.8-27b", "Qwen3.8 27B", "2026-08-14", 27.8, 27.8),  # dense
    # Served only by Alibaba/Featherless on OpenRouter: needs Alibaba in the account's
    # allowed providers. Left out of the 2026-12 sweep with --exclude. Size unpublished.
    _open("qwen/qwen3.8-flash", "Qwen3.8 Flash", "2026-08-26", None, None, "M"),
    _open("thinkingmachines/inkling-2-small", "Inkling 2 Small", "2026-11-09", 17, 594),
    _open("thinkingmachines/inkling-2-mini", "Inkling 2 Mini", "2026-11-20", 3.4, 26.4),
    # Size unpublished (gated weights); Z.ai's flagship, so placed with GLM-5.3 in XL.
    _open("z-ai/glm-5.4", "GLM-5.4", "2026-12-01", None, None, "XL"),
    _open("qwen/qwen4-35b-a3b", "Qwen4 35B-A3B", "2026-12-03", 3, 35),
)

BY_ID = {m.model_id: m for m in MODELS}


def select_models(
    model_ids: str | None, lineage: str | None, exclude: str | None = None
) -> list[SweepModel]:
    chosen = list(MODELS)
    if exclude:
        dropped = [s.strip() for s in exclude.split(",") if s.strip()]
        unknown = [d for d in dropped if d not in BY_ID]
        if unknown:
            raise ValueError(f"not in the sweep registry: {unknown}")
        chosen = [m for m in chosen if m.model_id not in dropped]
    if lineage:
        chosen = [m for m in chosen if m.lineage == lineage]
    if model_ids:
        wanted = [s.strip() for s in model_ids.split(",") if s.strip()]
        unknown = [w for w in wanted if w not in BY_ID]
        if unknown:
            raise ValueError(f"not in the sweep registry: {unknown}")
        chosen = [m for m in chosen if m.model_id in wanted]
    return chosen


@dataclass(frozen=True)
class RunSpec:
    model: SweepModel
    split: str
    rep: int
    out: Path
    limit: int | None = None

    @property
    def expected_rows(self) -> int:
        return self.limit or SPLIT_SIZES[self.split]


def plan_runs(
    sweep_dir: Path,
    models: list[SweepModel],
    *,
    test_reps: int,
    template_reps: int,
    smoke: bool = False,
) -> list[RunSpec]:
    runs: list[RunSpec] = []
    for m in models:
        mdir = sweep_dir / m.slug
        if smoke:
            runs.append(RunSpec(m, "templates", 1, mdir / "smoke.jsonl", limit=1))
            continue
        runs += [RunSpec(m, "test", r, mdir / f"test_r{r}.jsonl") for r in range(1, test_reps + 1)]
        runs += [
            RunSpec(m, "templates", r, mdir / f"templates_r{r}.jsonl")
            for r in range(1, template_reps + 1)
        ]
    return runs


def count_rows(path: Path) -> int:
    if not path.exists():
        return 0
    return sum(1 for line in path.read_text().splitlines() if line.strip())


def count_errors(path: Path) -> int:
    if not path.exists():
        return 0
    return sum(1 for line in path.read_text().splitlines()
               if line.strip() and json.loads(line).get("error"))


def is_complete(run: RunSpec) -> bool:
    """Every question has a row, and not every row is an error. A run where every
    question errored (a model the account cannot reach, a bad key) is a failed run,
    not a result, so it is rerun. Scattered errors (MCP flakes) are kept as results."""
    rows = count_rows(run.out)
    return rows >= run.expected_rows and count_errors(run.out) < rows


def evaluate_cmd(run: RunSpec, *, reasoning: str, concurrency: int) -> list[str]:
    cmd = [
        sys.executable, "-m", "src.run", "evaluate",
        "--split", run.split,
        "--model", run.model.model_id,
        "--reasoning", reasoning,
        "--concurrency", str(concurrency),
        "--out", str(run.out),
    ]
    if run.limit:
        cmd += ["--limit", str(run.limit)]
    return cmd


def run_one(run: RunSpec, *, reasoning: str, concurrency: int) -> int:
    run.out.parent.mkdir(parents=True, exist_ok=True)
    log_path = run.out.with_suffix(".log")
    with log_path.open("w") as log:
        proc = subprocess.run(
            evaluate_cmd(run, reasoning=reasoning, concurrency=concurrency),
            cwd=REPO_ROOT,
            stdout=log,
            stderr=subprocess.STDOUT,
            check=False,
        )
    return proc.returncode


def errored_task_ids(path: Path) -> list[str]:
    if not path.exists():
        return []
    return [str(r["task_id"]) for r in _load(path) if r.get("error")]


def repair_one(run: RunSpec, *, reasoning: str, concurrency: int) -> tuple[int, int]:
    """Rerun only the questions in `run.out` whose row is an infrastructure error
    (an exception before or during the agent loop, e.g. OpenRouter 402/429 or an
    MCP transport flake: the model never answered), and swap in the new rows.

    A row is replaced only when its rerun has no error, so a question that keeps
    failing stays visibly an error. Returns (errored before, still errored after)."""
    ids = errored_task_ids(run.out)
    if not ids:
        return 0, 0
    repair_out = run.out.with_name(run.out.stem + ".repair.jsonl")
    cmd = evaluate_cmd(
        RunSpec(run.model, run.split, run.rep, repair_out),
        reasoning=reasoning, concurrency=concurrency,
    )
    cmd = [c for c in cmd if c not in ("--split", run.split)]
    cmd += ["--task-ids", ",".join(ids)]
    with repair_out.with_suffix(".log").open("w") as log:
        subprocess.run(cmd, cwd=REPO_ROOT, stdout=log, stderr=subprocess.STDOUT, check=False)
    fixed = {str(r["task_id"]): r for r in _load(repair_out) if not r.get("error")} \
        if repair_out.exists() else {}
    merged = []
    for r in _load(run.out):
        tid = str(r["task_id"])
        if r.get("error") and tid in fixed:
            r = {**fixed[tid], "split": run.split, "repaired_from_error": r["error"][:300]}
        merged.append(r)
    run.out.write_text("".join(json.dumps(r) + "\n" for r in merged))
    return len(ids), len(errored_task_ids(run.out))


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------


def _load(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _pct(xs: list[float], q: float) -> float:
    if not xs:
        return 0.0
    xs = sorted(xs)
    return xs[min(len(xs) - 1, round(q * (len(xs) - 1)))]


def summarize_model(mdir: Path) -> dict | None:
    """Aggregate one model's runs. Returns None when the model has no test run."""
    # Only the runs themselves: test_r1.jsonl, not test_r1.repair.jsonl or other side files.
    run_file = re.compile(r"^(test|templates)_r\d+\.jsonl$")
    test_files = sorted(f for f in mdir.glob("test_r*.jsonl") if run_file.match(f.name))
    tmpl_files = sorted(f for f in mdir.glob("templates_r*.jsonl") if run_file.match(f.name))
    if not test_files and not tmpl_files:
        return None
    model_id = mdir.name.replace("__", "/")
    meta = BY_ID.get(model_id)
    out: dict = {
        "model_id": model_id,
        "label": meta.label if meta else model_id,
        "lineage": meta.lineage if meta else "",
        "model_class": meta.model_class if meta else "",
        "active_b": meta.active_b if meta else None,
        "total_b": meta.total_b if meta else None,
        "released": meta.released if meta else "",
    }

    test_rows = [r for f in test_files for r in _load(f)]
    if test_rows:
        n_runs = len(test_files)
        n = len(test_rows)
        correct = sum(1 for r in test_rows if r.get("is_correct"))
        cost = sum(r.get("cost_usd") or 0.0 for r in test_rows)
        elapsed = [r.get("elapsed_s") or 0.0 for r in test_rows]
        out.update(
            test_runs=n_runs,
            test_n=n // n_runs,
            test_correct=round(correct / n_runs, 1),
            test_accuracy=round(correct / n, 4),
            test_errors=sum(1 for r in test_rows if r.get("error")),
            test_repaired=sum(1 for r in test_rows if r.get("repaired_from_error")),
            test_cost_usd=round(cost / n_runs, 2),
            cost_per_question=round(cost / n, 5),
            cost_per_correct=round(cost / correct, 5) if correct else None,
            median_s_per_question=round(statistics.median(elapsed), 1),
            p90_s_per_question=round(_pct(elapsed, 0.9), 1),
            avg_tool_calls=round(
                sum(r.get("n_tool_calls") or 0 for r in test_rows) / n, 1
            ),
            avg_prompt_tokens=round(sum(r.get("prompt_tokens") or 0 for r in test_rows) / n),
            avg_completion_tokens=round(
                sum(r.get("completion_tokens") or 0 for r in test_rows) / n
            ),
        )

    if tmpl_files:
        reps = [_load(f) for f in tmpl_files]
        by_task: dict[str, list[dict]] = {}
        for rows in reps:
            for r in rows:
                by_task.setdefault(str(r["task_id"]), []).append(r)
        n_reps = len(reps)
        full = {t: rs for t, rs in by_task.items() if len(rs) == n_reps}
        accs = [sum(1 for r in rows if r.get("is_correct")) / max(len(rows), 1) for rows in reps]
        out.update(
            template_reps=n_reps,
            template_errors=sum(1 for rows in reps for r in rows if r.get("error")),
            template_repaired=sum(
                1 for rows in reps for r in rows if r.get("repaired_from_error")),
            template_accuracy_mean=round(statistics.mean(accs), 4),
            template_accuracy_min=round(min(accs), 4),
            # Same answer every time, whether right or wrong.
            template_same_answer=round(
                sum(1 for rs in full.values()
                    if len({str(r.get("predicted_answer")) for r in rs}) == 1)
                / max(len(full), 1), 4),
            # Right every time.
            template_always_correct=round(
                sum(1 for rs in full.values() if all(r.get("is_correct") for r in rs))
                / max(len(full), 1), 4),
        )
    return out


def build_report(sweep_dir: Path) -> list[dict]:
    rows = [s for d in sorted(sweep_dir.iterdir()) if d.is_dir()
            if (s := summarize_model(d)) is not None]
    order = {m.model_id: i for i, m in enumerate(MODELS)}
    rows.sort(key=lambda r: (r.get("released") or "9999", order.get(r["model_id"], 999)))
    return rows


def write_report(sweep_dir: Path, rows: list[dict]) -> tuple[Path, Path]:
    csv_path = sweep_dir / "summary.csv"
    json_path = sweep_dir / "summary.json"
    fields: list[str] = []
    for r in rows:
        fields += [k for k in r if k not in fields]
    with csv_path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)
    json_path.write_text(json.dumps(rows, indent=2) + "\n")
    return csv_path, json_path
