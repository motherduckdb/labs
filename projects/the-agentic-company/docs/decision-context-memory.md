# Memorializing decision context: retained reasoning for company agents

## Why this exists

OpenAI's July 2026 post, [How enabling two settings tripled our ARC-AGI-3 scores](https://openai.com/index/how-two-settings-tripled-our-arc-agi-3-scores/), showed that harness design — not model capability — was the binding constraint on a long-horizon, partially observable game benchmark. Turning on two API settings took GPT-5.6 Sol from 13.3% to 38.3% on the public task set (estimated human baseline: 48%) and cut output tokens 6x:

1. **Retained reasoning** — the model's own chain-of-thought (hypotheses, plans, lessons) is carried across turns instead of being dropped after each response.
2. **Compaction** — when context grows long, history is compressed rather than truncated, so the learned world-model survives a long session.

Same model, same game. The entire delta was whether the model's decision-making context survived between turns.

This document assesses our game harness against that finding and records the design for closing the gap.

## Where our harness stands

Each agent turn here is a **single stateless request/response** (`departments.py:_run_role`): render briefing → one structured LLM call → record decision. No conversation history persists. All memory is externalized to DuckDB and re-rendered into next turn's briefing.

### What we already do well (the compaction half)

- **Harness-authored compaction**: briefings are curated summaries over live SQL — capped tables (`TOP_N_SKUS = 14`, `TOP_N_CHANNELS = 8`), tail rollups, and a rule that flagged/exception rows are always re-appended so a material exception can never hide in a rollup (`dashboard_supply_chain.py`).
- **Outcome memorialization**: agents see requested-vs-applied quantities, `reason_code` rejections, denied exceptions with reasons, prior exception dispositions with outcomes. What *happened* is well recorded and fed back.
- **Intent memorialization**: typed decision payloads and public `memo_summary` persist in `ground_truth.decisions` / `comms.memos`.

### The gap (the retained-reasoning half)

