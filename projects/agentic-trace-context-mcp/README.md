# agentic-trace-context-mcp

Braintrust's **MCP cost-per-task** trace benchmark, run against **MotherDuck**:
20 trace-investigation questions over 4,000 τ²-bench support conversations
(133,062 spans), answered by an agent whose only data access is the
**MotherDuck context MCP**. The metric is **model spend per correct answer**;
spend on wrong answers counts.

Two arms, same model, same skill, same data:

- **baseline** — `list_tables`, `list_columns`, `query` + `submit_answer`. The
  only schema description is the table and column comments on `spans`.
- **guides** — the same plus `list_guides` / `get_guide`: dataset knowledge
  written as MotherDuck guides under `trace-query/<topic>`, with the topic map
  pre-seeded in the system prompt (the pattern from
  [`agentic-sql-context-mcp`](../agentic-sql-context-mcp), which this harness is
  adapted from).

## Credit

- **Benchmark:** [braintrustdata/mcp-trace-query](https://github.com/braintrustdata/mcp-trace-query)
  ([blog post](https://www.braintrust.dev/blog/optimizing-cost-per-task-in-our-mcp)).
  Questions, answer schemas, answer-key builder, scorer and prompt wording are
  theirs, licensed CC BY-NC-SA 4.0. They are **not vendored or copied here**:
  `atm setup` clones the repo at a pinned commit into `vendor/` (gitignored) and
  this harness imports `tau2_investigation_cases` and `tau2_mcp_run` from it at
  runtime.
- **Single-table port:** [Snowflake-Labs/mcp-cost-bench](https://github.com/Snowflake-Labs/mcp-cost-bench)
  (also CC BY-NC-SA). The `spans` table here follows their row derivation
  (root span per trace + one child per message, same columns); the column
  comments are our own wording.
- **Data:** the public [τ²-bench](https://github.com/sierra-research/tau2-bench)
  result exports, under their own terms.

## Published comparison

From the Snowflake port's README (spend per correct answer, 20 questions; the
Braintrust rows are Braintrust's published results):

| Agent | Source | Correct | Spend | Per correct |
|---|---|---|---|---|
| Claude Code, Opus 5.5 | Snowflake | 20/20 | $5.92 | **$0.30** |
| Claude Code, Opus 5.5 | Braintrust | 20/20 | $15.57 | $0.78 |
| Codex, GPT-6.2 Sol | Snowflake | 20/20 | $1.92 | **$0.096** |
| Codex, GPT-6.2 Sol | Braintrust | 20/20 | $2.34 | $0.117 |

**Not like-for-like with this harness.** Those runs use the Claude Code / Codex
CLIs with their own prompts, caching and pricing at fixed scorer rates. This
project uses its own `openai-agents` loop on OpenRouter (default
`thinkingmachines/inkling-2-small` at `--reasoning max`), OpenRouter's billed
cost, and a submit tool with schema validation in place of structured output.
Compare the two arms here with each other; treat the published numbers as
context.

## How a question flows

```
system prompt (preamble + skill [+ guide topic map])
user: upstream question prompt (location → MotherDuck table) + answer JSON schema
  → [guides] list_guides(topic) → get_guide(uuid)
  → list_tables / list_columns            (MCP; column comments = schema docs)
  → query (read-only SELECT, via MCP)     (repeat)
  → submit_answer(answer_json)            (validated against the schema; errors
                                           go back to the agent; first valid
                                           submission ends the run)
scorer: upstream score(case_id, answer, answer_key)
```

The answer key (`data/fixture-4000/cohort.json` → `answer_key`) is read only by
the scorer. It is never put in a prompt, guide, tool output, console line,
results row or controllog event.

## Stack

- Agent loop: `openai-agents` SDK → **OpenRouter** (`src/agent.py`). Anthropic
  models get prompt-cache breakpoints automatically.
- Data + guides: the **MotherDuck context MCP** (`src/mcp_client.py`), with a
  per-arm tool allowlist, a read-only `query` guard and guide reads confined to
  the topic prefix.
- Upstream bridge: `src/upstream.py` (imports, question prompt, fixture window,
  answer key) and `src/scoring.py` (the only consumer of the key).
- Logging: `controllog` events/postings; inspect with `controllog-viz`.

## Setup

Needs `git`, `uv`, `pnpm`, Node 22+.

```bash
uv sync
cp .env.example .env    # OPENROUTER_API_KEY; MOTHERDUCK_TOKEN for the shared devrel account
uv run atm setup        # pinned upstream clone + its envs, ~604 MB download, cohort, fixture
```

`atm setup` mirrors upstream README steps 1–2 and skips steps already done:
clone `braintrustdata/mcp-trace-query` at `865985520c95…` into
`vendor/mcp-trace-query`, `uv sync --locked --python 3.11` and
`pnpm install --frozen-lockfile` there, `download_dataset.py data/exports`,
`tau2_cohort.py … data/fixture-4000 --traces 4000`, then
`pnpm fixture data/exports data/fixture-4000 <anchor> prepare` with
anchor = now − 1 day (saved to `anchor.txt`, reused on rebuilds).

## Usage

```bash
# 1. Build <MD_DATABASE>.main.spans (default tau2_traces) and verify 133,062 rows / 4,000 traces
uv run atm load
uv run atm load --local data/spans.duckdb      # same table in a local DuckDB file

# 2. Publish context/guides/*.md as guides under trace-query/<topic> (guides arm only)
uv run atm guides-load --dry-run
uv run atm guides-load

# 3. Run an arm. Defaults: inkling-2-small, reasoning max, concurrency 10, the 20 cases
uv run atm evaluate --arm baseline --label v1
uv run atm evaluate --arm guides --label v1 --watch
uv run atm evaluate --arm guides --cases tool-retry-latency-tail,line-resume-outcomes --reps 3

# 4. Compare runs: correct, spend, spend per correct, tokens, MCP calls, response MB, median time, misses
uv run atm summary results/baseline_v1.jsonl results/guides_v1.jsonl

# 5. Trace cards (chain-of-thought + every tool call) from the evaluation_result events
uvx --from "git+https://github.com/motherduckdb/labs#subdirectory=projects/controllog-viz" \
    controllog-viz review --source results --latest --open -o review.html
```

Each results row records: correct, model cost, prompt/cached/completion/reasoning
tokens, model requests, MCP calls by tool, MCP response bytes, MCP errors and
transport errors, schema rejections, wall time, retries (`flaky`), and the full
tool-call trace. A run that raises any exception (an MCP transport flake, a provider
error) is retried once from scratch; spend from the failed attempt still counts. Each question has a
600 s deadline (upstream's) and a 40-turn cap.

## Arms in detail

| | baseline | guides |
|---|---|---|
| MCP tools | `list_tables`, `list_columns`, `query` | + `list_guides`, `get_guide` |
| Local tool | `submit_answer` | `submit_answer` |
| System prompt | preamble + `skill/SKILL.md` with the guides block removed | the same, guides block kept, topic map filled in |
| Schema docs | table/column comments | comments + guides |

`skill/SKILL.md` is generic (workflow, DuckDB JSON syntax, how to submit). Its
`<!-- guides-arm:start -->` … `<!-- guides-arm:end -->` block is the only text
that differs between the arms' system prompts.

## Results

December 2026, 20 questions. "×3" = three runs of all 20 (60 answers). Tokens = input
(including cached) + output. Spend is OpenRouter's billed cost.

Two guide sets, both written by a Fable subagent **without seeing the questions or the
answer key** (it worked from the raw fixture and the table schema only):

- **v1** (`context/guides-v1/`, 8 guides, 41K chars): verbose, with snapshot counts and
  SQL tutorials.
- **v2** (`context/guides/`, 6 guides, 15K chars, what is published): rewritten under
  stricter rules — no facts that change as data moves (counts, IDs, windows), nothing
  the schema metadata already says, nothing a frontier model already knows; terse.

| Model (reasoning) | Arm | Correct | Spend | Per correct | Tokens | MCP calls | Resp MB | Median time |
|---|---|---|---|---|---|---|---|---|
| Opus 5.5 (xhigh), ×1 | baseline | 20/20 | $3.57 | $0.178 | 2.34M | 304 | 0.45 | 52 s |
| Opus 5.5 (xhigh), ×1 | guides v2 | 19/20 | $3.00 | $0.158 | 1.97M | 303 | 0.38 | 47 s |
| GPT-6.1 Terra (low), ×3 | baseline | 60/60 | $0.58 | $0.010 | 1.12M | 443 | 0.80 | 17 s |
| GPT-6.1 Terra (low), ×3 | guides v2 | 60/60 | $0.59 | $0.010 | 1.57M | 660 | 1.02 | 17 s |
| Haiku 5.5 (low), ×3 | baseline | 48/60 | $0.22 | $0.005 | 3.47M | 464 | 1.26 | 18 s |
| Haiku 5.5 (low), ×3 | guides v2 | **57/60** | $0.23 | $0.004 | 4.41M | 754 | 1.22 | 19 s |
| Qwen4 35B-A3B (max), ×3 | baseline | 49/60¹ | $0.43 | $0.009 | 9.59M | 1,607 | 1.74 | 47 s |
| Qwen4 35B-A3B (max), ×3 | guides v2 | 55/60 | $0.45 | $0.008 | 11.05M | 1,736 | 1.90 | 48 s |
| Inkling 2 Small (max), ×3 | baseline | 54/60 | $0.75 | $0.014 | 9.62M | 1,483 | 1.44 | 40 s |
| Inkling 2 Small (max), ×3 | guides v1 | 55/60 | $1.07 | $0.019 | 14.54M | 1,206 | 2.31 | 30 s |

¹ 4 of the 11 misses are runs that died on an OpenRouter provider 403 (on both attempts);
49/56 excluding them.

Caveats on these runs:

- **Turn-budget countdown bug (fixed after these runs).** The "N turns remaining" hint
  counted tool calls instead of model turns, so models making several tool calls per turn
  were told to wrap up early (well before the 40-turn cap). It affected mostly Qwen4 and
  Inkling, and the guides arm more than baseline (guide reads add calls). Their numbers may
  be slightly pessimistic; rerun to compare.
- **The v1 guides stated snapshot counts**, a few of which happen to equal fields of one
  question's answer (per-domain human-transfer conversation counts). They were derived
  from the data without seeing the questions, but the Inkling guides-v1 row had that help.
  v2 has no counts.
- The agent's `query` tool is read-only but not confined to `tau2_traces`; on the shared
  devrel account it can see other databases. None hold this benchmark's answers.
- "Resp MB" in these runs was the size of the JSON-encoded structured result, and calls the
  harness refused locally counted as MCP calls. Since then both follow upstream: UTF-8 bytes
  of the returned content, and only calls that reach the server.

What it shows:

- **Guides lift weaker models most.** Haiku 5.5 low: 48 → 57/60 at a lower cost per
  correct answer. Strong models (Terra, Opus) are at or near 20/20 on table/column
  comments alone; guides cost them tokens (and Opus one answer) without adding accuracy.
- **Verbose guides cost more than they return.** Inkling with v1: +1 answer for +51% tokens.
- **A guide's default definition can override a precise question.** v2's retry
  definition ("any later TOOL row with the same name") does not filter by `requestor`;
  `tool-retry-latency-tail` asks about the *support agent*, and the Opus guides run
  followed the guide and counted customer-side calls, which shifts the cohort split.
  That question is also the hardest without guides (baseline missed it 3/3 on Haiku and Qwen, 2/3 on Inkling).
- **The harness dominates the published comparison.** Opus 5.5 here is $0.16–0.18 per
  correct vs $0.28–0.30 for Snowflake under Claude Code, mostly because this loop sends a
  small skill instead of Claude Code's system prompt — not a platform difference. A
  like-for-like MotherDuck number needs upstream's Claude Code runner pointed at
  MotherDuck.

Not done yet: an iterated guide round (fixing the retry definition is tuning against a
known miss, so it is reported separately), and 3× runs of Opus.

## Layout

```
skill/SKILL.md          always-on skill (guides-arm block stripped for baseline)
context/guides/*.md     guide sources, v2 (frontmatter: title, description, topic) — see its README
context/guides-v1/       frozen v1 guides + their lock, for the record (not published)
context/GUIDES_V1_NOTES.md  the guide author's verification notes (v1 counts are snapshot facts)
guides.lock.json        published guide uuids (written by guides-load)
src/upstream.py         runtime import of upstream cases/score/question_prompt; fixture + key loaders
src/scoring.py          scorer wrapper (the only reader of the answer key)
src/mcp_client.py       MCP session: per-arm allowlist, read-only guard, guide confinement
src/agent.py            prompts, tools, submit_answer validation, OpenRouter provider
src/load.py             fixture → spans (local Parquet → MotherDuck or a local DuckDB file)
src/guides_load.py      publish guides, maintain guides.lock.json
src/bootstrap.py        atm setup
src/run.py              CLI: setup / load / guides-load / evaluate / summary
vendor/                 upstream checkout (gitignored, not redistributed)
data/                   exports, cohort + answer key, fixture, spans.parquet (gitignored)
results/                per-question JSONL + controllog (gitignored)
```
