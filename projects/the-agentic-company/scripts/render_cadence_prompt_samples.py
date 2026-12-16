"""Print fixture-backed model request samples for the cadence review doc.

The samples come from the same functions that execute the offline tests. The
script captures ``ground_truth.llm_calls.request_json`` after running the
weekly, monthly, and quarterly orchestration against a deterministic fixture.
It prints Markdown instead of writing a file so the review artifact remains an
intentional, inspectable snapshot.
"""

from __future__ import annotations

import json
import tempfile
from datetime import date
from pathlib import Path
from typing import Any

from fixtures import seed_fixture_world
from test_agents import (
    FakeLLM,
    canned_finance_policy_plan,
    canned_finance_ruling_plan,
    full_payloads,
    settings as fixture_settings,
)
from test_dm import dm_payloads
from test_quarterly_financial_review import _seed_quarterly_financial_history

from agentic_company import endstates
from agentic_company.agents import dm as dm_agent
from agentic_company.agents import negotiation
from agentic_company.agents.base import AgentRunner
from agentic_company.agents.departments import run_monthly_sop, run_weekly_agents
from agentic_company.config import Settings
from agentic_company.db.migrate import init_db
from agentic_company.simulation import run_tick


WEEKLY_DATE = date(2026, 3, 23)
MONTHLY_DATE = date(2026, 4, 6)
QUARTERLY_DATE = date(2026, 9, 1)


def _new_world(root: Path, name: str):
    conn = init_db(root / name)
    seed_fixture_world(conn)
    return conn


def _weekly_payloads() -> dict[str, object]:
    payloads = full_payloads()
    payloads.update(
        {
            "FinancePolicyPlan": canned_finance_policy_plan,
            "FinanceRulingPlan": canned_finance_ruling_plan,
        }
    )
    return payloads


def _records(conn, *, purposes: set[str] | None = None) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT agent_role, purpose, model, request_json "
        "FROM ground_truth.llm_calls ORDER BY created_at, llm_call_id"
    ).fetchall()
    records = []
    for role, purpose, model, request_json in rows:
        if purposes is not None and purpose not in purposes:
            continue
        records.append(
            {
                "role": str(role),
                "purpose": str(purpose),
                "model": str(model),
                "request": json.loads(request_json),
            }
        )
    return records


def _body_before_schema_suffix(user_message: str) -> str:
    marker = "\n\n---\nReply with a single JSON object"
    return user_message.rsplit(marker, 1)[0] if marker in user_message else user_message


def _schema_name(record: dict[str, Any]) -> str:
    response_format = record["request"].get("response_format") or {}
    return str(
        response_format.get("json_schema", {}).get("name")
        or "schema in user message"
    )


def _print_record(
    record: dict[str, Any],
    *,
    label: str,
    seen_systems: set[str],
) -> None:
    request = record["request"]
    messages = request["messages"]
    system = next(message["content"] for message in messages if message["role"] == "system")
    user = next(message["content"] for message in reversed(messages) if message["role"] == "user")
    system_key = f"{record['role']}:{system}"
    print(
        f"### {label} — {record['role']}/{record['purpose']} → "
        f"{_schema_name(record)}\n"
    )
    print(
        "The following user body is the exact rendered request content before "
        "the runner's generic JSON-schema suffix. Dynamic values are from the "
        "fixture run; they are not placeholders.\n"
    )
    if system_key not in seen_systems:
        seen_systems.add(system_key)
        print("**System message (`messages[0].content`)**\n")
        print("```text")
        print(system.rstrip())
        print("```\n")
    else:
        print("**System message:** same exact role persona as the previous sample for this role.\n")
    print("**User message before the generic schema suffix**\n")
    print("```text")
    print(_body_before_schema_suffix(user).rstrip())
    print("```\n")
    print(
        "**Provider request metadata:** `model="
        f"{record['model']}`, `response_format.json_schema.name="
        f"{_schema_name(record)}`, `strict=false`. The sanitized JSON schema is "
        "appended to the user message and sent separately in `response_format`; "
        "the exact generic suffix is reproduced in the review file's assembly "
        "section.\n"
    )


