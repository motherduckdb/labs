"""Publish `context/guides/*.md` as MotherDuck guides (the guides arm's context).

Each guide file carries YAML frontmatter:

    ---
    title: Reading message spans
    description: One line saying what the guide covers and when to read it.
    topic: schema            # suffix; published under <prefix>/schema
    ---
    <markdown body>

and is published as

    topic       = f"{prefix}/{frontmatter.topic}"   # prefix: TRACE_GUIDES_PREFIX or "trace-query"
    title       = frontmatter.title
    description = frontmatter.description
    content     = body
    access      = TRACE_GUIDES_ACCESS (default "user")
    external_id = file stem                        # traceability only, not dedup

Idempotency comes from a committed lockfile, `guides.lock.json`, mapping each
file stem to the uuid the server minted (adapted from agentic-sql-context-mcp):
a known uuid is refreshed with update_guide + update_guide_metadata; an
unknown stem is created and its uuid written to the lock immediately (atomic
replace). A locked uuid the server reports missing is recreated. A lock made
for a different prefix is refused rather than moving those guides.

The guides are never given the answer key; this module reads only the guide
files.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

import yaml

from src.mcp_client import create_mcp_session

REPO_ROOT = Path(__file__).resolve().parents[1]
GUIDES_DIR = REPO_ROOT / "context" / "guides"
LOCKFILE_PATH = REPO_ROOT / "guides.lock.json"

DEFAULT_PREFIX = "trace-query"
DEFAULT_ACCESS = "user"

_FRONTMATTER = re.compile(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", re.DOTALL)
_TOPIC_SUFFIX = re.compile(r"^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*$")


@dataclass(frozen=True)
class Guide:
    id: str  # file stem
    title: str
    description: str
    topic: str  # suffix (without prefix)
    body: str


def guides_prefix(prefix: str | None = None) -> str:
    return (prefix or os.environ.get("TRACE_GUIDES_PREFIX") or DEFAULT_PREFIX).rstrip("/")


def parse_guide(path: Path) -> Guide:
    match = _FRONTMATTER.match(path.read_text())
    if not match:
        raise ValueError(f"guide {path} is missing YAML frontmatter")
    meta = yaml.safe_load(match.group(1)) or {}
    if not isinstance(meta, dict):
        raise TypeError(f"guide {path} frontmatter is not a mapping")
    missing = [k for k in ("title", "description", "topic") if not str(meta.get(k) or "").strip()]
    if missing:
        raise ValueError(f"guide {path} frontmatter is missing {missing}")
    topic = str(meta["topic"]).strip().strip("/")
    if not _TOPIC_SUFFIX.match(topic) or any(seg in (".", "..") for seg in topic.split("/")):
        raise ValueError(f"guide {path} has an invalid topic {topic!r}")
    body = match.group(2).strip()
    if not body:
        raise ValueError(f"guide {path} has an empty body")
    return Guide(
        id=path.stem,
        title=str(meta["title"]).strip(),
        description=str(meta["description"]).strip(),
        topic=topic,
        body=body,
    )


def load_guides(guides_dir: Path = GUIDES_DIR) -> list[Guide]:
    """Every guide file in `guides_dir` (README.md excluded), sorted by stem."""
    if not guides_dir.is_dir():
        return []
    return [
        parse_guide(p)
        for p in sorted(guides_dir.glob("*.md"))
        if p.name.lower() != "readme.md"
    ]


def topic_map(guides: list[Guide], prefix: str) -> list[tuple[str, list[str]]]:
    """[(full topic, [titles])] in first-seen order, for the guides arm's prompt."""
    topics: dict[str, list[str]] = {}
    for g in guides:
        topics.setdefault(f"{prefix}/{g.topic}", []).append(g.title)
    return list(topics.items())


def load_lock(path: Path = LOCKFILE_PATH) -> tuple[dict, str | None]:
    if not path.exists():
        return {}, None
    try:
        data = json.loads(path.read_text())
    except (ValueError, OSError):
        return {}, None
    if not isinstance(data, dict):
        return {}, None
    raw = data.get("guides")
    guides = {k: v for k, v in raw.items() if isinstance(v, dict)} if isinstance(raw, dict) else {}
    prefix = data.get("generated_for_prefix")
    return guides, prefix if isinstance(prefix, str) else None


def write_lock(lock: dict, prefix: str, path: Path = LOCKFILE_PATH) -> None:
    payload = {"generated_for_prefix": prefix, "guides": {k: lock[k] for k in sorted(lock)}}
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, path)


def unpublished(guides: list[Guide], prefix: str, path: Path = LOCKFILE_PATH) -> list[str]:
    """Guide ids that are not in the lock (or locked under another topic/prefix)."""
    lock, recorded = load_lock(path)
    if recorded is not None and recorded != prefix:
        return [g.id for g in guides]
    return [
        g.id
        for g in guides
        if not (lock.get(g.id) or {}).get("uuid")
        or (lock.get(g.id) or {}).get("topic") != f"{prefix}/{g.topic}"
    ]


