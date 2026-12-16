# Growth Lever 2: DM-offered retail account acquisition

## Context

The sim's growth engine has four levers (new products, new customers, warehouse space, new suppliers). Lever 2 is half-missing on the wholesale side: `wholesale.retail_accounts` is written only by genesis (2–3 accounts), and no action can add a retailer mid-run — Sales can only grow doors within existing accounts via quarterly line reviews. This plan gives the company a **measured** way to add new wholesale accounts.

**Decisions:** prospects are **DM-offered** (Sales chooses to pursue or pass — the DM paces growth against its difficulty telemetry), and pacing is **~1 per quarter** (one open pipeline item at a time + 90-day post-win cooldown + small pilot first contracts).

**Flow:** DM weekly turn emits an `account_opportunity` event → materializes a prospect row → Sales sees it in its monthly briefing and may pursue it (typed field, max 1) → same monthly hook runs a 4-leg pitch negotiation (DM role-plays the buyer, can shrink or decline) → a win inserts the account + pilot placements → the existing engine (doors-driven demand, pipeline-fill replenishment) and quarterly line reviews take over growth from there.

**Note:** this branch has an in-flight refactor — line-review application now lives in `src/agentic_company/erp/line_review.py` (command dataclasses + audit events + `rewind_day`/`assert_day_commit_consistent`, not yet wired in `simulation.py`). The new module mirrors that architecture and its rewind wiring lands together with line_review's.

## Throttles (the "measured" contract)

Constants in the new `erp/account_prospects.py` (following `line_review.MIN_GROSS_MARGIN_PCT` precedent):

| Throttle | Value | Enforced by |
|---|---|---|
| Open pipeline items (offered + pursuing) | 1 | ERP `offer_prospect` hard guard (DM over-offers rejected) |
| Pursuits per S&OP | 1 | `SalesPlan.account_pursuits` `max_length=1` + handler |
| Post-win cooldown | 90 days from last won `decided_date` | ERP, on both offer and pursue (derived, no extra state) |
| Offer window | DM `duration_days` clamped 28–91 (default 63 = spans ≥2 S&OP Mondays) | schema bound + ERP clamp; expiry is derived, never swept |
| First-contract doors | `max(50, min(cap_by_type, 0.25 × active book doors))`; type caps: mass 750, club/grocery 400, department 250, specialty 150, ecommerce 100; absolute `le=800` | typed bound + ERP + ruling resolver |
| Starter SKUs | 1–3 | typed `max_length=3` |
| First contract term | 3–12 months | typed bounds (then flows into quarterly line reviews) |
| Price / margin | ≤15% concession off `_default_wholesale_price` anchor; gross margin ≥ 0.10 | reuse LineReviewTerms bounds + margin floor |
| Account terms envelope | terms 30–120d, fill 0.85–0.99, chargeback 0.005–0.08 | typed bounds mirroring genesis `AccountSpec` (genesis_models.py:203) |

Net ceiling ≈ 4 new accounts/year; realistically 2–3 after DM declines. A declined pitch triggers no cooldown.

## Implementation steps

### 1. Schema — `src/agentic_company/db/schema.sql`
New table after `retail_accounts` (~line 220): `wholesale.account_prospects(prospect_id PK 'PRO-YYYYMMDD-NN', name, account_type, doors_hint, buyer_intent, offered_date, expiry_date, status offered|pursuing|won|declined, pursued_date, doors_asked, starter_skus JSON, decided_date, negotiation_id, resulting_account_id, lifecycle_payload JSON)`. `CREATE TABLE IF NOT EXISTS` suffices as migration (whole table is new). Deliberately **no `sim_date` column** → publish.py auto-classifies it full-refresh (it mutates in place).

### 2. Typed schemas — `src/agentic_company/agents/schemas.py`
- `AccountOpportunity(_DMEventBase)` in the DM-events section (~:818): `event_type: Literal["account_opportunity"]`, `prospect_name` (3–60), `account_type` (Literal of the 6 genesis types), `doors_hint` (25–800), `buyer_intent` (≤600, company-visible), `duration_days` redeclared 28–91 default 63. Add to the `DMEvent` union (:891–903) and to `_DM_EVENT_SIGNATURES` (:906) — its key set is unique so `_infer_dm_event_tag` stays unambiguous.
- `AccountPursuit(_Base)`: `prospect_id`, `starter_skus` (1–3), `doors_asked` (25–800). `SalesPlan` (:394) gains `account_pursuits: list[AccountPursuit]` `max_length=1`.
- `AccountPitchTerms` (same shape/coherence validator as `LineReviewTerms`, negotiation.py:99) with tighter caps: skus ≤3, doors ≤800, term 3–12, plus `payment_terms_days` 30–120, fill/chargeback in the genesis envelope; empty `skus` = no deal. `NewAccountOutcome` mirroring `LineReviewOutcome` (:991): `prospect_id`, `outcome: Literal["won","declined"]`, awarded terms, coherence validator, `public_message` property.
- `_ACTION_FIELD_RULES` (:100–140): first `"SalesPlan"` entry — pursue/pitch + "new account|prospect" prose pattern → `("account_pursuits",)`. Keep the pattern narrow so "pursue growth with existing accounts" doesn't trip it.

