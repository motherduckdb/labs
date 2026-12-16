"""CLI: setup / load / guides-load / evaluate / summary.

`atm evaluate --arm {baseline,guides}` runs the 20 upstream trace-investigation
questions against `<MD_DATABASE>.main.spans` through the MotherDuck MCP and
scores each submitted JSON object with upstream `score()`. The metric is model
spend per correct answer; spend on wrong answers counts.

The answer key is loaded only to score. It is never written to the results
JSONL, the controllog events or the console.
"""

from __future__ import annotations

import asyncio
import json
import os
import statistics
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path

import click
import controllog
from dotenv import load_dotenv
from rich.console import Console
from rich.padding import Padding
from rich.table import Table
from rich.text import Text

from src import guides_load, scoring, upstream
from src.agent import (
    ARM_TOOLS,
    ARMS,
    OpenRouterProvider,
    RunState,
    Usage,
    build_system_prompt,
    build_user_prompt,
    guide_topics_markdown,
    load_skill,
    run_agent,
)
from src.load import DEFAULT_DATABASE
from src.mcp_client import _DB_IDENTIFIER, ARM_MCP_TOOLS, create_mcp_session

REPO_ROOT = Path(__file__).resolve().parents[1]
RESULTS_DIR = REPO_ROOT / "results"

console = Console()
PROJECT_ID = "agentic-trace-context-mcp"
AGENT_ID = "atm-trace"
DEFAULT_MODEL = "thinkingmachines/inkling-2-small"
MODEL_ALIASES = {
    "inkling": "thinkingmachines/inkling-2-small",
    "opus": "anthropic/claude-opus-5.5",
    "sonnet": "anthropic/claude-sonnet-5.5",
    "haiku": "anthropic/claude-haiku-5.5",
    "fable": "anthropic/claude-fable-5.2",
    "luna": "openai/gpt-5.6-luna",
    "sol": "openai/gpt-6.2-sol",
}
REASONING_CHOICES = ["low", "medium", "high", "xhigh", "max", "off"]


def _git_output(*args: str) -> str | None:
    try:
        return subprocess.check_output(
            ["git", *args], cwd=REPO_ROOT, stderr=subprocess.DEVNULL, text=True
        ).strip()
    except Exception:  # noqa: BLE001 — provenance is best-effort.
        return None


def _md_database() -> str:
    return os.environ.get("MD_DATABASE", DEFAULT_DATABASE)


@click.group()
def cli() -> None:
    load_dotenv()


# ---------------------------------------------------------------------------
# setup / load / guides-load
# ---------------------------------------------------------------------------


@cli.command()
@click.option("--fixture", "fixture_dir", type=click.Path(path_type=Path),
              default=upstream.DEFAULT_FIXTURE_DIR, show_default=True)
def setup(fixture_dir: Path) -> None:
    """Clone the pinned upstream harness, download the dataset, build cohort + fixture."""
    from src.bootstrap import run_setup

    try:
        status = run_setup(fixture_dir=fixture_dir, log=lambda s: console.print(f"[dim]{s}[/dim]"))
    except (RuntimeError, subprocess.CalledProcessError) as exc:
        raise click.ClickException(str(exc)) from exc
    table = Table(show_header=False, box=None, padding=(0, 2))
    for step, state in status.items():
        table.add_row(step, "[green]done[/green]" if state == "done" else "[dim]skipped[/dim]")
    console.print(table)
    manifest = upstream.load_fixture_manifest(fixture_dir)
    console.print(
        f"[green]✓[/green] fixture: {manifest['traces']:,} traces, {manifest['spans']:,} spans, "
        f"window [{manifest['from']}, {manifest['to']})"
    )


@cli.command()
@click.option("--database", default=None, help="MotherDuck database (default $MD_DATABASE or tau2_traces).")
@click.option("--fixture", "fixture_dir", type=click.Path(path_type=Path),
              default=upstream.DEFAULT_FIXTURE_DIR, show_default=True)
@click.option("--local", "local", type=click.Path(path_type=Path), default=None,
              help="Build into this local DuckDB file instead of MotherDuck.")
