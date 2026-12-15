"""`atm setup`: the upstream harness, the τ²-bench exports, the cohort and fixture.

Mirrors upstream README steps 1–2 (install; download and prepare the data),
with the data written under this project's `data/` instead of the checkout's:

  1. clone braintrustdata/mcp-trace-query at UPSTREAM_COMMIT into vendor/
  2. `uv sync --locked --python 3.11` and `pnpm install --frozen-lockfile` there
  3. `download_dataset.py data/exports`                       (~604 MB, verified)
  4. `tau2_cohort.py data/exports data/fixture-4000 --traces 4000`
  5. anchor = now - 1 day (UTC), saved to anchor.txt, then
     `pnpm fixture data/exports data/fixture-4000 <anchor> prepare`

Idempotent: each step is skipped when its output already exists. The anchor in
an existing anchor.txt is reused so a rebuilt fixture keeps the same window.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from src.upstream import DEFAULT_FIXTURE_DIR, UPSTREAM_COMMIT, UPSTREAM_REPO, upstream_dir

REPO_ROOT = Path(__file__).resolve().parents[1]
EXPORTS_DIR = REPO_ROOT / "data" / "exports"
EXPECTED_EXPORTS = 26


def _env() -> dict:
    # Our own `uv run` exports VIRTUAL_ENV; drop it so upstream's uv uses its venv.
    env = {k: v for k, v in os.environ.items() if k not in ("VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT")}
    env["NODE_OPTIONS"] = "--max-old-space-size=4096"
    return env


def _run(cmd: list[str], cwd: Path, log: Callable[[str], None]) -> None:
    log("$ " + " ".join(cmd))
    subprocess.run(cmd, cwd=cwd, env=_env(), check=True)


def _need(*bins: str) -> None:
    missing = [b for b in bins if shutil.which(b) is None]
    if missing:
        raise RuntimeError(f"missing required tools on PATH: {', '.join(missing)}")


def run_setup(
    *,
    fixture_dir: Path = DEFAULT_FIXTURE_DIR,
    exports_dir: Path = EXPORTS_DIR,
    log: Callable[[str], None] = print,
) -> dict:
    """Run every setup step that has not been done yet. Returns step -> status."""
    _need("git", "uv", "pnpm", "node")
    up = upstream_dir()
    status: dict[str, str] = {}

    # 1. clone at the pinned commit
    if not (up / ".git").is_dir():
        up.parent.mkdir(parents=True, exist_ok=True)
        _run(["git", "clone", "-q", UPSTREAM_REPO, str(up)], REPO_ROOT, log)
        _run(["git", "-c", "advice.detachedHead=false", "checkout", "-q", UPSTREAM_COMMIT], up, log)
        status["clone"] = "done"
    else:
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=up, text=True).strip()
        if head != UPSTREAM_COMMIT:
            raise RuntimeError(
                f"{up} is at {head}, not the pinned {UPSTREAM_COMMIT}. Check out the pinned "
                "commit (or remove the checkout) and rerun."
            )
        status["clone"] = "skipped"

    # 2. upstream environments
    if not (up / ".venv").is_dir():
        _run(["uv", "sync", "--locked", "--python", "3.11"], up, log)
        status["uv sync"] = "done"
    else:
        status["uv sync"] = "skipped"
    if not (up / "node_modules").is_dir():
        _run(["pnpm", "install", "--frozen-lockfile"], up, log)
        status["pnpm install"] = "done"
    else:
        status["pnpm install"] = "skipped"

    # 3. dataset (download_dataset.py itself skips verified files)
    if len(list(exports_dir.glob("*.json"))) < EXPECTED_EXPORTS:
        _run(["uv", "run", "python", "download_dataset.py", str(exports_dir)], up, log)
        status["download"] = "done"
    else:
        status["download"] = "skipped"

    # 4. cohort + answer key
    if not (fixture_dir / "cohort.json").is_file():
        _run(
            ["uv", "run", "python", "tau2_cohort.py", str(exports_dir), str(fixture_dir),
             "--traces", "4000"],
            up,
            log,
        )
        status["cohort"] = "done"
    else:
        status["cohort"] = "skipped"

    # 5. anchor + fixture
    anchor_path = fixture_dir / "anchor.txt"
    if not (fixture_dir / "fixture.jsonl").is_file():
        if anchor_path.is_file() and anchor_path.read_text().strip():
            anchor = anchor_path.read_text().strip()
        else:
            anchor = (datetime.now(UTC) - timedelta(days=1)).isoformat()
        _run(["pnpm", "fixture", str(exports_dir), str(fixture_dir), anchor, "prepare"], up, log)
        anchor_path.write_text(anchor + "\n")
        status["fixture"] = "done"
    else:
        status["fixture"] = "skipped"
    return status
