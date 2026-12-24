### SKRSI evaluation: **inconclusive** (`skmemory-retrieval@3`)

**Warning:** both engines ran in one pass on the same queries, alternating which went first
**Warning:** the producer also ran the evaluation: not independent
**Warning:** not comparable with the 2026-11 records: exact copies now count as the sampled memory and the store grew

`python-0.11.187+391ad5c/live-live_self_retrieval-seed20261106` (n=397) against `skmem-core-0.1.3/live-live_self_retrieval-seed20261106` (n=397).
Evidence class `live_self_retrieval`; production code: yes; sabotage tested: no; dead arms reported: yes; baselines: bm25_only, vector_only, sqlite_like, lexical_local, graph_only, fallback_chain.

No measured metric moved.

Flat: `live_recall_at_5_all`, `live_recall_at_5_title`, `live_recall_at_5_rare_token`, `live_mrr_all`, `live_recall_margin_vs_bm25`, `live_p95_ms`.

Not measured by this instrument: `class_recall_at_5_per_class`, `class_recall_margin_vs_bm25`, `class_mrr_margin_vs_bm25`, `class_recall_at_5.affect`, `class_recall_at_5.conflict`, `class_recall_at_5.entity`, `class_recall_at_5.lexical`, `class_recall_at_5.multihop`, `class_recall_at_5.privacy`, `class_recall_at_5.procedural`, `class_recall_at_5.semantic`, `class_recall_at_5.temporal`, `class_mrr.affect`, `class_mrr.conflict`, `class_mrr.entity`, `class_mrr.lexical`, `class_mrr.multihop`, `class_mrr.privacy`, `class_mrr.procedural`, `class_mrr.semantic`, `class_mrr.temporal`, `class_abstain_correct.absent`, `leak_count`.

Stop rules not machine-checked: `privacy-regression`, `measurement-wrote`.

<details><summary>Missing or capped (30)</summary>

- both engines ran in one pass on the same queries, alternating which went first
- the producer also ran the evaluation: not independent
- not comparable with the 2026-11 records: exact copies now count as the sampled memory and the store grew
- class_recall_at_5_per_class: absent from baseline, so no base rules apply
- class_recall_margin_vs_bm25: absent from baseline, so no base rules apply
- class_mrr_margin_vs_bm25: absent from baseline, so no base rules apply
- class_recall_at_5.affect: absent from baseline, so no base rules apply
- class_recall_at_5.conflict: absent from baseline, so no base rules apply
- class_recall_at_5.entity: absent from baseline, so no base rules apply
- class_recall_at_5.lexical: absent from baseline, so no base rules apply
- class_recall_at_5.multihop: absent from baseline, so no base rules apply
- class_recall_at_5.privacy: absent from baseline, so no base rules apply
- class_recall_at_5.procedural: absent from baseline, so no base rules apply
- class_recall_at_5.semantic: absent from baseline, so no base rules apply
- class_recall_at_5.temporal: absent from baseline, so no base rules apply
- class_mrr.affect: absent from baseline, so no base rules apply
- class_mrr.conflict: absent from baseline, so no base rules apply
- class_mrr.entity: absent from baseline, so no base rules apply
- class_mrr.lexical: absent from baseline, so no base rules apply
- class_mrr.multihop: absent from baseline, so no base rules apply
- class_mrr.privacy: absent from baseline, so no base rules apply
- class_mrr.procedural: absent from baseline, so no base rules apply
- class_mrr.semantic: absent from baseline, so no base rules apply
- class_mrr.temporal: absent from baseline, so no base rules apply
- class_abstain_correct.absent: absent from baseline, so no base rules apply
- leak_count: absent from baseline, so no base rules apply
- invariant not asserted by the bench: leak_count stays 0 for a declared non-owner reader
- invariant not asserted by the bench: no gated class falls below its recorded floor in regression_gate
- invariant not asserted by the bench: a missing or dead arm is reported as missing, never as zero or success
- cap: instrument has no demonstrated sabotage failure

</details>

Advisory evidence only. It does not gate, approve or merge anything.
