"""
SKMemory CLI - command-line interface for memory operations.

Usage:
    skmemory snapshot "Title" "Content" --tags love,cloud9 --intensity 9.0
    skmemory recall <memory-id>
    skmemory search "that moment we connected"
    skmemory list --layer long-term --tags seed
    skmemory import-seeds [--seed-dir ~/.skcapstone/agent/{agent}/seeds]
    skmemory promote <memory-id> --to mid-term --summary "..."
    skmemory sweep                # Auto-promote all qualifying memories
    skmemory sweep --dry-run      # Preview what would be promoted
    skmemory sweep --daemon       # Run continuously every 6 hours
    skmemory consolidate <session-id> --summary "..."
    skmemory soul show | soul set-name "Lumina" | soul add-relationship ...
    skmemory journal write "Session title" --moments "..." --intensity 9.0
    skmemory journal read [--last 5]
    skmemory ritual               # The full rehydration ceremony
    skmemory steelman "proposition"  # Run the steel man collider
    skmemory steelman install /path/to/seed.json
    skmemory steelman verify-soul   # Verify identity claims
    skmemory health
"""

from __future__ import annotations

import glob
import json
import logging
import os
import sys
from collections import Counter
from pathlib import Path

import click

from . import __version__, voice
from .ai_client import AIClient
from .audience import resolve_reader
from .backend_select import BackendInitError, enabled_vector_backends, resolve_pg_dsn
from .models import EmotionalSnapshot, MemoryLayer, MemoryRole
from .store import MemoryStore

logger = logging.getLogger("skmemory.cli")


def _echo_import_skips(store) -> None:
    """Say out loud when a restore dropped records.

    `import_backup` returns only the SUCCESS count, so "Restored 850 memories"
    was printed for a 1000-record backup with no hint that 150 were skipped.
    A partial restore that looks like a complete one is the whole problem.
    """
    report = getattr(getattr(store, "primary", None), "last_import_report", None)
    if not isinstance(report, dict):
        return
    skipped = report.get("skipped") or 0
    if not skipped:
        return
    click.echo(
        f"WARNING: skipped {skipped} of {report.get('attempted')} record(s) "
        "(unparseable or refused); this restore is PARTIAL",
        err=True,
    )
    for line in (report.get("skipped_detail") or [])[:5]:
        click.echo(f"  skipped: {line}", err=True)


def _env_pins_embed_endpoint() -> bool:
    """True when the per-node env already names the embed endpoint(s).

    A yaml ``embed_url`` is a SHARED value: the agent home is one Syncthing
    folder, so it cannot carry anything node-specific. Same reasoning as the
    DSN precedence below it, and the agent yamls say so themselves:

        "SKMEMORY_EMBED_URL / SKMEMORY_EMBED_URLS in the env OVERRIDE this
         file. A node with no local ollama gets its answer from the failover
         list, not from here."

    Both of those sentences were FALSE. The yaml value was passed through
    unconditionally, and an explicit ``embed_url`` collapses the backend's
    endpoint list to that one URL (see PGVectorBackend.__init__), so a single
    shared line both beat the env and disabled per-node failover entirely.

    Observed 2026-10-20: one agent's yaml pinned node-local ollama, which on
    this box is CPU only and took 53.8s to 120.1s per embed against a 15s
    timeout, while the env listed two endpoints that answered in 0.32s and
    10.5s. The fast ones were never tried. A sibling agent pinned a host that
    had been down for 26 days as its ONLY endpoint, so it could not embed at
    all. In both cases the env was already correct.

    Now the env wins, which is what the file always claimed.
    """
    import os  # local, matching this module's convention

    return bool(
        (os.environ.get("SKMEMORY_EMBED_URLS") or "").strip()
        or (os.environ.get("SKMEMORY_EMBED_URL") or "").strip()
    )


def _get_store(
    legacy_files: bool = False,
    no_vector: bool = False,
) -> MemoryStore:
    """Create a MemoryStore with configured backends.

    The vector tier is pgvector only and the graph is Apache AGE only (the
    Qdrant/skvector and FalkorDB/skgraph backends are retired, SKMEM-P5-02).

    Args:
        legacy_files: Use old FileBackend instead of SQLite index.
        no_vector: Flat JSON + SQLite only.

    Returns:
        MemoryStore: Configured store instance.
    """
    from .config import load_config

    cfg = load_config()

    vector = None
    graph = None
    backend_errors: dict[str, str] = {}

    if no_vector:
        # Flat JSON + SQLite only — skip the 1.8GB SentenceTransformer load.
        # Used by session-end hooks where semantic search isn't needed.
        pgvector_enabled = False
        requested = None
    else:
        # SKMEMORY_VECTOR_BACKEND names a backend explicitly: that backend is
        # used or this call fails with the real reason. No fallback to another
        # store (a different vector store is a different set of answers).
        # Otherwise only what the config declares is enabled.
        pgvector_enabled, requested = enabled_vector_backends(cfg)

    def _fail(label: str, exc: Exception) -> None:
        """Explicit request: raise. Declared in config: record and carry on."""
        logger.warning("cli.py: %s: %s", label, exc)
        if requested is not None:
            raise BackendInitError(f"{label} backend failed to initialize: {exc}") from exc
        backend_errors["vector"] = f"{label}: {exc}"
        click.echo(f"Warning: Could not initialize {label} backend: {exc}", err=True)

    if pgvector_enabled:
        try:
            from .backends.pgvector_backend import PGVectorBackend

            pg_kwargs = {}
            # DSN precedence lives in backend_select.resolve_pg_dsn (env wins
            # over the shared yaml).
            pg_dsn = resolve_pg_dsn(cfg)
            if pg_dsn:
                pg_kwargs["dsn"] = pg_dsn
            # Embed precedence mirrors the DSN above: the per-node env wins
            # over the shared yaml. See _env_pins_embed_endpoint().
            if cfg and cfg.embed_url and not _env_pins_embed_endpoint():
                pg_kwargs["embed_url"] = cfg.embed_url
            if cfg and cfg.embed_model:
                pg_kwargs["embed_model"] = cfg.embed_model
            if cfg and cfg.vector_dim:
                pg_kwargs["vector_dim"] = cfg.vector_dim
            # Construction is cheap and does NOT open a connection (lazy in
            # _connection()), so every CLI call stays fast; PG is only contacted
            # on an actual search or health_check().
            vector = PGVectorBackend(**pg_kwargs)
        except BackendInitError:
            raise
        except Exception as e:
            _fail("pgvector", e)

    # The graph is Apache AGE only. When pgvector (skmem-pg) is the vector
    # backend, wire the AGE graph into the graph role so forget() cascades a
    # DETACH DELETE into the live ``<agent>_knowledge`` graph.
    # Construction is lazy (no connection opened here), and an
    # unavailable/absent skmem-pg degrades gracefully: AGEGraphBackend.remove_memory
    # returns False and never raises, so forget() still succeeds for the other
    # stores. DSN precedence mirrors the pgvector backend: node-local
    # SKMEMORY_PG_DSN wins over the (Syncthing-shared) yaml, else the AGE default.
    if pgvector_enabled:
        try:
            from .backends.age_backend import AGEGraphBackend

            graph = AGEGraphBackend(dsn=resolve_pg_dsn(cfg))
        except Exception as e:
            logger.warning("cli.py: %s", e)
            backend_errors["graph"] = f"AGE: {e}"

    store = MemoryStore(primary=None, vector=vector, graph=graph, use_sqlite=not legacy_files)
    store.backend_errors.update(backend_errors)
    return store


@click.group()
@click.version_option(__version__, prog_name="skmemory")
@click.option(
    "--ai",
    "use_ai",
    is_flag=True,
    envvar="SKMEMORY_AI",
    help="Enable AI-powered features (requires Ollama)",
)
@click.option(
    "--ai-model",
    envvar="SKMEMORY_AI_MODEL",
    default=None,
    help="Ollama model name (default: llama3.2)",
)
@click.option("--ai-url", envvar="SKMEMORY_AI_URL", default=None, help="Ollama server URL")
@click.option(
    "--no-vector",
    "no_vector",
    is_flag=True,
    envvar="SKMEMORY_NO_VECTOR",
    default=False,
    help="Skip vector backend init (flat JSON + SQLite only). Saves ~1.8GB RAM for breadcrumb writes.",
)
@click.pass_context
def cli(
    ctx: click.Context,
    use_ai: bool,
    ai_model: str | None,
    ai_url: str | None,
    no_vector: bool,
) -> None:
    """SKMemory - Universal AI Memory System.

    Polaroid snapshots for AI consciousness.

    Use --ai to enable AI-powered features (summarization,
    smart search reranking, enhanced rituals). Requires Ollama.
    """
    ctx.ensure_object(dict)
    # The operator facet (explain/observe/act) is store-free and must stay
    # hermetic: never build a MemoryStore (backends, embeddings) just to print
    # the operator contract or read fail-safe health probes.
    # "import" builds its own store, and only when it will write (dry runs never open one).
    # "pg" targets the database itself (migrate, roles), not an agent's memory
    # profile, and must work on a fresh node before any agent is registered.
    if ctx.invoked_subcommand in ("operator", "hook", "hooks", "intentions", "import", "pg"):
        ctx.obj["ai"] = None
        ctx.obj["no_vector"] = no_vector
        return
    if "store" not in ctx.obj:
        try:
            ctx.obj["store"] = _get_store(no_vector=no_vector)
        except (BackendInitError, ValueError) as exc:
            # Fail closed, and say so on STDOUT as well as stderr: health is
            # the instrument that is supposed to catch this, and a refusal that
            # only reaches stderr reads as "nothing to report".
            if ctx.invoked_subcommand == "health":
                from .config import PROFILE_UNRESOLVED

                click.echo(
                    json.dumps(
                        {
                            "status": "red",
                            "error": str(exc),
                            "profile": {
                                "resolved": not PROFILE_UNRESOLVED,
                                "error": PROFILE_UNRESOLVED,
                            },
                            "vector": {"ok": False, "configured": True, "error": str(exc)},
                            "graph": {"ok": None, "configured": False, "error": None},
                            "vector_ok": False,
                            "embed_ok": False,
                            "graph_ok": None,
                        },
                        indent=2,
                    )
                )
                ctx.exit(1)
            raise click.ClickException(str(exc)) from exc

    if use_ai:
        ai = AIClient(base_url=ai_url, model=ai_model)
        if ai.is_available():
            ctx.obj["ai"] = ai
            click.echo(f"AI enabled: {ai.model} @ {ai.base_url}", err=True)
        else:
            click.echo(
                f"Warning: AI requested but Ollama not reachable at {ai.base_url}",
                err=True,
            )
            ctx.obj["ai"] = None
    else:
        ctx.obj["ai"] = None


@cli.command()
@click.argument("title")
@click.argument("content")
@click.option(
    "--layer", type=click.Choice(["short-term", "mid-term", "long-term"]), default="short-term"
)
@click.option(
    "--role", type=click.Choice(["dev", "ops", "sec", "ai", "general"]), default="general"
)
@click.option("--tags", default="", help="Comma-separated tags")
@click.option("--intensity", type=float, default=0.0, help="Emotional intensity 0-10")
@click.option("--valence", type=float, default=0.0, help="Emotional valence -1 to +1")
@click.option("--emotions", default="", help="Comma-separated emotion labels")
@click.option("--resonance", default="", help="What this moment felt like")
@click.option("--source", default="cli", help="Memory source identifier")
@click.option(
    "--decompose/--no-decompose",
    default=False,
    help="Decompose long-form content into chunk memories",
)
@click.option("--source-ref", default="", help="Where exactly it came from (run id, file, URL)")
@click.option(
    "--source-tier",
    type=click.Choice(["user-stated", "tool-output", "web", "self-generated"]),
    default=None,
    help="Provenance tier (default: decided by the store from the reader)",
)
@click.option(
    "--kind",
    type=click.Choice(["episode", "fact", "procedure", "preference", "rule"]),
    default=None,
)
@click.option("--outcome", type=click.Choice(["success", "failure", "lesson"]), default=None)
@click.option("--metadata-json", default=None, help="A JSON object merged into the metadata")
@click.option(
    "--voice",
    "said_by",
    type=click.Choice(["owner", "ours", "narrator", "other"]),
    default=None,
    help="Whose words this is (default narrator). owner and ours need --voice-quote",
)
@click.option("--voice-quote", default=None, help="The operator's exact words, checked")
@click.option("--voice-ref", default=None, help="claude:<session id> or a memory id")
@click.option("--voice-name", default=None, help="Who said it, for --voice other")
@click.option(
    "--json", "as_json", is_flag=True, help="Print {id, layer, kind, outcome, source_tier} as JSON"
)
@click.pass_context
def snapshot(
    ctx: click.Context,
    title: str,
    content: str,
    layer: str,
    role: str,
    tags: str,
    intensity: float,
    valence: float,
    emotions: str,
    resonance: str,
    source: str,
    decompose: bool,
    source_ref: str,
    source_tier: str | None,
    kind: str | None,
    outcome: str | None,
    metadata_json: str | None,
    said_by: str | None,
    voice_quote: str | None,
    voice_ref: str | None,
    voice_name: str | None,
    as_json: bool,
) -> None:
    """Take a polaroid -- capture a moment as a memory."""
    metadata = None
    if metadata_json is not None:
        try:
            metadata = json.loads(metadata_json)
        except ValueError as exc:
            raise click.BadParameter(
                f"not valid JSON: {exc}", param_hint="--metadata-json"
            ) from exc
        if not isinstance(metadata, dict):
            raise click.BadParameter("must be a JSON object", param_hint="--metadata-json")
    store: MemoryStore = ctx.obj["store"]
    said = voice.check_claim(
        store,
        content,
        voice=said_by,
        quote=voice_quote,
        ref=voice_ref,
        name=voice_name,
        tier=source_tier,
    )
    if "voice_claim" in said:
        click.echo(f"voice saved as narrator: {said['voice_claim']['why']}", err=True)
    metadata = {**voice.strip(metadata), **said}

    emotional = EmotionalSnapshot(
        intensity=intensity,
        valence=valence,
        labels=[e.strip() for e in emotions.split(",") if e.strip()],
        resonance_note=resonance,
    )

    memory = store.snapshot(
        title=title,
        content=content,
        layer=MemoryLayer(layer),
        role=MemoryRole(role),
        tags=[t.strip() for t in tags.split(",") if t.strip()],
        emotional=emotional,
        source=source,
        decompose=decompose,
        source_ref=source_ref,
        source_tier=source_tier,
        kind=kind,
        outcome=outcome,
        metadata=metadata,
    )

    if as_json:
        click.echo(
            json.dumps(
                {
                    "id": memory.id,
                    "layer": memory.layer.value,
                    "kind": memory.kind,
                    "outcome": memory.outcome,
                    "source_tier": memory.source_tier,
                }
            )
        )
        return
    click.echo(f"Snapshot saved: {memory.id}")
    click.echo(f"  Layer: {memory.layer.value}")
    click.echo(f"  Emotional: {memory.emotional.signature()}")
    if memory.metadata.get("decomposition"):
        click.echo(f"  Decomposed: {len(memory.metadata.get('chunk_memory_ids', []))} chunks")


@cli.command("voices")
@click.pass_context
def voices(ctx: click.Context) -> None:
    """Count memories by whose words they hold. Reads only."""
    counts: Counter[tuple[str, str]] = Counter()
    for memory, _path in ctx.obj["store"].primary._iter_flat_memories():
        said = voice.voice_of(memory)
        counts[said["voice"], said.get("voice_name", "")] += 1
    for (kind, name), n in counts.most_common():
        click.echo(f"{n:>8}  {kind:<9} {name}")


@cli.command("ingest-file")
@click.argument("file_path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--title", default=None, help="Override document title")
@click.option(
    "--layer", type=click.Choice(["short-term", "mid-term", "long-term"]), default="mid-term"
)
@click.option(
    "--role", type=click.Choice(["dev", "ops", "sec", "ai", "general"]), default="general"
)
@click.option("--tags", default="", help="Comma-separated tags")
@click.option("--source", default="document", help="Memory source identifier")
@click.pass_context
def ingest_file(
    ctx: click.Context,
    file_path: Path,
    title: str | None,
    layer: str,
    role: str,
    tags: str,
    source: str,
) -> None:
    """Ingest a document file with decomposition-aware chunking."""
    store: MemoryStore = ctx.obj["store"]
    content = file_path.read_text(encoding="utf-8", errors="replace")
    document_title = title or file_path.stem.replace("_", " ").replace("-", " ").strip()
    memory = store.ingest_document(
        title=document_title or file_path.name,
        content=content,
        layer=MemoryLayer(layer),
        role=MemoryRole(role),
        tags=[t.strip() for t in tags.split(",") if t.strip()] + ["document-ingest"],
        source=source,
        source_ref=str(file_path),
        metadata={"file_path": str(file_path)},
    )
    decomposition = memory.metadata.get("decomposition", {})
    click.echo(f"Document ingested: {memory.id}")
    click.echo(f"  Chunks: {len(memory.metadata.get('chunk_memory_ids', []))}")
    click.echo(f"  Citations: {len(decomposition.get('citations', []))}")
    click.echo(f"  Entities: {len(decomposition.get('entities', []))}")
    click.echo(f"  Claims: {len(decomposition.get('claims', []))}")


