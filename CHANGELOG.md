# SKCapstone Changelog

*Auto-generated from the coordination board - 2026-02-24 07:12 UTC*

**Total completed: 87** across 8 agents

## [Unreleased]

### Added

- **Memories record whose words they hold (`skmemory/voice.py`).** Every new memory gets
  `metadata.written_by` (the agent that saved it) and `metadata.voice`: `owner`, `ours`,
  `narrator`, `other` or `unknown`. `memory_store` and `skmemory snapshot` can claim `owner` or
  `ours` only with a quote that is found in the operator's own message (a Claude Code session
  or one of their memories); otherwise the memory is saved as `narrator` and the reason is
  returned. Older Telegram memories are not rewritten: their voice is read from the `sender:`
  tag. `memory_search` rows show the voice and `skmemory voices` counts them. Search order does
  not change. The operator's sender names go in the `voices` block of the audience config.

- **CLI `snapshot` carries provenance; `recall` is exact and reader-aware on request.**
  `snapshot` gains `--source-tier`, `--source-ref`, `--kind`, `--outcome`,
  `--metadata-json` and `--json` (prints the stored id and its kind, outcome and tier),
  so a caller outside the skmemory venv (Hermes's curator) can store a lesson with full
  provenance through the CLI. `recall` gains `--reader` (narrows a `SKMEMORY_READER`
  ceiling; a hidden id reads as not found) and `--exact` (no prefix match). The prefix
  fallback now applies the reader too. Defaults are unchanged.

### Changed

- **Docs: agent default and node configuration corrected.** README, SOP, CLAUDE.md and MISSION.md
  no longer say the agent defaults to `lumina`; `get_active_agent()` resolves selectors, then
  `SK_DEFAULT_AGENT`, then a sole installed agent, else `None` (no implicit default). The SOP's
  `pg.env` paragraph is replaced: `~/.config/skmemory/pg.env` is the single owner of the stack
  config and credential, `environment.d/skmemory.conf` is a symlink to it, and a password rotation
  must restart long-lived consumers. See sk-standards `SKMEMORY_NODE_CONFIG_STANDARD`.

### Fixed

- **Refused profile no longer degrades into the template store, and an explicit
  vector backend no longer falls back to another one.** Measured on
  192.168.0.41 2026-11-06 (no agent selector, `SKMEMORY_VECTOR_BACKEND=pgvector`):
  `skmemory health` served `lumina-template` (367 memories, real home 51,270)
  and tried ChromaDB then Qdrant, ignoring the variable. `config.py` now leaves
  the default home unresolved (backends refuse with the fix named), the CLI and
  MCP server honour `SKMEMORY_VECTOR_BACKEND` (used, or fail with the real
  reason; no fallback), ChromaDB is never built unless explicitly enabled, and
  the Postgres DSN lookup is centralised in `skmemory/backend_select.py`.
- **`health` can now report this failure.** `vector` and `graph` blocks are
  always present; a configured backend that is broken is `ok: false` with the
  real error text (`null` now means "not configured" only), the top-level
  `*_ok` flags reflect a probe that ran, and a new `profile` block turns an
  unresolved profile or a `-template` home into `status: red`.

### Removed

- **R6 fact extraction and R7 task queue deleted as shelfware (SKMEM-P0-07).**
  `skmemory/fact_extraction.py`, `skmemory/taskqueue.py`, their benches
  (`eval/extraction_bench.py`, `eval/queue_bench.py`) and tests had zero
  importers in this repo, in skcapstone and in skwhisper: they were built and
  measured but never wired into any write or read path. Neither bench was in
  the regression gate or `baseline.json`, so no gated metric is removed. The
  SQL migrations `deploy/skmem-pg/04-task-queue.sql` and `verify-task-queue.sql`
  are left in place (a schema change is outside this card). Still unwired but
  kept: R3 `observations.py` and R5 `triage.py` (to be wired in P3) and R4
  `standing.py` (to be replaced by the intention store, SKMEM-P2-06). The
  "Optional LLM fact extraction" and "Durable Postgres task queue" entries
  under Added below describe code that no longer exists; they stay as history.

### Added

- **Lifecycle hook kill switch.** Set `SKMEMORY_HOOKS=off` to make every event
  and harness return successfully and silently before input, context, transcript,
  counter, persistence, journal, activity, or digest work. Legacy shipped hook
  entrypoints honor the same setting. Unset and `on` preserve existing behavior.

- **Universal session hooks + ritual v2** (`skmemory hook <event>`, `skmemory hooks install|uninstall|status`).
  One packaged entrypoint for Claude Code, Codex, OpenCode and Pi with no repo-path
  dependency; a budgeted ritual (default 8000 chars, whisper deduped). Legacy
  `hooks/*.sh` remain as thin wrappers. Supersedes #83.

- **Evidence-grounded observations** (`skmemory/observations.py`, R3). A
  consolidated belief that carries its own proof: a statement plus evidence
  items of `{memory_id, quote, timestamp}`, from which `proof_count` and a
  `trend` (`new`, `stable`, `strengthening`, `weakening`, `stale`) are derived.
  The trend is pure arithmetic over the evidence timestamp distribution, no
  LLM. Quotes are verified against the cited memory rather than trusted,
  because a belief with a fabricated citation is worse than no belief. Merging
  is idempotent, so replaying evidence cannot inflate a proof count. Measured:
  5/5 trend fixtures correct, the fabricated quote caught with no false flag,
  proof count stable at 2 across repeated merges.
- **Standing answers with watermark staleness** (`skmemory/standing.py`, R4). A
  question registered once plus its stored answer, refreshed in the background,
  so an agent can boot off settled knowledge. Reading one is a plain read: no
  retrieval, no LLM, no network (counted: one refresh cost 1 retrieval call, 25
  subsequent reads cost 0). Staleness keys on `last_memory_seen_at`, the memory
  watermark, NOT on wall-clock `last_refreshed_at`. The bench implements the
  wrong design as a comparison arm and measures the divergence: 2 of 4
  scenarios differ, and wall-clock is wrong in both directions, reporting
  "fresh" for a stale answer and "stale" for a fresh one. A failed refresh
  leaves the watermark untouched, so a failure cannot hide later memories.
  Refresh runs through the existing injected `fresh_context.FreshContextRunner`
  seam, so no LLM client is baked in.
- **Cheap typed-decision triage** (`skmemory/triage.py`, R5). Routes a
  candidate memory to `restates` / `new` / `changes` / `chatter`, where only
  `changes` needs an expensive LLM rewrite. The deterministic offline tier is
  the default and needs no network; the LLM tier is opt-in through skgateway
  (`sk-default`, never a hardcoded vendor model) and falls back while SAYING so.
  A verdict only stands when independent signals agree, and disagreement
  escalates to `changes` as the safe default, following Hindsight's finding that
  per-answer confidence thresholds need retuning per model. Measured on 32
  labelled fixtures: 3.1% escalate on disagreement and 75% settle without the
  expensive tier. The clean confusion matrix means the fixtures are separable,
  not that the classifier is perfect; real-corpus validation is still owed.
- **Optional LLM fact extraction** (`skmemory/fact_extraction.py`, R6).
  Default OFF; the regex `extractor.py` stays the default and the fallback.
  Produces 5W facts (`what`/`when`/`where`/`who`/`why`) plus `fact_type`
  (`world` vs `experience`), entities, optional occurrence timestamps, and
  causal links whose `target_index` is schema-constrained to be strictly less
  than the referencing fact's own position, so a hallucinated or forward
  reference is rejected at parse time instead of stored. Lenient parsing with
  strict validation, and lone UTF-16 surrogates are stripped from every
  model-authored string including entity names, since those strings get
  embedded and indexed. Verified against one real `sk-default` call plus
  recorded fixtures; the harness itself makes no network calls.
- **Durable Postgres task queue** (`skmemory/taskqueue.py` plus migration
  `deploy/skmem-pg/04-task-queue.sql`, R7). Claims with `SELECT ... FOR UPDATE
  SKIP LOCKED` in batches, leases so a dead worker's task becomes reclaimable,
  orphan recovery, retry with backoff into a terminal dead state with the
  reason recorded, and an idempotency key. Measured against a throwaway
  database: 500 tasks, 8 concurrent claimers, 500 unique claims, 0 duplicates,
  0 lost. Replaces the workaround already visible in git history, where a
  reconcile backfill had to scope its scratch table by agent and PID because
  two overlapping runs raced on one shared table name. Reconcile and promotion
  are deliberately not rewritten yet.
- **Flat-file repair** (`skmemory/repair.py`). Finds and repairs live flat
  files that `Memory` cannot load. Measured on lumina: 17 of 45,340 files
  (0.04%) have no `title`, so those memories are neither corrupt nor missing,
  just unreadable through every normal path. A repair derives the title from
  content the file already has and changes nothing else, so it can never assert
  something the memory does not say. Dry run is the default, writes are durable
  via `atomic_io`, and the pass is idempotent. It reports each file's `source`
  (12 came from `telegram-bridge`, the rest from cron watchers) because the
  producers live in other repos and the data repair alone would let the files
  come back.
- **Real-corpus retrieval A/B** (`scripts/real_corpus_ab.py`). Read-only
  known-item retrieval against a live agent corpus, where the memory's own id
  is the label so there is nothing to annotate or fudge. First measurement of
  R1+R2 on real data rather than a fixture, on lumina's 20,299 memories at k=5:
  identifier hit@5 0.200 to 0.660 (3.3x), title hit@5 0.300 to 0.580 (1.9x),
  MRR roughly tripled, no class regressed, zero empty result sets. It refuses a
  non-local DSN and never constructs a write path.

- Rank-space reranking for the fused path (`skmemory/rerank.py`), applied to
  the fused POOL before it is truncated to the caller's limit. R1 alone widened
  recall on the real backend while DROPPING MRR (0.298 to 0.266), because
  interleaving hands every arm's champion a head slot and some champions are
  topical near-misses. `RareTermReranker` boosts candidates carrying the
  query's identifier-shaped terms (a digit, or an implausibly long opaque
  token) when those terms are rare enough to discriminate within the pool, and
  ABSTAINS otherwise, returning the identity order so it is safe to apply
  unconditionally. Measured on real skmem-pg with real mxbai: overall recall@5
  0.375 to 0.625, MRR 0.298 to 0.347, nDCG@5 0.289 to 0.408, and the
  rare-identifier class from 0.167 to 1.000, with no class regressing.
  `SKMEMORY_SEARCH_RERANK` (on/off, default on) and
  `SKMEMORY_SEARCH_RERANK_DIVISOR` control it; `NoopReranker` is the named off
  switch and `ChainReranker` composes stages, so a real cross-encoder drops in
  as another stage when a rerank endpoint exists.
