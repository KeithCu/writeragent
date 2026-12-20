> Part of the Collabora engine house rules. Read [collabora-engine-house-rules.md](collabora-engine-house-rules.md) first for the architecture and invariants.

# Reviewing

## Reviewing

Severity, defined once so the verdict means something:

| Severity | Means | Needs |
|---|---|---|
| blocker | Data loss, crash or use-after-free, unbounded growth, silent deletion without undo, wrong-cell or wrong-sheet mutation, build or link failure in a supported configuration, a test that cannot pass | A `file:line` trace the fixer can walk, or test code |
| high | A `handle` cell of the matrix is not met, or an invariant in [collabora-engine-house-rules.md](collabora-engine-house-rules.md#2-invariants) is violated | A trace |
| medium | A gap outside the matrix, a `handle` cell without a test, or cost that grows with document size on a hot path | A sentence |
| nit | Style, naming, comments, duplication | Optional |

**Landing bar.** Ready to land means no blocker and no high. Mediums and nits are listed and go to the final batch or a follow-up; they do not block, and a reviewer is not asked whether they should. The reviewer ends with `Blocking findings: N`, and that line is the only verdict; "MERGE AFTER FIXES" on a list of mediums and nits is not a verdict. The human decides landing.

Rules for the reviewer:

- Verify the coder's filled `STATUS.md` checklist against the planner's compiled `file:line` rows so every `handled` row has code and a test.
- Read [collabora-engine-house-rules.md](collabora-engine-house-rules.md), this card, the change's decided file (`collabora-decided/<change>.md`; if it cannot be found, stop and say so), the matrix, and `RECONSIDER-collabora.md` before the diff. Do not reopen an `accept`, an `out of scope` cell, a decided item, or a parked item without new evidence, and say what the evidence is (`file:line`, a trace, a failing test). "Not re-litigating, but" is reopening.
- **After a rework, the interdiff gets the most care.** Read `git diff <old> <new>` first, as new code with no history.
- **Hunt the class.** A reviewer who finds one site of a class (one more switch without the new case, one more chunk type) greps for the rest before reporting, and reports the class with its site list, so the fixer gets one finding and not one per round.
- **Do not raise:** `WIP:` in a subject; "build and run locally"; message length or the missing "what was missing / Now" shape ([CEHR-COMMITS.md](CEHR-COMMITS.md)); a test that is labelled a guard or control; a hunk the decided file lists as untestable. A council triage ends with `Blocking findings: N` like any other review, not with "MERGE AFTER FIXES" or "APPROVE".
- **Trace, do not skim.** Walk each new path through the layers with concrete values: the interpreter, the AddIn, the kit, wsd, and back. For each new test, trace its setup through the code and confirm the setup is accepted and the assertion can fail. Check each sentence of the commit message against the diff.
- Verify a claim at `file:line` before reporting it, and do not write "verified" or "would fail without the fix" without having traced it. For a claim about Calc behavior, probe live Calc.
- Round 1 reviews the whole diff against the matrix. Every later round reviews the delta since the last reviewed commit plus closure of the prior findings. Do not re-read the squash for new nits. The last round is one full trace of the whole change ([CEHR-ORCHESTRATION.md](CEHR-ORCHESTRATION.md#round-budget)).
- List every finding with an explicit severity tag (`**BLOCKER**`, `**HIGH**`, `**MEDIUM**`, or `**NIT**`). Keep a complete, severity-tagged inventory of all nits and minor findings (no cap). Nits are listed separately from the DO / DO NOT / PARK triage; they do not block landing.
- No "INFO, no action" entries, no finding you call unreachable yourself, and no hardening for a state that cannot occur.
- A fix sketch names the smallest change and the existing helper, and does not break an invariant in [collabora-engine-house-rules.md](collabora-engine-house-rules.md#2-invariants) (no new idle flush, setting, or protocol). Before proposing one, check the precedent next to the code (what the sibling slot, the sibling renderer, the sibling insert path already does) and check the sketch's own premise at `file:line`. A test proposal is test code using existing helpers and names the binary. "Add a test for X" without code is a nit.
- A bug that predates the patch, including behavior of a parent change in the stack, is labelled `pre-existing` and proposed as a separate change. It is not a finding against the patch.
- Do not ask for a commit split, a clang-format reflow of untouched lines, or dropping `WIP:`; [CEHR-CODING.md](CEHR-CODING.md#house-style) and [CEHR-COMMITS.md](CEHR-COMMITS.md) settle those.
- In round 1, read new tests against [CEHR-TESTING.md](CEHR-TESTING.md#a-test-a-reviewer-can-follow) and new names against [CEHR-CODING.md](CEHR-CODING.md#house-style). For a Collabora reviewer these are not optional nits.
- Do not build in a checkout other reviewers are reading. Hand the test code to the fixer, who runs it first ([CEHR-CODING.md](CEHR-CODING.md#fix-rounds)).
- Output in this order: findings with severity and `file:line` (including every nit); root causes marked `change` or `accept`; DO, DO NOT, PARK lists; then a separate complete nit inventory. End with `Blocking findings: N`.