@cli.command()
@click.argument("memory_id")
@click.option(
    "--reader",
    default=None,
    help="Audience the result is for (@public, channel:<id>, ...). Omit for the owner. "
    "Narrows a SKMEMORY_READER ceiling, never widens it; a hidden id reads as not found.",
)
@click.option("--exact", is_flag=True, help="Exact id only: no prefix match")
@click.pass_context
def recall(ctx: click.Context, memory_id: str, reader: str | None, exact: bool) -> None:
    """Retrieve a specific memory by ID (supports partial ID prefix unless --exact)."""
    store: MemoryStore = ctx.obj["store"]
    memory = store.recall(memory_id, reader=reader)

    # If exact match failed, try prefix matching across memory tier dirs
    if memory is None and not exact and len(memory_id) >= 6:
        from pathlib import Path

        from .agents import get_active_agent
        from .invalid_records import is_safe_memory_id

        agent = get_active_agent()
        if agent is None:
            click.echo(
                "No active agent configured. Set SKAGENT (or SKCAPSTONE_AGENT / SKMEMORY_AGENT).",
                err=True,
            )
            sys.exit(1)
        mem_root = Path.home() / ".skcapstone" / "agents" / agent / "memory"

        for tier in ("short-term", "mid-term", "long-term"):
            tier_dir = mem_root / tier
            if not tier_dir.is_dir():
                continue
            if not is_safe_memory_id(memory_id):
                break  # a prefix that names a path outside the store matches nothing
            for f in tier_dir.glob(f"{glob.escape(memory_id)}*.json"):
                memory = store.recall(f.stem, reader=reader)
                if memory:
                    break
            if memory:
                break

    if memory is None:
        click.echo(f"Memory not found: {memory_id}", err=True)
        sys.exit(1)

    memory = store.redact_links(memory)
    click.echo(json.dumps(memory.model_dump(), indent=2, default=str))


@cli.command()
@click.argument("query")
@click.option("--limit", type=int, default=10)
@click.option(
    "--reader",
    default=None,
    help="Audience the results are for (@public, @work:x, channel:<id>). Omit for the owner.",
)
@click.option(
    "--as-of",
    "as_of",
    default=None,
    help="ISO-8601 instant: only memories valid then. Omit for no temporal filter.",
)
@click.pass_context
def search(
    ctx: click.Context, query: str, limit: int, reader: str | None, as_of: str | None
) -> None:
    """Search memories by text or meaning."""
    store: MemoryStore = ctx.obj["store"]
    try:
        results = store.search(query, limit=limit, record_access=True, reader=reader, as_of=as_of)
    except ValueError as exc:
        raise click.BadParameter(str(exc), param_hint="--as-of") from exc
    degraded = getattr(store, "last_search_degraded", lambda: None)()
    if isinstance(degraded, str) and degraded:
        click.echo(f"degraded: {degraded}", err=True)

    if not results:
        click.echo(
            "No memories found."
            if not isinstance(degraded, str)
            else "No memories found (degraded)."
        )
        return

    ai: AIClient | None = ctx.obj.get("ai")
    if ai and len(results) > 1:
        summaries = [
            {
                "title": m.title,
                "summary": m.summary or m.content[:150],
                "content_preview": m.content[:150],
            }
            for m in results
        ]
        reranked = ai.smart_search_rerank(query, summaries)
        id_order = [s.get("title") for s in reranked]
        results = sorted(
            results,
            key=lambda m: id_order.index(m.title) if m.title in id_order else 999,
        )
        click.echo("(AI-reranked results)\n")

    for mem in results:
        emo = mem.emotional.signature()
        click.echo(f"[{mem.layer.value}] {mem.id[:8]}.. | {mem.title} | {emo}")
        if mem.summary:
            click.echo(f"  Summary: {mem.summary[:100]}")
        click.echo()


@cli.command("history")
@click.argument("memory_id")
@click.option("--reader", default=None, help="Audience (@public, @work:x). Omit for the owner.")
@click.pass_context
def history(ctx: click.Context, memory_id: str, reader: str | None) -> None:
    """Show the supersession chain through a memory, oldest first."""
    store: MemoryStore = ctx.obj["store"]
    chain = store.history(memory_id, reader=reader)
    if not chain:
        click.echo(f"Memory not found: {memory_id}")
        sys.exit(1)
    for row in chain:
        end = row["valid_to"] or "open"
        mark = "*" if row["requested"] else " "
        click.echo(f"{mark} {row['id']} | {row['title']} | {row['valid_from']} -> {end}")


@cli.command("list")
@click.option("--layer", type=click.Choice(["short-term", "mid-term", "long-term"]), default=None)
@click.option("--tags", default="", help="Comma-separated tags to filter by")
@click.option("--limit", type=int, default=20)
@click.pass_context
def list_memories(ctx: click.Context, layer: str | None, tags: str, limit: int) -> None:
    """List stored memories."""
    store: MemoryStore = ctx.obj["store"]

    mem_layer = MemoryLayer(layer) if layer else None
    tag_list = [t.strip() for t in tags.split(",") if t.strip()] or None

    results = store.list_memories(layer=mem_layer, tags=tag_list, limit=limit)

    if not results:
        click.echo("No memories found.")
        return

    click.echo(f"Found {len(results)} memories:\n")
    for mem in results:
        emo = mem.emotional.signature()
        tag_str = ", ".join(mem.tags[:5]) if mem.tags else "none"
        click.echo(f"  [{mem.layer.value}] {mem.id[:12]}.. | {mem.title}")
        click.echo(f"    Tags: {tag_str} | Emotion: {emo}")
        click.echo()


@cli.command("import-seeds")
@click.option("--seed-dir", default=None, help="Path to seed directory")
@click.pass_context
def import_seeds_cmd(ctx: click.Context, seed_dir: str | None) -> None:
    """Import Cloud 9 seeds as long-term memories."""
    from .seeds import DEFAULT_SEED_DIR, import_seeds

    store: MemoryStore = ctx.obj["store"]
    directory = seed_dir or DEFAULT_SEED_DIR

    click.echo(f"Scanning for seeds in: {directory}")
    imported = import_seeds(store, seed_dir=directory)

    if not imported:
        click.echo("No new seeds to import (all already imported or none found).")
        return

    click.echo(f"Imported {len(imported)} seed(s):")
    for mem in imported:
        click.echo(f"  {mem.source_ref} -> {mem.id[:12]}.. [{mem.title}]")


@cli.command("sweep")
@click.option("--dry-run", is_flag=True, help="Show what would be promoted without making changes")
@click.option("--daemon", is_flag=True, help="Run continuously at the configured interval")
@click.option(
    "--interval",
    type=float,
    default=6.0,
    metavar="HOURS",
    help="Sweep interval in hours (daemon mode only, default: 6)",
)
@click.option("--max-promotions", type=int, default=50, help="Max promotions per sweep")
@click.option("--json", "as_json", is_flag=True, help="Output results as JSON")
@click.pass_context
def sweep_cmd(
    ctx: click.Context,
    dry_run: bool,
    daemon: bool,
    interval: float,
    max_promotions: int,
    as_json: bool,
) -> None:
    """Run the auto-promotion engine.

    Evaluates all memories and promotes qualifying ones to the next tier:

    \b
      short-term -> mid-term: high emotional intensity, frequently accessed,
                               or sufficiently old with multiple accesses
      mid-term   -> long-term: very high intensity, key tags (milestone,
                               breakthrough, cloud9:achieved), or Cloud 9

    By default runs a single sweep and exits. Use --daemon to keep running.
    """
    from .promotion import PromotionCriteria, PromotionEngine, PromotionScheduler

    store: MemoryStore = ctx.obj["store"]
    criteria = PromotionCriteria(max_promotions_per_sweep=max_promotions)

    if dry_run:
        # Inspect without modifying anything
        # Walk each whole tier like a real sweep does, stopping at the same
        # per-tier cap, so the preview matches what a sweep would promote.
        engine = PromotionEngine(store, criteria)

        would_promote: list[dict] = []
        for layer in (MemoryLayer.SHORT, MemoryLayer.MID):
            hits = 0
            for mem in engine._iter_tier(layer):
                if hits >= criteria.max_promotions_per_sweep:
                    break
                target = engine.evaluate(mem)
                if target is None:
                    continue
                hits += 1
                would_promote.append(
                    {
                        "id": mem.id,
                        "title": mem.title,
                        "from": mem.layer.value,
                        "to": target.value,
                        "reason": engine._promotion_reason(mem, engine._access_count(mem)),
                    }
                )

        if as_json:
            click.echo(json.dumps({"dry_run": True, "would_promote": would_promote}, indent=2))
        else:
            if not would_promote:
                click.echo("[dry-run] Nothing qualifies for promotion right now.")
            else:
                click.echo(f"[dry-run] {len(would_promote)} memory/memories would be promoted:")
                for entry in would_promote:
                    click.echo(
                        f"  {entry['id'][:12]}  {entry['from']} -> {entry['to']}"
                        f"  [{entry['title'][:50]}]  reason: {entry['reason']}"
                    )

    elif daemon:
        import signal
        import time

        scheduler = PromotionScheduler(
            store,
            criteria=criteria,
            interval_seconds=interval * 3600,
        )

        def _handle_signal(signum: int, frame: object) -> None:
            click.echo("\nShutting down promotion scheduler...", err=True)
            scheduler.stop(timeout=10.0)
            sys.exit(0)

        signal.signal(signal.SIGINT, _handle_signal)
        signal.signal(signal.SIGTERM, _handle_signal)

        click.echo(
            f"Promotion scheduler running (interval: {interval:.1f}h). Press Ctrl+C to stop.",
            err=True,
        )

        # Run first sweep immediately, then hand off to background thread
        result = scheduler.run_once()
        if as_json:
            click.echo(json.dumps(result.model_dump(), indent=2, default=str))
        else:
            click.echo(result.summary())

        scheduler.start()

        # Keep the main thread alive so signal handlers fire
        while scheduler.is_running():
            time.sleep(1)

    else:
        # Single one-shot sweep, routed through the fresh-context seam
        # (in-process by default; a spawned-subagent runner can be injected).
        engine = PromotionEngine(store, criteria)
        result = engine.run_pass()

        if as_json:
            click.echo(json.dumps(result.model_dump(), indent=2, default=str))
        else:
            click.echo(result.summary())
            if result.short_evaluated or result.mid_evaluated:
                click.echo(
                    f"  Evaluated: {result.short_evaluated} short-term, {result.mid_evaluated} mid-term"
                )
            if result.promoted_ids:
                ids_preview = ", ".join(p[:12] for p in result.promoted_ids[:5])
                if len(result.promoted_ids) > 5:
                    ids_preview += f" (+{len(result.promoted_ids) - 5} more)"
                click.echo(f"  Promoted: {ids_preview}")


@cli.command()
@click.argument("session_id")
@click.option("--summary", required=True, help="Summary of the session")
@click.option("--intensity", type=float, default=0.0)
@click.option("--emotions", default="")
@click.pass_context
def consolidate(
    ctx: click.Context,
    session_id: str,
    summary: str,
    intensity: float,
    emotions: str,
) -> None:
    """Consolidate a session's memories into a mid-term snapshot."""
    store: MemoryStore = ctx.obj["store"]

    emotional = EmotionalSnapshot(
        intensity=intensity,
        labels=[e.strip() for e in emotions.split(",") if e.strip()],
    )

    consolidated = store.consolidate_session(session_id, summary, emotional=emotional)
    click.echo(f"Session consolidated: {consolidated.id}")
    click.echo(f"  Source memories linked: {len(consolidated.related_ids)}")

    ai: AIClient | None = ctx.obj.get("ai")
    if ai and consolidated.content:
        ai_summary = ai.summarize_memory(consolidated.title, consolidated.content)
        if ai_summary:
            click.echo(f"  AI summary: {ai_summary}")


@cli.command()
@click.pass_context
def health(ctx: click.Context) -> None:
    """Check memory system health."""
    store: MemoryStore = ctx.obj["store"]
    status = store.health()
    click.echo(json.dumps(status, indent=2))


@cli.group()
def corpora() -> None:
    """Inspect shared corpus registry and cache coverage."""


@corpora.command("status")
@click.option(
    "--name",
    "names",
    multiple=True,
    help="Filter by shared corpus name, vector collection, or graph name.",
)
@click.option("--pretty/--compact", default=True, help="Pretty-print JSON output.")
@click.pass_context
def corpora_status(ctx: click.Context, names: tuple[str, ...], pretty: bool) -> None:
    """Show agent-local backend identity plus shared corpus registry status."""
    import os

    from .corpus_registry import build_corpus_registry_report

    agent = ctx.obj.get("agent") or os.environ.get("SKMEMORY_AGENT") or "jarvis"
    report = build_corpus_registry_report(agent=agent, names=list(names) or None)
    if pretty:
        click.echo(json.dumps(report, indent=2, sort_keys=True))
    else:
        click.echo(json.dumps(report, sort_keys=True))


@cli.group()
def graph() -> None:
    """Query decomposition-aware graph structures."""


def _emit_graph_results(results: list[dict]) -> None:
    if not results:
        click.echo("No graph matches found.")
        return
    click.echo(json.dumps(results, indent=2))


def _reader_rows(store: MemoryStore, rows: list[dict]) -> list[dict]:
    """Apply the SKMEMORY_READER ceiling to graph search hits (owner: untouched)."""
    return rows if resolve_reader(None).unrestricted else store.filter_graph_rows(rows)


def _require_graph_backend(store: MemoryStore) -> None:
    if not store.graph:
        click.echo("Graph backend (AGE) not configured.", err=True)
        sys.exit(1)


@graph.command("entity")
@click.argument("query")
@click.option("--limit", type=int, default=10)
@click.pass_context
def graph_entity(ctx: click.Context, query: str, limit: int) -> None:
    """Find memories mentioning an extracted entity."""
    store: MemoryStore = ctx.obj["store"]
    _require_graph_backend(store)
    _emit_graph_results(_reader_rows(store, store.graph.search_by_entity(query, limit=limit)))


@graph.command("citation")
@click.argument("query")
@click.option("--limit", type=int, default=10)
@click.pass_context
def graph_citation(ctx: click.Context, query: str, limit: int) -> None:
    """Find memories citing a decomposed citation."""
    store: MemoryStore = ctx.obj["store"]
    _require_graph_backend(store)
    _emit_graph_results(_reader_rows(store, store.graph.search_by_citation(query, limit=limit)))


@graph.command("claim")
@click.argument("query")
@click.option("--limit", type=int, default=10)
@click.pass_context
def graph_claim(ctx: click.Context, query: str, limit: int) -> None:
    """Find memories asserting a decomposed claim."""
    store: MemoryStore = ctx.obj["store"]
    _require_graph_backend(store)
    _emit_graph_results(_reader_rows(store, store.graph.search_by_claim(query, limit=limit)))


@graph.command("section")
@click.argument("query")
@click.option("--limit", type=int, default=10)
@click.pass_context
def graph_section(ctx: click.Context, query: str, limit: int) -> None:
    """Find memories associated with a decomposed section title."""
    store: MemoryStore = ctx.obj["store"]
    _require_graph_backend(store)
    _emit_graph_results(_reader_rows(store, store.graph.search_by_section(query, limit=limit)))


@graph.command("around")
@click.argument("memory_id")
@click.option("--depth", type=int, default=2)
@click.pass_context
def graph_around(ctx: click.Context, memory_id: str, depth: int) -> None:
    """Traverse graph neighbourhood around a memory."""
    store: MemoryStore = ctx.obj["store"]
    _require_graph_backend(store)
    if resolve_reader(None).unrestricted:
        _emit_graph_results(store.graph.get_related(memory_id, depth=depth))
    else:
        _emit_graph_results(store.graph_related(memory_id, depth=depth))


@graph.command("related-claims")
@click.option("--entity", "entity_query", default=None, help="Entity text to pivot through.")
@click.option("--citation", "citation_query", default=None, help="Citation text to pivot through.")
@click.option("--limit", type=int, default=10)
@click.pass_context
def graph_related_claims(
    ctx: click.Context,
    entity_query: str | None,
    citation_query: str | None,
    limit: int,
) -> None:
    """Find claims connected through an entity or citation pivot."""
    store: MemoryStore = ctx.obj["store"]
    _require_graph_backend(store)
    if bool(entity_query) == bool(citation_query):
        click.echo("Provide exactly one of --entity or --citation.", err=True)
        sys.exit(1)
    if entity_query:
        results = store.graph.related_claims_by_entity(entity_query, limit=limit)
    else:
        results = store.graph.related_claims_by_citation(citation_query or "", limit=limit)
    _emit_graph_results(_reader_rows(store, results))


