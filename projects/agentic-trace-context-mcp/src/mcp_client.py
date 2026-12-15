"""Async MotherDuck context-MCP client.

The single transport seam between the agent (and the guides migration) and the
MotherDuck MCP server. Adapted from agentic-sql-context-mcp's client: the same
allowlist, write gate, read-only `query` guard, argument injection,
`list_columns` name normalization and payload-failure detection, minus that
project's share attachment and private-schema filtering.

Arms are enforced here as well as in the agent's tool list:
  * baseline -> list_tables, list_columns, query
  * guides   -> the same plus list_guides, get_guide, confined to the guide
                topic prefix (list_guides topics under `<prefix>/`, get_guide
                only for uuids this session has listed)

Self-contained: stdlib + `mcp` + `duckdb` (for the SQL tokenizer).
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import duckdb
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

DEFAULT_BASE_URL = "https://api.motherduck.com"
DEFAULT_DATABASE = "tau2_traces"

DATA_TOOLS = frozenset({"list_tables", "list_columns", "query"})
GUIDE_READ_TOOLS = frozenset({"list_guides", "get_guide"})

# What the agent may call, per arm. Mirrors agent.ARM_TOOLS (minus submit_answer,
# which is local) — keep them in sync.
ARM_MCP_TOOLS: dict[str, frozenset[str]] = {
    "baseline": DATA_TOOLS,
    "guides": DATA_TOOLS | GUIDE_READ_TOOLS,
}

# Guide WRITES — used only by the guides migration (allow_write=True), never on
# the agent path.
GUIDE_WRITE_TOOLS = frozenset({"create_guide", "update_guide", "update_guide_metadata"})

ALLOWED_TOOLS = DATA_TOOLS | GUIDE_READ_TOOLS | GUIDE_WRITE_TOOLS

# Tools whose HTTP-200 response can carry `{"success": false}` at payload level.
SUCCESS_FIELD_TOOLS = GUIDE_WRITE_TOOLS

_GUIDE_TOPIC_CHARSET = re.compile(r"^[A-Za-z0-9._/-]+$")
_DB_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _read_only_violation(sql: str) -> str | None:
    """Return an error string if `sql` contains a non-read-only statement.

    Defense in depth over a read-scoped token: every statement must parse as
    SELECT or plain EXPLAIN. Unparseable SQL passes through so the server can
    return its actionable syntax error.
    """
    if not isinstance(sql, str) or not sql.strip():
        return None
    try:
        statements = duckdb.extract_statements(sql)
    except duckdb.Error:
        return None
    allowed_types = {duckdb.StatementType.SELECT, duckdb.StatementType.EXPLAIN}
    for statement in statements:
        if statement.type not in allowed_types:
            return (
                f"Refused: this path is read-only, but the SQL leads with "
                f"'{statement.type.name}'. Only read queries (SELECT / WITH / …) are permitted."
            )
        if statement.type == duckdb.StatementType.EXPLAIN and re.search(
            r"\bANALY[SZ]E\b", statement.query, re.IGNORECASE
        ):
            return (
                "Refused: EXPLAIN ANALYZE executes its child statement and is not "
                "permitted on this read-only path. Use plain EXPLAIN."
            )
    return None


def mcp_url() -> str:
    """The MCP endpoint URL: MOTHERDUCK_API_URL (or the default base) + /mcp."""
    base = os.environ.get("MOTHERDUCK_API_URL") or DEFAULT_BASE_URL
    return base.rstrip("/") + "/mcp"


@dataclass
class MCPResult:
    """Result of a single MCP tool call.

    text: JSON of structuredContent when present, else the joined text blocks.
    is_error: MCP isError, or a payload-level success:false for write tools.
    rows: positional rows (query), column list (list_columns), or table list.
    """

    text: str
    is_error: bool
    rows: list | None
    # UTF-8 bytes of the content blocks the server returned (upstream's measure);
    # None for results refused locally, which never reach the server.
    wire_bytes: int | None = None

    @property
    def local(self) -> bool:
        return self.wire_bytes is None

    @property
    def nbytes(self) -> int:
        return self.wire_bytes or 0


def payload_bytes(content: Any) -> int:
    """Response size as upstream counts it: text blocks' UTF-8 bytes, else compact JSON."""
    if content is None:
        return 0
    if isinstance(content, str):
        return len(content.encode())
    if isinstance(content, list):
        total = 0
        for block in content:
            text = block.get("text") if isinstance(block, dict) else getattr(block, "text", None)
            total += payload_bytes(text if text is not None else "")
        return total
    return len(json.dumps(content, ensure_ascii=False, separators=(",", ":")).encode())