### 3. New ERP module — `src/agentic_company/erp/account_prospects.py`
Mirror `erp/line_review.py` in shape: constants (throttle table), `ProspectReasonCode(StrEnum)` (`applied, offered, pipeline_occupied, cooldown_active, unknown_prospect, prospect_not_open, prospect_not_pursuing, prospect_expired, unknown_sku, doors_above_cap, price_below_margin_floor, incoherent_outcome, prospect_id_conflict`), and:
- `door_cap(conn, account_type)` — dynamic cap, exported for briefings.
- `offer_prospect(...)` — idempotent on prospect_id; hard guards `pipeline_occupied` / `cooldown_active`; rejections write WARN run-log + `audit.record_event` (the DM event stays in ground truth; the world shrugs). `reset_offers(conn, sim_date)` for DM day replay.
- `pursue_prospect(...)` — validates offered/unexpired/cooldown/no other pursuit/SKUs active/doors ≤ cap; flips to `pursuing`; audit event `account_pursuit`, document_id = prospect_id, causation_id = the sales `DEC-…` id (sales_actions.py pattern).
- `apply_account_pitch(...)` — called by negotiation with the resolved `NewAccountOutcome`. Rejection ladder incl. margin floor per SKU against `line_review._default_wholesale_price`. **Won:** allocate `ACC-{max index+1:03d}`; insert `retail_accounts` (status active, relationship/contract dates, terms from outcome) + `placements` with `weekly_sellthrough_target=0` (doors drive demand; replenishment self-primes — verified engine/wholesale.py:104–126 handles a placement with no prior sell-through row by raising a pipeline-fill order); update prospect (won, negotiation_id, resulting_account_id, lifecycle_payload with prior images). **Declined:** close prospect, no cooldown. Audit event `retail_account_acquisition`.
- `rewind_day` / `assert_day_commit_consistent` mirroring line_review.py:447–567; wire into simulation.py together with line_review's (both currently unwired on this branch — coordination point, don't invent a divergent mechanism).

### 4. DM side — `src/agentic_company/agents/dm.py`, `engine/events.py`
- `apply_events` (dm.py:174–201): after `record_event`, an `account_opportunity` event calls `offer_prospect` (deterministic `PRO-{date}-{ii}` ids). This is the right hook — `engine/events.py` translators emit param ops re-evaluated daily, wrong lifecycle for a one-time table write. `_reset_day` (:233) also calls `reset_offers`.
- `render_dm_briefing`: "## Account pipeline" section beside the accounts digest (:522–540) — open offer/pursuit, cooldown state, accounts won this year — so the DM doesn't over-offer.
- DM persona mandate (:79–104): offering an account is a boon; roughly one live opportunity per quarter at most; never while the pipeline/cooldown is occupied (ERP rejects it anyway); not to a company failing service on its existing book. Add `account_opportunity` to `_BOON_TYPES` (:774).
- `engine/events.py`: explicit no-op translator registered in `_MODIFIERS` (:270) so a stray `magnitude` can't leak into params.

### 5. Sales pursuit handler — `agents/sales_actions.py`, `agents/departments.py`
`apply_account_pursuits(conn, sim_date, plan)` following `apply_sales_commitments` (:17–244): loop the (≤1) pursuits → `pursue_prospect` → WARN/INFO run-log. Call it from `_apply_sales` (departments.py:736–755) after `apply_sales_commitments`.