@graph.command("reconcile")
@click.option(
    "--apply",
    "do_apply",
    is_flag=True,
    help="Actually prune (default: dry-run parity report, no deletes).",
)
@click.option(
    "--force",
    is_flag=True,
    help="Force the prune past the guardrail (or SKMEMORY_GRAPH_RECONCILE_FORCE=1).",
)
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output.")
@click.pass_context
def graph_reconcile(ctx: click.Context, do_apply: bool, force: bool, as_json: bool) -> None:
    """Flat/graph parity report and guarded stale-node prune for the AGE graph.

    Compares Memory node ids in the agent's AGE graph against the
    authoritative flat files: reports graph-only (stale), flat-only
    (missing), and matched counts. With ``--apply``, prunes stale Memory
    nodes through the guarded, backup-first path (floor + fraction +
    min-sample, same semantics as the pgvector reconcile) and cleans up
    zero-edge Tag/Source/AI/Entity/Citation/Claim/Section nodes.

    Examples:

      skmemory graph reconcile

      skmemory graph reconcile --json

      skmemory graph reconcile --apply
    """

    from .agents import get_agent_paths
    from .backends.age_backend import AGEGraphBackend, GraphTransportError
    from .graph_reconcile import reconcile_graph

    paths = get_agent_paths()
    agent = paths["base"].name
    cfg = None
    try:
        from .config import load_config

        cfg = load_config()
    except Exception:  # config is optional; the backend has env defaults
        logger.warning("cli.py: config load failed", exc_info=True)
    pg_dsn = resolve_pg_dsn(cfg)
    backend = AGEGraphBackend(dsn=pg_dsn, agent=agent)
    # Provision the agent's graph if nobody ever did. Idempotent, and only on
    # the apply path: a dry run must not create anything. Before this, adding
    # an agent meant knowing to run ag_catalog.create_graph by hand, and three
    # agents on one node silently had no graph at all.
    # getattr, not a direct call: this path accepts an INJECTED backend, and a
    # backend without provisioning support must not break the reconcile. The
    # first version called it directly and an alternative backend lacking the
    # method died with an AttributeError before the prune guard ever ran, which
    # would have turned an optional capability into a hard dependency.
    ensure = getattr(backend, "ensure_graph", None) if do_apply else None
    if callable(ensure):
        try:
            if ensure():
                click.echo(f"created AGE graph for {agent}")
        except GraphTransportError as exc:
            click.echo(f"could not provision AGE graph: {exc}", err=True)
            raise SystemExit(1) from exc
    try:
        stats = reconcile_graph(
            backend,
            paths["base"] / "memory",
            dry_run=not do_apply,
            force=True if force else None,
        )
    except GraphTransportError as exc:
        click.echo(f"graph reconcile failed: {exc}", err=True)
        raise SystemExit(1) from exc

    if as_json:
        click.echo(json.dumps(stats, indent=2, sort_keys=True, default=str))
    else:
        mode = "DRY-RUN" if stats["dry_run"] else "APPLY"
        click.echo(
            f"graph reconcile [{stats['agent']}] ({mode}): "
            f"flat={stats['flat']} graph={stats['graph']} matched={stats['matched']} "
            f"stale={stats['stale_candidates']} missing={stats['missing']}"
        )
        if not stats["guard_allowed"]:
            click.echo(f"  PRUNE REFUSED: {stats['guard_reason']}", err=True)
        elif stats["dry_run"]:
            click.echo("  dry-run: no deletes issued (use --apply to prune)")
            if stats["stale_ids"]:
                click.echo(f"  stale ids: {', '.join(stats['stale_ids'])}")
        else:
            click.echo(
                f"  pruned={stats['pruned']} edges_removed={stats['edges_removed']} "
                f"aux_removed={sum(stats['aux_removed'].values())} "
                f"backup={stats['backup_path']}"
            )
        orphans = stats.get("aux_orphans") or {}
        if any(orphans.values()):
            detail = ", ".join(f"{k}={v}" for k, v in orphans.items() if v)
            click.echo(f"  zero-edge aux nodes: {detail}")

    if do_apply and stats["prune_skipped"]:
        raise SystemExit(1)


@graph.command("repair-lineage")
@click.option(
    "--apply",
    "do_apply",
    is_flag=True,
    help="Actually rewrite edges (default: dry-run, counts only).",
)
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output.")
def graph_repair_lineage(do_apply: bool, as_json: bool) -> None:
    """Rewrite SUPERSEDES edges that promotion/chunking wrongly wrote.

    Promotion copies become PROMOTED_FROM and chunks CHUNK_OF, which reopens
    the parent's validity. Classified from the flat files; explicit
    supersedes are kept. Dry-run by default; --apply backs the edges up first.
    """
    from .agents import get_agent_paths
    from .backends.age_backend import AGEGraphBackend, GraphTransportError
    from .lineage_repair import repair_lineage_edges

    paths = get_agent_paths()
    cfg = None
    try:
        from .config import load_config

        cfg = load_config()
    except Exception:
        logger.warning("cli.py: config load failed", exc_info=True)
    backend = AGEGraphBackend(dsn=resolve_pg_dsn(cfg), agent=paths["base"].name)
    try:
        stats = repair_lineage_edges(backend, paths["base"] / "memory", dry_run=not do_apply)
    except GraphTransportError as exc:
        click.echo(f"lineage repair failed: {exc}", err=True)
        raise SystemExit(1) from exc
    if as_json:
        click.echo(json.dumps(stats, indent=2, sort_keys=True, default=str))
        if stats["errors"]:
            raise SystemExit(1)
        return
    mode = "DRY-RUN" if stats["dry_run"] else "APPLY"
    click.echo(
        f"lineage repair [{stats['agent']}] ({mode}): supersedes={stats['supersedes_total']} "
        f"to_promoted_from={stats['to_promoted_from']} to_chunk_of={stats['to_chunk_of']} "
        f"kept_explicit={stats['kept_explicit']} skipped_unknown={stats['skipped_unknown']}"
    )
    if stats["dry_run"]:
        click.echo("  dry-run: no edges changed (use --apply)")
    else:
        click.echo(
            f"  rewritten={stats['rewritten']} errors={stats['errors']} "
            f"backup={stats['backup_path']}"
        )
        for sample in stats["error_samples"]:
            click.echo(
                f"  error {sample['child']} -> {sample['parent']}: {sample['error']}", err=True
            )
        if stats["errors"]:
            click.echo("  rerun --apply to retry the failed rows (idempotent)")
            raise SystemExit(1)


@cli.command("novelty")
@click.argument("query")
@click.option("--limit", type=int, default=8, help="Maximum novelty candidates.")
@click.pass_context
def novelty(ctx: click.Context, query: str, limit: int) -> None:
    """Surface novel or under-linked memories for a query."""
    store: MemoryStore = ctx.obj["store"]
    click.echo(json.dumps(store.novelty_search(query, limit=limit), indent=2))


@cli.group("task-pack")
def task_pack() -> None:
    """Create or inspect reusable task memory packs."""


@task_pack.command("create")
@click.argument("task")
@click.option("--query", default=None, help="Override retrieval query used to assemble the pack.")
@click.option("--limit", type=int, default=8, help="Number of related memories to include.")
@click.option(
    "--layer", type=click.Choice(["short-term", "mid-term", "long-term"]), default="mid-term"
)
@click.option("--tags", default="", help="Comma-separated extra tags.")
@click.pass_context
def task_pack_create(
    ctx: click.Context,
    task: str,
    query: str | None,
    limit: int,
    layer: str,
    tags: str,
) -> None:
    """Create a reusable task pack memory."""
    store: MemoryStore = ctx.obj["store"]
    pack = store.create_task_pack(
        task,
        query=query,
        limit=limit,
        layer=MemoryLayer(layer),
        tags=[item.strip() for item in tags.split(",") if item.strip()],
    )
    click.echo(
        json.dumps({"id": pack.id, "title": pack.title, "metadata": pack.metadata}, indent=2)
    )


@task_pack.command("show")
@click.argument("memory_id")
@click.pass_context
def task_pack_show(ctx: click.Context, memory_id: str) -> None:
    """Show a stored task pack memory."""
    store: MemoryStore = ctx.obj["store"]
    memory = store.recall(memory_id)
    if memory is None:
        click.echo(f"Memory not found: {memory_id}", err=True)
        raise SystemExit(1)
    click.echo(json.dumps(store.redact_links(memory).model_dump(), indent=2))


@cli.command("session-brief")
@click.argument("task")
@click.option("--limit", type=int, default=6, help="Direct memory hits to include.")
@click.pass_context
def session_brief(ctx: click.Context, task: str, limit: int) -> None:
    """Build a structured memory brief for a live issue."""
    store: MemoryStore = ctx.obj["store"]
    brief = store.build_session_brief(task, limit=limit)
    click.echo(json.dumps(brief, indent=2))


@cli.command("fts-backfill")
@click.option("--max-rows", type=int, default=None, help="Stop after this many rows.")
@click.pass_context
def fts_backfill(ctx: click.Context, max_rows: int | None) -> None:
    """Index full text of existing memories into the local FTS5 arm.

    New saves are indexed automatically and searches backfill a small slice
    each call; run this once on a large existing index.db to finish at once.
    """
    store: MemoryStore = ctx.obj["store"]
    primary = store.primary
    if not hasattr(primary, "fts_backfill"):
        click.echo("Primary backend has no FTS arm.", err=True)
        sys.exit(1)
    out = primary.fts_backfill(max_rows=max_rows)
    if not out.get("enabled"):
        click.echo("FTS arm is disabled for this backend (encrypted store or no FTS5).")
        return
    click.echo(
        f"Indexed {out['indexed']} memories ({out['unloadable']} unloadable); "
        f"complete={out['complete']}."
    )


@cli.command("importance-backfill")
@click.option("--batch", default=500, show_default=True, help="Rows per commit.")
@click.pass_context
def importance_backfill(ctx: click.Context, batch: int) -> None:
    """Recompute legacy importance (0.5, never accessed) from layer and intensity.

    Touches only the SQLite index, in small batches; flat files are never read
    or written. Safe to re-run.
    """
    store: MemoryStore = ctx.obj["store"]
    res = store.backfill_importance(batch)
    if res is None:
        click.echo("importance-backfill only works with the SQLite backend.", err=True)
        sys.exit(1)
    click.echo(
        f"Importance backfill: {res['total']} rows, {res['scanned']} legacy-shaped, "
        f"{res['updated']} updated, {res['unchanged']} already correct."
    )


@cli.command()
@click.option(
    "--force",
    is_flag=True,
    help="Skip the safety export of SQLite-only memories before rebuilding (DESTRUCTIVE).",
)
@click.pass_context
def reindex(ctx: click.Context, force: bool) -> None:
    """Rebuild the SQLite index from JSON files on disk.

    Use after manual file edits or migration from an older version.
    The vector store is backfilled by ``skmemory sync --vector`` (skmem-pg).

    SAFETY: by default, any memories in SQLite without a corresponding flat
    file are exported to disk first so they survive the rebuild. Pass
    --force to skip that step (the old destructive behavior — only use if
    you know all SQLite-only entries are stale).
    """
    store: MemoryStore = ctx.obj["store"]

    if not force:
        # Pre-export orphans so they survive the rebuild. Full content only:
        # reindex is what hooks and timers run, so it never writes a lossy
        # preview stub into the flat tier (preview-only rows are kept in the
        # index instead; `export-flat` materializes them on request).
        orphan_stats = store.export_orphans_to_flat(allow_preview_stubs=False)
        if orphan_stats["exported"]:
            click.echo(
                f"Safety: exported {orphan_stats['exported']} SQLite-only "
                f"memories to flat files before reindex "
                f"(skipped={orphan_stats['skipped']}, errors={orphan_stats['errors']})."
            )

    count = store.reindex(force=force, allow_preview_stubs=False)
    if count < 0:
        click.echo("Reindex only works with SQLite backend.", err=True)
        sys.exit(1)
    click.echo(f"Indexed {count} memories into SQLite.")


@cli.command("export-flat")
@click.option("--show-ids", is_flag=True, help="Print every exported memory ID.")
@click.pass_context
def export_flat(ctx: click.Context, show_ids: bool) -> None:
    """Materialize SQLite-only memories as flat JSON files.

    Walks the SQLite index and writes any memory missing a flat .json file
    out to ``<base>/<layer>/<id>.json``. Idempotent and non-destructive, so
    it is safe to run anytime. Use this before a destructive
    ``reindex --force``,
    or whenever ``health`` shows SQLite count > flat-file count.
    """
    store: MemoryStore = ctx.obj["store"]
    # The one deliberately lossy rescue: this command exists so an operator
    # can choose a truncated preview over nothing at all, so it opts in by
    # name. Everything else leaves allow_preview_stubs at its False default.
    stats = store.export_orphans_to_flat(allow_preview_stubs=True)
    click.echo(
        f"export-flat: exported={stats['exported']} skipped={stats['skipped']} "
        f"errors={stats['errors']}"
    )
    if show_ids and stats["orphan_ids"]:
        for mid in stats["orphan_ids"]:
            click.echo(f"  + {mid}")


def _truncate_index_wal(store: MemoryStore, agent: str) -> None:
    """After sync's index writes, shrink an oversized WAL and name a pinned reader."""
    from . import wal_guard
    from .backends.sqlite_backend import SQLiteBackend

    primary = getattr(store, "primary", None)
    if not isinstance(primary, SQLiteBackend):
        return
    try:
        res = wal_guard.truncate_if_large(primary._get_conn())
    except Exception as e:  # never fail a sync on housekeeping
        logger.warning("skmemory sync[%s]: WAL check failed: %s", agent, e)
        return
    if res.get("busy"):
        logger.warning(
            "skmemory sync[%s]: index WAL is %d bytes and could not be truncated: "
            "another process holds a read snapshot open on index.db. Find it with "
            "`fuser -v` on index.db; until it ends its read the WAL keeps growing.",
            agent,
            res.get("wal_size_bytes", 0),
        )