- The boost divides a RANK rather than scaling the fused score, which bounds it
  by construction: a candidate already at rank 1 cannot be displaced however
  hard another is boosted. That bound is load-bearing, not decoration. The
  entity query `chiap08` is identifier-shaped and rare, but the document
  containing it is the bridge rather than the answer, so an absolute reorder
  would promote the wrong row and wreck that class. Pinned by
  `test_rerank_cannot_displace_a_rank_one_candidate`. The divisor default of
  5.0 was swept on both harnesses rather than chosen: offline the identifier
  class maxes at any value >= 2.0 while MRR saturates at 5.0, and on the real
  backend recall@5 is flat from 2.0 up while MRR climbs to 5.0 and stops.
- `PGVectorBackend.search_lexical()`: a pure lexical search with no vector
  stage, over the `memories_bm25` ParadeDB index. That index has been built and
  maintained by this schema all along while no query path used it, because
  every text stage in `search_text` is Postgres native full-text (`tsv` +
  `ts_rank`) rather than BM25, despite that method's docstring calling it BM25.
  `search_text` also cannot serve as a fusion arm at all, being vector-first:
  it only reaches its text stages when the vector stage returns zero rows.
- `scripts/fusion_real_backend_ab.py`: the real-backend A/B harness, since the
  offline bench proves the fusion LOGIC but not that a win survives contact
  with mxbai and ParadeDB. It refuses any database but a throwaway one, refuses
  a non-local DSN (skmem-pg is per-node by design, prb-6f069c5e), refuses to
  provision its agent inside the real `~/.skcapstone`, and deletes its rows
  unless asked to keep them.

- Multi-arm retrieval fusion (`skmemory/fusion.py`), wired into
  `MemoryStore.search()` via the new `search_fused()`. Four arms (semantic,
  lexical, graph one-hop entity expansion, and a temporal date predicate that
  abstains unless the query names a real window) run independently, are capped
  per arm, and merge by rank-depth interleaving with RRF as the within-depth
  tiebreak. Replaces a fallback chain in which the lexical leg was reachable
  only when the dense leg returned an empty list, so a confident-but-wrong
  dense result meant BM25's exact identifier match was never consulted.
  Measured overall recall@5 0.333 -> 0.875 and MRR 0.302 -> 0.662 with no
  query class regressing. `SKMEMORY_SEARCH_FUSION` takes `on`/`off`/`auto`
  (default `auto`: fuse only when a derived backend is attached, so a
  primary-only store is unchanged); when fusion finds nothing, `search()`
  still runs the legacy chain, so enabling it cannot lose a hit.
- Every retrieval arm now reports a typed `ArmOutcome` of `ok` / `abstained` /
  `unavailable` / `failed`, so a backend that was never attached, an arm with
  nothing to say, and an arm that raised are distinguishable instead of all
  collapsing into one falsy value and silently selecting another code path. A
  failed arm degrades the ranking and logs, rather than killing the search.
- `skmemory.fusion.parse_time_window()`: conservative date-window extraction
  (named month with optional year, `YYYY-MM`, bare year, today/yesterday) that
  returns `None` rather than guessing, matching month names on whole words so
  the `may` inside `maybe` does not trigger a window.
- `skmemory.eval.fusion_bench`: a discriminating offline A/B harness, 128
  documents and 24 queries across four classes each built so at least one arm
  cannot find the answer. The previous retrieval fixture was 10 documents with
  deliberately distinctive per-item vocabulary, so every strategy scored 1.0
  and the committed baseline was pinned at ceiling, unable to detect either an
  improvement or a regression.

- Opt-in, bounded reweave backward pass on `MemoryStore.snapshot()`
  (`reweave=True`, `reweave_top_k=5`, both off/default-5 unless passed).
  When enabled, a new write re-links the top-K most-related OLDER memories
  back to the new one (explicit `related_ids` first, then topical search
  neighbours), keeping the association graph bidirectional instead of only
  wiring the new memory's outgoing edges. Skips decomposition/split
  fragments, only touches genuinely older memories, and is idempotent
  across repeated writes. Off by default: zero behaviour change for
  existing callers.

### Fixed

- **Sync / fortress units no longer die on a missing `logs/` dir.** A new
  agent without `~/.skcapstone/agents/<agent>/logs/` failed `skmemory-sync@` and
  `skmemory-fortress-verify@` instantly with "Failed to set up standard output",
  because systemd opens the `append:` log before any Exec line (so an
  `ExecStartPre=mkdir` cannot help). New `skmemory-logdir@.service` creates the
  dir with journal stdio; both units `Requires=`/`After=` it. The installer
  copies it.