### 6. Pitch negotiation — `agents/negotiation.py`, `agents/__init__.py`
- New `account_pitch` section after line reviews: wrapper leg models around `AccountPitchTerms` (same accept-can't-rewrite validator as :199–223); `AccountPitchRuling` with `decision: Literal["accept_company_counter","hold_buyer_terms","decline"]` — unlike line reviews the buyer can walk away entirely (the measured release valve).
- `run_account_pitches(conn, settings, sim_date, runner)`: for each `pursuing` prospect (≤1), `run_negotiation` with `NegotiationSpec(negotiation_type="account_pitch", company_role="sales", counterparty=f"{name} buying team", counterparty_type="retail_buyer", suffix=prospect_id)`. Company brief `_prospect_brief`: prospect card, door cap, catalog with wholesale anchors, trailing service record. DM brief: `safe_dm_brief` + doors_hint/buyer_intent + Sales' private rationale (the `_account_truth` pattern). Ruling instruction: a first-time vendor rarely gets its full ask — land smaller or decline.
- `_resolve_account_pitch_ruling` mirroring `_resolve_line_review_ruling` (:662–716): terms picked mechanically; `won` iff skus non-empty. Apply via `apply_account_pitch`; on ERP rejection overwrite turn 4 of the published transcript (the `_publish_line_review_rejection` pattern).
- Monthly hook (agents/__init__.py:74–81): `run_account_pitches` immediately after `run_monthly_sop` (consumes the just-recorded sales decision), before `run_platform_supplier_quotes`.

### 7. Briefing + persona — `agents/dashboard_sales.py`, `agents/personas.py`
- Sales briefing: "## New-account pipeline" — open offers (id, name, type, doors hint, buyer intent, expiry, door cap via `door_cap()`), current pursuit, cooldown state, last 3 decided prospects. Instruction text: pursue at most one offered prospect via `account_pursuits` with 1–3 starter SKUs and a doors ask ≤ cap; passing needs no action — offers lapse.
- SALES persona (:108–140): one "What you decide" bullet — pursuing DM-offered prospects, throttles, first contracts are pilots that grow later through line reviews.

### 8. Acceptance gate — `action_surface_tracking.py`, `action_surface.py`
- `extract_attempts` sales branch (:210–212): also emit `account_pursuits` → kind `account_acquisition`, subject = prospect_id.
- `_attach_outcomes`: new branch matching `workflow.events` `event_type='account_pursuit'` by document_id.
- `_PROMISES` (:791–820): pursue/pitch new-account prose → `account_pursuits`.
- `category_kinds`: no change — pursuits are proactive growth, not exception remediation.
- **Quarterly completeness fix (breaks today):** `_phase_findings` (action_surface.py:103–135) compares each quarter's line-review count to `active_accounts` measured *at report time* — the first mid-run win fails every earlier quarter. Fix: count accounts per review date with `relationship_start_date <= sim_date` (new accounts get win-date; genesis accounts predate opening). At the next quarter boundary a new account under first contract gets a `skipped` review row, so counts still match.

### 9. Genesis / publish / sanity
- `genesis_seed.py` rewind list (:89–110): add `wholesale.account_prospects`.
- `publish.py`: nothing — auto-discovered full-refresh (no sim_date column).
- `engine/sanity.py`: referential check `account_prospects.resulting_account_id → retail_accounts` beside :527.

## Verification

- `pytest tests/` — full suite; the fixture world (ACC-001/ACC-002) means the first win allocates ACC-003.
- New `tests/test_account_prospects.py` (fixture world, direct calls, no LLM): full throttle ladder (pipeline_occupied, cooldown, expiry, per-type + relative door caps, unknown SKU, margin floor); win creates account + placements with target=0 and contract dates; declined closes without cooldown; idempotent re-apply; `rewind_day` restores exactly; next quarter's `run_line_reviews` records `skipped` for the new account.
- `tests/test_dm.py`: canned `account_opportunity` turn materializes prospect + memo trace; duplicate offer rejected with audit event; replayed Monday doesn't double-offer; register the four pitch leg schemas in `dm_payloads()`.
- `tests/test_agents.py` (FakeLLM): SalesPlan pursuit applied end-to-end through `build_all_hooks` monthly path; expired/unknown prospect → typed rejection.
- Schema tests: `NewAccountOutcome`/`AccountPitchTerms` validators, `_infer_dm_event_tag` recovery, `_ACTION_FIELD_RULES`/`_PROMISES` mismatch detection.
- `tests/test_action_surface_gate.py`: `account_acquisition` attempt extraction + outcome attachment via direct SQL; regression test for the mid-quarter-add completeness fix.
- End-to-end: run the acceptance script (`scripts/run_action_surface_acceptance.py`) over a window that includes a canned opportunity → pursuit → win, and check the gate report shows the chain with no phase findings.