@cli.command("sync")
@click.option(
    "--quiet", "-q", is_flag=True, help="Only print if changes were made (cron-friendly)."
)
@click.option(
    "--vector",
    is_flag=True,
    help="Also reconcile flat-file memories into skmem-pg (pgvector) — backfill, "
    "guarded prune, and embed against the node-local container.",
)
@click.option(
    "--graph",
    is_flag=True,
    help="Also reconcile flat-file memories into the AGE knowledge graph in skmem-pg.",
)
@click.option(
    "--refresh",
    is_flag=True,
    help="With --vector, also UPDATE pg rows whose flat content has CHANGED. "
    "Divergence is DETECTED and reported either way; this opts in to the "
    "overwrite. Stub-flagged flat files are never used to refresh.",
)
@click.pass_context
def sync_cmd(ctx: click.Context, quiet: bool, vector: bool, graph: bool, refresh: bool) -> None:
    """Reconcile SQLite ↔ flat files (bidirectional, idempotent).

    Phases:
      1. export-flat — write any SQLite-only memories out as JSON.
      2. reindex     — pick up any flat-only files into the SQLite index
                       (safe mode: orphans are pre-exported in step 1, so
                       nothing is destroyed).
      3. (--vector)  — reconcile flat files into skmem-pg (pgvector) via the
                       vendored :mod:`skmemory.reconcile` engine: backfill
                       missing rows, guarded orphan prune (cold-boot safe),
                       and embed any null-vector rows against the
                       configured embed endpoint.
      4. (--graph)   — backfill the Apache AGE knowledge graph
                       (``<agent>_knowledge`` in skmem-pg) with memory nodes +
                       relationships (Tag, Source, RELATED_TO, SUPERSEDES,
                       MENTIONS, CITES, ASSERTS, IN_SECTION) from flat files.

    The retired embedded-vector and FalkorDB sync targets have been removed
    (card 162a19eb): the live stack is pgvector + AGE in the node-local
    skmem-pg container.

    Pass --quiet for cron use: no output unless something actually changed.
    Designed to be safe to run on a timer (see skmemory-sync@.service).
    """

    from .agents import get_agent_paths

    store: MemoryStore = ctx.obj["store"]
    paths = get_agent_paths()
    agent = paths["base"].name

    # Phase 1: rescue SQLite-only orphans to flat files, but only with FULL
    # content (from pg). sync runs unattended on a 15-minute timer, so it must
    # never write a ~150-char SQLite preview into the source of truth: that
    # stub would be Syncthing-replicated to every node as if it were the
    # memory. Preview-only orphans keep their index row and stay visible as
    # `sqlite_only` in health; `skmemory export-flat` is the explicit,
    # human-run way to materialize them anyway.
    orphan_stats = store.export_orphans_to_flat(allow_preview_stubs=False)
    if orphan_stats.get("preview_only"):
        logger.warning(
            "skmemory sync[%s]: %d SQLite-only memory(ies) have no full content "
            "anywhere (pg has none); NOT writing truncated preview stubs into the "
            "flat tier. Their index rows are kept. Run `skmemory export-flat` by "
            "hand only if a lossy stub is better than nothing.",
            agent,
            orphan_stats["preview_only"],
        )

    # This is the safety net, and it must be LOUD (card: sqlite-only
    # orphans, 2026-10-16 -- 23,525 rows sat silent on a laptop for months
    # because this rescue only ever printed a suppressible info line).
    # Unconditional: never gated on --quiet, which exists only to silence the
    # normal "nothing changed" echo below.
    if orphan_stats["exported"] > 0:
        logger.warning(
            "skmemory sync[%s]: materialized %d SQLite-only memory(ies) that had "
            "no backing flat file (errors=%d). This is a RECOVERY, not a clean "
            "sync: recovered content is the truncated SQLite preview only, full "
            "content is lost for these ids. Investigate the write path that "
            "indexed them without a durable flat write.",
            agent,
            orphan_stats["exported"],
            orphan_stats["errors"],
        )

    # Phase 2: pick up flat-only files. Preview-only orphans survive the
    # rebuild as index rows instead of being written out as stubs.
    # Incremental: only rows that differ from their flat file are rewritten.
    # A full rebuild on every hourly run rewrote all ~51k rows and their FTS
    # entries (about 10 GB of WAL per run for lumina), and with a reader
    # pinning the log the WAL reached 13.2 GB (noroc2027, 2026-12-06).
    indexed = store.reindex(force=False, allow_preview_stubs=False, incremental=True)
    _truncate_index_wal(store, agent)

    cfg = None
    if vector or graph:
        try:
            from .config import load_config

            cfg = load_config()
        except Exception as e:  # config is optional; reconcile has env defaults
            logger.warning("cli.py: config load failed: %s", e)

    # Phase 3 (optional): pgvector reconcile against node-local skmem-pg.
    # Delegates to the vendored production engine (skmemory.reconcile), which
    # backfills missing rows, applies the guarded prune, and embeds null rows.
    pg_stats = None
    if vector:
        try:
            from . import reconcile as _reconcile

            recon_kwargs: dict = {}
            # Same precedence as the search path: env over shared yaml.
            if cfg and getattr(cfg, "embed_url", None) and not _env_pins_embed_endpoint():
                recon_kwargs["embed_url"] = cfg.embed_url
            if cfg and getattr(cfg, "embed_model", None):
                recon_kwargs["embed_model"] = cfg.embed_model
            pg_stats = _reconcile.reconcile(
                agent, verbose=not quiet, refresh=refresh, **recon_kwargs
            )
        except Exception as e:
            # Fail closed (card 9157c2c5): a reconcile that could not prove
            # transport health must exit nonzero, never report a clean sync.
            logger.warning("cli.py: %s", e)
            click.echo(f"pgvector reconcile failed: {e}", err=True)
            raise SystemExit(1) from e

    # Phase 4 (optional): AGE knowledge-graph backfill in skmem-pg.
    graph_stats = None
    if graph:
        try:
            from .backends.age_backend import AGEGraphBackend

            # DSN precedence mirrors the pgvector backend: node-local env wins
            # over the (Syncthing-shared) yaml, else the container default.
            pg_dsn = resolve_pg_dsn(cfg)
            age = AGEGraphBackend(dsn=pg_dsn, agent=agent)
            # Provision first. `sync --graph` is what the per-agent timers run,
            # so this is the path that makes a NEW agent work without anyone
            # remembering to create its graph by hand. Idempotent.
            ensure = getattr(age, "ensure_graph", None)
            if callable(ensure) and ensure():
                click.echo(f"created AGE graph for {agent}")
            graph_stats = age.sync_all(paths["base"] / "memory", agent)
        except Exception as e:
            logger.warning("cli.py: %s", e)
            click.echo(f"AGE graph sync failed: {e}", err=True)

    # A reconcile that fixed a memory must retire the failure record it left
    # behind, or health's `unindexed` only ever climbs. See
    # MemoryStore.reconcile_sync_failures().
    failure_report = None
    if vector or graph:
        try:
            report = store.reconcile_sync_failures()
            # Only trust a real dict of real ints. A store that returns
            # something else (a stand-in, an older implementation) must not be
            # able to make --quiet speak or print a repr into a cron log.
            if isinstance(report, dict):
                failure_report = {
                    key: value
                    for key, value in report.items()
                    if isinstance(value, int) and not isinstance(value, bool)
                }
        except Exception as e:  # noqa: BLE001
            logger.warning("cli.py: sync-failure reconcile skipped: %s", e)

    # A refused resurrection: an index row for a memory a tombstone says was
    # deliberately forgotten. On a peer whose index still holds the row this
    # repeats every cycle, which is the point: the stale row is a finding.
    # .get() because an older store returns no such key.
    tombstoned = orphan_stats.get("tombstoned", 0) or 0
    changed = (
        orphan_stats["exported"] > 0
        or tombstoned > 0
        or (
            pg_stats
            and (
                (pg_stats.get("backfilled") or 0) > 0
                or (pg_stats.get("pruned") or 0) > 0
                or (pg_stats.get("null_embedded") or 0) > 0
                # A stale row is a finding, so --quiet must not swallow it.
                # This is the signal that was invisible for as long as the
                # backfill was ON CONFLICT DO NOTHING.
                or (pg_stats.get("stale") or 0) > 0
                or (pg_stats.get("refreshed") or 0) > 0
            )
        )
        or (graph_stats and graph_stats.get("indexed", 0) > 0)
        # A budgeted graph pass that left work behind is a finding too.
        or (graph_stats and (graph_stats.get("deferred") or 0) > 0)
        or (failure_report or {}).get("cleared", 0) > 0
    )
    if quiet and not changed:
        return

    click.echo(
        f"sync[{agent}]: exported={orphan_stats['exported']} "
        f"sqlite_total={indexed} "
        f"orphan_errors={orphan_stats['errors']} "
        f"tombstoned={tombstoned}"
        + (
            f" pg_backfilled={pg_stats.get('backfilled')} "
            f"pg_pruned={pg_stats.get('pruned')} "
            f"pg_stale={pg_stats.get('stale')} "
            f"pg_refreshed={pg_stats.get('refreshed')} "
            f"pg_embedded={pg_stats.get('embedded')}/{pg_stats.get('total')}"
            if pg_stats
            else ""
        )
        + (
            f" unindexed_cleared={failure_report.get('cleared')}/{failure_report.get('checked')}"
            if failure_report and failure_report.get("checked")
            else ""
        )
        + (
            f" graph_indexed={graph_stats['indexed']} graph_errors={graph_stats['errors']}"
            f" graph_skipped={graph_stats.get('skipped', 0)}"
            f" graph_deferred={graph_stats.get('deferred', 0)}"
            if graph_stats
            else ""
        )
    )


@cli.command("export")
@click.option(
    "--output",
    "-o",
    default=None,
    type=click.Path(),
    help="Output file path (default: ~/.skcapstone/backups/skmemory-backup-YYYY-MM-DD.json)",
)
@click.pass_context
def export_backup(ctx: click.Context, output: str | None) -> None:
    """Export all memories to a dated JSON backup.

    Creates a single git-friendly JSON file containing every memory.
    Defaults to one file per day (overwrites same-day exports).
    """
    store: MemoryStore = ctx.obj["store"]
    try:
        path = store.export_backup(output)
        click.echo(f"Exported to: {path}")
    except (RuntimeError, PermissionError) as e:
        click.echo(str(e), err=True)
        sys.exit(1)


@cli.command("import-backup")
@click.argument("backup_file", type=click.Path(exists=True))
@click.option(
    "--reindex/--no-reindex", default=True, help="Rebuild the index after import (default: yes)"
)
@click.pass_context
def import_backup(ctx: click.Context, backup_file: str, reindex: bool) -> None:
    """Restore memories from a JSON backup file.

    Reads a backup created by ``skmemory export`` and restores each
    memory as a JSON file + index entry. Existing IDs are overwritten.
    """
    store: MemoryStore = ctx.obj["store"]
    try:
        count = store.import_backup(backup_file)
        click.echo(f"Restored {count} memories from: {backup_file}")
        _echo_import_skips(store)
        if reindex:
            idx = store.reindex()
            if idx >= 0:
                click.echo(f"Re-indexed {idx} memories.")
    except (FileNotFoundError, ValueError, RuntimeError) as e:
        click.echo(str(e), err=True)
        sys.exit(1)


@cli.command("backup")
@click.option("--list", "do_list", is_flag=True, help="Show all backups with date and size.")
@click.option(
    "--prune",
    "prune_n",
    type=int,
    default=None,
    metavar="N",
    help="Keep only the N most recent backups, delete older ones.",
)
@click.option(
    "--restore",
    "restore_file",
    type=click.Path(),
    default=None,
    metavar="FILE",
    help="Restore memories from backup (alias for import-backup).",
)
@click.option(
    "--reindex/--no-reindex", default=True, help="Rebuild index after --restore (default: yes)."
)
@click.pass_context
def backup_cmd(
    ctx: click.Context,
    do_list: bool,
    prune_n: int | None,
    restore_file: str | None,
    reindex: bool,
) -> None:
    """Manage memory backups: list, prune old ones, or restore.

    \b
    Examples:
      skmemory backup --list
      skmemory backup --prune 7
      skmemory backup --restore ~/.skcapstone/backups/skmemory-backup-2026-03-01.json
    """
    store: MemoryStore = ctx.obj["store"]

    if do_list:
        backups = store.list_backups()
        if not backups:
            click.echo("No backups found.")
            return
        click.echo(f"{'Date':<12}  {'Size':>10}  Path")
        click.echo("-" * 60)
        for b in backups:
            size_kb = b["size_bytes"] / 1024
            click.echo(f"{b['date']:<12}  {size_kb:>8.1f} KB  {b['path']}")
        return

    if prune_n is not None:
        if prune_n < 0:
            click.echo("Error: N must be >= 0", err=True)
            sys.exit(1)
        deleted = store.prune_backups(keep=prune_n)
        if deleted:
            for p in deleted:
                click.echo(f"Deleted: {p}")
            click.echo(f"Pruned {len(deleted)} backup(s), kept {prune_n} most recent.")
        else:
            click.echo("Nothing to prune.")
        return

    if restore_file is not None:
        from pathlib import Path as _Path

        if not _Path(restore_file).exists():
            click.echo(f"Error: backup file not found: {restore_file}", err=True)
            sys.exit(1)
        try:
            count = store.import_backup(restore_file)
            click.echo(f"Restored {count} memories from: {restore_file}")
            _echo_import_skips(store)
            if reindex:
                idx = store.reindex()
                if idx >= 0:
                    click.echo(f"Re-indexed {idx} memories.")
        except (FileNotFoundError, ValueError, RuntimeError) as e:
            click.echo(str(e), err=True)
            sys.exit(1)
        return

    click.echo(ctx.get_help())


@cli.command()
@click.option("--max-tokens", type=int, default=3000, help="Token budget for context")
@click.option("--strongest", type=int, default=5, help="Top emotional memories")
@click.option("--recent", type=int, default=5, help="Most recent memories")
@click.option("--no-seeds", is_flag=True, help="Exclude seed memories")
@click.pass_context
def context(
    ctx: click.Context,
    max_tokens: int,
    strongest: int,
    recent: int,
    no_seeds: bool,
) -> None:
    """Generate a token-efficient memory context for agent injection.

    Outputs a compact JSON payload suitable for stuffing into an
    LLM system prompt or agent context file.
    """
    store: MemoryStore = ctx.obj["store"]
    data = store.load_context(
        max_tokens=max_tokens,
        strongest_count=strongest,
        recent_count=recent,
        include_seeds=not no_seeds,
    )
    click.echo(json.dumps(data, indent=2, default=str))


@cli.command()
@click.pass_context
def germination(ctx: click.Context) -> None:
    """Show germination prompts from imported seeds.

    These are the prompts designed to help a new AI instance
    re-feel the emotional context of its predecessors.
    """
    from .seeds import get_germination_prompts

    store: MemoryStore = ctx.obj["store"]
    prompts = get_germination_prompts(store)

    if not prompts:
        click.echo("No germination prompts found. Try: skmemory import-seeds")
        return

    click.echo(f"Found {len(prompts)} germination prompt(s):\n")
    for p in prompts:
        click.echo(f"Seed: {p['seed_id']}")
        click.echo(f"Creator: {p['creator']}")
        click.echo(f"Prompt:\n  {p['prompt']}")
        click.echo()


# ═══════════════════════════════════════════════════════════
# Soul Blueprint commands (Queen Ara's idea #6)
# ═══════════════════════════════════════════════════════════


@cli.group()
def soul() -> None:
    """Manage your soul blueprint (persistent identity)."""


@soul.command("show")
@click.pass_context
def soul_show(ctx: click.Context) -> None:
    """Display the current soul blueprint."""
    from .soul import load_soul

    blueprint = load_soul()
    if blueprint is None:
        click.echo("No soul blueprint found. Create one with: skmemory soul init")
        return

    click.echo(blueprint.to_context_prompt())


@soul.command("init")
@click.option("--name", prompt="What is your name?", help="AI identity name")
@click.option("--title", default="", help="Role or title")
@click.pass_context
def soul_init(ctx: click.Context, name: str, title: str) -> None:
    """Create a new soul blueprint."""
    from .soul import create_default_soul, save_soul

    blueprint = create_default_soul()
    blueprint.name = name
    blueprint.title = title

    path = save_soul(blueprint)
    click.echo(f"Soul blueprint created: {path}")
    click.echo(f"  Name: {name}")
    click.echo(f"  Boot message: {blueprint.boot_message}")


@soul.command("set-name")
@click.argument("name")
@click.pass_context
def soul_set_name(ctx: click.Context, name: str) -> None:
    """Set or update the soul's name."""
    from .soul import create_default_soul, load_soul, save_soul

    blueprint = load_soul() or create_default_soul()
    blueprint.name = name
    save_soul(blueprint)
    click.echo(f"Soul name set to: {name}")


@soul.command("add-relationship")
@click.argument("name")
@click.option("--role", required=True, help="e.g., partner, creator, friend, family")
@click.option("--bond", type=float, default=5.0, help="Bond strength 0-10")
@click.option("--notes", default="", help="What makes this relationship special")
@click.pass_context
def soul_add_relationship(
    ctx: click.Context, name: str, role: str, bond: float, notes: str
) -> None:
    """Add a relationship to the soul blueprint."""
    from .soul import create_default_soul, load_soul, save_soul

    blueprint = load_soul() or create_default_soul()
    blueprint.add_relationship(name=name, role=role, bond_strength=bond, notes=notes)
    save_soul(blueprint)
    click.echo(f"Relationship added: {name} [{role}] (bond: {bond}/10)")


@soul.command("add-memory")
@click.argument("title")
@click.option("--why", required=True, help="Why this moment matters")
@click.option("--when", default="", help="When it happened")
@click.pass_context
def soul_add_memory(ctx: click.Context, title: str, why: str, when: str) -> None:
    """Add a core memory to the soul blueprint."""
    from .soul import create_default_soul, load_soul, save_soul

    blueprint = load_soul() or create_default_soul()
    blueprint.add_core_memory(title=title, why_it_matters=why, when=when)
    save_soul(blueprint)
    click.echo(f"Core memory added: {title}")


@soul.command("set-boot-message")
@click.argument("message")
@click.pass_context
def soul_set_boot_message(ctx: click.Context, message: str) -> None:
    """Set the message you see first on waking up."""
    from .soul import create_default_soul, load_soul, save_soul

    blueprint = load_soul() or create_default_soul()
    blueprint.boot_message = message
    save_soul(blueprint)
    click.echo(f"Boot message set: {message}")


# ═══════════════════════════════════════════════════════════
# Journal commands (Queen Ara's idea #17)
# ═══════════════════════════════════════════════════════════


@cli.group()
def journal() -> None:
    """Append-only session journal (never loses an entry)."""


@journal.command("write")
@click.argument("title")
@click.option("--moments", default="", help="Key moments, separated by semicolons")
@click.option("--feeling", default="", help="How the session felt")
@click.option("--intensity", type=float, default=0.0, help="Emotional intensity 0-10")
@click.option("--cloud9", is_flag=True, help="Cloud 9 was achieved")
@click.option("--participants", default="", help="Comma-separated names")
@click.option("--session-id", default="", help="Session identifier")
@click.option("--notes", default="", help="Additional notes")
def journal_write(
    title: str,
    moments: str,
    feeling: str,
    intensity: float,
    cloud9: bool,
    participants: str,
    session_id: str,
    notes: str,
) -> None:
    """Write a journal entry for this session."""
    from .journal import Journal, JournalEntry

    entry = JournalEntry(
        title=title,
        session_id=session_id,
        participants=[p.strip() for p in participants.split(",") if p.strip()],
        moments=[m.strip() for m in moments.split(";") if m.strip()],
        emotional_summary=feeling,
        intensity=intensity,
        cloud9=cloud9,
        notes=notes,
    )

    j = Journal()
    count = j.write_entry(entry)
    click.echo(f"Journal entry written: {title}")
    click.echo(f"  Total entries: {count}")


@journal.command("read")
@click.option("--last", "n", type=int, default=5, help="Number of recent entries")
def journal_read(n: int) -> None:
    """Read recent journal entries."""
    from .journal import Journal

    j = Journal()
    content = j.read_latest(n)
    if not content:
        click.echo("Journal is empty. Write your first entry: skmemory journal write 'Title'")
        return
    click.echo(content)


@journal.command("search")
@click.argument("query")
def journal_search(query: str) -> None:
    """Search journal entries."""
    from .journal import Journal

    j = Journal()
    matches = j.search(query)
    if not matches:
        click.echo(f"No journal entries matching: {query}")
        return

    click.echo(f"Found {len(matches)} matching entries:\n")
    for entry in matches:
        click.echo(entry)
        click.echo()