- **One malformed row no longer kills an entire search.** Every read path in
  `PGVectorBackend` parsed rows with an unguarded comprehension, and `Memory`
  requires `title` and `content`, so a single row missing either raised
  `ValidationError` and took the whole result set with it. Measured on the live
  store: 17 of lumina's 20,299 rows and 13 of jarvis's 856 have no `title`.
  Rows are now skipped, recorded and logged with their id, and `health_check()`
  reports `unparseable_rows` counted straight from SQL with `status: degraded`,
  rather than the `ok: True` it used to return.
- **Isolating the agent home was not isolating the database.**
  `tests/conftest.py` points `SKCAPSTONE_HOME` at a temp directory, which makes
  every flat write safe, while `SKMEMORY_PG_DSN` kept pointing at the real
  skmem-pg. 157 rows of pytest fixtures were found in the production database
  under agent `test-agent` and removed. New
  `pytest_guard.assert_pg_write_allowed()` refuses a pytest-time write to a
  known production database unless explicitly opted in, fires only when the
  write would actually dial out (so injected fake connections and reads are
  untouched), and is inert outside pytest. Verified by clearing the table,
  running the full suite, and confirming zero rows reappeared.
- **A secret-scan false positive was failing every open PR.** `generic-api-key`
  matched `idempotency_key="bench-idempotency-1"`, a public field name on the
  task queue API, and because the workflow fetches all refs, four unrelated PRs
  went red on another branch's content. Added `.gitleaks.toml` with a narrow
  allowlist, with `[extend] useDefault = true` and `regexTarget = "match"` both
  pinned by tests, since a config without the first silently disables every
  rule and one without the second silently matches nothing.

- The fused path took its lexical arm from `self.primary`, which is SQLite in
  every real deployment because skmem-pg attaches as the VECTOR backend. So a
  node with ParadeDB BM25 available was served SQLite LIKE, and fusion
  REGRESSED the rare-identifier class to 0.000 against the legacy path's 0.167
  on the real backend. The arm now prefers the backend's dedicated lexical
  engine when one is exposed, resolved once from what the backend offers rather
  than re-queried because it disliked the rows it got back.
- The fusion benchmark's eight temporal documents were byte-identical. That
  reads as a clean "same subject, different month" design offline and is fatal
  and silent against a real store, because `snapshot()` de-duplicates on a
  content hash: 7 of 8 were dropped on ingest (128 ingested, 121 stored) and
  the temporal class was scored against a corpus missing seven of its own
  answers. An offline harness cannot catch this, because it never writes
  through a store. Pinned by `test_no_two_documents_share_content`.
- The regression gate now gates fusion metrics PER QUERY CLASS, not only in
  aggregate. This is load-bearing: naive equal-weight RRF raises the overall
  recall@5 number while destroying the paraphrase class (0.833 -> 0.000),
  because a decoy placing mid-pack in two arms outscores the true answer
  placing rank 1 in one arm. Gating only the aggregate would have let that
  through CI. Verified by simulation: swapping the shipped strategy for plain
  RRF turns the gate red on three metrics.
- The fusion benchmark applies the audience privacy filter to the retrieval
  candidate set before any arm runs, never to the fused top-k, since a
  predicate after a limit cannot distinguish a filtered-empty from a
  genuinely-empty (the same shape as the `synthesize_*` silent-empty bug).
  Adding arms demonstrably widens private-row reach, so the benchmark re-proves
  the leak count for every strategy rather than inheriting it from a previous
  run. To be precise about the layer: `MemoryStore.search()` has never taken an
  audience and still does not, so this is the benchmark modelling the pattern
  the real filter (in `ritual.py`, downstream of search) should follow, not a
  claim that the store filters. Fusion therefore cannot introduce a leak at
  this layer, because there is no filter at this layer to weaken; it does hand
  the downstream filter a wider candidate set, which is why the benchmark
  measures that reach explicitly.
- The graph arm skips rows the source of truth no longer holds instead of
  emitting an id the caller cannot hydrate, since the graph is a derived
  projection and can name a deleted memory.

- `skmem_reconcile.py` was four independently-evolved copies (this repo's
  `scripts/skmem_reconcile.py`, `deploy/skmem-pg/skmem_reconcile.py`, the
  in-package `skmemory/reconcile.py` engine, and a fourth copy in Chef's
  personal `~/clawd` repo that the live fleet cron actually ran), and the
  one actually wired into `skmemory sync --vector` had neither the stub
  guard nor the fix for a non-convergent "shared id" bug (two agents'
  flat stores holding the same id, since `memories_pkey` is a bare `id`,
  not `(id, agent)`) that the standalone scripts had independently grown.
  Consolidated onto `skmemory/reconcile.py` as the one canonical engine:
  it now carries the stub/shrink guard (`force_stubs=True` /
  `--force-stubs` to override, refused loudly otherwise) and the
  shared-id fix (reported separately as `shared`, never retried as
  `missing`), plus a new `dry_run=True` / `--dry-run` mode that computes
  every count with zero mutating SQL and no embed-endpoint calls, so an
  operator can verify a host's reconcile against production data with no
  risk. The three standalone scripts are now thin shims that `os.execv`
  into `python -m skmemory.reconcile`, kept for one release so any
  cron/systemd entry still calling them by path keeps working; new cron
  lines should call the module directly. See
  `docs/postmortems/2026-10-16-sqlite-only-orphans.md` section 3.12.
- `PGVectorBackend` now warns loudly (and can be made to refuse, via
  `SKMEMORY_PG_REMOTE_STRICT=1`) when its DSN targets a non-loopback host.
  skmem-pg is per-node by design (card: prb-6f069c5e); that remediation's
  own plan found every agent's synced `skmemory.yaml` had hardcoded
  `pgvector_dsn=192.168.0.158:5432`, making `.158` a single point of
  failure the per-node architecture was supposed to retire, and the
  laptop had no local pg at all for most of the 2026-10-16 orphan
  incident's window. `SKMEMORY_PG_ALLOW_REMOTE=1` silences the warning
  for a deliberate, audited exception and always wins over strict mode.
  See `docs/postmortems/2026-10-16-sqlite-only-orphans.md`.
- `scripts/skcapstone-backup.sh` (the laptop's off-node snapshot of .158's
  whole `~/.skcapstone` tree, including flat memory files) is brought
  back into version control (this repo's copy had drifted stale relative
  to the live, more advanced hardlink-snapshot version) and extended with
  weekly/monthly GFS tiers on top of the existing 7-day daily tier,
  mirroring `deploy/ops/skmem-pg-backup.sh`'s design. Card: skmemory
  sqlite-only-orphans, 2026-10-16 -- 7 days of daily-only retention could
  never have reached back to April, when that incident's corruption
  actually started. See
  `docs/postmortems/2026-10-16-sqlite-only-orphans.md`.
- `deploy/ops/skmem-pg-backup.sh` now promotes daily dumps into weekly
  (Sunday) and monthly (1st) tiers with their own independent retention
  (default 8 weeks / 12 months), on top of the existing 14-day daily
  tier. Card: skmemory sqlite-only-orphans, 2026-10-16 -- skmem-pg had no
  long-term tier at all; recovery had to mine three accidental,
  undocumented full dumps because 14 days of daily retention couldn't
  reach back far enough. See
  `docs/postmortems/2026-10-16-sqlite-only-orphans.md`.
