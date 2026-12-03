# Post-1.0 follow-on list

Deferred follow-up and audit items kept here so they are not lost while 1.0 work continues. This is a pointer, not a queue: queue an item only when a user, an eval, or a headed run reproduces it.

- **Row numbers** in `[...]` or `row N` are `followups.tsv` IDs from the Nov 24 (`1124f`) and Nov 28–30 triage rounds (2323–3350).
- **Sources:** Consolidated from the Nov 24 audits (`~/Desktop/Python/wa-reviews/followup-loop-audit-2026-11-24.md`, `followup-loop-audit-nonwriter-2026-11-24.md`) and the Nov 28–30 triage rounds (`DO-NOW` rounds 1–5 were worked through and removed).

## Topic files

| Topic | File |
|---|---|
| Writer (Track Changes, reads, writes, specialized tools, probes, corpus) | [writer.md](writer.md) |
| Calc, `=PY`, spills, and scripting | [calc-and-scripting.md](calc-and-scripting.md) |
| Draw, Impress, and shapes | [draw-and-shapes.md](draw-and-shapes.md) |
| Framework, chat, MCP, OCR, vision, and logs | [framework-chat-mcp.md](framework-chat-mcp.md) |
| Tests, CI, eval, and docs | [tests-ci-eval.md](tests-ci-eval.md) |
| Upstream LibreOffice reports & Collabora engine rows | [upstream-and-collabora.md](upstream-and-collabora.md) |

## Reports and briefs

- [TRACK-CHANGES-CORRECTNESS.md](TRACK-CHANGES-CORRECTNESS.md) — Nov 27 Track Changes probe run and remaining open items after #4109–#4124.
- [AUDIT-HEADED-PASS.md](AUDIT-HEADED-PASS.md) — Headed LibreOffice contract pass brief (not yet run; write results to `chain-work/AUDIT-HEADED-PASS.results.md`).
- [FOLLOWUPS-PROPOSAL-1124f.md](FOLLOWUPS-PROPOSAL-1124f.md) — Nov 24 follow-ups proposal (historical source of the 1124f row numbers).

## Parked from earlier rounds

- Row 1409: `FU-HTTP-STOP` stays parked (`DISCUSS`).
- Row 1439: web-research eval suite, still deferred.
- Row 1449: manual `USER.md` cleanup.
- Row 2494: not a repo PR; the local `docs/calc/future-research-questions.md` 1.2 row can be closed locally if Gerrit 21281 has merged.

## Already decided

Do not reopen these unless a new report comes in.

- Row 2352: documented limitation; plot-drag onto another `=PY()` stays unchanged (`FU-CALC-PY-FIXES-5`).
- Row 2356: stacked deletes on another author's insertion stay untagged by design (2170); do not add a new review category.
- Row 2359: recorded Undo with a character style at the paragraph start (row 2150) stays a documented limitation (`FU-REPLACE-PARA-INHERIT-2`).
- Row 2380: expected result of the planned RTL rule; earlier rounds also dropped RTL XLSX edges (1752, 1753); nothing is deleted.
- Row 2434: the math dialog is a user insert, not an agent edit, so skipping the review wrapper is correct.
- Row 2481: header/footer `\n` inside `$...$` staying literal matches the body path and the documented rule.
- Row 2500: slow blocked-check on a 100k-cell checkerboard was accepted in the spill-remap plan.
- Row 2420: `LinguServiceManager.setConfiguredServices` hang is undiagnosed, product code does not call it, and it may be upstream LibreOffice; not a WriterAgent patch we can specify.
- Leave `web_research` hidden from MCP (non-Writer audit item 19).
- A blank field in Settings may delete the stored key (item 24); that behaviour is accepted.
- Keep the Firefox BiDi client (item 27).
- Keep the blocked-spill erase of previous output (#3966) and the plot position / cell-text change (#3863) (item 22).

## Nits phase 2 leftovers

The 162 nits gathered after 0.9.6 were rechecked on Nov 25 and replaced by `docs/archive/NITS-PLAN.md` and `docs/archive/NITS-PHASE-2.md` (original list: `docs/archive/OLD-NITS-0.9.6.md`). Entry IDs below are from `docs/archive/NITS-PHASE-2.md`:

- **Waiting on Keith (`DECIDE`):** 2813, 2822, 2823, 2826, 2829, 2837, 2838, 2839, 2840, 2841, 2842, 2843, 2847, 2849, 2850, 2862, 2865, 2866, 2871, 2876, 2878, 2879.
- **Touch test doubles or a model-visible result:** 2803, 2806, 2814, 2844, 2855, 2864, 2860.
- **Test helper that applies schema defaults before `execute()`:** 2828.
- **Parked with their areas** (disposal rule, transform, auto-plot, contrib re-sync, embeddings): 2801, 2802, 2811, 2817, 2831, 2853, 2861, 2867, 2868, 2874.