def _print_group(title: str, records: list[dict[str, Any]], labels: dict[str, str], seen_systems: set[str]) -> None:
    print(f"## {title}\n")
    for record in records:
        key = f"{record['role']}/{record['purpose']}"
        label = labels.get(key, key)
        _print_record(record, label=label, seen_systems=seen_systems)


def _print_schema_catalog(records: list[dict[str, Any]]) -> None:
    schemas: dict[str, dict[str, Any]] = {}
    for record in records:
        response_format = record["request"].get("response_format") or {}
        schema_payload = response_format.get("json_schema") or {}
        name = str(schema_payload.get("name") or _schema_name(record))
        schema = schema_payload.get("schema")
        if isinstance(schema, dict):
            schemas.setdefault(name, schema)

    print("## Exact JSON Schema catalog\n")
    print(
        "Each block below is the exact sanitized `response_format.json_schema.schema` "
        "sent for the captured request model. The runner appends the same JSON "
        "object to the user message after the generic typed-action instructions. "
        "Repeated requests use the same schema name and therefore the same block.\n"
    )
    for name, schema in schemas.items():
        print(f"### `{name}`\n")
        print("```json")
        print(json.dumps(schema, indent=2, sort_keys=True))
        print("```\n")


def main() -> None:
    settings = fixture_settings()
    with tempfile.TemporaryDirectory(prefix="cadence-prompt-samples-") as temp:
        root = Path(temp)

        weekly_conn = _new_world(root, "weekly.duckdb")
        run_tick(weekly_conn, 21, echo_sanity=False)
        dm_runner = AgentRunner(
            settings,
            backend=FakeLLM(dm_payloads(fire_on=WEEKLY_DATE)),
        )
        dm_agent.run_weekly_turn(weekly_conn, settings, WEEKLY_DATE, dm_runner)
        # This deterministic offer makes the conditional Sales exception turn
        # material, so the sample shows its real short briefing.
        from agentic_company.agents.account_acquisition import run_prospect_cadence

        run_prospect_cadence(weekly_conn, WEEKLY_DATE)
        weekly_runner = AgentRunner(settings, backend=FakeLLM(_weekly_payloads()))
        run_weekly_agents(
            weekly_conn,
            settings,
            WEEKLY_DATE,
            weekly_runner,
            split_finance=True,
            exception_turns=True,
        )
        weekly_records = _records(weekly_conn)

        monthly_conn = _new_world(root, "monthly.duckdb")
        run_tick(monthly_conn, 30, echo_sanity=False)
        monthly_backend = FakeLLM(dm_payloads())
        monthly_runner = AgentRunner(settings, backend=monthly_backend)
        dm_agent.run_market_brief(monthly_conn, settings, MONTHLY_DATE, monthly_runner)
        department_runner = AgentRunner(settings, backend=FakeLLM(full_payloads()))
        run_monthly_sop(monthly_conn, settings, MONTHLY_DATE, department_runner)
        # Launch reception is outside the requested cadences, but it is useful
        # to show because it is a hidden DM input to later monthly performance.
        dm_agent.set_launch_reception(
            monthly_conn, settings, MONTHLY_DATE, "SKU-0303", monthly_runner
        )
        monthly_records = _records(monthly_conn)

        quarterly_conn = _new_world(root, "quarterly.duckdb")
        _seed_quarterly_financial_history(quarterly_conn)
        quarterly_backend = FakeLLM(dm_payloads())
        quarterly_runner = AgentRunner(settings, backend=quarterly_backend)
        negotiation.run_line_reviews(
            quarterly_conn, settings, QUARTERLY_DATE, quarterly_runner
        )
        endstates.run_quarterly_check(
            quarterly_conn, settings, QUARTERLY_DATE, quarterly_runner
        )
        quarterly_records = _records(quarterly_conn)

        print("# High-fidelity model request samples\n")
        print(
            "Captured from actual `ground_truth.llm_calls.request_json` records "
            "created by the live orchestration against the deterministic fixture "
            "in `tests/fixtures.py`. The fixture is warmed with rules-only physics "
            "before each cadence. Each sample shows the exact system persona and "
            "the exact rendered user body before the runner appends the generic "
            "typed-schema suffix. The response schema is identified by its exact "
            "provider name because the large schema is already documented by the "
            "typed model and is not decision data.\n"
        )
        print(
            "To inspect a production request with no loss of fidelity, query "
            "`ground_truth.llm_calls.request_json`; the persisted JSON contains "
            "the full `messages`, `response_format`, model, and retry metadata.\n"
        )
        print("```sql")
        print(
            "SELECT sim_date, agent_role, purpose, model, "
            "json_extract(request_json, '$.messages') AS messages, "
            "json_extract(request_json, '$.response_format') AS response_format "
            "FROM ground_truth.llm_calls ORDER BY created_at;"
        )
        print("```\n")

        seen_systems: set[str] = set()
        quarterly_purposes = {
            "line_review_ask",
            "line_review_counter",
            "line_review_response",
            "line_review_ruling",
            "board_memo",
            "board_feedback",
        }
        quarterly_samples: list[dict[str, Any]] = []
        seen_purposes: set[str] = set()
        for record in quarterly_records:
            if record["purpose"] in quarterly_purposes and record["purpose"] not in seen_purposes:
                quarterly_samples.append(record)
                seen_purposes.add(record["purpose"])

        _print_group(
            "Weekly samples",
            [
                record
                for record in weekly_records
                if record["purpose"]
                in {
                    "weekly_turn",
                    "weekly_exception",
                    "weekly_finance_policy",
                    "weekly",
                    "weekly_finance_rulings",
                }
            ],
            {
                "dm/weekly_turn": "W-01 DM world turn",
                "sales/weekly_exception": "W-02 Sales exception turn",
                "finance/weekly_finance_policy": "W-04 Finance policy pass",
                "supply_chain/weekly": "W-05 Supply Chain planning",
                "marketing/weekly": "W-06 Marketing plan",
                "warehouse/weekly": "W-07 Warehouse plan",
                "finance/weekly_finance_rulings": "W-08 Finance ruling pass",
            },
            seen_systems,
        )
        _print_group(
            "Monthly samples",
            [
                record
                for record in monthly_records
                if record["purpose"] in {"market_brief", "monthly_sop", "launch_reception"}
            ],
            {
                "dm/market_brief": "M-01 DM market brief",
                "sales/monthly_sop": "M-02 Sales S&OP draft",
                "product/monthly_sop": "M-03 Product S&OP draft",
                "ceo/monthly_sop": "M-04 CEO S&OP arbitration",
                "dm/launch_reception": "D-01 DM launch reception (outside cadence)",
            },
            seen_systems,
        )
        _print_group(
            "Quarterly samples",
            quarterly_samples,
            {
                "sales/line_review_ask": "Q-01 line review — company opening",
                "dm/line_review_counter": "Q-01 line review — buyer counter",
                "sales/line_review_response": "Q-01 line review — company response",
                "dm/line_review_ruling": "Q-01 line review — buyer ruling",
                "ceo/board_memo": "Q-02 CEO board memo",
                "dm/board_feedback": "Q-03 board feedback",
            },
            seen_systems,
        )

        _print_schema_catalog(
            [
                *weekly_records,
                *monthly_records,
                *quarterly_samples,
            ]
        )

        weekly_conn.close()
        monthly_conn.close()
        quarterly_conn.close()


if __name__ == "__main__":
    main()