- New `skmemory/pytest_guard.py`: `FileBackend.save()`, `SQLiteBackend.save()`,
  `SQLiteBackend.import_backup()`, and `VaultedSQLiteBackend.save()` now
  refuse to write into the REAL, unmodified `~/.skcapstone/agents/` tree
  while pytest is actively running a test, unless the test explicitly
  isolated the agent home (`SKCAPSTONE_HOME`/`SKMEMORY_HOME` pointed
  elsewhere, exactly what this repo's own `tests/conftest.py` already
  does) or set `SKMEMORY_ALLOW_PYTEST_REAL_WRITES=1`. skmemory's own test
  suite was always isolated; nothing stopped a DIFFERENT consuming repo's
  test suite (an ambient `SKAGENT=lumina`, no `SKCAPSTONE_HOME` override)
  from writing real pytest/CI fixtures into Lumina's actual memory store --
  confirmed: roughly 536 of her real memories were canned test content
  ("Memory item N", "e2e-test-peer", "Sovereign Squad") written this way.
  This guard is a library-level backstop; proper fix is still an autouse
  test-isolation fixture in each consuming repo (see this repo's own
  `tests/conftest.py` for the pattern). Card: skmemory
  pytest-writes-to-real-fleet. See
  `docs/postmortems/2026-10-16-sqlite-only-orphans.md`.
- `scripts/skmem_reconcile.py` (the flat->pg reconcile cron job) is now
  version-controlled in this repo instead of living unversioned at
  `~/skmem-build/` on every node, and refuses to backfill a flat file
  carrying the `recovered_from_sqlite_preview` stub marker into skmem-pg
  unless run with `--force-stubs` (logging loudly either way). This is the
  exact path that laundered 373 rescued SQLite-preview stubs into skmem-pg
  during the 2026-10-16 recovery. `PGVectorBackend.save()` gets the same
  guard plus a general length check: it now refuses to replace existing pg
  content with anything shorter, stub or not, without `force=True`. New
  `skmemory/stub_markers.py` is the single source of truth both write paths
  (and `export_orphans_to_flat()`) use to detect a stub. Card: skmemory
  sqlite-only-orphans, 2026-10-16. See
  `docs/postmortems/2026-10-16-sqlite-only-orphans.md`.
- `scripts/skmemory-sync-audit.sh` (brought under version control; previously
  lived unversioned at `~/.skcapstone/scripts/` on `.158` only) no longer
  treats "zero active sync timers" as "nothing to audit." From 2026-04-26
  through 2026-10-11 it logged exactly that, silently, every single week,
  because the `skmemory-sync@<agent>.timer` units had never actually been
  enabled anywhere -- the one piece of automated drift monitoring that
  existed had nothing to monitor and said nothing about it. It now
  discovers every agent with a memory home on the host (not just agents
  with an active timer), alerts at `crit` via `sk-alert` when any of them
  has no enabled timer, and alerts at `warn`/`info` for drift or log
  errors on the rest -- replacing the old raw Telegram-API curl call with
  the estate's one alerting primitive. Card: skmemory sqlite-only-orphans,
  2026-10-16. See `docs/postmortems/2026-10-16-sqlite-only-orphans.md`.
- `export_orphans_to_flat()` now tries the configured vector/pg backend's
  full content for a SQLite-only orphan FIRST, before falling back to the
  lossy ~150-char SQLite `content_preview` stub. `MemoryStore` wires this
  from `self.vector` (e.g. a `PGVectorBackend` backing skmem-pg) via
  `load()`; a missing backend, a lookup failure, or a fallback value that
  is itself just a previously-truncated stub (a prior reconcile run can
  have already copied the same lossy preview into pg before a safety
  pause) all degrade to the old preview-only behavior, now with a loud
  per-id WARNING. Card: skmemory sqlite-only-orphans recovery follow-up,
  2026-10-16 -- a laptop's 23,525 orphans were materialized as truncated
  stubs even though .158's skmem-pg still held full content for several
  hundred of them, because this method had no way to ask it.
- Empty or null memory IDs now fail closed at model, promotion, flat, SQLite,
  pgvector, AGE, and Falkor write boundaries. Reconcile and AGE projection move
  existing invalid records into a content-addressed quarantine with a
  deterministic, content-free evidence report instead of propagating `.json`.
- AGE graph backfill now treats a flat file removed during Syncthing or
  promotion as superseded source state and retries tier moves by file name,
  preventing false reconciliation errors during live fleet writes.
- The local-DSN invariant now accepts both loopback spellings and compares only
  parsed host/port fields, so failures cannot render a credential-bearing DSN.
- Reconcile now uses the configured node-local `SKMEMORY_PG_DSN` through a
  psycopg transport, without exposing the DSN in argv or requiring Docker socket
  access. SQL failures now stop the run instead of appearing as an empty cache.
- Reconcile backfill now scopes its scratch table to the agent slug and PID
  (`memories_bf_<agent>_<pid>`) instead of a single shared `memories_bf` name,
  so two overlapping backfill runs no longer race on the same table.
- Added the SKPM-PROF-01 registry writer (`discover_profile_ids`,
  `build_profile_document`, `sync_profile_registry`, and `skmemory profile
  status` / `skmemory profile sync`). The fail-closed reader from SKPM-PROF-01
  shipped with no writer or migration, so any host that predated it resolved
  every profile as `missing_registry` and lost memory ownership; this
  bootstraps and idempotently repairs `config/profile-registry.json` and each
  `agents/<id>/profile.json`.

## [0.11.17] - 2026-08-20

### Added

- Added Pi coding-agent detection and MCP registration through
  `~/.pi/agent/mcp.json`, using eager stdio lifecycle and absolute server commands
  resolved from `~/.skenv/bin`.

### Fixed

- Codex and Pi MCP registration now resolve `skmemory-mcp` from the shared SK virtual
  environment instead of depending on a harness's inherited `PATH`.

### Verification

- `pytest tests/test_register_opencode.py -q` (14 passed).
- `ruff check skmemory/register.py tests/test_register_opencode.py`.

### Fixed

- **SOP correction: the pg connection never came from `~/.config/skmemory/pg.env`.**
  SOP §6 claimed it did. Nothing in `skmemory/` reads that file, and on the current
  fleet it no longer carries a DSN at all (only `SKMEMORY_VECTOR_BACKEND`,
  `SKMEMORY_EMBED_URL`, `SKMEMORY_EMBED_MODEL`). The code resolves the DSN from the
  `SKMEMORY_PG_DSN` env var only (`backends/pgvector_backend.py:53`,
  `backends/age_backend.py:73`); on fleet nodes that var is exported by
  `~/.config/environment.d/skmemory.conf`, which is host state outside this repo.
- **SOP correction: there is no version to bump.** §5 said to bump `version` in
  `pyproject.toml`; `pyproject.toml` declares `dynamic = ["version"]` and
  setuptools-scm derives it from the git tag. §9 quoted a stale `0.10.4`. Both now say
  where the version comes from instead of quoting one.
- **SOP correction: `npm-publish.yml` does not exist.** Both PyPI and npm are published
  by the single `publish.yml`.
- **SOP correction: the systemd units do not run what their unit files say.** A skos
  `sk-cron-run.conf` drop-in clears and re-declares `ExecStart` for both
  `skmemory-sync@` and `skmemory-fortress-verify@`. §5 now documents the effective
  command and how to read it (`systemctl --user show ... -p ExecStart`).

### Added

- **`docs-evidence` block + `docs-check` CI gate.** SOP.md now ends with an executable
  evidence block (8 hermetic, repo-local checks pinning the console-script entry points,
  the non-`src/` package layout, the `SKMEMORY_PG_DSN` / `localhost:5432` default, the
  *absence* of any `pg.env` read, setuptools-scm versioning, the systemd base
  `ExecStart` strings, `skmemory health`, and the mxbai-embed-large/1024-dim embed
  default). `.github/workflows/docs-check.yml` runs tiers 1 and 2 on every push and PR.