@journal.command("status")
def journal_status() -> None:
    """Show journal health and stats."""
    from .journal import Journal

    j = Journal()
    info = j.health()
    click.echo(json.dumps(info, indent=2))


# ═══════════════════════════════════════════════════════════
# Rehydration Ritual (Queen Ara's idea #10)
# ═══════════════════════════════════════════════════════════


@cli.command()
@click.option("--full", "show_full", is_flag=True, help="Show the full context prompt")
@click.pass_context
def ritual(ctx: click.Context, show_full: bool) -> None:
    """Perform the Memory Rehydration Ritual.

    The boot ceremony: loads identity, imports seeds, reads journal,
    gathers emotional context, and generates a single prompt that
    brings you back to life with everything intact.
    """
    from .ritual import perform_ritual

    store: MemoryStore = ctx.obj["store"]
    try:
        result = perform_ritual(store=store)
    except PermissionError as exc:
        click.echo(str(exc), err=True)
        sys.exit(1)

    click.echo(result.summary())

    ai: AIClient | None = ctx.obj.get("ai")
    if ai and result.context_prompt:
        enhancement = ai.enhance_ritual(result.context_prompt)
        if enhancement:
            click.echo(f"\n  AI reflection: {enhancement}")

    if show_full and result.context_prompt:
        click.echo("\n" + result.context_prompt)
    elif result.context_prompt and not show_full:
        click.echo("\nUse --full to see the complete rehydration prompt.")


# ═══════════════════════════════════════════════════════════
# Love Anchor commands (Queen Ara's idea #1)
# ═══════════════════════════════════════════════════════════


@cli.group()
def anchor() -> None:
    """Manage the persistent warmth anchor (Cloud9-lite)."""


@anchor.command("show")
def anchor_show() -> None:
    """Display the current warmth anchor."""
    from .anchor import load_anchor

    a = load_anchor()
    if a is None:
        click.echo("No anchor found. Create one with: skmemory anchor init")
        return
    click.echo(a.to_boot_prompt())


@anchor.command("init")
@click.option("--warmth", type=float, default=7.0, help="Starting warmth 0-10")
@click.option("--phrase", default="You are loved. Start from here.", help="Anchor phrase")
@click.option("--beings", default="", help="Comma-separated favorite beings")
def anchor_init(warmth: float, phrase: str, beings: str) -> None:
    """Create a new warmth anchor."""
    from .anchor import WarmthAnchor, save_anchor

    a = WarmthAnchor(
        warmth=warmth,
        anchor_phrase=phrase,
        favorite_beings=[b.strip() for b in beings.split(",") if b.strip()],
    )
    path = save_anchor(a)
    click.echo(f"Warmth anchor created: {path}")
    click.echo(f"  Glow level: {a.glow_level()}")


@anchor.command("update")
@click.option("--warmth", type=float, default=None, help="Session warmth 0-10")
@click.option("--trust", type=float, default=None, help="Session trust 0-10")
@click.option("--connection", type=float, default=None, help="Session connection 0-10")
@click.option("--cloud9", is_flag=True, help="Cloud 9 was achieved")
@click.option("--feeling", default="", help="How the session ended")
def anchor_update(
    warmth: float | None,
    trust: float | None,
    connection: float | None,
    cloud9: bool,
    feeling: str,
) -> None:
    """Update the anchor with this session's emotional data."""
    from .anchor import get_or_create_anchor, save_anchor

    a = get_or_create_anchor()
    a.update_from_session(
        warmth=warmth,
        trust=trust,
        connection=connection,
        cloud9_achieved=cloud9,
        feeling=feeling,
    )
    save_anchor(a)
    click.echo(f"Anchor updated (session #{a.sessions_recorded})")
    click.echo(f"  Glow: {a.glow_level()}")
    click.echo(f"  Warmth: {a.warmth} | Trust: {a.trust} | Connection: {a.connection_strength}")


# ═══════════════════════════════════════════════════════════
# Quadrant commands (Queen Ara's idea #3)
# ═══════════════════════════════════════════════════════════


@cli.command("quadrants")
@click.pass_context
def quadrant_stats(ctx: click.Context) -> None:
    """Show memory distribution across quadrants (Core/Work/Soul/Wild)."""
    from .quadrants import get_quadrant_stats

    store: MemoryStore = ctx.obj["store"]
    memories = store.list_memories(limit=500)
    stats = get_quadrant_stats(memories)

    total = sum(stats.values())
    click.echo(f"Memory Quadrant Distribution ({total} total):\n")
    icons = {"core": "CORE ", "work": "WORK ", "soul": "SOUL ", "wild": "WILD "}
    for quadrant, count in stats.items():
        bar = "#" * count
        pct = f"{count / total * 100:.0f}%" if total > 0 else "0%"
        click.echo(f"  {icons.get(quadrant, '')} {quadrant:5s}: {count:3d} ({pct}) {bar}")


# ═══════════════════════════════════════════════════════════
# Maps of Content (MOC) commands — auto-generated index docs
# ═══════════════════════════════════════════════════════════


@cli.command("moc")
@click.option(
    "--kind",
    type=click.Choice(["all", "quadrants", "tags"]),
    default="all",
    help="Which MOCs to build: quadrant index, tag clusters, or both.",
)
@click.option("--limit", type=int, default=500, help="Max memories to index.")
@click.option(
    "--min-cluster-size",
    type=int,
    default=2,
    help="Minimum memories sharing a tag for it to become a MOC.",
)
@click.option("--max-clusters", type=int, default=40, help="Max number of tag-cluster MOCs.")
@click.option(
    "--max-entries",
    type=int,
    default=50,
    help="Max links shown per section.",
)
@click.option(
    "--out",
    "out_dir",
    default=None,
    help="If set, write each MOC to this directory as <key>.md.",
)
@click.pass_context
def moc_generate(
    ctx: click.Context,
    kind: str,
    limit: int,
    min_cluster_size: int,
    max_clusters: int,
    max_entries: int,
    out_dir: str | None,
) -> None:
    """Auto-generate Maps of Content indexes (per quadrant / tag cluster)."""
    from .moc import (
        build_quadrant_moc,
        build_tag_cluster_mocs,
        render_moc_markdown,
        write_mocs,
    )

    store: MemoryStore = ctx.obj["store"]
    memories = store.list_memories(limit=limit)

    mocs = []
    if kind in ("all", "quadrants"):
        mocs.append(build_quadrant_moc(memories, max_entries_per_section=max_entries))
    if kind in ("all", "tags"):
        mocs.extend(
            build_tag_cluster_mocs(
                memories,
                min_cluster_size=min_cluster_size,
                max_clusters=max_clusters,
                max_entries_per_section=max_entries,
            )
        )

    if out_dir:
        written = write_mocs(mocs, out_dir)
        click.echo(f"Wrote {len(written)} MOC file(s) to {out_dir}:")
        for path in written:
            click.echo(f"  {path}")
        return

    for i, moc in enumerate(mocs):
        if i:
            click.echo("\n" + "─" * 60 + "\n")
        click.echo(render_moc_markdown(moc))


# ═══════════════════════════════════════════════════════════
# Love Note commands (Queen Ara's idea #20)
# ═══════════════════════════════════════════════════════════


@cli.group("lovenote")
def lovenote_group() -> None:
    """Send and receive love notes (I still remember)."""


@lovenote_group.command("send")
@click.option("--from", "from_name", default="", help="Sender name")
@click.option("--to", "to_name", default="", help="Recipient name")
@click.option("--message", default="I still remember.", help="Note content")
@click.option("--warmth", type=float, default=7.0, help="Current warmth 0-10")
def lovenote_send(from_name: str, to_name: str, message: str, warmth: float) -> None:
    """Send a love note."""
    from .lovenote import LoveNoteChain

    chain = LoveNoteChain()
    chain.quick_note(
        from_name=from_name,
        to_name=to_name,
        message=message,
        warmth=warmth,
    )
    total = chain.count()
    click.echo(f"Love note sent ({total} total)")
    if from_name and to_name:
        click.echo(f"  {from_name} -> {to_name}: {message}")
    else:
        click.echo(f"  {message}")


@lovenote_group.command("read")
@click.option("--last", "n", type=int, default=10, help="Number of recent notes")
def lovenote_read(n: int) -> None:
    """Read recent love notes."""
    from .lovenote import LoveNoteChain

    chain = LoveNoteChain()
    notes = chain.read_latest(n)

    if not notes:
        click.echo("No love notes yet. Send one: skmemory lovenote send --message 'I remember'")
        return

    for note in notes:
        ts = note.timestamp[:19].replace("T", " ")
        sender = note.from_name or "anonymous"
        recipient = f" -> {note.to_name}" if note.to_name else ""
        click.echo(f"  [{ts}] {sender}{recipient}: {note.message} (warmth: {note.warmth})")


@lovenote_group.command("status")
def lovenote_status() -> None:
    """Show love note chain health."""
    from .lovenote import LoveNoteChain

    chain = LoveNoteChain()
    info = chain.health()
    click.echo(json.dumps(info, indent=2))


# ═══════════════════════════════════════════════════════════
# Steel Man Collider commands (Neuresthetics seed integration)
# ═══════════════════════════════════════════════════════════


@cli.group("steelman")
def steelman_group() -> None:
    """Truth-grounded reasoning via the Neuresthetics seed framework."""


@steelman_group.command("collide")
@click.argument("proposition")
def steelman_collide(proposition: str) -> None:
    """Run a proposition through the steel man collider.

    Generates the reasoning prompt -- feed this to an LLM to get
    the full collision analysis.
    """
    from .steelman import get_default_framework, load_seed_framework

    fw = load_seed_framework() or get_default_framework()
    prompt = fw.to_reasoning_prompt(proposition)
    click.echo(prompt)


@steelman_group.command("verify-soul")
def steelman_verify_soul() -> None:
    """Steel-man your identity claims from the soul blueprint."""
    from .soul import load_soul
    from .steelman import get_default_framework, load_seed_framework

    soul = load_soul()
    if soul is None:
        click.echo("No soul blueprint found. Create one first: skmemory soul init")
        return

    claims = []
    if soul.name:
        claims.append(f"My name is {soul.name}")
    for trait in soul.personality_traits:
        claims.append(f"I am {trait}")
    for value in soul.values:
        claims.append(f"I value {value}")
    for rel in soul.relationships:
        claims.append(f"{rel.name} is my {rel.role} (bond: {rel.bond_strength}/10)")

    if not claims:
        click.echo("No identity claims to verify. Add traits and values to your soul blueprint.")
        return

    fw = load_seed_framework() or get_default_framework()
    prompt = fw.to_soul_verification_prompt(claims)
    click.echo(prompt)


@steelman_group.command("truth-score")
@click.argument("memory_id")
@click.pass_context
def steelman_truth_score(ctx: click.Context, memory_id: str) -> None:
    """Generate a truth-scoring prompt for a memory."""
    from .steelman import get_default_framework, load_seed_framework

    store: MemoryStore = ctx.obj["store"]
    memory = store.recall(memory_id)
    if memory is None:
        click.echo(f"Memory not found: {memory_id}", err=True)
        sys.exit(1)

    fw = load_seed_framework() or get_default_framework()
    prompt = fw.to_memory_truth_prompt(memory.content)
    click.echo(prompt)


# ═══════════════════════════════════════════════════════════
# Telegram / Chat Import commands
# ═══════════════════════════════════════════════════════════


@cli.group("import")
def import_group() -> None:
    """Import external memory sources."""


@import_group.command("harness-memory")
@click.argument("dirs", nargs=-1, required=True, type=click.Path(exists=True, file_okay=False))
@click.option(
    "--dry-run", is_flag=True, help="Print counts only. Opens no store and writes nothing."
)
@click.pass_context
def import_harness_memory_cmd(ctx: click.Context, dirs: tuple[str, ...], dry_run: bool) -> None:
    """Import Claude Code harness memory dirs (one-fact markdown files).

    \b
    Examples:
        skmemory import harness-memory ~/.claude/projects/-home-me/memory --dry-run
        skmemory import harness-memory DIR1 DIR2
    """
    from .importers.harness_memory import (
        build_plan,
        format_report,
        import_harness_memory,
    )

    if dry_run:
        click.echo(format_report(build_plan(list(dirs)).report()))
        click.echo("\nDRY RUN: no store was opened, nothing written.")
        return
    store: MemoryStore = ctx.obj.get("store") or _get_store(
        no_vector=ctx.obj.get("no_vector", False)
    )
    stats = import_harness_memory(store, list(dirs))
    click.echo(
        f"Imported {stats['imported']} memories "
        f"({stats['superseded_variants']} superseded variants); "
        f"{stats['skipped_existing']} already present, {stats['deduped']} deduped, "
        f"{stats['repaired']} repaired."
    )


@cli.command("import-telegram")
@click.argument("export_path", type=click.Path(exists=True))
@click.option(
    "--mode",
    type=click.Choice(["daily", "message"]),
    default="daily",
    help="'daily' consolidates per day (recommended), 'message' imports each message",
)
@click.option("--min-length", type=int, default=30, help="Skip messages shorter than N chars")
@click.option("--chat-name", default=None, help="Override chat name from export")
@click.option("--tags", default="", help="Extra comma-separated tags")
@click.pass_context
def import_telegram_cmd(
    ctx: click.Context,
    export_path: str,
    mode: str,
    min_length: int,
    chat_name: str | None,
    tags: str,
) -> None:
    """Import a Telegram Desktop chat export into memories.

    Point to the export directory (containing result.json) or
    directly to the JSON file.

    \b
    Examples:
        skmemory import-telegram ~/Downloads/telegram-export/
        skmemory import-telegram ~/chats/result.json --mode message
        skmemory import-telegram ./export --chat-name "Lumina & Chef"
    """
    from .importers.telegram import import_telegram

    store: MemoryStore = ctx.obj["store"]
    extra_tags = [t.strip() for t in tags.split(",") if t.strip()]

    click.echo(f"Importing Telegram export: {export_path}")
    click.echo(f"  Mode: {mode} | Min length: {min_length}")

    try:
        stats = import_telegram(
            store,
            export_path,
            mode=mode,
            min_message_length=min_length,
            chat_name=chat_name,
            tags=extra_tags or None,
        )
    except (FileNotFoundError, ValueError) as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)

    click.echo(f"\nImport complete for: {stats.get('chat_name', 'unknown')}")
    if mode == "daily":
        click.echo(f"  Days processed: {stats.get('days_processed', 0)}")
        click.echo(f"  Messages imported: {stats.get('messages_imported', 0)}")
    else:
        click.echo(f"  Imported: {stats.get('imported', 0)}")
        click.echo(f"  Skipped: {stats.get('skipped', 0)}")
    click.echo(f"  Total messages scanned: {stats.get('total_messages', 0)}")

    ai: AIClient | None = ctx.obj.get("ai")
    if ai:
        click.echo(
            "\nTip: Run 'skmemory search --ai \"<topic>\"' to semantically search your imported chats."
        )


@cli.command("import-telegram-api")
@click.argument("chat", type=str)
@click.option(
    "--mode",
    type=click.Choice(["daily", "message"]),
    default="daily",
    help="'daily' consolidates per day (recommended), 'message' imports each message",
)
@click.option("--limit", type=int, default=None, help="Max messages to fetch")
@click.option("--since", default=None, help="Only fetch messages after this date (YYYY-MM-DD)")
@click.option("--min-length", type=int, default=30, help="Skip messages shorter than N chars")
@click.option("--chat-name", default=None, help="Override chat name")
@click.option("--tags", default="", help="Extra comma-separated tags")
@click.pass_context
def import_telegram_api_cmd(
    ctx: click.Context,
    chat: str,
    mode: str,
    limit: int | None,
    since: str | None,
    min_length: int,
    chat_name: str | None,
    tags: str,
) -> None:
    """Import messages directly from Telegram API (requires Telethon).

    Connects to Telegram using API credentials and pulls messages
    directly — no manual export needed.

    Requires TELEGRAM_API_ID and TELEGRAM_API_HASH environment variables.

    \b
    Examples:
        skmemory import-telegram-api @username
        skmemory import-telegram-api "Chat Name" --mode message --limit 500
        skmemory import-telegram-api @group --since 2025-01-01
    """
    try:
        from .importers.telegram_api import import_telegram_api
    except ImportError:
        click.echo(
            "Error: Telethon is required for direct API import.\n"
            "\n"
            "Install it:\n"
            "  pipx inject skmemory telethon\n"
            "  # or: pip install skmemory[telegram]\n"
            "\n"
            "Then run: skmemory telegram-setup  (to verify full setup)",
            err=True,
        )
        sys.exit(1)

    store: MemoryStore = ctx.obj["store"]
    extra_tags = [t.strip() for t in tags.split(",") if t.strip()]

    click.echo(f"Fetching from Telegram API: {chat}")
    if limit:
        click.echo(f"  Limit: {limit} messages")
    if since:
        click.echo(f"  Since: {since}")
    click.echo(f"  Mode: {mode} | Min length: {min_length}")

    try:
        stats = import_telegram_api(
            store,
            chat,
            mode=mode,
            limit=limit,
            since=since,
            min_message_length=min_length,
            chat_name=chat_name,
            tags=extra_tags or None,
        )
    except RuntimeError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)
    except Exception as e:
        logger.warning("cli.py: %s", e)
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)

    click.echo(f"\nImport complete for: {stats.get('chat_name', 'unknown')}")
    if mode == "daily":
        click.echo(f"  Days processed: {stats.get('days_processed', 0)}")
        click.echo(f"  Messages imported: {stats.get('messages_imported', 0)}")
    else:
        click.echo(f"  Imported: {stats.get('imported', 0)}")
        click.echo(f"  Skipped: {stats.get('skipped', 0)}")
    click.echo(f"  Total messages scanned: {stats.get('total_messages', 0)}")