Decision context has three parts: **intent** (what I did), **outcome** (what happened), and **beliefs** (why I did it — hypotheses, calibration lessons, things I'm watching). We memorialize the first two. The third is written down (`rationale` in `ground_truth.decisions`) but **never surfaced back to the agent that wrote it**:

- Department agents never see their own prior `rationale`. Verified: no dashboard module queries it back for its own role.
- Only the **DM** gets retained reasoning — every department's private rationales from the last 14 days (`dm.py:684`) plus its own last 3 market briefs as an "arc notebook" (`dm.py:700`).

So every Monday, each department wakes up amnesiac about *why* its current levers are set — why receiving priority is on "newest", why it stopped requesting air freight, whether its forecasts have been running hot. It must re-derive its world model from tables each turn. That is precisely the failure mode the ARC-AGI-3 post identifies, with the same predicted costs: worse decisions (flip-flopping levers, re-litigating settled questions, forgetting lessons from denials) and more tokens spent on re-derivation.

The DM/company asymmetry is partly by design — the DM's information advantage is the difficulty mechanism — but the company side's amnesia about *its own reasoning* is not an intended handicap; it's a harness artifact.

## Design: self-compacted `journal` field

Decisions made (2026-07-29): self-compacted journal (not rationale replay); DM sees journals; all 7 company roles.

Give each of the 7 company roles a model-authored persistent memory:

- **`journal: str`** added to the shared `_Decision` base (`decision_contract.py`), `default=""`, hard `max_length=1500`. "Notes to your future self."
- **Replayed verbatim** at the next cadence in a `## Your working notes` briefing section — the agent rewrites (compacts) it from scratch every turn. This is retained reasoning *and* model-authored compaction in one mechanism: the model chooses what to remember, under a size budget.
- **The DM sees journals** alongside the rationales it already reads — consistent with the existing asymmetry design. Its own arc notebook is unchanged.

Example of what a supply-chain journal looks like after a few turns:

```
## Your working notes (verbatim from your last `journal`)
- Forecasts ran ~12% hot on SKU-7 two months straight; trimming.
- Set receiving priority to 'newest' 3 wks ago to protect launch — revisit after wk 22.
- Finance denied air expedite twice; reason_code over_authority. Ask CEO for delegated limit.
```

### Key implementation decisions

| Decision | Choice | Why |
|---|---|---|
| Persistence | Inside the JSON `payload` column — no DDL | `_record_decision` (`departments.py:216`) pops only `rationale`/`memo_summary` into columns; everything else already rides in `payload`. All payload readers are duck-typed `.get()`; replay snapshots are whole-row; old payloads validate because journal defaults to `""`. |
| Cap enforcement | Hard Pydantic `max_length=1500`, advertise ~1,200 target | `sanitize_json_schema` strips `maxLength` into description text; Pydantic + the retry loop is the real gate, like every other bound. Soft truncation would silently corrupt the model's own notes and never teach compaction. |
| Validator interaction | None needed — verify with tests | `_prose_matches_typed_actions` scans only `rationale + memo_summary`, so free-form journal prose ("we will launch a promotion") cannot trip the prose/action coherence check. Lock in with tests + a comment. |
| Briefing injection | One shared point: `render_briefing` (`dashboard_registry.py:47`) | Used by the live loop, the acceptance gate, and tests alike — zero edits to the 7 dashboard templates, identical briefings everywhere. Latest journal fetched per `agent_role` at or before `sim_date`; the inclusive bound preserves memory for same-date re-renders, and an empty latest journal clears older notes. |
| Prompt contract | New bullet in `personas._CONTRACT` | Reaches exactly the 7 role personas. NOT `base._TYPED_ACTION_INSTRUCTIONS`, which is injected into every structured call including DM/negotiation/genesis schemas that have no journal field (`extra="forbid"`). |
| Discoverability | Section always renders, with a bootstrap line when empty | "(none yet — whatever you write in `journal` this turn appears here next time)" makes the channel discoverable on turn 1 without requiring the field. |

### Persona contract wording

> `journal` is your working memory. It is replayed to you VERBATIM in your next briefing under "Your working notes" — the only model-authored private working memory that survives between your turns. Rewrite it from scratch every turn: carry forward open threads, hypotheses, commitments you are watching, and lessons from outcomes; drop anything stale. Hard limit 1,500 characters (aim under 1,200) — compact aggressively. It is private (never a memo; `memo_summary` remains the public channel) and nothing in it executes: any action you intend still belongs in the typed fields.

### Files touched

1. `src/agentic_company/agents/decision_contract.py` — extracted shared decision context/action-coherence machinery; `journal` field on `_Decision` with deliberate validator isolation.
2. `src/agentic_company/agents/schemas.py` — import the shared contract while retaining the public concrete-schema surface.
3. `src/agentic_company/agents/dashboard_support.py` — `latest_journal(conn, role, sim_date)` helper next to `latest_decision_payload`.
4. `src/agentic_company/agents/dashboard_registry.py` — append the working-notes section in `render_briefing`.
5. `src/agentic_company/agents/personas.py` — journal bullet in `_CONTRACT`.
6. `src/agentic_company/agents/dm.py` — extend the private-rationales query with `json_extract_string(payload, '$.journal')`; render clipped per-department notes.
7. `src/agentic_company/agents/departments.py` — comment only (journal intentionally not popped from payload).
8. `tests/test_decision_context_memory.py`, `tests/test_agents.py`, and `tests/test_action_surface.py` — focused memory contract/integration coverage plus shared query-surface and non-executable-field policy updates.

### Test plan

- Round trip: journal in payload → verbatim in next cadence's briefing (one weekly role + CEO, proving per-role retrieval); fresh-seed briefing shows bootstrap line.
- Validator isolation: action prose in `journal` validates; identical text in `rationale` raises. No `find_memo_mismatches` hit from journal text.
- Cap: 1,501 chars raises, 1,500 passes, omitted key defaults to `""`; sanitized wire schema carries the cap in the description, not `maxLength`.
- Back-compat: `SupplyPlan.model_validate` on a pre-journal payload (the `engine/inventory.py:47-59` re-validation path) succeeds.
- DM: briefing includes a seeded department journal.

## Risks and open questions

- **Optional field may go unfilled.** Persona contract + the always-present briefing section mitigate; escalate to a required field if live runs show omission (then update ~41 direct test constructions and `setdefault` at the inventory re-validation path).
- **Self-correction of designed dysfunction.** A persistent memory channel may let agents calibrate away the *designed* forecast bias (`personas.py:8-24`). Calibration nudges still counteract drift, but watch acceptance runs. Note this is also the intended upside: better decisions over time is the point of the mechanism.
- **Token cost.** +~1.5KB per briefing per role — negligible; the ARC-AGI-3 result suggests net token *savings* from less re-derivation and fewer validation retries.
- **Measurement.** Before/after comparison is available for free: lever flip-flop rate (e.g., receiving-priority toggles), repeat-denial rate for the same ask, forecast-bias trajectory, and `ground_truth.llm_calls` token counts per role.
