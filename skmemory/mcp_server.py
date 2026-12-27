"""
SKMemory MCP Server - memory tools for AI agents via Model Context Protocol.

Tool-agnostic: works with Cursor, Claude Code CLI, Claude Desktop,
Windsurf, Aider, Cline, or any MCP client that speaks stdio.

Tools:
    memory_store       - Store a new memory (snapshot with title + content)
    memory_search      - Full-text search across memories
    memory_check_duplicate - Advisory semantic dedup check before writing
    memory_recall      - Recall a specific memory by ID
    memory_list        - List memories with optional layer/tag filters
    memory_forget      - Delete a memory by ID
    memory_promote     - Promote a memory to a higher persistence tier
    memory_consolidate - Compress a session's memories into one mid-term memory
    memory_context     - Load token-efficient context for agent injection
    memory_export      - Export all memories to a JSON backup
    memory_import      - Restore memories from a JSON backup
    memory_health      - Full health check across all backends
    memory_graph       - Graph traversal, lineage, and cluster discovery
    memory_extract     - Extract decisions/preferences/milestones from text (no storage)
    memory_save_session - Auto-extract + save memories from a conversation transcript
    memory_pre_compact - Emergency snapshot of current context before compression
    memory_remind, memory_intentions, memory_intention_done - prospective memory (owner only)

Invocation:
    python -m skmemory.mcp_server
    skmemory-mcp

Client configuration (Cursor / Claude Desktop / Claude Code CLI):
    {"mcpServers": {"skmemory": {
        "command": "skmemory-mcp"}}}
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import TextContent, Tool

from . import voice
from ._version import __version__
from .audience import READER_ENV, resolve_reader
from .backend_select import BackendInitError, requested_vector_backend, resolve_pg_dsn
from .disclosure import (
    EXPAND_DEFAULT_CHARS,
    ExpandError,
    expand_episode,
    index_row,
    sessions_dir,
)
from .hooks.sensitivity import is_sensitive
from .models import MemoryLayer
from .procedures import index_title
from .store import MemoryStore
from .tiers import tier_for_explicit_store
from .validity import superseded_by_map

logger = logging.getLogger("skmemory.mcp")

# Report skmemory's own version in serverInfo (the default is the mcp library's),
# so clients such as hermes-skmemory can check which skmemory they are talking to.
server = Server("skmemory", version=__version__)

# ---------------------------------------------------------------------------
# Shared store instance
# ---------------------------------------------------------------------------

_store: MemoryStore | None = None


def _get_store() -> MemoryStore:
    global _store
    if _store is None:
        vector = None
        graph = None
        backend_errors: dict[str, str] = {}
        # Contract (see backend_select): SKMEMORY_VECTOR_BACKEND names a backend
        # explicitly -> that backend is used or this raises BackendInitError.
        # Unset -> PGVector is the sovereign default; if it is unhealthy we run
        # on the always-on SQLite/BM25 path and say so in health.
        requested = requested_vector_backend()
        want = requested if requested is not None else "pgvector"
        if want == "pgvector":
            try:
                from .backends.pgvector_backend import PGVectorBackend

                pg = PGVectorBackend()
                health = pg.health_check()
                if health.get("ok"):
                    vector = pg
                    logger.info("mcp_server.py: vector backend = PGVectorBackend")
                    # Gap B (card dc8280a7): wire the live skmem-pg AGE graph into the
                    # graph role so forget() also cascades a DETACH DELETE to the AGE
                    # <agent>_knowledge graph. Construction is lazy (no connection
                    # here); an unavailable graph degrades gracefully.
                    try:
                        from .backends.age_backend import AGEGraphBackend

                        graph = AGEGraphBackend(dsn=resolve_pg_dsn())
                    except Exception as e:
                        logger.warning("mcp_server.py age: %s", e)
                        backend_errors["graph"] = f"AGE: {e}"
                else:
                    raise RuntimeError(f"pgvector unhealthy: {health.get('error') or health}")
            except Exception as e:
                logger.warning("mcp_server.py pgvector: %s", e)
                if requested is not None:
                    raise BackendInitError(f"pgvector backend failed to initialize: {e}") from e
                backend_errors["vector"] = f"pgvector: {e}"
        _store = MemoryStore(vector=vector, graph=graph)
        _store.backend_errors.update(backend_errors)
    return _store


# ---------------------------------------------------------------------------
# Response helpers
# ---------------------------------------------------------------------------


def _json_response(data: Any) -> list[TextContent]:
    return [TextContent(type="text", text=json.dumps(data, indent=2, default=str))]


def _error_response(message: str) -> list[TextContent]:
    return [TextContent(type="text", text=json.dumps({"error": message}))]


def _memory_dict(m: Any) -> dict:
    return m.model_dump() if hasattr(m, "model_dump") else vars(m)


def _reader_memory_dict(store: Any, m: Any, reader: str | None) -> dict:
    """``_memory_dict`` with links to memories the reader cannot see removed."""
    return _memory_dict(store.redact_links(m, reader))


_LAYER_MAP = {
    "short-term": MemoryLayer.SHORT,
    "mid-term": MemoryLayer.MID,
    "long-term": MemoryLayer.LONG,
}


# ---------------------------------------------------------------------------
# Tool definitions
# ---------------------------------------------------------------------------


@server.list_tools()
async def list_tools() -> list[Tool]:
    tools = [
        Tool(
            name="memory_store",
            description="Store a new memory in SKMemory (polaroid snapshot).",
            inputSchema={
                "type": "object",
                "properties": {
                    "title": {
                        "type": "string",
                        "description": "Short label for this memory.",
                    },
                    "content": {
                        "type": "string",
                        "description": "The full memory content.",
                    },
                    "layer": {
                        "type": "string",
                        "enum": ["short-term", "mid-term", "long-term"],
                        "description": "Memory layer (default: short-term).",
                    },
                    "tags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional tags for categorisation.",
                    },
                    "source": {
                        "type": "string",
                        "description": "Where this memory came from (default: mcp).",
                    },
                    "voice": {
                        "type": "string",
                        "enum": ["owner", "ours", "narrator", "other"],
                        "description": (
                            "Whose words or decision this is, not who saves it. 'narrator' "
                            "(default): your own note or summary. 'owner': the operator said or "
                            "decided it; needs voice_quote, their exact words, also in content. "
                            "'ours': worked out together and they agreed; needs voice_quote, the "
                            "words they agreed with. 'other': someone else; needs voice_name. A "
                            "quote that is not in the operator's message is saved as 'narrator'."
                        ),
                    },
                    "voice_quote": {
                        "type": "string",
                        "description": "The operator's exact words, checked against their message.",
                    },
                    "voice_ref": {
                        "type": "string",
                        "description": (
                            "Where they said it: 'claude:<session id>' (default: this session) "
                            "or the id of a memory holding their message."
                        ),
                    },
                    "voice_name": {
                        "type": "string",
                        "description": "Who said it, for voice 'other'.",
                    },
                },
                "required": ["title", "content"],
            },
        ),
        Tool(
            name="memory_search",
            description="Full-text search across all SKMemory layers with optional metadata filters.",
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search query."},
                    "limit": {
                        "type": "integer",
                        "description": "Max results (default: 10).",
                    },
                    "tags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Filter results to memories matching ALL specified tags.",
                    },
                    "layer": {
                        "type": "string",
                        "enum": ["short-term", "mid-term", "long-term"],
                        "description": "Filter results to a specific memory layer.",
                    },
                    "source": {
                        "type": "string",
                        "description": "Filter results by source (e.g. 'manual', 'mcp', 'claude-code-hook').",
                    },
                    "as_of": {
                        "type": "string",
                        "description": (
                            "ISO-8601 instant. Only memories valid then: valid_from (or "
                            "created_at) <= as_of and valid_to unset or > as_of. Omit for no "
                            "temporal filter (closed facts are still returned)."
                        ),
                    },
                    "reader": {
                        "type": "string",
                        "description": (
                            "Audience the results are for, e.g. '@public', '@community', "
                            "'@work-circle', '@inner-circle', '@work:<x>' or 'channel:<id>'. "
                            "Only returns memories that audience may see. Omit for the owner. "
                            "Can only narrow a SKMEMORY_READER declared for the server process."
                        ),
                    },
                    "detail": {
                        "type": "string",
                        "enum": ["full", "index"],
                        "description": (
                            "'full' (default) returns whole memories. 'index' returns one cheap "
                            "row per hit (id, title, date, rank score, short snippet, source_ref, "
                            "est_tokens vs est_tokens_full); follow with memory_recall for the "
                            "full memory or memory_expand for the raw episode."
                        ),
                    },
                },
                "required": ["query"],
            },
        ),
        Tool(
            name="memory_expand",
            description=(
                "Return the raw episode (session JSONL slice) a digest memory was made from, "
                "when its source_ref resolves to a file under this agent's sessions directory. "
                "Capped in size. Owner sessions only: raw episodes carry no audience labels."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "memory_id": {"type": "string", "description": "The digest memory's ID."},
                    "max_chars": {
                        "type": "integer",
                        "description": "Max characters returned (default 4000, hard cap 20000).",
                    },
                },
                "required": ["memory_id"],
            },
        ),
        Tool(
            name="memory_check_duplicate",
            description=(
                "Advisory pre-write duplicate check: semantically search for existing "
                "memories similar to a piece of candidate content, BEFORE storing it. "
                "Read-only — does not write, merge, or modify anything. Complements "
                "memory_store's automatic exact-hash dedup by catching near-duplicates "
                "(paraphrases, reworded notes) via embedding similarity."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "content": {
                        "type": "string",
                        "description": "Candidate content to check for near-duplicates.",
                    },
                    "threshold": {
                        "type": "number",
                        "description": "Minimum similarity 0.0-1.0 to count as a match (default: 0.73, tuned for mxbai-embed-large).",
                    },
                    "k": {
                        "type": "integer",
                        "description": "Max candidates to consider before threshold filtering (default: 5).",
                    },
                },
                "required": ["content"],
            },
        ),
        Tool(
            name="memory_recall",
            description="Recall a specific memory by its ID.",
            inputSchema={
                "type": "object",
                "properties": {
                    "memory_id": {
                        "type": "string",
                        "description": "The memory's unique ID.",
                    },
                },
                "required": ["memory_id"],
            },
        ),
        Tool(
            name="memory_history",
            description=(
                "Supersession chain through a memory, oldest first: what it replaced and "
                "what replaced it, with each record's validity window."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "memory_id": {"type": "string", "description": "Any memory in the chain."},
                },
                "required": ["memory_id"],
            },
        ),
        Tool(
            name="memory_list",
            description="List memories with optional layer and tag filters.",
            inputSchema={
                "type": "object",
                "properties": {
                    "layer": {
                        "type": "string",
                        "enum": ["short-term", "mid-term", "long-term"],
                        "description": "Filter by memory layer.",
                    },
                    "tags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Filter by tags (all must match).",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Max results (default: 50).",
                    },
                },
                "required": [],
            },
        ),
        Tool(
            name="memory_forget",
            description="Delete (forget) a memory by its ID.",
            inputSchema={
                "type": "object",
                "properties": {
                    "memory_id": {
                        "type": "string",
                        "description": "The memory's unique ID.",
                    },
                },
                "required": ["memory_id"],
            },
        ),
        Tool(
            name="memory_promote",
            description="Promote a memory to a higher persistence tier (short→mid→long).",
            inputSchema={
                "type": "object",
                "properties": {
                    "memory_id": {
                        "type": "string",
                        "description": "ID of the memory to promote.",
                    },
                    "target": {
                        "type": "string",
                        "enum": ["mid-term", "long-term"],
                        "description": "Target layer to promote to.",
                    },
                    "summary": {
                        "type": "string",
                        "description": "Optional compressed summary for the promoted memory.",
                    },
                },
                "required": ["memory_id", "target"],
            },
        ),
        Tool(
            name="memory_consolidate",
            description=("Compress a session's short-term memories into one mid-term memory."),
            inputSchema={
                "type": "object",
                "properties": {
                    "session_id": {
                        "type": "string",
                        "description": "Session identifier to consolidate.",
                    },
                    "summary": {
                        "type": "string",
                        "description": "Human/AI-written summary of the session.",
                    },
                },
                "required": ["session_id", "summary"],
            },
        ),
        Tool(
            name="memory_context",
            description=(
                "Load token-efficient memory context for agent system prompt injection. "
                "Uses tiered lazy loading: today's memories (full), yesterday (summaries), "
                "older (reference counts only). Deep details available via memory_search."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "token_budget": {
                        "type": "integer",
                        "description": (
                            "Max tokens for context (default: 4000). "
                            "Uses word_count * 1.3 approximation."
                        ),
                    },
                },
                "required": [],
            },
        ),
        Tool(
            name="memory_export",
            description="Export all memories to a dated JSON backup file.",
            inputSchema={"type": "object", "properties": {}, "required": []},
        ),
        Tool(
            name="memory_import",
            description="Restore memories from a JSON backup file.",
            inputSchema={
                "type": "object",
                "properties": {
                    "backup_path": {
                        "type": "string",
                        "description": "Absolute path to the backup JSON file.",
                    },
                },
                "required": ["backup_path"],
            },
        ),
        Tool(
            name="memory_health",
            description=("Full health check across all backends (primary, vector, graph)."),
            inputSchema={"type": "object", "properties": {}, "required": []},
        ),
        Tool(
            name="memory_graph",
            description=(
                "Graph operations: traverse connections, get lineage, find clusters, "
                "and pivot through entities or citations to related claims. Requires "
                "the AGE graph backend."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["traverse", "around", "lineage", "clusters", "related_claims"],
                        "description": "Graph operation to perform.",
                    },
                    "memory_id": {
                        "type": "string",
                        "description": "Memory ID (required for traverse/around/lineage).",
                    },
                    "depth": {
                        "type": "integer",
                        "description": "Traversal depth (default: 2, for traverse/around only).",
                    },
                    "pivot_type": {
                        "type": "string",
                        "enum": ["entity", "citation"],
                        "description": "Pivot type for related_claims.",
                    },
                    "query": {
                        "type": "string",
                        "description": "Entity or citation text for related_claims.",
                    },
                },
                "required": ["action"],
            },
        ),
        # ── Synthesis & Auto-Context ──────────────────────────────
        Tool(
            name="memory_synthesize_daily",
            description=(
                "Synthesize today's (or a given date's) memories into a single "
                "narrative entry stored in mid-term. No LLM — uses tag frequency, "
                "emotional arc, and template-based narrative."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "date": {
                        "type": "string",
                        "description": "Date to synthesize (YYYY-MM-DD). Defaults to today.",
                    },
                },
                "required": [],
            },
        ),
        Tool(
            name="memory_synthesize_dreams",
            description=(
                "Process dream-engine memories into curated narrative memories "
                "grouped by theme. Creates one mid-term memory per theme cluster."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "since": {
                        "type": "string",
                        "description": (
                            "Only process dreams after this date (YYYY-MM-DD). "
                            "Defaults to 7 days ago."
                        ),
                    },
                },
                "required": [],
            },
        ),
        Tool(
            name="memory_auto_context",
            description=(
                "Search all memory layers for context related to keywords. "
                "Runs one search per keyword (max 10), deduplicates, and ranks by fused search "
                "relevance (reciprocal-rank sum across keywords); emotional intensity is only a "
                "tiebreak. Returns results within a token budget. Background tool: it does not "
                "count as a read, so it never reinforces memories. Use this for contextual auto-search."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "keywords": {
                        "type": "string",
                        "description": "Space-separated keywords to search for.",
                    },
                    "token_budget": {
                        "type": "integer",
                        "description": "Max tokens for results (default: 2000).",
                    },
                    "reader": {
                        "type": "string",
                        "description": "Audience the results are for (see memory_search). Omit for the owner.",
                    },
                },
                "required": ["keywords"],
            },
        ),
        # ── Memory Integrity ──────────────────────────────────────
        Tool(
            name="memory_verify",
            description=(
                "Verify integrity hashes for all stored memories. "
                "Returns a report of passed, tampered, and unsealed memories. "
                "Tampered memories are flagged with CRITICAL severity."
            ),
            inputSchema={
                "type": "object",
                "properties": {},
                "required": [],
            },
        ),
        Tool(
            name="memory_audit",
            description=(
                "Show the most recent audit trail entries. "
                "The audit trail is a chain-hashed JSONL log of every "
                "store/recall/delete/tamper operation."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "last": {
                        "type": "integer",
                        "description": "Number of recent entries to return (default: 20).",
                    },
                },
                "required": [],
            },
        ),
        Tool(
            name="memory_extract",
            description=(
                "Extract decisions, preferences, milestones, problems, and emotional moments "
                "from arbitrary text using regex pattern matching. Returns the matches without "
                "storing anything — useful for previewing what auto-save would capture."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "text": {
                        "type": "string",
                        "description": "Text to extract memory-worthy moments from.",
                    },
                    "min_length": {
                        "type": "integer",
                        "description": "Minimum extracted-segment length (default: 20).",
                        "default": 20,
                    },
                },
                "required": ["text"],
            },
        ),
        Tool(
            name="memory_save_session",
            description=(
                "Auto-extract memories from a conversation transcript and store each as a "
                "short-term memory. Mirrors the Stop hook used by Claude Code's settings.json "
                "but invoked directly via MCP. Returns counts + the IDs of saved memories."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "conversation": {
                        "type": "string",
                        "description": "Full conversation transcript text.",
                    },
                    "session_id": {
                        "type": "string",
                        "description": "Session identifier (default: auto from CLAUDE_SESSION_ID env or 'mcp-session').",
                    },
                    "min_length": {
                        "type": "integer",
                        "description": "Minimum extracted-segment length (default: 100 — same as the Stop hook).",
                        "default": 100,
                    },
                    "event_at": {
                        "type": "string",
                        "description": (
                            "ISO 8601 time the conversation happened. When given, relative "
                            "dates (yesterday, next Monday) in each saved memory get the "
                            "resolved ISO date appended, in this timestamp's own offset, and "
                            "the memory's event_at is set. Absent: text is saved unchanged."
                        ),
                    },
                },
                "required": ["conversation"],
            },
        ),
        Tool(
            name="memory_pre_compact",
            description=(
                "Emergency snapshot of current conversation context before context compression. "
                "Stores the last N characters as a single short-term memory tagged 'pre-compact'. "
                "Mirrors the PreCompact hook used by Claude Code."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "context": {
                        "type": "string",
                        "description": "Current conversation context to snapshot.",
                    },
                    "session_id": {
                        "type": "string",
                        "description": "Session identifier (default: auto).",
                    },
                    "tail_chars": {
                        "type": "integer",
                        "description": "How many trailing characters to save (default: 4000).",
                        "default": 4000,
                    },
                },
                "required": ["context"],
            },
        ),
        Tool(
            name="memory_remind",
            description=(
                "Create a time intention: remember to do something at a later time. "
                "It is delivered through sk-alert by the intentions tick. Owner only."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "What to remember."},
                    "due_at": {
                        "type": "string",
                        "description": "ISO 8601 time, or 'in N days' / 'in N hours'.",
                    },
                    "channel": {"type": "string", "description": "Delivery channel hint."},
                    "interval_s": {
                        "type": "integer",
                        "description": "Repeat every N seconds (re-arms after each fire).",
                    },
                    "origin_memory_id": {
                        "type": "string",
                        "description": "Memory this reminder came from (optional).",
                    },
                },
                "required": ["title", "due_at"],
            },
        ),
        Tool(
            name="memory_intentions",
            description="List intentions, optionally by state (pending, armed, fired, done...). Owner only.",
            inputSchema={
                "type": "object",
                "properties": {"state": {"type": "string", "description": "Filter by state."}},
            },
        ),
        Tool(
            name="memory_intention_done",
            description="Mark an intention done. Owner only.",
            inputSchema={
                "type": "object",
                "properties": {"id": {"type": "string", "description": "Intention id."}},
                "required": ["id"],
            },
        ),
    ]
    for tool in tools:
        if tool.name in _READER_TOOLS:
            tool.inputSchema.setdefault("properties", {})["reader"] = _READER_PROP
    return tools


# ---------------------------------------------------------------------------
# Tool handlers
# ---------------------------------------------------------------------------


# Read tools that take an optional ``reader`` (the schema gains it below).
_READER_TOOLS = frozenset(
    {
        "memory_check_duplicate",
        "memory_recall",
        "memory_expand",
        "memory_history",
        "memory_list",
        "memory_context",
        "memory_health",
        "memory_graph",
    }
)

# Every registered tool is in exactly one class. ``call_tool`` reads this table on
# every call: owner-only tools are refused to a declared reader and a tool with no
# entry is refused to everyone. Filtered tools apply the reader in their own query.
_FILTERED = "filtered"
_OWNER_ONLY = "owner-only"
_EXEMPT = "exempt"
TOOL_READER_POLICY: dict[str, tuple[str, str]] = {
    "memory_search": (_FILTERED, ""),
    "memory_auto_context": (_FILTERED, ""),
    "memory_recall": (_FILTERED, ""),
    "memory_expand": (
        _FILTERED,
        "hidden id is not-found; a declared reader is then refused, raw episodes are unlabeled",
    ),
    "memory_history": (
        _FILTERED,
        "chain cut at the first hidden member; hidden start is not-found",
    ),
    "memory_list": (_FILTERED, ""),
    "memory_context": (_FILTERED, ""),
    "memory_graph": (_FILTERED, ""),
    "memory_health": (_FILTERED, ""),
    "memory_check_duplicate": (_FILTERED, ""),
    "memory_store": (_FILTERED, "dedup only matches memories the reader can see"),
    "memory_save_session": (_FILTERED, "dedup only matches memories the reader can see"),
    "memory_pre_compact": (_FILTERED, "dedup only matches memories the reader can see"),
    "memory_promote": (_OWNER_ONLY, "a write: a declared reader, per-call or env, is refused"),
    "memory_forget": (_OWNER_ONLY, "a delete: a declared reader, per-call or env, is refused"),
    "memory_export": (_OWNER_ONLY, ""),
    "memory_import": (_OWNER_ONLY, ""),
    "memory_consolidate": (_OWNER_ONLY, ""),
    "memory_verify": (_OWNER_ONLY, ""),
    "memory_audit": (_OWNER_ONLY, ""),
    "memory_synthesize_daily": (_OWNER_ONLY, ""),
    "memory_synthesize_dreams": (_OWNER_ONLY, ""),
    "memory_remind": (_OWNER_ONLY, "creates standing intentions that fire into hooks and alerts"),
    "memory_intentions": (_OWNER_ONLY, "intention titles are unclassified private text"),
    "memory_intention_done": (_OWNER_ONLY, "resolves intentions"),
    "memory_extract": (_EXEMPT, "pure text-in, text-out; reads no stored memory"),
}

_READER_PROP = {
    "type": "string",
    "description": (
        "Audience the results are for, e.g. '@public', '@community', '@work-circle', "
        "'@inner-circle', '@work:<x>' or 'channel:<id>'. Omit for the owner. "
        f"Can only narrow a {READER_ENV} declared for the server process."
    ),
}


def _owner_only(arguments: dict, tool: str) -> list[TextContent] | None:
    """Refuse an owner-only tool to any declared (or env-ceilinged) reader."""
    if resolve_reader(arguments.get("reader")).unrestricted:
        return None
    return _error_response(f"{tool} is owner-only and cannot be used by a declared reader")


@server.call_tool()
async def call_tool(name: str, arguments: dict) -> list[TextContent]:
    try:
        # Enforced here from the table, before any store is opened, so a tool cannot
        # ship owner-only on paper and open in code. No entry is a refusal.
        policy = TOOL_READER_POLICY.get(name)
        if policy is None:
            return _error_response(f"Unknown tool: {name}")
        if policy[0] == _OWNER_ONLY and (refused := _owner_only(arguments, name)) is not None:
            return refused

        store = _get_store()

        if name == "memory_store":
            title = arguments["title"]
            content = arguments["content"]
            layer_str = arguments.get("layer", "short-term")
            tags = arguments.get("tags", [])
            source = arguments.get("source", "mcp")
            layer = _LAYER_MAP.get(layer_str, MemoryLayer.SHORT)
            owner = resolve_reader(arguments.get("reader")).unrestricted
            tier = tier_for_explicit_store(source, owner=owner)
            # A declared reader is someone other than the operator: it cannot claim their voice.
            said = voice.check_claim(
                store,
                content,
                voice=arguments.get("voice") if owner else None,
                quote=arguments.get("voice_quote"),
                ref=arguments.get("voice_ref"),
                name=arguments.get("voice_name"),
                tier=tier,
            )
            memory = store.snapshot(
                title=title,
                content=content,
                layer=layer,
                tags=tags,
                source=source,
                source_tier=tier,
                metadata=said,
                reader=arguments.get("reader"),
            )
            out = {"memory_id": memory.id, "stored": True, **voice.voice_of(memory)}
            if "voice_claim" in said:
                out["voice_refused"] = said["voice_claim"]["why"]
            return _json_response(out)

        elif name == "memory_search":
            query = arguments["query"]
            limit = int(arguments.get("limit", 10))
            tags = arguments.get("tags") or None
            layer = arguments.get("layer") or None
            source = arguments.get("source") or None
            reader = arguments.get("reader")
            memories = store.search(
                query,
                limit=limit,
                tags=tags,
                layer=layer,
                source=source,
                record_access=True,
                reader=reader,
                as_of=arguments.get("as_of") or None,
            )
            reader = arguments.get("reader")
            # Under a reader, a superseder is named only when the reader may see
            # it: metadata.superseded_by can point at a hidden record.
            sup = {
                k: v
                for k, v in superseded_by_map(memories).items()
                if store.reader_can_see(v, reader)
            }
            rows = [
                {
                    **_reader_memory_dict(store, m, reader),
                    **voice.voice_of(m),
                    "superseded": m.id in sup,
                    "superseded_by": sup.get(m.id),
                }
                for m in memories
            ]
            if arguments.get("detail") == "index":
                rows = [
                    index_row(
                        m,
                        rank,
                        full,
                        superseded=full["superseded"],
                        superseded_by=full["superseded_by"],
                    )
                    for rank, (m, full) in enumerate(zip(memories, rows, strict=True), 1)
                ]
            degraded = getattr(store, "last_search_degraded", lambda: None)()
            if isinstance(degraded, str) and degraded:
                # Not a plain list: an empty list here would read as a true miss.
                return _json_response({"results": rows, "degraded": degraded})
            return _json_response(rows)

        elif name == "memory_history":
            chain = store.history(arguments["memory_id"], reader=arguments.get("reader"))
            if not chain:
                return _error_response(f"Memory not found: {arguments['memory_id']}")
            return _json_response(chain)

        elif name == "memory_check_duplicate":
            content = arguments["content"]
            threshold = float(arguments.get("threshold", 0.73))
            k = int(arguments.get("k", 5))
            matches = store.check_duplicate(
                content, threshold=threshold, k=k, reader=arguments.get("reader")
            )
            return _json_response(
                {
                    "duplicate_candidates": matches,
                    "possible_duplicate": len(matches) > 0,
                }
            )

        elif name == "memory_recall":
            memory_id = arguments["memory_id"]
            memory = store.recall(memory_id, reader=arguments.get("reader"))
            if memory is None:
                return _error_response(f"Memory not found: {memory_id}")
            return _json_response(_reader_memory_dict(store, memory, arguments.get("reader")))

        elif name == "memory_expand":
            memory_id = arguments["memory_id"]
            reader = arguments.get("reader")
            memory = store.recall(memory_id, reader=reader)
            if memory is None:
                return _error_response(f"Memory not found: {memory_id}")
            if not resolve_reader(reader).unrestricted:
                return _error_response(
                    "memory_expand is owner-only for declared readers: raw episodes are unlabeled"
                )
            try:
                try:
                    max_chars = int(arguments.get("max_chars", EXPAND_DEFAULT_CHARS))
                except (TypeError, ValueError):
                    return _error_response("max_chars must be an integer")
                out = expand_episode(memory.source_ref, sessions_dir(), max_chars=max_chars)
            except ExpandError as exc:
                return _error_response(str(exc))
            return _json_response({"memory_id": memory_id, **out})

        elif name == "memory_list":
            layer_str = arguments.get("layer")
            tags = arguments.get("tags")
            limit = int(arguments.get("limit", 50))
            layer = _LAYER_MAP.get(layer_str) if layer_str else None
            memories = store.list_memories(
                layer=layer, tags=tags, limit=limit, reader=arguments.get("reader")
            )
            reader = arguments.get("reader")
            return _json_response([_reader_memory_dict(store, m, reader) for m in memories])

        elif name == "memory_forget":
            memory_id = arguments["memory_id"]
            # Full forget/redaction cascade across every store, returning a
            # per-store verification report (flat, index.db, skmem-pg,
            # graph). ``deleted`` stays top-level for backward compatibility.
            report = store.forget_cascade(memory_id)
            return _json_response(report.to_dict())

        elif name == "memory_promote":
            memory_id = arguments["memory_id"]
            target_str = arguments["target"]
            summary = arguments.get("summary", "")
            target = _LAYER_MAP.get(target_str)
            if target is None:
                return _error_response(f"Invalid target layer: {target_str}")
            promoted = store.promote(memory_id, target, summary=summary)
            if promoted is None:
                return _error_response(f"Memory not found: {memory_id}")
            return _json_response(
                {
                    "promoted_id": promoted.id,
                    "source_id": memory_id,
                    "target_layer": target_str,
                }
            )

        elif name == "memory_consolidate":
            session_id = arguments["session_id"]
            summary = arguments["summary"]
            consolidated = store.consolidate_session(session_id, summary)
            return _json_response(
                {
                    "memory_id": consolidated.id,
                    "session_id": session_id,
                    "consolidated": True,
                }
            )

        elif name == "memory_context":
            token_budget = int(arguments.get("token_budget", 4000))
            context = store.load_context(max_tokens=token_budget, reader=arguments.get("reader"))
            return _json_response(context)

        elif name == "memory_export":
            path = store.export_backup()
            return _json_response({"exported": True, "path": path})

        elif name == "memory_import":
            backup_path = arguments["backup_path"]
            count = store.import_backup(backup_path)
            return _json_response({"imported": count, "path": backup_path})

        elif name == "memory_health":
            health = store.health(reader=arguments.get("reader"))
            return _json_response(health)

        elif name == "memory_graph":
            action = arguments["action"]
            reader = arguments.get("reader")
            if store.graph is None:
                return _error_response(
                    "Graph backend (AGE) not configured. "
                    "Set SKMEMORY_VECTOR_BACKEND=pgvector with a reachable skmem-pg."
                )
            if action in {"traverse", "around"}:
                mid = arguments.get("memory_id")
                if not mid:
                    return _error_response("memory_id required for traverse/around")
                depth = int(arguments.get("depth", 2))
                results = store.graph_related(mid, depth=depth, reader=reader)
                return _json_response(results)
            elif action == "lineage":
                mid = arguments.get("memory_id")
                if not mid:
                    return _error_response("memory_id required for lineage")
                chain = store.graph_lineage(mid, reader=reader)
                return _json_response(chain)
            elif action == "clusters":
                clusters = store.graph_clusters(reader=reader)
                return _json_response(clusters)
            elif action == "related_claims":
                pivot_type = arguments.get("pivot_type")
                query = arguments.get("query", "")
                if pivot_type not in {"entity", "citation"}:
                    return _error_response("pivot_type must be 'entity' or 'citation'")
                if not query:
                    return _error_response("query required for related_claims")
                if pivot_type == "entity":
                    results = store.graph.related_claims_by_entity(query)
                else:
                    results = store.graph.related_claims_by_citation(query)
                return _json_response(store.filter_graph_rows(results, reader))
            else:
                return _error_response(f"Unknown graph action: {action}")

        elif name == "memory_verify":
            from .config import SKMEMORY_HOME
            from .fortress import FortifiedMemoryStore

            fortress = FortifiedMemoryStore(
                primary=store.primary,
                use_sqlite=False,
                audit_path=SKMEMORY_HOME / "audit.jsonl",
            )
            result = fortress.verify_all()
            return _json_response(result)

        elif name == "memory_audit":
            from .config import SKMEMORY_HOME
            from .fortress import AuditLog

            n = int(arguments.get("last", 20))
            audit = AuditLog(path=SKMEMORY_HOME / "audit.jsonl")
            records = audit.tail(n)
            return _json_response(records)

        # ── Synthesis & Auto-Context tools ────────────────────
        elif name == "memory_synthesize_daily":
            from .journal import Journal
            from .synthesis import JournalSynthesizer

            date = arguments.get("date")
            synthesizer = JournalSynthesizer(store, Journal())
            memory = synthesizer.synthesize_daily(date)
            return _json_response(
                {
                    "memory_id": memory.id,
                    "title": memory.title,
                    "themes": memory.metadata.get("themes", []),
                    "memory_count": memory.metadata.get("memory_count", 0),
                }
            )

        elif name == "memory_synthesize_dreams":
            from .journal import Journal
            from .synthesis import JournalSynthesizer

            since = arguments.get("since")
            synthesizer = JournalSynthesizer(store, Journal())
            memories = synthesizer.synthesize_dreams(since)
            return _json_response(
                {
                    "synthesized": len(memories),
                    "clusters": [
                        {
                            "memory_id": m.id,
                            "title": m.title,
                            "theme": m.metadata.get("theme", ""),
                            "dream_count": m.metadata.get("dream_count", 0),
                        }
                        for m in memories
                    ],
                }
            )

        elif name == "memory_auto_context":
            keywords_str = arguments["keywords"]
            token_budget = int(arguments.get("token_budget", 2000))
            keywords = keywords_str.split()

            # Search for each keyword and collect results
            # store.search returns each keyword's hits in fused-relevance order
            # (no score is exposed), so fuse the keywords by reciprocal rank.
            seen_ids: set[str] = set()
            all_results: list[dict] = []
            rrf: dict[str, float] = {}

            # Auto-inject path: the owner never gets sensitive-tagged rows here
            # (skmemory.hooks.sensitivity); they pull them with memory_search.
            # A declared reader is already bounded by its audience scope.
            owner = resolve_reader(arguments.get("reader")).unrestricted
            for kw in keywords[:10]:  # cap at 10 keywords
                results = store.search(kw, limit=10, reader=arguments.get("reader"))
                if owner:
                    results = [m for m in results if not is_sensitive(m.tags)]
                for rank, m in enumerate(results):
                    rrf[m.id] = rrf.get(m.id, 0.0) + 1.0 / (60 + rank)
                    if m.id not in seen_ids:
                        seen_ids.add(m.id)
                        all_results.append(
                            {
                                "id": m.id,
                                "title": index_title(m),
                                "summary": m.summary or m.content[:200],
                                "layer": m.layer.value,
                                "intensity": m.emotional.intensity,
                                "tags": m.tags[:5],
                                "source": m.source,
                            }
                        )

            # Fused relevance first, emotional intensity only as a tiebreak.
            # sorted() is stable, so remaining ties keep first-seen order.
            all_results.sort(key=lambda r: (-rrf[r["id"]], -r["intensity"]))

            # Trim to token budget (estimate: title + summary per entry)
            trimmed: list[dict] = []
            used_tokens = 0
            for entry in all_results:
                text = entry["title"] + " " + entry["summary"]
                est = int(len(text.split()) * 1.3)
                if used_tokens + est > token_budget:
                    break
                used_tokens += est
                trimmed.append(entry)

            return _json_response(
                {
                    "results": trimmed,
                    "total_found": len(all_results),
                    "returned": len(trimmed),
                    "token_estimate": used_tokens,
                }
            )

        elif name == "memory_extract":
            from .extractor import extract_memories

            text = arguments["text"]
            min_length = int(arguments.get("min_length", 20))
            extracted = extract_memories(text, min_length=min_length)
            return _json_response(
                [
                    {
                        "type": e.type,
                        "content": e.content,
                        "confidence": e.confidence,
                        "source_line": e.source_line,
                    }
                    for e in extracted
                ]
            )

        elif name == "memory_save_session":
            import os

            from .extractor import extract_memories

            conversation = arguments["conversation"]
            session_id = (
                arguments.get("session_id") or os.environ.get("CLAUDE_SESSION_ID") or "mcp-session"
            )
            min_length = int(arguments.get("min_length", 100))
            if len(conversation) < min_length:
                return _json_response(
                    {
                        "extracted": 0,
                        "saved": 0,
                        "session_id": session_id,
                        "memories": [],
                        "skipped": "below_min_length",
                    }
                )
            from .dates import parse_event_at, resolve_relative_dates

            event_dt = parse_event_at(arguments.get("event_at"))
            extracted = extract_memories(conversation)
            saved_memories = []
            for mem in extracted:
                try:
                    try:
                        content = resolve_relative_dates(mem.content, event_dt)
                    except Exception as exc:  # a resolver bug must never drop a memory
                        logger.warning(
                            "memory_save_session: date resolution failed, saving original: %s",
                            exc,
                        )
                        content = mem.content
                    memory = store.snapshot(
                        title=f"[auto-{mem.type}] {mem.content[:60]}",
                        content=content,
                        **({"event_at": event_dt.isoformat()} if event_dt else {}),
                        layer=MemoryLayer.SHORT,
                        tags=["auto-extract", mem.type, f"session:{session_id}"],
                        source="mcp:memory_save_session",
                        source_tier="self-generated",
                        source_ref=f"session:{session_id}",
                        reader=arguments.get("reader"),
                        metadata={
                            "extraction_confidence": mem.confidence,
                            "extraction_type": mem.type,
                            "tool": "memory_save_session",
                        },
                    )
                    saved_memories.append(
                        {"id": memory.id, "type": mem.type, "title": memory.title}
                    )
                except Exception as exc:
                    logger.warning("memory_save_session: failed to save extracted memory: %s", exc)
            return _json_response(
                {
                    "extracted": len(extracted),
                    "saved": len(saved_memories),
                    "session_id": session_id,
                    "memories": saved_memories,
                }
            )

        elif name == "memory_pre_compact":
            import os

            context = arguments["context"]
            session_id = (
                arguments.get("session_id") or os.environ.get("CLAUDE_SESSION_ID") or "mcp-session"
            )
            tail_chars = int(arguments.get("tail_chars", 4000))
            content = context[-tail_chars:] if len(context) > tail_chars else context
            from . import hook_cli

            guard_agent = os.environ.get("SKMEMORY_AGENT") or os.environ.get("SKAGENT") or "mcp"
            guard_sid = session_id[:8]
            if hook_cli._is_flush_replay(content) or hook_cli._flush_seen(
                guard_agent, guard_sid, content
            ):
                return _json_response(
                    {
                        "skipped": "replay of an earlier flush",
                        "session_id": session_id,
                        "original_length": len(context),
                    }
                )
            # one memory per flush: never a parent plus chunk children
            _prev_min = store.decompose_min_length
            store.decompose_min_length = 10**9
            try:
                memory = store.snapshot(
                    title=f"Pre-compact session snapshot ({session_id[:8]})",
                    content=content,
                    layer=MemoryLayer.SHORT,
                    tags=["pre-compact", "auto-save", f"session:{session_id}"],
                    source="mcp:memory_pre_compact",
                    source_tier="self-generated",
                    source_ref=f"session:{session_id}",
                    reader=arguments.get("reader"),
                    metadata={
                        "tool": "memory_pre_compact",
                        "original_length": len(context),
                        "saved_length": len(content),
                    },
                )
            finally:
                store.decompose_min_length = _prev_min
            hook_cli._flush_record(guard_agent, guard_sid, content)
            return _json_response(
                {
                    "memory_id": memory.id,
                    "session_id": session_id,
                    "content_length": len(content),
                    "original_length": len(context),
                }
            )

        elif name in ("memory_remind", "memory_intentions", "memory_intention_done"):
            return _intention_tool(store, name, arguments)

        else:
            return _error_response(f"Unknown tool: {name}")

    except Exception as exc:
        logger.exception("Tool %s failed", name)
        return _error_response(str(exc))


def _intention_tool(store: Any, name: str, arguments: dict) -> list[TextContent]:
    """Owner-only intention tools. Bad input is a clear error, never a guess."""
    import uuid

    from .intentions import Intention, IntentionStore, _check_id, parse_due_at

    base = getattr(getattr(store, "primary", None), "base_path", None)
    if base is None:
        from .backends.sqlite_backend import DEFAULT_BASE_PATH as base
    ist = IntentionStore(base)
    try:
        if name == "memory_remind":
            title = " ".join(str(arguments.get("title") or "").split())
            if not title:
                return _error_response("title is required")
            if len(title) > 500:
                return _error_response("title is too long (500 characters max)")
            try:
                due = parse_due_at(arguments.get("due_at"))
                origin = arguments.get("origin_memory_id") or None
                if origin:
                    _check_id(str(origin))
                interval = arguments.get("interval_s")
                interval = int(interval) if interval not in (None, "") else None
                if interval is not None and interval < 60:
                    raise ValueError("interval_s must be at least 60 seconds")
            except (ValueError, TypeError) as e:
                return _error_response(str(e))
            i = Intention(
                id=uuid.uuid4().hex[:16],
                kind="time",
                title=title,
                due_at=due,
                channel=str(arguments.get("channel") or "inline"),
                origin_memory_id=origin,
                interval_s=interval,
            )
            ist.save(i)
            return _json_response({"id": i.id, "state": i.state, "due_at": due.isoformat()})
        if name == "memory_intentions":
            state = arguments.get("state") or None
            return _json_response([json.loads(i.model_dump_json()) for i in ist.list(state=state)])
        iid = str(arguments.get("id") or "")
        try:
            res = ist.apply(iid, "done")
        except ValueError as e:
            return _error_response(str(e))
        if res is None:
            return _error_response(f"Intention not found: {iid}")
        return _json_response({"id": iid, "state": res.state})
    finally:
        ist.close()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main() -> None:
    """Run the SKMemory MCP server on stdio transport."""
    logging.basicConfig(level=logging.WARNING, format="%(name)s: %(message)s")
    asyncio.run(_run_server())


async def _run_server() -> None:
    """Async entry point for the stdio MCP server."""
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


if __name__ == "__main__":
    main()