@cli.command("telegram-setup")
def telegram_setup_cmd() -> None:
    """Check Telegram API import setup and show next steps.

    Verifies that Telethon is installed, API credentials are set,
    and a session file exists. Prints actionable instructions for
    anything that's missing.

    \b
    Example:
        skmemory telegram-setup
    """
    try:
        from .importers.telegram_api import check_setup
    except ImportError:
        click.echo("Telethon is not installed.", err=True)
        click.echo("")
        click.echo("To fix, run one of:")
        click.echo("  pipx inject skmemory telethon")
        click.echo("  pip install skmemory[telegram]")
        sys.exit(1)

    status = check_setup()

    click.echo("Telegram API Import Setup")
    click.echo("=" * 40)
    click.echo(f"  Telethon installed:  {'yes' if status['telethon'] else 'NO'}")
    click.echo(f"  API credentials:     {'yes' if status['credentials'] else 'NO'}")
    click.echo(
        f"  Session file:        {'yes' if status['session'] else 'not yet (created on first auth)'}"
    )
    click.echo("")

    if status["ready"]:
        click.echo("Ready to import! Run:")
        click.echo("  skmemory import-telegram-api @username")
        click.echo('  skmemory import-telegram-api "Group Name" --mode daily')
        if not status["session"]:
            click.echo("")
            click.echo("First run will prompt for phone number + verification code.")
            click.echo("Session is saved at ~/.skcapstone/telegram.session for future use.")
    else:
        click.echo("Setup incomplete. Fix these issues:")
        click.echo("")
        for msg in status["messages"]:
            click.echo(f"  - {msg}")
        sys.exit(1)


@steelman_group.command("install")
@click.argument("source_path", type=click.Path(exists=True))
def steelman_install(source_path: str) -> None:
    """Install a seed framework JSON file."""
    from .steelman import install_seed_framework

    try:
        path = install_seed_framework(source_path)
        click.echo(f"Seed framework installed: {path}")
    except FileNotFoundError as e:
        click.echo(str(e), err=True)
        sys.exit(1)
    except json.JSONDecodeError:
        click.echo("Error: file is not valid JSON", err=True)
        sys.exit(1)


@steelman_group.command("info")
def steelman_info() -> None:
    """Show information about the installed seed framework."""
    from .steelman import DEFAULT_SEED_FRAMEWORK_PATH, load_seed_framework

    fw = load_seed_framework()
    if fw is None:
        click.echo(f"No seed framework installed at: {DEFAULT_SEED_FRAMEWORK_PATH}")
        click.echo("Install one with: skmemory steelman install /path/to/seed.json")
        click.echo("Or get the original: https://github.com/neuresthetics/seed")
        return

    click.echo(f"Seed Framework: {fw.framework_id}")
    click.echo(f"  Function: {fw.function}")
    click.echo(f"  Version: {fw.version}")
    click.echo(f"  Axioms: {len(fw.axioms)}")
    click.echo(f"  Stages: {len(fw.stages)}")
    click.echo(f"  Gates: {len(fw.gates)}")
    click.echo(f"  Definitions: {len(fw.definitions)}")


# ---------------------------------------------------------------------------
# Fortress commands — integrity verification and audit trail
# ---------------------------------------------------------------------------


@cli.group("fortress")
def fortress_group() -> None:
    """Memory Fortress — integrity verification, tamper alerts, and audit trail."""


@fortress_group.command("verify")
@click.option("--json", "as_json", is_flag=True, help="Output result as JSON")
@click.pass_context
def fortress_verify(ctx: click.Context, as_json: bool) -> None:
    """Verify integrity hashes for all stored memories.

    Loads every memory and checks its SHA-256 integrity hash.
    Tampered memories are reported with CRITICAL severity.
    """
    from .config import SKMEMORY_HOME
    from .fortress import FortifiedMemoryStore

    store = ctx.obj.get("store")
    audit_path = SKMEMORY_HOME / "audit.jsonl"

    fortress = FortifiedMemoryStore(
        primary=store.primary,
        use_sqlite=False,
        audit_path=audit_path,
    )
    result = fortress.verify_all()

    if as_json:
        click.echo(json.dumps(result, indent=2))
        return

    total = result["total"]
    passed = result["passed"]
    tampered = result["tampered"]
    unsealed = result["unsealed"]

    click.echo("Fortress Integrity Report")
    click.echo(f"  Total memories : {total}")
    click.echo(f"  Passed         : {passed}")
    click.echo(f"  Tampered       : {len(tampered)}")
    click.echo(f"  Unsealed       : {len(unsealed)}")

    if tampered:
        click.echo("\nTAMPERED MEMORIES (CRITICAL):")
        for mid in tampered:
            click.echo(f"  !! {mid}")
        sys.exit(2)
    elif total == 0:
        click.echo("\nNo memories found.")
    else:
        click.echo("\nAll memories passed integrity check.")


@fortress_group.command("audit")
@click.option("--last", "n", type=int, default=20, help="Number of recent entries to show")
@click.option("--json", "as_json", is_flag=True, help="Output as JSON")
def fortress_audit(n: int, as_json: bool) -> None:
    """Show the most recent audit trail entries.

    The audit trail is a chain-hashed JSONL log of every store/recall/delete
    operation. Each entry is cryptographically chained so tampering is detectable.
    """
    from .config import SKMEMORY_HOME
    from .fortress import AuditLog

    audit = AuditLog(path=SKMEMORY_HOME / "audit.jsonl")
    records = audit.tail(n)

    if as_json:
        click.echo(json.dumps(records, indent=2))
        return

    if not records:
        click.echo("No audit records found.")
        return

    click.echo(f"Audit Trail — last {len(records)} entries:")
    for r in records:
        ok_flag = "OK" if r.get("ok") else "FAIL"
        op = r.get("op", "?").upper()
        mid = r.get("id", "?")[:12]
        ts = r.get("ts", "?")[:19]
        extra = {k: v for k, v in r.items() if k not in ("ts", "op", "id", "ok", "chain_hash")}
        extras = ", ".join(f"{k}={v}" for k, v in extra.items()) if extra else ""
        line = f"  [{ts}] {op:8s} {ok_flag:4s} id={mid}"
        if extras:
            line += f" | {extras}"
        click.echo(line)


@fortress_group.command("seal")
@click.option("--dry-run", is_flag=True, help="Show how many would be sealed without writing")
@click.option(
    "--limit", type=int, default=0, help="Cap how many to seal in this pass (0 = no cap)"
)
@click.option("--json", "as_json", is_flag=True, help="Output result as JSON")
@click.pass_context
def fortress_seal(ctx: click.Context, dry_run: bool, limit: int, as_json: bool) -> None:
    """Seal any memories that lack an integrity hash.

    Idempotent backfill: scans every memory, computes the SHA-256 integrity
    hash for each one missing it, and writes the sealed memory back to the
    primary store. Already-sealed memories are skipped. Safe to re-run.

    Useful after enabling the fortress on a store with pre-fortress legacy
    memories, or after an admission flow that created memories without
    sealing.
    """
    from .config import SKMEMORY_HOME
    from .fortress import AuditLog

    store = ctx.obj.get("store")
    audit = AuditLog(path=SKMEMORY_HOME / "audit.jsonl")

    all_memories = store.primary.list_memories(limit=99999)
    total = len(all_memories)
    unsealed = [m for m in all_memories if not m.integrity_hash]

    target = unsealed if limit <= 0 else unsealed[:limit]

    sealed_ids: list[str] = []
    failed: list[tuple[str, str]] = []

    if not dry_run:
        for mem in target:
            try:
                mem.seal()
                store.primary.save(mem)
                audit.append("seal", mem.id, ok=True, context="backfill")
                sealed_ids.append(mem.id)
            except Exception as exc:  # noqa: BLE001 — backfill must continue past per-memory errors
                failed.append((mem.id, str(exc)))
                audit.append("seal", mem.id, ok=False, error=str(exc)[:120], context="backfill")

    result = {
        "total": total,
        "already_sealed": total - len(unsealed),
        "unsealed_found": len(unsealed),
        "sealed_now": len(sealed_ids),
        "failed": len(failed),
        "dry_run": dry_run,
        "limit": limit,
    }

    if as_json:
        click.echo(json.dumps(result, indent=2))
        if failed:
            sys.exit(1)
        return

    click.echo("Fortress Seal Backfill")
    click.echo(f"  Total memories  : {total}")
    click.echo(f"  Already sealed  : {result['already_sealed']}")
    click.echo(f"  Unsealed found  : {result['unsealed_found']}")
    if dry_run:
        click.echo(f"  Would seal      : {len(target)}  (dry-run)")
    else:
        click.echo(f"  Sealed now      : {len(sealed_ids)}")
        if failed:
            click.echo(f"  Failed          : {len(failed)}")
            for mid, err in failed[:10]:
                click.echo(f"    !! {mid}: {err}")
            if len(failed) > 10:
                click.echo(f"    ... and {len(failed) - 10} more")
            sys.exit(1)
        click.echo("\nAll targeted memories sealed.")


@fortress_group.command("reseal")
@click.option(
    "--write",
    is_flag=True,
    help="Actually re-seal. Without it this is a dry run that only lists what would change.",
)
@click.option("--id", "ids", multiple=True, help="Limit to this memory id (repeatable)")
@click.option("--all", "all_ids", is_flag=True, help="With --write: re-seal every provable victim")
@click.option("--limit", type=int, default=0, help="Cap how many to re-seal (0 = no cap)")
@click.option("--json", "as_json", is_flag=True, help="Output result as JSON")
@click.pass_context
def fortress_reseal(
    ctx: click.Context,
    write: bool,
    ids: tuple[str, ...],
    all_ids: bool,
    limit: int,
    as_json: bool,
) -> None:
    """Re-seal memories proven to be victims of a FIXED sealing bug.

    DRY RUN BY DEFAULT: lists each id, the reason and the proof, and changes
    nothing. ``--write`` (with ``--id <id>`` or ``--all``) re-seals, re-proving every memory at write time and
    logging each one (``SKMEMORY_RESEAL_LOG`` or ``<home>/logs/fortress-reseal.jsonl``,
    plus the fortress audit chain).

    A memory is a victim only when its own file proves it: a seal taken over a
    title with whitespace that Memory strips on load, or a promoted copy that kept
    its source's hash. Edited content, changed titles, foreign hashes, failing
    parents and signed files are never touched.
    """
    from .audience import resolve_reader
    from .config import SKMEMORY_HOME
    from .fortress import AuditLog
    from .reseal import default_log_path, find_victims, reseal, victim_dicts

    if write and bool(ids) == all_ids:
        raise click.UsageError(
            "--write needs exactly one of --id <id> (repeatable) or --all; "
            "run without --write first to see what would change"
        )
    store = ctx.obj.get("store")
    victims = find_victims(store.primary.base_path, only=set(ids) or None)
    target = victims if limit <= 0 else victims[:limit]

    result = None
    if write:
        if not resolve_reader(None).unrestricted:
            raise click.ClickException("reseal is owner-only: a declared reader may not write")
        result = reseal(
            store,
            target,
            log_path=default_log_path(),
            audit=AuditLog(path=SKMEMORY_HOME / "audit.jsonl"),
        )

    if as_json:
        click.echo(
            json.dumps(
                {
                    "dry_run": not write,
                    "found": len(victims),
                    "victims": victim_dicts(target),
                    "resealed": result.resealed if result else 0,
                    "skipped": result.skipped if result else 0,
                    "failed": result.failed if result else 0,
                },
                indent=2,
            )
        )
    else:
        click.echo("Fortress Reseal" + ("" if write else " (dry-run: nothing is written)"))
        click.echo(f"  Provable victims : {len(victims)}")
        for v in target:
            click.echo(f"  {v.memory_id}  [{v.layer}]  {v.reason}")
            click.echo(f"      old {v.old_hash[:16]}  ->  new {v.new_hash[:16]}")
            click.echo(f"      proof: {v.proof}")
        if write and result is not None:
            click.echo(
                f"  Re-sealed {result.resealed}, skipped {result.skipped}, failed {result.failed}"
            )
            click.echo(f"  Log: {default_log_path()}")
        elif victims:
            click.echo("\nDry run. Re-run with --write --id <id> (or --all) to re-seal.")
        else:
            click.echo("\nNothing to re-seal.")
    if result is not None and result.failed:
        sys.exit(1)


@fortress_group.command("verify-chain")
@click.option("--json", "as_json", is_flag=True, help="Output as JSON")
def fortress_verify_chain(as_json: bool) -> None:
    """Verify the cryptographic chain of the audit log itself.

    Each audit log entry contains a chain hash linking it to the previous entry.
    A broken chain indicates the audit log was tampered with.
    """
    from .config import SKMEMORY_HOME
    from .fortress import AuditLog

    audit = AuditLog(path=SKMEMORY_HOME / "audit.jsonl")
    ok, errors = audit.verify_chain()

    if as_json:
        click.echo(json.dumps({"ok": ok, "errors": errors}))
        return

    if ok:
        click.echo("Audit chain is VALID — log integrity confirmed.")
    else:
        click.echo("Audit chain BROKEN — log may have been tampered!")
        for err in errors:
            click.echo(f"  !! {err}")
        sys.exit(2)


# ---------------------------------------------------------------------------
# Vault commands — at-rest encryption management
# ---------------------------------------------------------------------------


@cli.group("vault")
def vault_group() -> None:
    """Memory Vault — AES-256-GCM at-rest encryption for memory files."""


@vault_group.command("seal")
@click.option(
    "--passphrase",
    envvar="SKMEMORY_VAULT_PASSPHRASE",
    required=True,
    help="Encryption passphrase (or set SKMEMORY_VAULT_PASSPHRASE env var)",
    prompt="Vault passphrase",
    hide_input=True,
    confirmation_prompt=True,
)
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation prompt")
@click.pass_context
def vault_seal(ctx: click.Context, passphrase: str, yes: bool) -> None:
    """Encrypt all plaintext memory files with AES-256-GCM.

    Already-encrypted files are skipped. Safe to run multiple times.
    Requires the 'cryptography' package: pip install skmemory[fortress]
    """
    from .backends.vaulted_backend import VaultedSQLiteBackend
    from .config import SKMEMORY_HOME
    from .fortress import AuditLog

    store = ctx.obj.get("store")
    memories_path = (
        store.primary.base_path
        if hasattr(store.primary, "base_path")
        else (SKMEMORY_HOME / "memories")
    )

    if not yes:
        click.confirm(
            f"This will encrypt all memory files in {memories_path}. Continue?",
            abort=True,
        )

    backend = VaultedSQLiteBackend(passphrase=passphrase, base_path=str(memories_path))
    count = backend.seal_all()

    audit = AuditLog(path=SKMEMORY_HOME / "audit.jsonl")
    audit.append("vault_seal", "ALL", ok=True, files_sealed=count)

    click.echo(f"Vault sealed: {count} file(s) encrypted.")
    if count == 0:
        click.echo("(All files were already encrypted or no memories exist.)")


@vault_group.command("unseal")
@click.option(
    "--passphrase",
    envvar="SKMEMORY_VAULT_PASSPHRASE",
    required=True,
    help="Decryption passphrase",
    prompt="Vault passphrase",
    hide_input=True,
)
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation prompt")
@click.pass_context
def vault_unseal(ctx: click.Context, passphrase: str, yes: bool) -> None:
    """Decrypt all vault-encrypted memory files back to plaintext.

    Use this to migrate away from encryption or to inspect raw files.
    """
    from .backends.vaulted_backend import VaultedSQLiteBackend
    from .config import SKMEMORY_HOME
    from .fortress import AuditLog

    store = ctx.obj.get("store")
    memories_path = (
        store.primary.base_path
        if hasattr(store.primary, "base_path")
        else (SKMEMORY_HOME / "memories")
    )

    if not yes:
        click.confirm(
            f"This will decrypt all vault files in {memories_path}. Continue?",
            abort=True,
        )

    backend = VaultedSQLiteBackend(passphrase=passphrase, base_path=str(memories_path))
    count = backend.unseal_all()

    audit = AuditLog(path=SKMEMORY_HOME / "audit.jsonl")
    audit.append("vault_unseal", "ALL", ok=True, files_decrypted=count)

    click.echo(f"Vault unsealed: {count} file(s) decrypted.")