def _guide_write_violation(name: str, args: dict) -> str | None:
    if name == "create_guide":
        required = ("title", "content")
    elif name == "update_guide":
        required = ("uuid", "content")
    else:
        required = ("uuid",)
    for field in required:
        value = args.get(field)
        if not isinstance(value, str) or not value.strip():
            return f"{name} requires a non-empty string `{field}` argument."
    topic = args.get("topic")
    if topic is not None:
        if not isinstance(topic, str) or not topic:
            return f"{name} `topic` must be a non-empty string when provided."
        if any(seg in ("", ".", "..") for seg in topic.split("/")):
            return f"{name} topic may not contain empty, '.' or '..' segments (got '{topic}')."
        if not _GUIDE_TOPIC_CHARSET.match(topic):
            return f"{name} topic must be plain [A-Za-z0-9._/-] characters (got '{topic}')."
    return None


def _sanitize_guide_args(args: dict) -> dict:
    """Drop empty-string / None values models pad optional fields with."""
    return {k: v for k, v in args.items() if v != "" and v is not None}


def _detect_payload_failure(name: str, text: str) -> tuple[bool, str | None]:
    if name not in SUCCESS_FIELD_TOOLS:
        return (False, None)
    trimmed = text.strip()
    if not trimmed.startswith(("{", "[")):
        return (False, None)
    try:
        parsed = json.loads(trimmed)
    except (ValueError, TypeError):
        return (False, None)
    for item in parsed if isinstance(parsed, list) else [parsed]:
        if isinstance(item, dict) and item.get("success") is False:
            error, message = item.get("error"), item.get("message")
            msg = error if isinstance(error, str) else message if isinstance(message, str) else None
            return (True, msg or "Tool reported success: false")
    return (False, None)


class MCPSession:
    """A thin wrapper over an initialized `mcp` ClientSession.

    `agent_tools` is the set of read tools this session will dispatch without
    `allow_write`; anything else is refused. `guide_prefix` confines guide reads
    to one topic tree.
    """

    def __init__(
        self,
        session: Any,
        database: str | None = None,
        agent_tools: frozenset[str] = ARM_MCP_TOOLS["guides"],
        guide_prefix: str | None = None,
    ) -> None:
        self._session = session
        db = database or os.environ.get("MD_DATABASE") or DEFAULT_DATABASE
        if not _DB_IDENTIFIER.match(db):
            raise ValueError(
                f"Invalid database identifier {db!r}: expected a plain [A-Za-z_][A-Za-z0-9_]* slug."
            )
        self._database = db
        self._agent_tools = frozenset(agent_tools)
        self._guide_prefix = guide_prefix.rstrip("/") if guide_prefix else None
        self._listed_guide_uuids: set[str] = set()

    @property
    def database(self) -> str:
        return self._database

    def _guide_topic_violation(self, topic: Any) -> str | None:
        if self._guide_prefix is None:
            return None
        if topic is None:
            return (
                f"Refused: pass a topic. This benchmark's guides live under "
                f"'{self._guide_prefix}/<topic>'."
            )
        if not isinstance(topic, str) or not (
            topic == self._guide_prefix or topic.startswith(self._guide_prefix + "/")
        ):
            return f"Refused: only topics under '{self._guide_prefix}/' are available here."
        return None

    async def call_tool(self, name: str, args: dict, *, allow_write: bool = False) -> MCPResult:
        """Dispatch one MCP tool call and pack the result.

        Guardrail violations come back as `is_error=True` results (not
        exceptions) so the model can read the message and retry.
        """
        if name not in ALLOWED_TOOLS:
            raise ValueError(f'Tool "{name}" is not in the allowed tool set')
        if name in GUIDE_WRITE_TOOLS:
            if not allow_write:
                raise ValueError(f'Tool "{name}" is a guide-write tool and is not permitted here.')
        elif name not in self._agent_tools:
            raise ValueError(f'Tool "{name}" is not available in this session.')

        call_args = dict(args)
        if name in ("query", "list_tables"):
            call_args["database"] = self._database
        elif name in GUIDE_READ_TOOLS:
            call_args = _sanitize_guide_args(call_args)

        if name == "list_guides":
            violation = self._guide_topic_violation(call_args.get("topic"))
            if violation:
                return MCPResult(text=violation, is_error=True, rows=None)
        if (
            name == "get_guide"
            and self._guide_prefix is not None
            and call_args.get("uuid") not in self._listed_guide_uuids
        ):
            return MCPResult(
                text=(
                    "Refused: get_guide takes a uuid copied from a list_guides result "
                    "in this session."
                ),
                is_error=True,
                rows=None,
            )

        if name == "list_columns":
            normalized = await self._normalize_list_columns_args(call_args)
            if isinstance(normalized, MCPResult):
                return normalized
            call_args = normalized

        if name == "query":
            violation = _read_only_violation(call_args.get("sql", ""))
            if violation is not None:
                return MCPResult(text=violation, is_error=True, rows=None)

        if name in GUIDE_WRITE_TOOLS:
            violation = _guide_write_violation(name, call_args)
            if violation is not None:
                return MCPResult(text=violation, is_error=True, rows=None)

        result = await self._session.call_tool(name, call_args)
        is_error = getattr(result, "isError", False) is True
        wire_bytes = payload_bytes(getattr(result, "content", None))

        structured = getattr(result, "structuredContent", None)
        if structured is not None:
            text = json.dumps(structured)
            if isinstance(structured, dict) and name == "list_columns":
                rows = structured.get("columns")
            elif isinstance(structured, dict) and name == "list_tables":
                rows = [*structured.get("tables", []), *structured.get("views", [])]
            else:
                rows = structured.get("rows") if isinstance(structured, dict) else None
        else:
            text = _join_content_text(getattr(result, "content", None))
            rows = None

        if (
            name == "list_guides"
            and isinstance(structured, dict)
            and isinstance(structured.get("guides"), list)
        ):
            self._listed_guide_uuids.update(
                str(guide["uuid"])
                for guide in structured["guides"]
                if isinstance(guide, dict)
                and guide.get("uuid")
                and (
                    self._guide_prefix is None
                    # list_guides is already confined to the prefix; also drop any
                    # entry the server labels with a topic outside it.
                    or not guide.get("topic")
                    or str(guide["topic"]).startswith(self._guide_prefix + "/")
                    or guide["topic"] == self._guide_prefix
                )
            )

        failed, message = _detect_payload_failure(name, text)
        if failed:
            is_error = True
            text = f"Tool reported failure: {message}\n\n{text}"
        return MCPResult(text=text, is_error=is_error, rows=rows, wire_bytes=wire_bytes)

    async def _normalize_list_columns_args(self, args: dict) -> dict | MCPResult:
        """Accept `table`, `schema.table` or `database.schema.table`."""
        raw_table = args.get("table")
        if not isinstance(raw_table, str) or not raw_table.strip():
            return MCPResult(text="list_columns requires a non-empty table name.", is_error=True, rows=None)
        parts = [part.strip().strip('"') for part in raw_table.split(".")]
        if not 1 <= len(parts) <= 3 or any(not _DB_IDENTIFIER.fullmatch(p) for p in parts):
            return MCPResult(
                text="Invalid table name. Use table, schema.table, or database.schema.table.",
                is_error=True,
                rows=None,
            )
        normalized = dict(args)
        normalized["database"] = self._database
        if len(parts) == 3:
            if parts[0].casefold() != self._database.casefold():
                return MCPResult(
                    text=f"Refused: this session exposes only database {self._database!r}.",
                    is_error=True,
                    rows=None,
                )
            normalized["schema"], normalized["table"] = parts[1], parts[2]
        elif len(parts) == 2:
            normalized["schema"], normalized["table"] = parts
        else:
            normalized["table"] = parts[0]
            normalized.setdefault("schema", "main")
        return normalized


