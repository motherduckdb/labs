"""Runtime bridge to the upstream braintrustdata/mcp-trace-query checkout.

The benchmark's questions, answer schemas, scorer and prompt wording belong to
upstream (CC BY-NC-SA 4.0). None of it is copied into this repository: we put
the checkout on `sys.path` and import it at runtime.

    ATM_UPSTREAM  path to the checkout (default: vendor/mcp-trace-query,
                  created by `atm setup` at UPSTREAM_COMMIT)

Two stdlib-only upstream modules are used:
  * `tau2_investigation_cases` -> `cases`, `default_case_ids`, `score`
  * `tau2_mcp_run`             -> `question_prompt` (we call it, then swap the
                                  platform location line for our table)

The fixture manifest (`fixture-info.json`) supplies the archive window. The
answer key lives in `cohort.json`; only `load_answer_key` reads it, and only the
scorer (`src.scoring`) calls that.
"""

from __future__ import annotations

import importlib
import json
import os
import sys
from functools import lru_cache
from pathlib import Path
from types import ModuleType
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_UPSTREAM_DIR = REPO_ROOT / "vendor" / "mcp-trace-query"
DEFAULT_FIXTURE_DIR = REPO_ROOT / "data" / "fixture-4000"

UPSTREAM_REPO = "https://github.com/braintrustdata/mcp-trace-query.git"
UPSTREAM_COMMIT = "865985520c953390def0d9a5a0f369ce4bc89550"

EXPECTED_TRACES = 4000
EXPECTED_SPANS = 133_062

# Upstream's question_prompt() opens with one platform-specific location line.
# We render it for a source whose line names no platform object, then replace
# that first line with ours. Everything after it stays byte-identical.
_UPSTREAM_PROMPT_SOURCE = "langfuse"


def upstream_dir() -> Path:
    return Path(os.environ.get("ATM_UPSTREAM") or DEFAULT_UPSTREAM_DIR).resolve()


def _import(name: str) -> ModuleType:
    root = upstream_dir()
    if not (root / "tau2_investigation_cases.py").is_file():
        raise FileNotFoundError(
            f"Upstream mcp-trace-query checkout not found at {root}. Run `atm setup` "
            "or set ATM_UPSTREAM."
        )
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    return importlib.import_module(name)


@lru_cache(maxsize=1)
def cases_module() -> ModuleType:
    return _import("tau2_investigation_cases")


@lru_cache(maxsize=1)
def run_module() -> ModuleType:
    return _import("tau2_mcp_run")


def cases() -> dict[str, dict]:
    """{case_id: {"question": str, "schema": JSON Schema}} for every upstream case."""
    return cases_module().cases


def default_case_ids() -> tuple[str, ...]:
    """The 20 benchmark case ids, in upstream order."""
    return tuple(cases_module().default_case_ids)


def upstream_score(case_id: str, found: Any, answer_key: dict) -> bool:
    return bool(cases_module().score(case_id, found, answer_key))


def location_line(database: str) -> str:
    return f"The support data is in the MotherDuck table {database}.main.spans."


def question_prompt(database: str, window: dict, question: str) -> str:
    """Upstream's question prompt with the location line pointing at our table."""
    rendered = run_module().question_prompt(
        _UPSTREAM_PROMPT_SOURCE,
        {"from": window["from"], "to": window["to"]},
        question,
    )
    _, sep, rest = rendered.partition("\n")
    if not sep:
        raise ValueError("Upstream question_prompt() no longer starts with a location line.")
    return f"{location_line(database)}\n{rest}"


def load_fixture_manifest(fixture_dir: Path = DEFAULT_FIXTURE_DIR) -> dict:
    """`fixture-info.json` written by upstream `pnpm fixture ... prepare`.

    Fields relied on: from, to (archive window, ISO-8601 UTC), traces, spans.
    """
    path = Path(fixture_dir) / "fixture-info.json"
    if not path.is_file():
        raise FileNotFoundError(f"{path} not found. Run `atm setup` to build the fixture.")
    manifest = json.loads(path.read_text())
    for key in ("from", "to", "traces", "spans"):
        if key not in manifest:
            raise ValueError(f"{path} is missing {key!r}")
    return manifest


def load_answer_key(fixture_dir: Path = DEFAULT_FIXTURE_DIR) -> dict:
    """The oracle answers from `cohort.json`. For the scorer only.

    Never pass the result (or anything derived from it) into a prompt, guide,
    tool output, watch output or log line.
    """
    path = Path(fixture_dir) / "cohort.json"
    if not path.is_file():
        raise FileNotFoundError(f"{path} not found. Run `atm setup` to build the cohort.")
    key = json.loads(path.read_text()).get("answer_key")
    if not isinstance(key, dict):
        raise TypeError(f"{path} has no answer_key object")
    return key