def _parse_created_uuid(text: str) -> str | None:
    try:
        parsed = json.loads(text)
    except (ValueError, TypeError):
        return None
    guide = parsed.get("guide") if isinstance(parsed, dict) else None
    uuid = guide.get("id") if isinstance(guide, dict) else None
    return uuid if isinstance(uuid, str) and uuid else None


_NOT_FOUND_MARKERS = ("not found", "does not exist", "no such guide", "404", "unknown guide")


def _looks_like_not_found(text: str | None) -> bool:
    return bool(text) and any(m in text.lower() for m in _NOT_FOUND_MARKERS)


async def publish_all(
    prefix: str | None = None,
    access: str | None = None,
    dry_run: bool = False,
    guides_dir: Path = GUIDES_DIR,
    lockfile_path: Path = LOCKFILE_PATH,
) -> list[dict]:
    """Create or update every guide. Returns one record per guide:
    {id, topic, uuid, action (created/updated/failed/planned), error, warning}."""
    prefix = guides_prefix(prefix)
    access = access or os.environ.get("TRACE_GUIDES_ACCESS") or DEFAULT_ACCESS
    guides = load_guides(guides_dir)
    lockfile_existed = lockfile_path.exists()
    lock, recorded_prefix = load_lock(lockfile_path)
    if lock and recorded_prefix is not None and recorded_prefix != prefix:
        raise RuntimeError(
            f"{lockfile_path.name} was generated for prefix '{recorded_prefix}', but '{prefix}' "
            f"was requested. Reusing these uuids would move the existing guides. Use --prefix "
            f"{recorded_prefix}, or remove the lockfile to publish a fresh set."
        )

    def topic_of(g: Guide) -> str:
        return f"{prefix}/{g.topic}"

    if dry_run:
        return [
            {"id": g.id, "topic": topic_of(g), "uuid": (lock.get(g.id) or {}).get("uuid"),
             "action": "planned", "error": None, "warning": None}
            for g in guides
        ]

    results: list[dict] = []
    try:
        async with create_mcp_session(session_hint="guides-load") as session:

            async def create(g: Guide, record: dict) -> None:
                created = await session.call_tool(
                    "create_guide",
                    {"title": g.title, "content": g.body, "description": g.description,
                     "topic": topic_of(g), "access": access, "external_id": g.id},
                    allow_write=True,
                )
                if created.is_error:
                    record.update(action="failed", error=created.text)
                    return
                new_uuid = _parse_created_uuid(created.text)
                if not new_uuid:
                    record.update(
                        action="failed",
                        error=f"create_guide returned no guide.id: {created.text[:200]}",
                    )
                    return
                record.update(uuid=new_uuid, action="created")
                lock[g.id] = {"uuid": new_uuid, "topic": topic_of(g), "title": g.title,
                              "access": access}
                write_lock(lock, prefix, lockfile_path)

            for g in guides:
                existing = lock.get(g.id) or {}
                known_uuid = existing.get("uuid")
                record: dict = {"id": g.id, "topic": topic_of(g), "uuid": known_uuid,
                                "action": None, "error": None, "warning": None}
                try:
                    if not known_uuid:
                        await create(g, record)
                    else:
                        body = await session.call_tool(
                            "update_guide",
                            {"uuid": known_uuid, "content": g.body, "external_id": g.id},
                            allow_write=True,
                        )
                        if body.is_error and _looks_like_not_found(body.text):
                            record["warning"] = f"locked uuid {known_uuid} not found; recreated"
                            await create(g, record)
                        elif body.is_error:
                            record.update(action="failed", error=body.text)
                        else:
                            meta = await session.call_tool(
                                "update_guide_metadata",
                                {"uuid": known_uuid, "title": g.title,
                                 "description": g.description, "topic": topic_of(g)},
                                allow_write=True,
                            )
                            if meta.is_error:
                                record.update(action="failed", error=meta.text)
                            else:
                                record["action"] = "updated"
                            locked_access = existing.get("access") or access
                            if access != locked_access:
                                record["warning"] = (
                                    f"access change '{locked_access}' -> '{access}' not applied "
                                    "(update tools don't set access); recreate the guide to change it."
                                )
                            lock[g.id] = {"uuid": known_uuid, "topic": topic_of(g),
                                          "title": g.title, "access": locked_access}
                except Exception as exc:  # noqa: BLE001 — record, keep publishing.
                    record.update(action="failed", error=f"{type(exc).__name__}: {exc}")
                results.append(record)
    finally:
        if lock or lockfile_existed:
            write_lock(lock, prefix, lockfile_path)
    return results


def publish_all_sync(
    prefix: str | None = None, access: str | None = None, dry_run: bool = False
) -> list[dict]:
    return asyncio.run(publish_all(prefix=prefix, access=access, dry_run=dry_run))
