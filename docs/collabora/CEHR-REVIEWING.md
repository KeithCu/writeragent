> Part of the Collabora engine house rules. Read [collabora-engine-house-rules.md](collabora-engine-house-rules.md) first for the architecture and invariants.

# Reviewing

## Reviewing

Severity, defined once so the verdict means something:

| Severity | Means | Needs |
|---|---|---|
| blocker | Data loss, crash/UAF, unbounded growth, silent deletion without undo, wrong-cell/sheet mutation, build/link failure in a supported config, test that cannot pass | `file:line` trace or test code |
| high | Unmet `handle` cell in matrix, or violated invariant in [collabora-engine-house-rules.md](collabora-engine-house-rules.md#2-invariants) | Trace |
| medium | Gap outside matrix, `handle` cell without test, or hot-path cost growing with document size | One sentence |
| nit | Style, naming, comments, duplication | Optional |

**Landing bar:** no blocker and no high. Mediums and nits go to the final batch or a follow-up; they do not block. End every review and council triage with `Blocking findings: N`—the only verdict (never "MERGE AFTER FIXES" or "APPROVE"). The human decides landing.

Rules:

- Check the coder's `STATUS.md` against the planner's compiled `file:line` rows: every `handled` row needs code and a test.
- Read [collabora-engine-house-rules.md](collabora-engine-house-rules.md), this card, `collabora-decided/<change>.md` (stop if missing), the matrix, and `RECONSIDER-collabora.md` (if attached/present) before the diff. Never reopen `accept`, `out of scope`, decided, or parked items without new evidence (`file:line`, trace, failing test); "not re-litigating, but" is reopening.
- **After rework, scrutinize the interdiff:** read `git diff <old> <new>` first as fresh code.
- **Hunt the class.** When finding one instance (missing switch case, unchecked chunk type), grep for siblings and report the whole class with its site list.
- **Do not raise:** `WIP:` in subject; commit splits or clang-format reflow of untouched lines ([CEHR-CODING.md](CEHR-CODING.md#house-style), [CEHR-COMMITS.md](CEHR-COMMITS.md)); "build and run locally"; message length or missing "what was missing / Now" shape ([CEHR-COMMITS.md](CEHR-COMMITS.md)); guard/control labels on tests; hunks listed untestable in the decided file.
- **Trace, don't skim.** Walk new paths across interpreter, AddIn, kit, wsd, and back with concrete values. Verify each new test's setup is accepted and its assertion can fail. Check every commit-message sentence against the diff.
- Verify claims at `file:line` before reporting; never claim "verified" or "would fail without the fix" untraced. Probe Calc behavior via headless stock system Calc with isolated `/tmp` profile (never build the repo or `pkill soffice`).
- Round 1 reviews the full diff against the matrix; later rounds review only the delta since last reviewed SHA plus prior-finding closure (no new nits on untouched squash code). Final round runs one full trace.
- Tag every finding (`**BLOCKER**`, `**HIGH**`, `**MEDIUM**`, or `**NIT**`). Keep a complete, uncapped nit inventory separate from DO / DO NOT / PARK triage; nits never block.
- Omit "INFO, no action", self-declared unreachable findings, and hardening for impossible states.
- Fix sketches name the smallest change and existing helper without breaking [invariants](collabora-engine-house-rules.md#2-invariants) (no new idle flush, setting, or protocol). Check neighboring precedent and the sketch's premise at `file:line`. Test proposals include code using existing helpers and name the binary ("add a test for X" without code is a nit).
- Label pre-existing bugs (including parent-change behavior) `pre-existing` as separate changes, not findings against this patch.
- In round 1, check new tests against [CEHR-TESTING.md](CEHR-TESTING.md#a-test-a-reviewer-can-follow) and new names against [CEHR-CODING.md](CEHR-CODING.md#house-style) (Collabora reviewers treat these as real findings).
- Never build in a checkout other reviewers read; hand test code to the fixer to run first ([CEHR-CODING.md](CEHR-CODING.md#fix-rounds)).
- Output order: severity-tagged findings with `file:line` (including nits); root causes marked `change` or `accept`; DO, DO NOT, PARK lists; separate complete nit inventory; end with `Blocking findings: N`.