def _join_content_text(content: Any) -> str:
    if not isinstance(content, list):
        return json.dumps(content, default=str)
    parts: list[str] = []
    for block in content:
        if getattr(block, "type", None) == "text":
            parts.append(getattr(block, "text", "") or "")
        else:
            dump = getattr(block, "model_dump", None)
            parts.append(json.dumps(dump() if callable(dump) else block, default=str))
    return "\n".join(parts)


@asynccontextmanager
async def create_mcp_session(
    session_hint: str | None = None,
    database: str | None = None,
    agent_tools: frozenset[str] = ARM_MCP_TOOLS["guides"],
    guide_prefix: str | None = None,
) -> AsyncIterator[MCPSession]:
    """Open an authenticated MCP session (streamable HTTP, MOTHERDUCK_TOKEN bearer)."""
    token = os.environ.get("MOTHERDUCK_TOKEN")
    if not token:
        raise RuntimeError("MOTHERDUCK_TOKEN is not set.")
    url = mcp_url()
    if session_hint:
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}session_name={quote(str(session_hint), safe='')}"
    headers = {"Authorization": f"Bearer {token}"}
    async with (
        streamablehttp_client(url, headers=headers) as (read_stream, write_stream, _),
        ClientSession(read_stream, write_stream) as session,
    ):
        await session.initialize()
        yield MCPSession(
            session,
            database=database,
            agent_tools=agent_tools,
            guide_prefix=guide_prefix,
        )


async def call_tool_write(session: MCPSession, name: str, args: dict) -> MCPResult:
    """Migration-only helper: invoke a guide-write tool with the write gate open."""
    return await session.call_tool(name, args, allow_write=True)
