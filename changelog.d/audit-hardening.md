Hardening from an external audit.

- **File modes.** Files the store creates (memory JSON, tombstones, `index.db`, write log, journal, ledger, audit log) are owner-only (0600) whatever the umask. They were 0644 or 0664. Existing files keep their mode until rewritten; `chmod 700` the store's parent directory to cover them. skmem-core has the same change.
- **No default password.** The fallback Postgres DSN no longer carries one. Without `SKMEMORY_PG_DSN`, libpq uses `PGPASSWORD` or `~/.pgpass`, else the connection fails. The health probe now follows `SKMEMORY_PG_DSN` and `SKMEMORY_EMBED_URL` and has no LAN address in it.
- **Reader policy enforced.** The MCP server checks `TOOL_READER_POLICY` on every call, before it opens a store. Owner-only tools were each refused by hand in their own branch, and the table was only read by tests. A tool with no entry is now refused.
- **Packaging.** `httpx` is declared (it only arrived through `mcp`). New extras: `vault` (AES-256-GCM files) and `fortress` (GPG files).
- **Docs.** The README, SECURITY and SOP said memories are GPG sealed at rest. They are plain JSON with an unkeyed SHA-256 checksum unless you opt in to encryption, and `VaultedSQLiteBackend` is AES-256-GCM, not PGP. The docs also said every search arm filters by reader before its limit; Postgres BM25, `LIKE` and temporal filter after an over-fetch.