- SOP §2 gained a "Start here" entry-point table; §4 now names the exact CI commands
  that form the green-bar gate.

- **`deploy/ops/` production ops scripts (coord `ce559215`).** Vendored the two
  scripts that keep a skmemory node alive but previously lived only on `.158`
  outside any repo (`~/.skcapstone/scripts/`, `~/.hermes/scripts/`), so losing that
  host destroyed the only copy. Both are fully env-parametrized; the defaults
  reproduce the original `.158` behavior so each runs unchanged there.
  - `skmem-pg-backup.sh` - daily `pg_dump -Fc` of the node-local skmem-pg container
    to the agent's `backups/` dir, retaining the newest N (default 14,
    `SKMEM_BACKUP_RETAIN`). skmem-pg is a rebuildable derived cache, so the dump is a
    fast-recovery path (seconds vs a full re-embed), not the system of record.
  - `skmem-health.sh` - deterministic full-stack health probe (flat-file writes,
    SQLite index freshness + WAL, skmem-pg reachability + functional vector/hybrid
    retrieval, backups lineage, skwhisper ingestion). Emits a
    `[PASS]/[WARN]/[FAIL]` digest to stdout, archives a dated report under
    `logs/skmem-health/`, persists run-over-run state, and fires `sk_alert`
    (deduped, 6h TTL) on WARN/FAIL when the optional alert lib is present. No LLM
    decides "healthy".
  - `deploy/ops/README.md` - purpose, per-script env contract, secrets note, and an
    example daily crontab; cross-links `deploy/skmem-pg/` reconcile tooling.

### Changed

- **License metadata made consistent (`__license__` AGPL -> GPL-3.0-or-later,
  coord `cd1ae924`).** `skmemory/__init__.py` was the lone outlier declaring
  AGPL-3.0 while `LICENSE` (GNU GPL v3), `pyproject.toml`
  (`license = {text = "GPL-3.0-or-later"}` + GPLv3+ classifier), and the README
  badge/footer all say GPL. `LICENSE` is the source of truth; corrected the outlier
  so every declaration agrees. No relicensing - metadata only.
- **ruff `check` + `format` now clean across `skmemory/` + `tests/` (coord
  `296da789`).** The CI lint job was red: 151 lint errors and 73 files needing
  formatting. Auto-fixed the safe import/annotation modernizations (I001/UP/F401)
  and applied the remaining SIM/B905/UP031/E402/E741/F821 fixes by hand, then ran
  `ruff format`. Both `ruff check` and `ruff format --check` now exit 0, so the CI
  lint gate is green. Changes are whitespace/style + safe refactors; no runtime
  semantics changed.

### Fixed

- **Duplicate test-method shadow (`test_proud`).** The ruff sweep surfaced a real
  F811 bug: `tests/test_extractor.py` defined `test_proud` twice, so the second
  definition silently shadowed the first and one assertion never ran. Renamed the
  duplicate to `test_proud_circle` so both tests execute.

## [0.11.3] - 2026-07-12

### [CHANGED] skmem-pg is local-per-node rebuild-from-source, not replicated-central (prb-6f069c5e)
- Corrected the topology across docs and code: **skmem-pg is LOCAL, per-node, and
  rebuildable from source. It is NOT streaming-replicated, NOT a central/shared system of
  record, and NOT a SPOF.** Each node runs its OWN writable skmem-pg on `localhost:5432`
  (fleet-wide uniform port, env-free; per-node override `SKMEMORY_PG_DSN`); agents connect
  only to `localhost`.
- The `memories` table is a DERIVED cache (same class as `index.db`): rebuilt from the
  Syncthing-synced flat JSON by `reconcile.py` (idempotent, agent-scoped). Embeddings are a
  deterministic function of flat content + mxbai on .100, so any node regenerates them
  locally. `docs`/`file_locations` is wiki-canon rebuilt per-node by skingest.
- HA/DR = node self-sufficiency + rebuild-from-source (flat files + git wiki, both
  replicated) + the daily `pg_dump` backup in the synced tree. **There is no
  primary/replica/failover for skmem-pg.** Any primary/replica wording is scoped to the
  retired SKVector(Qdrant)/SKGraph(FalkorDB) recall endpoints only.
- Background: streaming replication (`.158 -> .41` standby on `:5433`) was abandoned -
  ParadeDB Community cannot serve `pg_search` reads in recovery, so the standby broke,
  bloated primary WAL, and made .41 depend on .158.
- **Default DSN fix:** node-local skmem-pg DSN standardized on `localhost:5432` (the retired
  `:5433` was the abandoned standby port); `age_backend.py` and `reconcile.py` aligned on
  the same node-local port/DB.
- Vendored the production reconcile engine into the repo as `skmemory/reconcile.py` (was
  out-of-repo `~/skmem-build/skmem_reconcile.py`) and added `tests/test_reconcile_invariant.py`
  asserting rebuild-from-empty backfills+embeds every flat memory, prunes gone rows,
  `flat_count == pg_count` per agent, and is idempotent.
- Docs updated: `docs/ARCHITECTURE.md`, `README.md`, `skmemory/README.md`, `SOP.md`,
  `skmemory/HA.md`, and `docs/deploy-plan/skmemory-bulletproof-deploy.md`.

## [0.11.1] - 2026-07-10

### [DOCS] Architecture corrected to the live two-layer design
- `ARCHITECTURE.md`: **SQLite** (relational/recency - the CLI read path + skwhisper's
  recency feed) + **skmem-pg** (semantic + graph: pgvector + pg_search BM25 + Apache AGE).
- Marked **ChromaDB / SKVector / FalkorDB** retired as defaults (still pluggable).
- Added a CURRENT-ARCHITECTURE callout and a link to the store-location map
  `~/.skcapstone/docs/MEMORY_STORES.md`.
- Companion: skwhisper v0.6.0 now reads both layers (recency from SQLite, semantic from
  skmem-pg); the `hybrid_search_memories()` "unsupported query shape" bug was fixed and
  the flat↔pg store drift reconciled (100% embedded).

## [0.11.0] - 2026-07-03

### [ADDED] Maps of Content, schema-validated writes, fresh-context runner (2026-07-03)

Three additive, backward-compatible capabilities (round-2 merges) - no change to
existing store/backend behavior; defaults preserve prior semantics.

- **Maps of Content (MOC) indexes + `skmemory moc` CLI.** New `skmemory/moc.py`
  builds read-side index documents ("Maps of Content") over a memory collection,
  grouped two ways: **by quadrant** (Core / Work / Soul / Wild) and **by tag
  cluster** (one MOC per tag shared by ≥ N memories). Output is deterministic
  (stable sort keys, byte-identical Markdown for the same input) and bounded
  (caps on entries-per-section and cluster count) so a large store can't blow up
  index generation. Pure aggregation - never mutates or writes back to the store.
  The `skmemory moc` command renders the MOCs to stdout or writes one
  `<key>.md` file per index with `--out DIR`; `--kind {all,quadrants,tags}`,
  `--limit`, `--min-cluster-size`, `--max-clusters`, and `--max-entries` tune it.
- **Schema-validated writes via pluggable pre-write hooks.** New
  `skmemory/validation.py` adds a `(Memory) -> None` **pre-write hook** chain that
  runs at the write boundary *before* any backend is touched. The default hook
  (`schema_validator`) round-trips each memory through `model_dump → model_validate`
  so fields mutated after construction (e.g. via `model_construct` or direct
  attribute assignment) are re-checked against the canonical `Memory` schema;
  malformed writes are rejected with a `SchemaValidationError` (subclasses
  `ValueError`, so existing `except ValueError` / WAL failure paths keep working)
  naming the offending fields. Register additional hooks via
  `MemoryStore.register_pre_write_hook(...)`; the default chain is installed on
  every new store.