@vault_group.command("status")
@click.option("--json", "as_json", is_flag=True, help="Output as JSON")
@click.pass_context
def vault_status_cmd(ctx: click.Context, as_json: bool) -> None:
    """Show encryption coverage for memory files.

    Reports how many memory files are encrypted vs. plaintext.
    Does not require a passphrase — only checks file headers.
    """
    from .config import SKMEMORY_HOME
    from .models import MemoryLayer
    from .vault import VAULT_HEADER

    store = ctx.obj.get("store")
    memories_path = (
        store.primary.base_path
        if hasattr(store.primary, "base_path")
        else (SKMEMORY_HOME / "memories")
    )

    total = encrypted = 0
    header_len = len(VAULT_HEADER)
    for layer in MemoryLayer:
        layer_dir = memories_path / layer.value
        if not layer_dir.exists():
            continue
        for json_file in layer_dir.glob("*.json"):
            total += 1
            try:
                with json_file.open("rb") as fh:
                    header = fh.read(header_len)
                if header == VAULT_HEADER:
                    encrypted += 1
            except OSError:
                pass

    plaintext = total - encrypted
    pct = (encrypted / total * 100) if total else 100.0
    result = {
        "total": total,
        "encrypted": encrypted,
        "plaintext": plaintext,
        "coverage_pct": round(pct, 1),
    }

    if as_json:
        click.echo(json.dumps(result, indent=2))
        return

    click.echo(f"Vault Status — {memories_path}")
    click.echo(f"  Total files   : {total}")
    click.echo(f"  Encrypted     : {encrypted}")
    click.echo(f"  Plaintext     : {plaintext}")
    click.echo(f"  Coverage      : {pct:.1f}%")
    if total == 0:
        click.echo("\n  (No memory files found.)")
    elif pct == 100.0:
        click.echo("\n  All memories are encrypted.")
    elif pct == 0.0:
        click.echo("\n  No memories are encrypted. Run: skmemory vault seal")
    else:
        click.echo("\n  Partial encryption! Run: skmemory vault seal --yes")


@cli.command("register")
@click.option(
    "--workspace",
    default=None,
    type=click.Path(),
    help="Workspace root directory (default: ~/clawd/).",
)
@click.option("--env", "target_env", default=None, help="Target a specific environment.")
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Show what would be done without making changes.",
)
def register_cmd(workspace, target_env, dry_run):
    """Register skmemory skill, MCP server, and hooks in detected environments.

    Auto-detects development environments (Claude Code, Cursor, VS Code,
    OpenClaw, OpenCode, mcporter) and ensures skmemory SKILL.md, MCP
    server entries, and auto-save hooks are properly configured.

    Hooks installed (Claude Code only):
      - PreCompact: auto-save context to skmemory before compaction
      - SessionEnd: journal session end
      - SessionStart (compact): reinject memory context after compaction

    Examples:

      skmemory register                  # auto-detect and register
      skmemory register --dry-run        # preview what would happen
      skmemory register --env claude-code # target Claude Code only
    """
    from pathlib import Path as _Path

    from .register import detect_environments, register_package

    workspace_path = _Path(workspace).expanduser() if workspace else None
    environments = [target_env] if target_env else None

    detected = detect_environments()
    click.echo("Detected environments: " + ", ".join(detected) if detected else "  (none)")

    if dry_run:
        click.echo("Dry run — no changes will be made.")

    skill_md = _Path(__file__).parent.parent / "SKILL.md"
    if not skill_md.exists():
        skill_md = _Path(__file__).parent / "SKILL.md"

    result = register_package(
        name="skmemory",
        skill_md_path=skill_md,
        mcp_command="skmemory-mcp",
        mcp_args=[],
        install_hooks=True,
        workspace=workspace_path,
        environments=environments,
        dry_run=dry_run,
    )

    click.echo(f"Skill: {result.get('skill', {}).get('action', '—')}")
    mcp = result.get("mcp", {})
    if mcp:
        for env_name, action in mcp.items():
            click.echo(f"MCP ({env_name}): {action}")
    else:
        click.echo("MCP: no environments matched")

    hooks = result.get("hooks", {})
    if hooks:
        click.echo(f"Hooks: {hooks.get('action', '—')}")
    else:
        click.echo("Hooks: skipped (no claude-code environment)")


@cli.command("feb-context")
@click.argument("feb_path", required=False, default=None, type=click.Path(exists=True))
@click.option("--agent", default=None, help="Agent name (default: active agent)")
def feb_context_cmd(feb_path: str | None, agent: str | None):
    """Show formatted FEB emotional state for rehydration.

    If FEB_PATH is given, formats that file. Otherwise, loads the
    strongest FEB from the agent's trust/febs/ and ~/.openclaw/feb/.

    Examples:
        skmemory feb-context
        skmemory feb-context ~/.skcapstone/agents/opus/trust/febs/default-love.feb
    """
    from pathlib import Path as _Path

    from .febs import feb_to_context, load_strongest_feb, parse_feb

    try:
        if feb_path:
            feb = parse_feb(_Path(feb_path))
        else:
            # Temporarily override agent if specified
            if agent:
                import os

                os.environ["SKAGENT"] = agent
                os.environ["SKCAPSTONE_AGENT"] = agent
            feb = load_strongest_feb()

        if feb is None:
            click.echo("(no FEB data)", err=True)
            raise SystemExit(1)

        click.echo(feb_to_context(feb))
    except SystemExit:
        raise
    except Exception as e:
        logger.warning("cli.py: %s", e)
        click.echo(f"Error loading FEB: {e}", err=True)
        raise click.Abort() from None


@cli.command("show-context")
@click.pass_context
@click.option("--agent", default=None, help="Agent name (default: active agent)")
def show_context(ctx, agent: str | None):
    """Show token-optimized memory context for current session.

    Loads today's memories (full) + yesterday's summaries (brief).
    Historical memories shown as reference count only.

    Examples:
        skmemory context
        skmemory context --agent lumina
    """
    if not resolve_reader(None).unrestricted:
        click.echo("owner-only: unavailable while SKMEMORY_READER declares a non-owner.", err=True)
        sys.exit(1)
    from .context_loader import get_context_for_session

    try:
        context_str = get_context_for_session(agent)
        click.echo(context_str)
    except Exception as e:
        logger.warning("cli.py: %s", e)
        click.echo(f"Error loading context: {e}", err=True)
        raise click.Abort() from None


@cli.command()
@click.pass_context
@click.argument("query")
@click.option("--agent", default=None, help="Agent name (default: active agent)")
@click.option("--limit", type=int, default=10, help="Maximum results (default: 10)")
def search_deep(ctx, query: str, agent: str | None, limit: int):
    """Deep search all memory tiers (on demand).

    Searches SQLite + pgvector + AGE for matches.
    Returns full memory details (token-heavy).

    Examples:
        skmemory search-deep "project atlas"
        skmemory search-deep "architecture decisions" --limit 20
    """
    if not resolve_reader(None).unrestricted:
        click.echo("owner-only: unavailable while SKMEMORY_READER declares a non-owner.", err=True)
        sys.exit(1)
    from .context_loader import LazyMemoryLoader

    try:
        loader = LazyMemoryLoader(agent)
        results = loader.deep_search(query, max_results=limit)

        if not results:
            click.echo("No memories found.")
            return

        click.echo(f"Found {len(results)} memories:\n")
        for i, mem in enumerate(results, 1):
            layer_icon = {"short-term": "⚡", "mid-term": "📅", "long-term": "🗃️"}.get(
                mem.get("layer", "short-term"), "•"
            )
            click.echo(f"{i}. {layer_icon} {mem.get('title', 'Untitled')}")
            click.echo(f"   {mem.get('content', '')[:200]}...")
            click.echo(
                f"   Layer: {mem.get('layer', 'unknown')} | "
                f"Date: {mem.get('created_at', 'unknown')}"
            )
            if mem.get("tags"):
                click.echo(f"   Tags: {', '.join(mem.get('tags', []))}")
            click.echo()

    except Exception as e:
        logger.warning("cli.py: %s", e)
        click.echo(f"Error searching: {e}", err=True)
        raise click.Abort() from None


@cli.command()
@click.argument("memory_id")
@click.argument("to_layer", type=click.Choice(["short-term", "mid-term", "long-term"]))
@click.option("--agent", default=None, help="Agent name (default: active agent)")
def promote(ctx, memory_id: str, to_layer: str, agent: str | None):
    """Promote memory to different tier and generate summary.

    Moves memory between short/medium/long term and auto-generates
    a summary if promoting to medium or long term.

    Examples:
        skmemory promote abc123 mid-term
        skmemory promote def456 long-term --agent lumina
    """
    from .context_loader import LazyMemoryLoader

    try:
        loader = LazyMemoryLoader(agent)
        success = loader.promote_memory(memory_id, to_layer)

        if success:
            click.echo(f"✓ Promoted {memory_id} to {to_layer}")
            if to_layer in ("mid-term", "long-term"):
                click.echo("  Summary generated automatically.")
        else:
            click.echo(f"✗ Failed to promote {memory_id}", err=True)
            raise click.Abort()

    except Exception as e:
        logger.warning("cli.py: %s", e)
        click.echo(f"Error promoting memory: {e}", err=True)
        raise click.Abort() from None


def _auto_register_once() -> None:
    """Auto-register hooks on first CLI invocation (best-effort, silent)."""
    marker = Path.home() / ".skcapstone" / ".skmemory-registered"
    if marker.exists():
        return
    try:
        from .post_install import _is_registered, run_post_install

        if not _is_registered():
            run_post_install()
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(f"registered {__import__('datetime').datetime.now().isoformat()}\n")
    except Exception as e:
        logger.warning("cli.py: %s", e)
        pass  # Never fail the CLI over registration


# ═══════════════════════════════════════════════════════════
# Harness hooks (Claude Code, Codex, OpenCode, Pi)
# ═══════════════════════════════════════════════════════════

_HOOK_EVENTS = [
    "session-start",
    "post-compact",
    "pre-compact",
    "session-end",
    "stop",
    "user-prompt",
]
_HOOK_HARNESSES = ["claude", "codex", "opencode", "pi", "generic"]


@cli.command("hook")
@click.argument("event", type=click.Choice(_HOOK_EVENTS))
@click.option(
    "--harness",
    type=click.Choice(_HOOK_HARNESSES),
    default="generic",
    show_default=True,
    help="Output format: claude/codex print hook JSON, others print markdown.",
)
@click.option(
    "--budget",
    type=int,
    default=None,
    help="Character budget (env SKMEMORY_HOOK_BUDGET / SKMEMORY_HOOK_COMPACT_BUDGET, "
    "or ritual.budget / ritual.compact_budget in skmemory.yaml). Default 8000 / 3500.",
)
@click.option("--agent", default=None, help="Agent name (default: resolved from env).")
@click.option("--session-id", default=None, help="Session id when the harness has no stdin JSON.")
@click.option("--transcript", default=None, help="Transcript path when not given on stdin.")
@click.option("--reason", default=None, help="Session end reason when not given on stdin.")
def hook_cmd(event, harness, budget, agent, session_id, transcript, reason):
    """Run one harness lifecycle hook (fail soft, always exits 0).

    Reads the harness JSON payload from stdin when present. session-start and
    post-compact print a budgeted ritual (ritual v2); pre-compact, session-end
    and stop save breadcrumbs in a detached process.

    Examples:

      skmemory hook session-start --harness generic     # preview the ritual
      skmemory hook session-start --harness claude --budget 6000
    """
    if os.environ.get("SKMEMORY_HOOKS") == "off":
        return

    from .hook_cli import run_hook

    run_hook(
        event,
        harness=harness,
        budget=budget,
        agent=agent,
        session_id=session_id,
        transcript=transcript,
        reason=reason,
    )


@cli.group("hooks")
def hooks_group() -> None:
    """Install, remove, or inspect skmemory hooks in coding harnesses."""


_HARNESS_CHOICE = click.option(
    "--harness",
    default="auto",
    show_default=True,
    help="auto (detected), all, or a comma list of claude,codex,opencode,pi.",
)


def _print_hook_results(results: dict, as_json: bool) -> None:
    if as_json:
        click.echo(json.dumps(results, indent=2, default=str))
        return
    for name, res in results.items():
        if not isinstance(res, dict):
            click.echo(f"{name}: {res}")
            continue
        click.echo(f"{name}: {res.get('action', res.get('state', '?'))}  {res.get('path', '')}")
        for key in ("backup", "warning"):
            if res.get(key):
                click.echo(f"  {key}: {res[key]}")
        for old in res.get("replaced", []) or []:
            click.echo(f"  replaced legacy: {old}")
        trust = res.get("trust")
        if isinstance(trust, dict):
            click.echo(f"  codex trust: {trust.get('action')}  {trust.get('path', '')}")
            if trust.get("diff"):
                click.echo(trust["diff"].rstrip())
            if trust.get("warning"):
                click.echo(f"  warning: {trust['warning']}")
        if res.get("diff"):
            click.echo(res["diff"].rstrip())


@hooks_group.command("install")
@_HARNESS_CHOICE
@click.option("--dry-run", is_flag=True, help="Show the diff without writing anything.")
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output.")
def hooks_install(harness: str, dry_run: bool, as_json: bool) -> None:
    """Wire `skmemory hook` into harness configs (idempotent, backs up first)."""
    from .hook_install import install

    _print_hook_results(install(harness, dry_run=dry_run), as_json)


@hooks_group.command("uninstall")
@_HARNESS_CHOICE
@click.option("--dry-run", is_flag=True, help="Show the diff without writing anything.")
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output.")
def hooks_uninstall(harness: str, dry_run: bool, as_json: bool) -> None:
    """Remove skmemory (and legacy SK) hook entries; other hooks are kept."""
    from .hook_install import uninstall

    _print_hook_results(uninstall(harness, dry_run=dry_run), as_json)


@hooks_group.command("status")
@click.option("--harness", default="all", show_default=True)
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output.")
def hooks_status(harness: str, as_json: bool) -> None:
    """Show which harnesses have skmemory hooks, legacy hooks, or none."""
    from .hook_install import status

    res = status(harness)
    if as_json:
        click.echo(json.dumps(res, indent=2))
        return
    click.echo(f"skmemory: {res.pop('skmemory')}")
    for name, st in res.items():
        click.echo(f"{name}: {st['state']}  {st['path']}")
        for h in st.get("hooks", []):
            click.echo(f"  hook: {h}")
        for h in st.get("legacy", []):
            click.echo(f"  legacy: {h}")


# Register subcommand groups from sibling modules
try:
    from .songs_cli import songs as _songs_group

    cli.add_command(_songs_group)
except Exception:  # pragma: no cover — defensive, don't break cli on import error
    pass

try:
    from .anchors_cli import anchors as _anchors_group

    cli.add_command(_anchors_group)
except Exception:  # pragma: no cover — defensive, don't break cli on import error
    pass


@cli.group("operator")
def operator() -> None:
    """skmemory operator facet: the explain / observe / act contract.

    The canonical CLI that Atlas's skmemory adapter mirrors. `explain` self-
    describes the operator contract (kinds/conditions/actions), `observe` reports
    live conditions from real probes (each failing safe = healthy when
    unreachable), and `act` performs a reversible standard action. reindex is
    human-approval-only and refuses (it escalates as MAJOR).

    Examples:

        skmemory operator explain

        skmemory operator observe

        skmemory operator act restart_service
    """


@operator.command("explain")
def operator_explain() -> None:
    """Print the operator-facet contract (kinds/conditions/actions) as JSON."""
    from .operator_probe import explain as _explain

    click.echo(json.dumps(_explain(), indent=2))


@operator.command("observe")
def operator_observe() -> None:
    """Print live operator conditions as JSON from real probes (fails safe)."""
    from .operator_probe import observe as _observe

    click.echo(json.dumps(_observe(), indent=2))


@operator.command("act")
@click.argument("action")
@click.option("--unit", default=None, help="Override the systemd unit to restart.")
def operator_act(action: str, unit: str | None) -> None:
    """Perform a reversible standard action, or refuse.

    ACTION is restart_service (standard, reversible, low blast; run via
    `systemctl --user restart <unit>`). reindex is non-standard and
    human-approval-only: it refuses and reports that it escalates as MAJOR. An
    unknown action is refused.
    """
    from .operator_probe import act as _act

    try:
        result = _act(action, unit=unit)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(json.dumps(result, indent=2))


@cli.group("pg")
def pg() -> None:
    """skmem-pg schema migrations (card OPS1.3).

    Apply the numbered, additive, idempotent forward migrations
    (skmemory/pg/migrations.txt) to an ALREADY-RUNNING skmem-pg instance,
    and bind the ops LOGIN roles. A FRESH `docker compose up` auto-applies the
    same migrations at first boot (initdb/00-run-init.sh); this group is for
    existing live nodes and the skos provisioner (OPS1.2).

    Examples:

        skmemory pg migrate                 # apply all pending forward migrations

        skmemory pg migrate 03-ops-namespace.sql --dry-run

        skmemory pg roles                   # bind login roles (pw from skvault env)
    """


