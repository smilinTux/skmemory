Rebuild a record: `python3 skrsi/live_bench_metrics.py <baseline or rows.json> <out>` for each side, then `build_evaluation.py` from smilinTux/skrsi with the flags in the record's notes. `evaluation_id` and `evidence_sha256` hash the exact inputs, the notes included, so a rebuild with different notes or a different `--now` gets a different id with the same table.

This repo's history was rewritten on 2026-12-24, so commit ids recorded before then no longer resolve: `2eee38dc` is now `cc6441a8` and `6366da8` is now `fec4101`. The records keep the ids they were hashed with.