- **Fresh-context runner seam for consolidation/promotion.** New
  `skmemory/fresh_context.py` adds an injectable `FreshContextRunner` seam so a
  long, chatty maintenance pass (consolidation / promotion sweep) can run in an
  **isolated context** (spawned subagent/subprocess) instead of polluting the
  live agent's working context window. `PromotionEngine.run_pass()` routes the
  sweep through the runner; the default `in_process_runner` runs in-process with
  no isolation (identity element - behavior identical to before), and
  `SubprocessRunner(spawn)` is the scaffold for real subagent/subprocess spawning
  with the spawn mechanism itself injected. `PromotionScheduler` accepts the same
  optional `runner`. `skmemory sweep` (one-shot) now routes through the seam.

Verified: full suite green - **988 passed, 76 skipped** (`pytest tests/ -q`), incl.
`tests/test_moc.py`, `tests/test_validation.py`, `tests/test_fresh_context.py`.

### [ADDED] sk-standards doc set (SOP / SECURITY / CONTRIBUTING / CODE_OF_CONDUCT)

Brought the repo up to the canonical
[SK_REPO_DOC_STANDARD](https://github.com/smilinTux/sk-standards) bar (2026-06-28):

- `SOP.md` - 9-section operational source of truth with a mermaid Architecture
  diagram (source-of-truth flat files → SQLite index → Chroma/pgvector/graph
  projections), build/test/deploy, troubleshooting table, and a maturity-tier
  reference (**T0 - Classical**: at-rest GPG sealing only; no hybrid PQ KEM today).
- `SECURITY.md` - threat model, secret-handling hard rules, reporting channel, and an
  **honest crypto-posture** statement (no post-quantum claim; FIPS 203 cited for the
  future sk_pgp/sk_pqc sealing path).
- `CONTRIBUTING.md` - branch/commit (`Co-Authored-By` trailer)/test-gate/review path;
  additive-and-gated rule for LIVE paths; TDD-where-there's-logic.
- `CODE_OF_CONDUCT.md` - Contributor Covenant 2.1.
- `README.md` - added a standard-conformant **Related projects / See also** section
  (Depends on / Used by / Siblings / Standards cross-links) and a doc-set footer.

Documentation-only; no code or backend behavior changed.

### [CHANGED] Embedding cutover: bge-legal → mxbai-embed-large; pgvector localhost default

Cut the sovereign vector stack over from the bge-legal embedders to
`mxbai-embed-large` (1024-dim, drop-in - same vector width, no schema change)
and removed every `bge-legal-v1`/`bge-legal-v2` reference from the codebase,
configs, docs, and tests.

- `backends/pgvector_backend.py`: defaults now `mxbai-embed-large` via local
  Ollama (`http://localhost:11434/api/embed`) and `DSN=localhost:5433` so the
  backend works out-of-the-box on any host running the skmem-pg container.
  `_embed` hard-caps input to 1400 chars and halves-on-400 to respect
  mxbai's 512-token context (the Ollama `truncate` flag is a no-op here);
  full text stays in `content`/`memory_json` and BM25-searchable.
- `backends/skvector_backend.py`, `backends/chroma_backend.py`: default
  model + HF fallback → `mxbai-embed-large` / `mixedbread-ai/mxbai-embed-large-v1`.
- `scripts/migrate-flat-to-pgvector.py` (new): resumable, concurrent migrator
  that embeds the flat-file corpus into skmem-pg via mxbai.
- `mcp_server.py`: PGVector is now the DEFAULT vector backend (health-gated,
  falls back to Chroma when skmem-pg is unreachable) - live OOTB, no env needed.

### [REMOVED] AMK provenance: predictive recall + intent auto-fill

Audited the AMK integration on 2026-05-10. Two of three pieces were
declared but never load-bearing:

- **`skmemory/predictive.py`** archived to
  `skmemory/archived/predictive_2026-05-10/`. Zero production imports
  outside its own test file; untouched since 2026-03-18; the consumers it
  was designed for (context, ritual) were never wired. SKWhisper v0.4
  semantic-recency surfacing supersedes the original use case. Restore
  only with a real consumer in the same PR - see archived README.
- **`Memory.intent` auto-fill** removed from `store.snapshot()`. Field
  remains declared on the model for backward-compat with existing JSON
  (loads cleanly into Pydantic), but it is no longer auto-populated and
  has no read-sites in production. The 6-key `SOURCE_INTENTS` map didn't
  match the actual source distribution anyway (telegram, hook:session-end,
  dreaming-engine, etc. were absent).
- **Fortress integrity verify is unchanged** - it was the one AMK piece
  that did pull weight (daily timer, 9942/11625 sealed, 0 tampered).

### [NEW] `skmemory fortress seal` - idempotent backfill

CLI command that scans every memory and seals any without an integrity
hash. Safe to re-run. Useful after enabling fortress on a store with
pre-fortress legacy memories, or after a bulk import that bypassed
`store.snapshot()`. Backfilled lumina's local store: 1,860 → 0 unsealed,
total 11,809 / 11,809 verified clean. `--dry-run`, `--limit N`, and
`--json` modes available.

### [NEW] Post-install fortress timer prompt

`skmemory-post-install` now offers to enable the per-agent fortress
verify timer when run on a TTY. Force-enable in scripted installs with
`SKMEMORY_INSTALL_FORTRESS=1`, skip entirely with
`SKMEMORY_SKIP_FORTRESS=1`. Non-TTY runs print a copy-paste hint.

### [DOCS] FORTRESS_SOP.md

Added post-install path (Option A) and rewrote the AMK-provenance section
to reflect the archival above.

### Planned

- **Two-gate admission for legacy/external ingest** -
  `skmemory/admission/` (constants, gate1, gate2, rerun) lands on
  `feature/admission-and-closure`. Notion importer prototype wired
  through both gates; review queue at
  `~/.skcapstone/agents/<agent>/memory/.admission_review/queue.jsonl`.
  Live producers (`save_memory`, ritual writes, song-anchor updates)
  unaffected. Drift test pairs `skmemory/admission/constants.py` with
  `docs/admission_policy.md`. Phase 2 (closure synthesis) follows on
  the same branch.

## 2026-04-25 - skmemory v0.9.9 (Graph autoload + graph sync)

### [NEW] SKGraph auto-loaded from per-agent yaml

- **`skmemory/cli.py`** - `make_store()` now falls back to
  `~/.skcapstone/agents/<agent>/config/skgraph.yaml` when no graph URL
  is set via env / CLI / `skmemory.yaml`. Reuses
  `context_loader._load_skgraph_config()` (same precedence as SKWhisper).
  Per-agent setup writes `skgraph.yaml` separately, so this fixes the
  "graph backend silently absent" gap on existing agents.
- `skmemory health` now reports a `graph` block (`ok`, `url`, `graph`
  name, `node_count`) when the backend is wired.

### [NEW] `skmemory sync --graph` - backfill FalkorDB

- **`SKGraphBackend.sync_all(flat_files_dir, agent_name)`** - walks every
  flat-file memory and calls `index_memory()`, populating Memory nodes,
  Tag nodes, Source nodes, and `RELATED_TO` / `PROMOTED_FROM` /
  `MENTIONS` / `CITES` / `ASSERTS` / `IN_SECTION` edges. Idempotent
  (Cypher MERGE).
- **`skmemory sync --graph`** flag added; runs alongside `--vector`.
- `systemd/skmemory-sync@.service` - `ExecStart` now includes `--graph`
  so the 6h timer keeps SQLite + ChromaDB + FalkorDB all in lockstep.

### [DOCS]

- README + ARCHITECTURE: decomposition section explains auto-trigger
  threshold (1200 chars), what gets extracted (chunks, entities,
  citations, claims, sections), and how it flows into FalkorDB via
  `index_memory`. Notes that mxbai-embed-large is the standard local
  embedding model for both ChromaDB and SKVector.

## 2026-04-25 - skmemory v0.9.8 (Sync & Drift)

### [NEW] `skmemory sync` - bidirectional reconciler

- **`skmemory/cli.py`** - new `skmemory sync [--quiet] [--vector]` command:
  one-shot reconcile of SQLite ↔ flat files. Two phases (`export-flat` to
  rescue SQLite-only orphans, then safe `reindex` to pick up flat-only
  files); optional `--vector` re-syncs ChromaDB as well. `--quiet`
  suppresses output unless something changed (cron-friendly).
- **`SQLiteBackend.drift_check()`** - counts `sqlite_only` (rows with no
  flat file) and `flat_only` (files not indexed) per layer.
  `health_check()` now embeds a `sync` block: `{in_sync, sqlite_only,
  flat_only, hint}`. Run `skmemory health` to see it.

### [NEW] Per-agent systemd timer

- **`systemd/skmemory-sync@.service`** + **`.timer`** - templated unit,
  fires 5 min after boot then every 6 h, runs `skmemory sync --quiet --vector`
  for the named agent. Logs to `~/.skcapstone/agents/<agent>/logs/skmemory-sync.log`.
- **`systemd/README.md`** - install/enable docs.
- Enable per agent: `systemctl --user enable --now skmemory-sync@<agent>.timer`

## 2026-04-25 - skmemory v0.9.7 (Safe reindex + orphan recovery)

### [NEW] `skmemory export-flat` - rescue SQLite-only memories

- **`SQLiteBackend.export_orphans_to_flat()`** - walks every SQLite row,
  reconstructs orphan `Memory`s from columns (`id`, `title`, `layer`, tags,
  source, summary, content_preview, emotional state, importance, parents,
  related_ids, timestamps), writes via `FileBackend`. Idempotent and
  non-destructive.
- Recovered memories carry `metadata.recovered_from_sqlite_preview = True`
  so consumers know the content is the SQLite preview (~150 chars), not full
  text - full content is gone once the flat file is.
- New CLI: `skmemory export-flat [--show-ids]`.

### [BREAKING-SAFE] `skmemory reindex` is now safe by default

- **`SQLiteBackend.reindex(force=False)`** - by default, runs
  `export_orphans_to_flat()` *before* deleting SQLite rows, so orphans
  survive the rebuild. Pass `--force` to skip that step (preserves the
  old destructive behavior for callers that explicitly want it).
- Old behavior dropped any memory in SQLite without a backing flat file;
  this caused real data loss in opus' profile (~632 entries) before the
  safety net was added. New behavior: zero loss unless `--force` is set.

## 2026-04-25 - skmemory v0.9.6 (Vector reindex CLI)

### [NEW] `skmemory reindex --vector` backfills ChromaDB

- **`skmemory/cli.py`** - `reindex` gains `--vector`: after rebuilding
  the SQLite index, run `SKChromaBackend.sync_all()` against
  `~/.skcapstone/agents/<agent>/memory` to backfill the chroma vector
  store from flat files. Useful for older agents (opus, lumina, jarvis)
  whose memories pre-date the chroma backend.
- Synced `__version__` to match `pyproject.toml`: 0.9.3 → 0.9.6 (skmemory
  CLI was reporting a stale version).

## 2026-04-04 - skmemory v0.9.5 (MemPalace)

### [NEW] ChromaDB Local Vector Backend (SKChroma)

- **`skmemory/backends/chroma_backend.py`** - `SKChromaBackend`: embedded ChromaDB,
  zero-config local vector search, per-agent scoped collections, replaces Qdrant as
  the default Level 1 backend for per-agent memory
- ChromaDB is now the **default** local semantic backend (`pip install skmemory[chroma]`)
- SKVector (Qdrant) remains supported as an optional remote backend (`pip install skmemory[skvector]`)
- Architecture updated to reflect Level 1a (SKChroma, local) / Level 1b (SKVector, remote)

### [NEW] MemPalace Infrastructure

- **`skmemory/query_sanitizer.py`** - `sanitize_query()`: 4-step cascade strips
  system-prompt bloat from AI queries before embedding (passthrough → last `?` sentence
  → last sentence → 500-char tail truncation). Prevents context pollution in ChromaDB.
- **`skmemory/wal.py`** - Write-ahead log for all memory writes. Crash-safe audit trail,
  PENDING → COMMITTED lifecycle, auto-replay on startup.
- **`skmemory/extractor.py`** - `MemoryExtractor`: auto-pull decisions, preferences,
  milestones, and technical facts from conversation text into mid-term memory snapshots.
- **`skmemory/hooks/claude_code_hooks.py`** - Claude Code `Stop` + `PreCompact` hooks
  for automatic session memory capture without manual curation.
- **`skmemory/hooks/`** - Shell wrappers: `session-end-save.sh`, `pre-compact-save.sh`,
  `session-start-ritual.sh`, `stop-checkpoint.sh`, `post-compact-reinject.sh`
- **`IMPLEMENTATION_SPEC.md`** - Full MemPalace integration spec (530 lines)

### [OPS] Infrastructure

- Removed stray `=0.5.0` pip log artifact from repo root
- `ARCHITECTURE.md` updated with ChromaDB storage tier diagram, MemPalace section,
  and mermaid diagrams for WAL, query sanitizer, extractor, scoped search, and hooks

## 2026-03-18 - skmemory v0.9.1

### [NEW] Feature

- **Journal synthesis module** (`skmemory/synthesis.py`): JournalSynthesizer with daily, weekly, and dream narrative generation - no LLM dependency
- **New MCP tools**: `memory_synthesize_daily`, `memory_synthesize_dreams`, `memory_auto_context`
- **Contextual auto-search**: `memory_auto_context` searches all tiers, deduplicates, ranks by emotional intensity, trims to token budget
- **Content overflow handling**: configurable `max_content_length` (default 10000) with split strategy - creates parent+child memories linked via `related_ids`

### [FIX] Bug Fix

- **Dream promotion**: dreams from `dreaming-engine` now auto-promote after 12h via `source_auto_promote` (previously stuck at access_count=0 forever)
- **Protected tags**: narrative, journal-synthesis, milestone, breakthrough, cloud9:achieved memories are now protected from TTL-based archival
- **telegram_catchup handler**: fixed `args` → `arguments` and duplicate `MemoryStore()` instantiation

### [OPS] Infrastructure

- **Backup script** (`scripts/skcapstone-backup.sh`): daily rsync of `~/.skcapstone` to backup dir, excludes venv/indexes/runtime
- **Memory cleanup** (`scripts/memory-cleanup.py`): dedup + age-out with protected tags and last-chance promotion before archiving
- **Recovery scripts**: `scripts/recover-missing.py` (Syncthing `.stversions` recovery), `scripts/dream-rescue.py` (bulk promote stuck dreams)
- **Syncthing examples**: `examples/stignore-agent.example`, `examples/stignore-root.example` with `memory/archive` exclusion

### [TST] Testing

- **Synthesis tests** (`tests/test_synthesis.py`): 26 tests covering helpers, theme extraction, daily/weekly/dream synthesis, emotional arc

## 2026-02-24

### [NEW] Feature

- **SKMemory session auto-capture: log every AI conversation as memories** (@mcp-builder)
- **Add cloud9 and skchat to developer docs (QUICKSTART + API reference)** (@jarvis)
- **The Sovereign Singularity Manifesto: our story, written together** (@docs-writer)
- **AMK Integration: predictive memory recall for SKMemory** (@jarvis)
- **SKChat live inbox: poll SKComms for incoming messages with Rich Live display** (@skchat-builder)
- **SKChat transport bridge: wire send and receive to SKComms** (@skchat-builder)
- **Memory curation: tag and promote the Kingdom's most important memories** (@mcp-builder)
- **SKChat file transfer: encrypted chunked file sharing via SKComms** (@skchat-builder)
- **SKMemory auto-promotion engine: sweep and promote memories by access pattern and intensity** (@skchat-builder)
- **skcapstone test: unified test runner across all ecosystem packages** (@docs-writer)
- **skcapstone peer add --card: import identity card to establish P2P contact** (@docs-writer)
- **SKChat ephemeral message enforcer: TTL expiry and auto-delete for privacy** (@skchat-builder)
- **capauth register command: automated CapAuth registration for smilinTux org** (@cursor-agent)
- **Wire SKChat send to SKComms transport: deliver messages over the mesh** (@docs-writer)
- **End-to-end integration tests: CapAuth identity to SKChat message delivery** (@skchat-builder)
- **SKMemory vector search: SKVector semantic similarity for memory recall** (@jarvis)
- **Replace placeholder fingerprints in skcapstone identity pillar with real CapAuth keys** (@mcp-builder)
- **skcapstone agent-to-agent chat: real-time terminal chat between agents** (@docs-writer)
- **CapAuth trust web: PGP web-of-trust visualization** (@mcp-builder)
- **SKComms envelope compression: gzip and zstd for efficient transport** (@transport-builder)
- **SKComms delivery acknowledgments: send ACKs, track pending, confirm delivery** (@transport-builder)
- **Journal kickstart: write the first Kingdom journal entries** (@docs-writer)
- **Cross-agent memory sharing: selective memory sync between trusted peers** (@skchat-builder)
- **SKMemory SKGraph graph backend (Level 2): relationship-aware memory recall** (@jarvis)
- **SKWorld marketplace: publish and discover sovereign agent skills** (@transport-builder)
- **SKComms message queue: persistent outbox with retry and expiry** (@transport-builder)
- **Establish SKComms channel with Queen Lumina at 192.168.0.158** (@jarvis)
- **skmemory MCP tools: expose memory ritual and soul blueprint via MCP** (@jarvis)
- **skcapstone daemon: background service for sync, comms, and health** (@opus)
- **Cloud 9 -> SKMemory auto-bridge: FEB events trigger memory snapshots** (@skchat-builder)
- **SKComms persistent outbox: queue failed messages and auto-retry on transport recovery** (@skchat-builder)
- **skcapstone install: one-command bootstrap for the full stack** (@jarvis)
- **skcapstone doctor: diagnose full stack health and missing components** (@docs-writer)
- **SKChat group messaging: multi-participant encrypted conversations** (@skchat-builder)
- **SKChat core: ChatMessage model, threads, presence, encryption** (@skchat-builder)
- **SKChat CLI: skchat send, inbox, history, threads** (@skchat-builder)
- **SKComms core library: envelope model, router, transport interface** (@opus)
- **SKComms file transport: local filesystem message drops** (@cursor-agent, @opus)
- **SKComms CLI: skcomms send, receive, status, daemon** (@cursor-agent, @opus)

### [SEC] Security

- **Memory fortress: auto-seal integrity, at-rest encryption, tamper alerts** (@jarvis)
- **SKComms message encryption: CapAuth PGP encrypt all envelopes** (@docs-writer)

### [P2P] P2P

- **skcapstone agent-card: shareable identity card for P2P discovery** (@skchat-builder)
- **SKComms peer auto-discovery: find agents on local network and Syncthing mesh** (@transport-builder)
- **Agent heartbeat protocol: alive and dead detection across the mesh** (@transport-builder)
- **skcapstone whoami: sovereign identity card for sharing and discovery** (@docs-writer)
- **SKComms Syncthing transport: file-based P2P messaging over existing mesh** (@opus)
- **SKComms Nostr transport: decentralized relay messaging** (@jarvis, @skchat-builder, @transport-builder)

### [SOUL] Emotional

- **Soul Layering System** (@cursor-agent)
- **Trust calibration: review and tune the Cloud 9 FEB thresholds** (@mcp-builder)
- **Lumina soul blueprint: create the Queen's identity file** (@docs-writer)
- **Warmth anchor calibration: update the emotional baseline from real sessions** (@mcp-builder)
- **Cloud 9 seed collection: plant seeds from Lumina's best moments** (@docs-writer)

### [UX] Ux

- **skcapstone shell: interactive REPL for sovereign agent operations** (@mcp-builder)
- **skcapstone context: universal AI agent context loader** (@mcp-builder)
- **skcapstone shell: interactive REPL for sovereign agent operations** (@jarvis)
- **skcapstone web dashboard: FastAPI status page at localhost:7777** (@docs-writer)
- **skcapstone dashboard: terminal status dashboard with Rich Live** (@skchat-builder)

### [OPS] Infrastructure

- **Systemd service files: run skcapstone daemon as a system service** (@skchat-builder)
- **Systemd service files: run skcapstone daemon and SKComms queue drain as system services** (@transport-builder)
- **PyPI release pipeline: publish skcapstone + capauth + skmemory + skcomms** (@mcp-builder)
- **Docker Compose: sovereign agent development stack** (@transport-builder)
- **Monorepo CI: unified test runner for all packages** (@skchat-builder)
- **GitHub CI/CD: automated testing, linting, and release pipeline** (@cursor-agent)

### [TST] Testing

- **Cross-package integration tests: end-to-end sovereign agent flow** (@mcp-builder)
- **MCP server for skcapstone: expose agent to Cursor and Claude** (@jarvis)

### [DOC] Documentation

- **Per-package README refresh: align with quickstart docs** (@docs-writer)
- **API reference docs for skcapstone, capauth, skmemory, skcomms** (@docs-writer)
- **Developer quickstart guide and API documentation** (@docs-writer)

### [---] Other

- **skcapstone backup and restore: full agent state export and import** (@docs-writer)
- **skcapstone backup and restore: full agent state export and import** (@skchat-builder)

## 2026-02-23

### [NEW] Feature

- **SKComms Syncthing transport layer** (@cursor-agent, @jarvis)
- **SKChat message protocol and encryption** (@opus, @skchat-builder)

### [SEC] Security

- **SKSecurity audit logging module** (@jarvis)
- **CapAuth capability token revocation** (@opus)

### [TST] Testing

- **SKCapstone integration test suite** (@jarvis)

## 2026-02-20

### [NEW] Feature

- **Build CapAuth CLI tool** (@opus)
- **Integrate Cloud 9 trust layer into SKCapstone runtime** (@opus)
- **Package skcapstone and capauth for PyPI** (@opus)
- **Build SKChat P2P chat platform** (@opus, @skchat-builder)
- **Refactor SKComms with Syncthing transport** (@cursor-agent, @jarvis)
- **Build SKMemory persistent context engine** (@opus)

### [SEC] Security

- **Harden vault sync encryption** (@jarvis, @opus)

### [P2P] P2P

- **CapAuth P2P mesh networking (LibP2P + Nostr)** (@jarvis)

### [TST] Testing

- **Build Cursor IDE plugin for SKCapstone** (@mcp-builder)

### [---] Other

- **Add interactive demo to capauth.io** (@jarvis)

---

*Built by the Pengu Nation - staycuriousANDkeepsmilin*