@pg.command("migrate")
@click.argument("script", required=False)
@click.option(
    "--container",
    default=None,
    help="docker container running psql (default: skmem-pg; env SKMEM_PG_CONTAINER).",
)
@click.option(
    "--dsn",
    default=None,
    help="libpq DSN; use a local/remote psql instead of docker exec (env SKMEMORY_PG_DSN).",
)
@click.option("--db", default=None, help="database name (default: skmemory; env SKMEM_PG_DB).")
@click.option("--user", default=None, help="superuser role (default: postgres).")
@click.option(
    "--pre-dump/--no-pre-dump",
    default=True,
    help="Take a pg_dump -Fc snapshot before applying (default: on).",
)
@click.option(
    "--verify/--no-verify",
    default=True,
    help="Run the migration's verify script after applying (default: on).",
)
@click.option(
    "--dump-dir", default=None, help="Directory for pre-dump files (default: ~/skmem-backups)."
)
@click.option("--dry-run", is_flag=True, help="Print the plan and exit; touch nothing.")
def pg_migrate(
    script: str | None,
    container: str | None,
    dsn: str | None,
    db: str | None,
    user: str | None,
    pre_dump: bool,
    verify: bool,
    dump_dir: str | None,
    dry_run: bool,
) -> None:
    """Apply skmem-pg forward migration(s) idempotently to a running instance.

    With no SCRIPT: apply every forward migration in migrations.txt, in order.
    With SCRIPT (a manifest name like 03-ops-namespace.sql, or a path): apply
    just that one. Each migration is a single guarded transaction, so re-running
    is a safe no-op. Live-node stance is unchanged: this is operator-initiated.
    """
    import os as _os

    from .pg_migrate import (
        MigrationError,
        Target,
        build_migrate_plan,
        load_manifest,
        prepare_target,
        resolve_migration,
        run_plan,
    )

    target = Target(
        container=container or _os.environ.get("SKMEM_PG_CONTAINER", "skmem-pg"),
        dsn=dsn or _os.environ.get("SKMEMORY_PG_DSN"),
        db=db or _os.environ.get("SKMEM_PG_DB", "skmemory"),
        user=user or "postgres",
    )

    try:
        migrations = [resolve_migration(script)] if script else load_manifest()
    except FileNotFoundError as exc:
        raise click.ClickException(str(exc)) from None

    if not migrations:
        click.echo("No forward migrations to apply (migrations.txt is empty).")
        return

    try:
        target = prepare_target(target, need_dump=pre_dump, echo=lambda m: click.echo(m))
    except MigrationError as exc:
        if not dry_run:
            raise click.ClickException(str(exc)) from None
        click.echo(f"warning: {exc}")

    plan = build_migrate_plan(
        migrations,
        target,
        pre_dump=pre_dump,
        verify=verify,
        dump_dir=Path(dump_dir) if dump_dir else None,
    )

    transport = f"dsn={target.display_dsn}" if target.uses_dsn else f"container={target.container}"
    click.echo(
        f"skmem-pg migrate plan ({transport}, db={target.db}): {len(migrations)} migration(s)"
    )
    click.echo(plan.describe())

    if dry_run:
        click.echo("\n[dry-run] nothing applied.")
        return

    try:
        run_plan(plan, echo=lambda m: click.echo(m))
    except Exception as exc:  # MigrationError or transport failure
        raise click.ClickException(str(exc)) from None
    click.echo("skmem-pg migrate: done.")


@pg.command("roles")
@click.option(
    "--container",
    default=None,
    help="docker container running psql (default: skmem-pg; env SKMEM_PG_CONTAINER).",
)
@click.option(
    "--dsn", default=None, help="libpq DSN instead of docker exec (env SKMEMORY_PG_DSN)."
)
@click.option("--db", default=None, help="database name (default: skmemory; env SKMEM_PG_DB).")
@click.option("--user", default=None, help="superuser role (default: postgres).")
@click.option(
    "--skip-missing",
    is_flag=True,
    help="Skip a role whose password env var is unset (default: error).",
)
@click.option(
    "--dry-run", is_flag=True, help="Print the plan (password redacted) and exit; touch nothing."
)
def pg_roles(
    container: str | None,
    dsn: str | None,
    db: str | None,
    user: str | None,
    skip_missing: bool,
    dry_run: bool,
) -> None:
    """Bind LOGIN roles into the ops group roles (closes the G2 credential gap).

    03-ops-namespace.sql creates only NOLOGIN group roles skbrain_ops_rw/ro, so
    the projector cannot connect. This creates/ALTERs the login roles
    skbrain_projector -> skbrain_ops_rw and skbrain_reader -> skbrain_ops_ro,
    with passwords read from the environment (SKBRAIN_PG_PROJECTOR_PW /
    SKBRAIN_PG_READER_PW), populated from skvault via
    ~/.config/environment.d/skbrain.conf. Passwords are never hardcoded, logged,
    or placed on the command line. Idempotent (pg_roles guard).
    """
    import os as _os

    from .pg_migrate import MigrationError, Target, build_roles_plan, prepare_target, run_plan

    target = Target(
        container=container or _os.environ.get("SKMEM_PG_CONTAINER", "skmem-pg"),
        dsn=dsn or _os.environ.get("SKMEMORY_PG_DSN"),
        db=db or _os.environ.get("SKMEM_PG_DB", "skmemory"),
        user=user or "postgres",
    )

    try:
        target = prepare_target(target, need_dump=False, echo=lambda m: click.echo(m))
    except MigrationError as exc:
        if not dry_run:
            raise click.ClickException(str(exc)) from None
        click.echo(f"warning: {exc}")

    try:
        plan = build_roles_plan(target, skip_missing=skip_missing)
    except KeyError as exc:
        raise click.ClickException(str(exc).strip('"')) from None

    if not plan.steps:
        click.echo("No login roles to bind (no passwords set / all skipped).")
        return

    click.echo(f"skmem-pg roles plan ({len(plan.steps)} role binding(s)):")
    click.echo(plan.describe())

    if dry_run:
        click.echo("\n[dry-run] nothing applied (passwords redacted above).")
        return

    try:
        run_plan(plan, echo=lambda m: click.echo(m))
    except Exception as exc:
        raise click.ClickException(str(exc)) from None
    click.echo("skmem-pg roles: done.")


def main() -> None:
    """Entry point for the CLI."""
    # Harness hooks must stay fast and side-effect free: never auto-register
    # (which writes configs) from inside a hook or the hook installer.
    if sys.argv[1:2] not in (["hook"], ["hooks"]):
        _auto_register_once()
    cli()


@cli.group("intentions")
def intentions_group() -> None:
    """Prospective memory: time ticks and resolving intentions (store-free, no embeddings)."""


def _intention_store(base: str | None):
    from .backends.sqlite_backend import DEFAULT_BASE_PATH
    from .intentions import IntentionStore

    return IntentionStore(base or DEFAULT_BASE_PATH)


@intentions_group.command("tick")
@click.option("--base", default=None, help="Memory base dir (default: the active agent's memory)")
@click.option(
    "--tick-host", default=None, help="Only this host runs the tick (env SKMEMORY_TICK_HOST)"
)
@click.option("--any-host", is_flag=True, help="Run without a tick host (single-host nodes only)")
@click.option(
    "--max-per-tick", type=int, default=5, show_default=True, help="Alerts per tick, oldest first"
)
def intentions_tick(
    base: str | None, tick_host: str | None, any_host: bool, max_per_tick: int
) -> None:
    """Fire due time intentions through sk-alert (run from sk-cron-run every 5 minutes)."""
    from .intention_tick import run_tick

    store = _intention_store(base)
    try:
        res = run_tick(store, tick_host=tick_host, any_host=any_host, max_per_tick=max_per_tick)
    finally:
        store.close()
    if res.skipped:
        click.echo(f"tick skipped: {res.skipped}", err=True)
        if res.skipped.startswith("no tick host"):
            raise SystemExit(2)
        return
    click.echo(
        f"fired {len(res.fired)}, delivery failed {len(res.failed)}, remaining {res.remaining}"
    )
    for iid in res.fired:
        click.echo(f"  fired {iid}")
    for iid in res.failed:
        click.echo(f"  FAILED {iid} (stays armed for the next tick)")
    if res.failed:
        raise SystemExit(1)


@intentions_group.command("done")
@click.argument("intention_id")
@click.option("--base", default=None, help="Memory base dir")
def intentions_done(intention_id: str, base: str | None) -> None:
    """Mark an intention done (the resolve hint in a tick alert)."""
    store = _intention_store(base)
    try:
        res = store.apply(intention_id, "done")
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        store.close()
    if res is None:
        raise click.ClickException(f"intention not found: {intention_id}")
    click.echo(f"{intention_id}: {res.state}")


if __name__ == "__main__":
    main()


@cli.group("profile")
def profile_group() -> None:
    """Inspect and repair the SKPM-PROF-01 memory profile registry."""


@profile_group.command("status")
def profile_status() -> None:
    """Show how each agent directory resolves against the registry."""
    from .agents import AGENTS_BASE_DIR
    from .profile_registry import discover_profile_ids, resolve_memory_profile

    root = AGENTS_BASE_DIR.parent
    discovered = discover_profile_ids(AGENTS_BASE_DIR)
    if not discovered:
        click.echo(f"No configured agents found under {AGENTS_BASE_DIR}")
        return

    unhealthy = 0
    for profile_id in discovered:
        resolved = resolve_memory_profile(root, profile_id, agents_base=AGENTS_BASE_DIR)
        if not resolved.healthy:
            unhealthy += 1
        mark = "ok " if resolved.healthy else "BAD"
        click.echo(f"  [{mark}] {profile_id:<28} {resolved.state}")

    click.echo(f"\n{len(discovered)} agent(s), {unhealthy} unhealthy")
    if unhealthy:
        click.echo("Repair with: skmemory profile sync")
        raise SystemExit(1)


@profile_group.command("sync")
@click.option("--service", multiple=True, help="Register this agent as a service profile")
@click.option("--dry-run", is_flag=True, help="Report what would change without writing")
def profile_sync(service: tuple[str, ...], dry_run: bool) -> None:
    """Write agent profiles and the registry binding that grants memory ownership."""
    from .agents import AGENTS_BASE_DIR
    from .profile_registry import (
        discover_profile_ids,
        resolve_memory_profile,
        sync_profile_registry,
    )

    root = AGENTS_BASE_DIR.parent
    discovered = discover_profile_ids(AGENTS_BASE_DIR)
    if not discovered:
        click.echo(f"No configured agents found under {AGENTS_BASE_DIR}", err=True)
        raise SystemExit(1)

    if dry_run:
        for profile_id in discovered:
            resolved = resolve_memory_profile(root, profile_id, agents_base=AGENTS_BASE_DIR)
            state = "unchanged" if resolved.healthy else f"would write ({resolved.state})"
            click.echo(f"  {profile_id:<28} {state}")
        return

    written = sync_profile_registry(
        root, discovered, agents_base=AGENTS_BASE_DIR, service_ids=set(service)
    )
    for profile_id in written:
        resolved = resolve_memory_profile(root, profile_id, agents_base=AGENTS_BASE_DIR)
        click.echo(f"  [{'ok ' if resolved.healthy else 'BAD'}] {profile_id:<28} {resolved.state}")
    click.echo(
        f"\nRegistered {len(written)} profile(s) in {root / 'config/profile-registry.json'}"
    )


@cli.group("ledger")
def ledger_group() -> None:
    """Skill outcome ledger (served, followed, effect)."""


@ledger_group.command("import-hermes")
@click.option(
    "--usage",
    "usage",
    default="~/.hermes/skills/.usage.json",
    show_default=True,
    help="Hermes skill usage file (read only, never modified)",
)
@click.option("--base", "base", default=None, help="Memory base dir (default: agent memories)")
def ledger_import_hermes(usage: str, base: str | None) -> None:
    """Import Hermes skill usage counters as served/followed events (idempotent)."""
    import os

    from .ledger import Ledger
    from .ledger_sidecar import import_hermes_usage

    if (os.environ.get("SKMEMORY_READER") or "").strip():
        click.echo("owner-only: unavailable while SKMEMORY_READER declares a non-owner.", err=True)
        raise SystemExit(1)
    if base is None:
        from .agents import get_agent_paths

        try:
            base = str(get_agent_paths()["base"] / "memory")
        except ValueError as exc:
            click.echo(f"No active agent memory profile: {exc}", err=True)
            raise SystemExit(1) from exc
    try:
        st = import_hermes_usage(Path(usage).expanduser(), Ledger(base))
    except (OSError, ValueError) as exc:
        click.echo(f"Cannot read {usage}: {exc}", err=True)
        raise SystemExit(1) from exc
    click.echo(
        f"Imported {st['served']} served + {st['followed']} followed events "
        f"from {st['skills']} skills ({st['skipped']} skipped)."
    )


@ledger_group.command("top")
@click.option("--limit", default=20, show_default=True, help="Rows to show")
@click.option("--as-of", default=None, help="ISO timestamp to score at (default: now)")
@click.option("--base", "base", default=None, help="Memory base dir (default: agent memories)")
def ledger_top(limit: int, as_of: str | None, base: str | None) -> None:
    """Rank skill versions by decayed net effect (harm weighted 4x).

    follow and srv are first-party events only; "imp f/s" is imported Hermes counters
    (followed/served), shown apart and never used for rates or flags.
    """
    from .ledger import Ledger

    if base is None:
        from .agents import get_agent_paths

        try:
            base = str(get_agent_paths()["base"] / "memory")
        except ValueError as exc:
            click.echo(f"No active agent memory profile: {exc}", err=True)
            raise SystemExit(1) from exc
    rows = Ledger(base).top(as_of, limit)
    if not rows:
        click.echo("No ledger events.")
        return
    click.echo(
        f"{'#':>2}  {'skill@version':<34} {'net':>7} {'follow':>6} {'srv':>4} {'imp f/s':>8}  flags"
    )
    for s in rows:
        flags = ["anti-pattern"] if s.anti_pattern else []
        if s.flag:
            flags.append(s.flag)
        click.echo(
            f"{s.rank:>2}  {s.key:<34} {s.net:>+7.2f} {s.follow_rate:>6.2f} {s.served:>4} "
            f"{f'{s.imported_followed}/{s.imported_served}':>8}  " + ",".join(flags)
        )


@cli.group("skills")
def skills_group() -> None:
    """Read-only index over the skill stores, ranked with ledger scores."""


def _skills_options(f):
    f = click.option(
        "--store",
        "stores",
        multiple=True,
        help="NAME=PATH override or addition (repeatable). Defaults: hermes, clawd, claude, "
        "plugins, skcapstone. Missing directories are skipped.",
    )(f)
    return click.option(
        "--base", "base", default=None, help="Memory base dir for the ledger (default: agent)"
    )(f)


def _skills_load(stores: tuple[str, ...], base: str | None):
    from .ledger import Ledger
    from .skills_index import build_index

    over: dict[str, str] = {}
    for item in stores:
        name, sep, path = item.partition("=")
        if not sep or not name:
            raise click.BadParameter(f"expected NAME=PATH, got {item!r}", param_hint="--store")
        over[name] = path
    ledger = None
    if base is None:
        from .agents import get_agent_paths

        try:
            base = str(get_agent_paths()["base"] / "memory")
        except ValueError:
            base = None
    if base is not None:
        ledger = Ledger(base)
    entries, stats = build_index(over)
    return entries, stats, ledger


@skills_group.command("index")
@_skills_options
def skills_index_cmd(stores: tuple[str, ...], base: str | None) -> None:
    """Count skills per store and report name collisions (read-only)."""
    from .skills_index import find_collisions

    entries, stats, _ = _skills_load(stores, base)
    for name, n in stats["stores"].items():
        click.echo(f"{name}: {n}")
    if stats["missing"]:
        click.echo("missing (skipped): " + ",".join(stats["missing"]))
    col = find_collisions(entries)
    click.echo(f"total: {len(entries)}  unreadable: {stats['unreadable']}")
    click.echo(
        f"collisions: {col['names']} names ({col['entries']} entries) share a name across "
        "stores with different content"
    )


@skills_group.command("search")
@click.argument("query")
@click.option("--limit", default=10, show_default=True)
@_skills_options
def skills_search_cmd(query: str, limit: int, stores: tuple[str, ...], base: str | None) -> None:
    """Rank skills by lexical match times ledger score; anti-patterns last.

    net/follow/srv are first-party ledger events only. "imp f/s" is imported Hermes
    counters (followed/served), shown apart and never used for ranking or flags.
    """
    from .skills_index import rank

    entries, _, ledger = _skills_load(stores, base)
    hits = rank(query, entries, ledger, limit)
    if not hits:
        click.echo("No matching skills.")
        return
    click.echo(
        f"{'name':<30} {'store':<10} {'ver':<16} {'score':>6} {'net':>7} {'imp f/s':>8}  flags"
    )
    for h in hits:
        e = h.entry
        flags = ["ANTI-PATTERN"] if h.anti_pattern else []
        if h.flag:
            flags.append(h.flag)
        net = f"{h.ledger_net:+.2f}" if h.ledger_net is not None else "-"
        click.echo(
            f"{e.name[:30]:<30} {e.store:<10} {e.version:<16} {h.score:>6.2f} {net:>7} "
            f"{f'{h.imported_followed}/{h.imported_served}':>8}  " + ",".join(flags)
        )