def load(database: str | None, fixture_dir: Path, local: Path | None) -> None:
    """Build <MD_DATABASE>.main.spans from the fixture and verify it."""
    from src.load import load as build

    database = database or _md_database()
    target = f"local file {local}" if local else f"MotherDuck database [bold]{database}[/bold]"
    console.print(f"Building spans in {target} …")
    try:
        totals = build(fixture_dir=fixture_dir, database=database, local=local)
    except (RuntimeError, FileNotFoundError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    table = Table(show_header=False, box=None, padding=(0, 2))
    table.add_column(style="cyan")
    table.add_column(justify="right")
    for key, value in totals.items():
        if isinstance(value, float):
            shown = f"{value:,.6f}"
        elif isinstance(value, int):
            shown = f"{value:,}"
        else:
            shown = str(value)
        table.add_row(key, shown)
    console.print(table)
    console.print(f"[green]✓[/green] {totals['table']}: {totals['rows']:,} rows / {totals['traces']:,} traces")


@cli.command("guides-load")
@click.option("--dry-run", is_flag=True, default=False, help="Plan only; no MCP calls.")
@click.option("--prefix", default=None, help="Topic prefix (default $TRACE_GUIDES_PREFIX or trace-query).")
def guides_load_cmd(dry_run: bool, prefix: str | None) -> None:
    """Publish context/guides/*.md as MotherDuck guides (recorded in guides.lock.json)."""
    if not dry_run and not os.environ.get("MOTHERDUCK_TOKEN"):
        raise click.ClickException("MOTHERDUCK_TOKEN is not set.")
    try:
        results = guides_load.publish_all_sync(prefix=prefix, dry_run=dry_run)
    except (RuntimeError, ValueError, TypeError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc
    if not results:
        console.print(f"[yellow]no guides found in {guides_load.GUIDES_DIR}[/yellow]")
        return
    table = Table(show_header=True, box=None, padding=(0, 2))
    for col in ("id", "topic", "uuid", "action"):
        table.add_column(col)
    styles = {"created": "green", "updated": "green", "planned": "dim", "failed": "red"}
    for r in results:
        action = r.get("action") or "?"
        cell = f"[{styles.get(action, 'white')}]{action}[/]"
        if r.get("error"):
            cell += f"  [red]{str(r['error'])[:80]}[/red]"
        elif r.get("warning"):
            cell += f"  [yellow]{str(r['warning'])[:80]}[/yellow]"
        table.add_row(str(r["id"]), str(r["topic"]), str(r.get("uuid") or "—"), cell)
    console.print(table)
    counts = {a: sum(1 for r in results if r.get("action") == a) for a in styles}
    if dry_run:
        console.print(f"[dim]{len(results)} guide(s) planned (dry run).[/dim]")
    else:
        console.print(
            f"[green]✓[/green] created {counts['created']} · updated {counts['updated']} · "
            f"[red]failed {counts['failed']}[/red]"
        )


# ---------------------------------------------------------------------------
# evaluate
# ---------------------------------------------------------------------------


def _tid_prefix(task_id: str | None) -> str:
    return f"[dim][{task_id}][/dim] " if task_id else ""


def _render_thinking(text: str, task_id: str | None = None) -> None:
    text = (text or "").strip()
    if not text:
        return
    label = Text.from_markup(_tid_prefix(task_id)) + Text("💭 thinking", style="italic blue dim")
    console.print(Padding(label, (0, 0, 0, 6)))
    console.print(Padding(Text(text, style="italic dim"), (0, 0, 0, 8)))


def _render_tool_call(call: dict, task_id: str | None = None) -> None:
    tool = call.get("tool", "?")
    err = call.get("error")
    turn, max_turns = call.get("turn"), call.get("max_turns")
    head = Text.from_markup(_tid_prefix(task_id))
    if turn is not None and max_turns is not None:
        head.append(f"[turn {turn}/{max_turns}]  ", style="yellow" if max_turns - turn <= 5 else "dim")
    head.append("→ ", style="magenta")
    head.append(tool, style="bold magenta")
    arg = call.get("topic") or call.get("uuid") or call.get("table")
    if arg:
        head.append(f"({arg})", style="cyan")
    if err:
        head.append("  ERR ", style="bold red")
        head.append(str(err)[:200], style="red")
    elif tool == "submit_answer":
        head.append("  accepted", style="green")
    else:
        detail = [f"{call.get('bytes', 0):,} B"]
        if call.get("rows") is not None:
            detail.append(f"{call['rows']} rows")
        head.append("  (" + ", ".join(detail) + ")", style="dim")
    console.print(Padding(head, (0, 0, 0, 6)))
    body = call.get("sql") or (call.get("answer_json") if tool == "submit_answer" else None)
    if body:
        console.print(Padding(Text(str(body).strip(), style="bold" if tool == "submit_answer" else ""), (0, 0, 0, 8)))


def _describe_exception(e: BaseException) -> str:
    """Flatten ExceptionGroups (the MCP SDK surfaces transport failures through one)."""
    desc = f"{type(e).__name__}: {e}"
    if isinstance(e, BaseExceptionGroup):
        leaves: list[BaseException] = []
        stack: list[BaseException] = [e]
        while stack:
            cur = stack.pop()
            if isinstance(cur, BaseExceptionGroup):
                stack.extend(cur.exceptions)
            else:
                leaves.append(cur)
        desc += " [" + "; ".join(f"{type(s).__name__}: {s}" for s in leaves) + "]"
    return desc


def _guides_context(prefix: str) -> tuple[str, list[tuple[str, list[str]]]]:
    try:
        guides = guides_load.load_guides()
    except (ValueError, TypeError) as exc:
        raise click.ClickException(str(exc)) from exc
    if not guides:
        raise click.ClickException(
            f"--arm guides needs guides in {guides_load.GUIDES_DIR} (see its README)."
        )
    missing = guides_load.unpublished(guides, prefix)
    if missing:
        raise click.ClickException(
            f"guides not published under '{prefix}/' (run `atm guides-load`): {', '.join(missing)}"
        )
    topics = guides_load.topic_map(guides, prefix)
    return guide_topics_markdown(topics), topics


@cli.command()
@click.option("--arm", type=click.Choice(list(ARMS)), required=True)
@click.option("--model", default=DEFAULT_MODEL, show_default=True,
              help="OpenRouter model id or alias: " + ", ".join(MODEL_ALIASES))
@click.option("--reasoning", type=click.Choice(REASONING_CHOICES), default="max", show_default=True)
@click.option("--concurrency", type=click.IntRange(min=1), default=10, show_default=True)
@click.option("--cases", "case_ids", default=None, help="Comma-separated case ids (default: the 20).")
@click.option("--reps", type=click.IntRange(min=1), default=1, show_default=True)
@click.option("--label", default=None, help="Results file label (default: UTC timestamp).")
@click.option("--watch", is_flag=True, default=False, help="Stream tool calls live.")
@click.option("--database", default=None, help="MotherDuck database (default $MD_DATABASE).")
@click.option("--fixture", "fixture_dir", type=click.Path(path_type=Path),
              default=upstream.DEFAULT_FIXTURE_DIR, show_default=True)
@click.option("--max-turns", type=click.IntRange(min=2), default=40, show_default=True)
@click.option("--timeout", "timeout_s", type=click.IntRange(min=30), default=600, show_default=True,
              help="Per-question deadline in seconds (upstream uses 600).")
@click.option("--prefix", default=None, help="Guide topic prefix (guides arm).")
def evaluate(
    arm: str, model: str, reasoning: str, concurrency: int, case_ids: str | None, reps: int,
    label: str | None, watch: bool, database: str | None, fixture_dir: Path, max_turns: int,
    timeout_s: int, prefix: str | None,
) -> None:
    """Run the agent on the benchmark questions and write results/<arm>_<label>.jsonl."""
    model = MODEL_ALIASES.get(model, model)
    database = database or _md_database()
    if not _DB_IDENTIFIER.match(database):
        raise click.ClickException(
            f"Invalid database {database!r}: expected a plain [A-Za-z_][A-Za-z0-9_]* identifier."
        )
    try:
        all_cases = upstream.cases()
        default_ids = upstream.default_case_ids()
        manifest = upstream.load_fixture_manifest(fixture_dir)
        answer_key = upstream.load_answer_key(fixture_dir)
    except (FileNotFoundError, ValueError, TypeError, ImportError) as exc:
        raise click.ClickException(str(exc)) from exc
    if (manifest["traces"], manifest["spans"]) != (upstream.EXPECTED_TRACES, upstream.EXPECTED_SPANS):
        raise click.ClickException(
            f"fixture is {manifest['traces']} traces / {manifest['spans']} spans, "
            f"expected {upstream.EXPECTED_TRACES} / {upstream.EXPECTED_SPANS}"
        )

    if case_ids:
        selected = [c.strip() for c in case_ids.split(",") if c.strip()]
        unknown = [c for c in selected if c not in all_cases]
        if unknown or len(set(selected)) != len(selected):
            raise click.ClickException(f"unknown or duplicate case ids: {unknown or selected}")
    else:
        selected = list(default_ids)

    guide_prefix = None
    guide_topics_md = None
    if arm == "guides":
        guide_prefix = guides_load.guides_prefix(prefix)
        guide_topics_md, _ = _guides_context(guide_prefix)
    skill_text = load_skill(arm, guide_topics_md)
    system_prompt = build_system_prompt(database, skill_text)

    ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    out = RESULTS_DIR / f"{arm}_{label or ts}.jsonl"
    if out.exists():
        raise click.ClickException(f"{out} exists; pick another --label")
    out.parent.mkdir(parents=True, exist_ok=True)

    console.rule(
        f"[bold]{arm}[/bold] · {len(selected)} cases × {reps} · {model} · reasoning={reasoning} · "
        f"db={database} · concurrency={concurrency}"
    )
    asyncio.run(
        _evaluate_loop(
            arm=arm, model=model, reasoning=reasoning, concurrency=concurrency,
            selected=selected, reps=reps, watch=watch, database=database, manifest=manifest,
            answer_key=answer_key, system_prompt=system_prompt, guide_prefix=guide_prefix,
            max_turns=max_turns, timeout_s=timeout_s, out=out,
        )
    )


async def _evaluate_loop(
    *, arm: str, model: str, reasoning: str, concurrency: int, selected: list[str], reps: int,
    watch: bool, database: str, manifest: dict, answer_key: dict, system_prompt: str,
    guide_prefix: str | None, max_turns: int, timeout_s: int, out: Path,
) -> None:
    if not os.environ.get("MOTHERDUCK_TOKEN"):
        raise click.ClickException("MOTHERDUCK_TOKEN is not set.")
    all_cases = upstream.cases()
    jobs = [(case_id, rep) for rep in range(1, reps + 1) for case_id in selected]
    sem = asyncio.Semaphore(concurrency)
    write_lock = asyncio.Lock()
    provider = OpenRouterProvider(reasoning_effort="none" if reasoning == "off" else reasoning)
    agent_tools = ARM_MCP_TOOLS[arm]
    window = {"from": manifest["from"], "to": manifest["to"]}
    totals = {"correct": 0, "cost": 0.0, "done": 0}

    run_id = controllog.new_id()
    dirty = _git_output("status", "--porcelain")
    resolved_config = {
        "arm": arm, "model": model, "reasoning": reasoning, "database": database,
        "max_turns": max_turns, "timeout_s": timeout_s, "concurrency": concurrency,
        "cases": selected, "reps": reps, "run_label": out.stem, "guide_prefix": guide_prefix,
        "tools": list(ARM_TOOLS[arm]), "upstream_commit": upstream.UPSTREAM_COMMIT,
        "fixture_window": window,
    }
    controllog.init(
        project_id=PROJECT_ID,
        log_dir=RESULTS_DIR,
        default_dims={"arm": arm, "model": model, "database": database, "run_id": run_id,
                      "run_label": out.stem},
    )
    run_provenance = dict(controllog.run_metadata(
        run_id=run_id,
        commit_sha=_git_output("rev-parse", "HEAD"),
        repo=_git_output("config", "--get", "remote.origin.url"),
        dirty=bool(dirty) if dirty is not None else None,
        effort=reasoning,
        resolved_config=resolved_config,
        agent_name=AGENT_ID,
        dataset_name=database,
        dataset_version=upstream.UPSTREAM_COMMIT,
    )["payload_json"])

    f = out.open("w")
    wall_t0 = time.time()

    async def run_one(case_id: str, rep: int) -> None:
        tid = case_id if reps == 1 else f"{case_id}#r{rep}"
        case = all_cases[case_id]
        user_prompt = build_user_prompt(
            upstream.question_prompt(database, window, case["question"]), case["schema"]
        )
        async with sem:
            if watch:
                console.print()
                console.print(f"  {_tid_prefix(tid)}[bold]{case_id}[/bold]")
                console.print(Padding(Text(case["question"]), (0, 0, 0, 4)))
            controllog.state_move(task_id=tid, from_="NEW", to="WIP", agent_id=AGENT_ID,
                                  run_id=run_id, idempotency_key=f"{run_id}:{tid}:NEW:WIP")
            usage = Usage()
            on_call = (lambda call, _t=tid: _render_tool_call(call, _t)) if watch else None
            state = RunState(schema=case["schema"], on_tool_call=on_call, max_turns=max_turns)
            earlier_calls: list[dict] = []
            messages = None
            hit_limit = timed_out = False
            err: str | None = None
            attempts = 0
            t0 = time.time()
            deadline = t0 + timeout_s

            async def attempt(st: RunState):
                async with create_mcp_session(
                    session_hint=f"{tid}-{attempts}", database=database,
                    agent_tools=agent_tools, guide_prefix=guide_prefix,
                ) as mcp:
                    st.mcp = mcp
                    return await run_agent(
                        state=st, usage=usage, arm=arm, system_prompt=system_prompt,
                        user_prompt=user_prompt, model=model, provider=provider,
                        max_turns=max_turns,
                        on_thinking=(lambda text, _t=tid: _render_thinking(text, _t)) if watch else None,
                    )

            # One retry for MCP transport flakes (they come in bursts under
            # concurrency). Spend from a failed attempt still counts.
            for attempts in range(1, 3):
                try:
                    run = await asyncio.wait_for(attempt(state), timeout=max(1.0, deadline - time.time()))
                    hit_limit, messages, err = run.hit_limit, run.messages, None
                    break
                except TimeoutError:
                    timed_out, err = True, f"timeout after {timeout_s}s"
                    break
                except Exception as e:  # noqa: BLE001 — recorded on the row; retried once.
                    err = _describe_exception(e)
                    if state.submitted or attempts == 2 or time.time() >= deadline:
                        break
                    console.print(f"  {_tid_prefix(tid)}[yellow]run failed, retrying:[/yellow] [dim]{err[:160]}[/dim]")
                    for c in state.tool_calls:
                        c["attempt"] = attempts
                    earlier_calls.extend(state.tool_calls)
                    state = RunState(schema=case["schema"], on_tool_call=on_call, max_turns=max_turns)
                    await asyncio.sleep(3)
            elapsed = time.time() - t0

            for c in state.tool_calls:
                c.setdefault("attempt", attempts)
            all_calls = earlier_calls + state.tool_calls
            stats_state = RunState(schema=case["schema"], tool_calls=all_calls)
            stats = stats_state.mcp_stats()
            # Upstream's "at least one MCP call" gate applies to the attempt that
            # produced the answer, not to calls from a discarded earlier attempt.
            final_attempt_mcp_calls = len(state.mcp_calls())
            result = scoring.score_answer(
                case_id, state.answer, answer_key, mcp_calls=final_attempt_mcp_calls,
                run_error=None if state.submitted else err,
            )
            correctness = result.correctness
            if correctness == scoring.NO_SUBMISSION and timed_out:
                correctness = "timeout"
            elif correctness == scoring.NO_SUBMISSION and hit_limit:
                correctness = "hit_limit"
            submit_calls = [c for c in all_calls if c.get("tool") == "submit_answer"]
            flaky = stats["mcp_transport_errors"] > 0 or attempts > 1
            cost = usage.cost_usd

            row = {
                "case_id": case_id, "rep": rep, "task_id": tid, "arm": arm, "model": model,
                "reasoning": reasoning, "label": out.stem.split("_", 1)[-1],
                "question": case["question"],
                "answer": state.answer, "submitted": state.submitted,
                "is_correct": result.is_correct, "correctness": correctness, "reason": result.reason,
                "cost_usd": round(cost, 6),
                "prompt_tokens": usage.prompt_tokens, "cached_tokens": usage.cached_tokens,
                "completion_tokens": usage.completion_tokens,
                "reasoning_tokens": usage.reasoning_tokens,
                "model_requests": usage.requests,
                "n_tool_calls": len(all_calls),
                **stats,
                "submit_attempts": len(submit_calls),
                "schema_rejections": sum(1 for c in submit_calls if c.get("error")),
                "elapsed_s": round(elapsed, 2),
                "hit_limit": hit_limit, "timed_out": timed_out, "attempts": attempts,
                "flaky": flaky, "error": err,
                "tool_calls": all_calls,
                "ts": datetime.now(UTC).isoformat(),
            }

            total_tokens = usage.prompt_tokens + usage.completion_tokens
            wall_ms = int(elapsed * 1000)
            reward = 1.0 if result.is_correct else 0.0
            postings = [
                controllog.post("resource.tokens", "provider:openrouter", "+tokens", -total_tokens, {"model": model}),
                controllog.post("resource.tokens", f"project:{PROJECT_ID}", "+tokens", +total_tokens, {"model": model}),
                controllog.post("truth.time", f"agent:{AGENT_ID}", "ms", -wall_ms, {"kind": "wall"}),
                controllog.post("truth.time", f"project:{PROJECT_ID}", "ms", +wall_ms, {"kind": "wall"}),
                controllog.post("truth.money", "vendor:openrouter", "$", -float(cost), {"model": model}),
                controllog.post("truth.money", f"project:{PROJECT_ID}", "$", +float(cost), {"model": model}),
                controllog.post("truth.state", f"task:{tid}", "tasks", -1, {"from": "WIP"}),
                controllog.post("truth.state", f"task:{tid}", "tasks", +1, {"to": "DONE" if state.submitted else "FAILED"}),
                controllog.post("truth.utility", f"task:{tid}", "points", +reward, {"metric": "reward"}),
                controllog.post("truth.utility", f"project:{PROJECT_ID}", "points", -reward, {"metric": "reward"}),
            ]
            controllog.event(
                kind="task_complete",
                actor={"agent_id": AGENT_ID, "task_id": tid},
                run_id=run_id,
                payload={"question_id": tid, "case_id": case_id, "arm": arm,
                         "correctness": correctness, "hit_limit": hit_limit,
                         "n_tool_calls": len(all_calls), "mcp_calls": stats["mcp_calls"],
                         "mcp_response_bytes": stats["mcp_response_bytes"],
                         "cached_tokens": usage.cached_tokens, "error": err},
                postings=postings,
                idempotency_key=f"{run_id}:task:{tid}",
            )
            # Rich per-question event for `controllog-viz review`. No gold: the
            # answer key never leaves the scorer.
            raw_response = (
                {"messages": json.loads(json.dumps(messages, default=str))}
                if messages is not None else None
            )
            controllog.event(
                kind="evaluation_result",
                actor={"agent_id": AGENT_ID, "task_id": tid},
                run_id=run_id,
                payload={
                    "question_id": tid,
                    "question_text": user_prompt,
                    "evidence": None,
                    "db_id": database,
                    "database": database,
                    "model": model,
                    "config_type": arm,
                    "level": None,
                    "predicted_sql": None,
                    "gold_sql": None,
                    "gold_result": None,
                    "predicted_result": json.dumps(state.answer) if state.answer is not None else None,
                    "is_correct": result.is_correct,
                    "correctness_level": correctness,
                    "match_source": "upstream_score",
                    "partial_reason": result.reason,
                    "hit_iteration_limit": hit_limit,
                    "tool_calls": len(all_calls),
                    "sql_errors": sum(1 for c in all_calls if c.get("tool") == "query" and c.get("error")),
                    "query_count": stats["mcp_calls_by_tool"].get("query", 0),
                    "duration_ms": wall_ms,
                    "cost_usd": float(cost),
                    "input_tokens": usage.prompt_tokens,
                    "output_tokens": usage.completion_tokens,
                    "run": {"config_hash": run_provenance.get("config_hash")},
                    "raw_response": raw_response,
                    "error_description": err,
                },
                idempotency_key=f"{run_id}:eval:{tid}",
            )

            async with write_lock:
                totals["done"] += 1
                totals["cost"] += cost
                totals["correct"] += int(result.is_correct)
                f.write(json.dumps(row) + "\n")
                f.flush()
                color = "green" if result.is_correct else "red" if correctness == "incorrect" else "yellow"
                line = Text(f"  [{totals['done']:>{len(str(len(jobs)))}}/{len(jobs)}] ")
                line.append(f"{tid}: ", style="bold")
                line.append(correctness, style=color)
                line.append(
                    f"  ${cost:.4f} · {usage.requests} turns · {stats['mcp_calls']} MCP calls · "
                    f"{stats['mcp_response_bytes'] / 1e6:.2f} MB · {elapsed:.0f}s"
                    + (" · [flaky]" if flaky else ""),
                    style="dim",
                )
                console.print(line)

    try:
        await asyncio.gather(*(run_one(c, r) for c, r in jobs))
    finally:
        f.close()
        await provider.aclose()

    n = len(jobs)
    per_correct = totals["cost"] / totals["correct"] if totals["correct"] else None
    t = Table(show_header=False, box=None, padding=(0, 2))
    t.add_column(style="dim")
    t.add_column()
    t.add_row("run", f"[bold]{arm}[/bold] · {model} · reasoning={reasoning}")
    t.add_row("correct", f"[bold]{totals['correct']}/{n}[/bold]")
    t.add_row("spend", f"${totals['cost']:.4f}")
    t.add_row("per correct", f"${per_correct:.4f}" if per_correct is not None else "—")
    t.add_row("wall", f"{time.time() - wall_t0:.0f}s")
    t.add_row("results", str(out))
    console.print()
    console.print(t)


# ---------------------------------------------------------------------------
# summary
# ---------------------------------------------------------------------------


def summarize_rows(rows: list[dict]) -> dict:
    """Aggregate one run's rows into the summary-table metrics."""
    n = len(rows)
    correct = sum(1 for r in rows if r.get("is_correct"))
    spend = sum(float(r.get("cost_usd") or 0.0) for r in rows)
    times = [float(r.get("elapsed_s") or 0.0) for r in rows]
    return {
        "n": n,
        "correct": correct,
        "spend_usd": spend,
        "per_correct_usd": spend / correct if correct else None,
        "prompt_tokens": sum(int(r.get("prompt_tokens") or 0) for r in rows),
        "cached_tokens": sum(int(r.get("cached_tokens") or 0) for r in rows),
        "completion_tokens": sum(int(r.get("completion_tokens") or 0) for r in rows),
        "reasoning_tokens": sum(int(r.get("reasoning_tokens") or 0) for r in rows),
        "mcp_calls": sum(int(r.get("mcp_calls") or 0) for r in rows),
        "response_mb": sum(int(r.get("mcp_response_bytes") or 0) for r in rows) / 1e6,
        "median_s": statistics.median(times) if times else 0.0,
        "flaky": sum(1 for r in rows if r.get("flaky")),
    }


@cli.command()
@click.argument("files", nargs=-1, required=True, type=click.Path(exists=True, path_type=Path))
def summary(files: tuple[Path, ...]) -> None:
    """Per-run table (correct, spend, spend per correct, tokens, MCP calls, MB, median time) + misses."""
    runs: list[tuple[Path, list[dict]]] = []
    for path in files:
        rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
        if rows:
            runs.append((path, rows))
        else:
            console.print(f"[yellow]empty results file: {path}[/yellow]")
    if not runs:
        return

    t = Table(title="Runs", show_header=True)
    for col, just in (("run", "left"), ("arm", "left"), ("model", "left"), ("correct", "right"),
                      ("spend", "right"), ("per correct", "right"), ("tokens in/cached/out", "right"),
                      ("reasoning", "right"), ("MCP calls", "right"), ("resp MB", "right"),
                      ("median s", "right"), ("flaky", "right")):
        t.add_column(col, justify=just)
    for path, rows in runs:
        s = summarize_rows(rows)
        t.add_row(
            path.stem, str(rows[0].get("arm")), str(rows[0].get("model")),
            f"{s['correct']}/{s['n']}", f"${s['spend_usd']:.2f}",
            f"${s['per_correct_usd']:.3f}" if s["per_correct_usd"] is not None else "—",
            f"{s['prompt_tokens'] / 1e6:.2f}M/{s['cached_tokens'] / 1e6:.2f}M/"
            f"{s['completion_tokens'] / 1e6:.2f}M",
            f"{s['reasoning_tokens'] / 1e6:.2f}M", f"{s['mcp_calls']:,}",
            f"{s['response_mb']:.2f}", f"{s['median_s']:.0f}", str(s["flaky"]),
        )
    console.print(t)

    for path, rows in runs:
        misses = [r for r in rows if not r.get("is_correct")]
        if not misses:
            continue
        m = Table(title=f"Misses · {path.stem}", show_header=True)
        for col in ("case", "correctness", "spend", "MCP calls", "reason"):
            m.add_column(col)
        for r in misses:
            m.add_row(
                str(r.get("task_id")), str(r.get("correctness")), f"${float(r.get('cost_usd') or 0):.4f}",
                str(r.get("mcp_calls")), str(r.get("reason") or r.get("error") or "")[:80],
            )
        console.print(m)


if __name__ == "__main__":
    cli()
