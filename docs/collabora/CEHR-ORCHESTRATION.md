> Part of the Collabora engine house rules. Read [collabora-engine-house-rules.md](collabora-engine-house-rules.md) first for the architecture and invariants.

# Orchestration, briefs, and round budget

## Prompt and card routing

- Every coding and review brief includes [collabora-engine-house-rules.md](collabora-engine-house-rules.md) plus only the cards chosen for that job; domain cards are compiled by the planner in Round 0. A prompt that asks for "a thorough code review" without them gets findings these rules already settle.
- Every review brief carries the decided list (`collabora-decided/<change>.md`), including a "fresh" review brief (quote settled and dropped items with one-line reasons). Fresh means the reviewer has not seen earlier findings, not that it is ignorant of decisions.
- Review briefs name the angles for the kind of change ([CEHR-RESULT-TYPES.md](CEHR-RESULT-TYPES.md), [CEHR-DECODERS-AND-IMPORTERS.md](CEHR-DECODERS-AND-IMPORTERS.md), [CEHR-RENDERERS.md](CEHR-RENDERERS.md), [CEHR-STATE-AND-CACHES.md](CEHR-STATE-AND-CACHES.md)) and grant permission for probes outside the repo when needed, rather than only saying "review this commit".
- After a rework, pass the previous reviewed SHA so the reviewer reads `git diff <old> <new>` first, as new code with no history.
- A fix prompt for one change does not include message or documentation nits; those are batched into the last amend ([Round budget](#round-budget)).
- Do not forbid a test in a fix prompt. If a test is expensive, the plan says so with a reason.
- An experimental feature is opt-in in `configure.ac` on both the engine and Online side (`--enable-x`, default off). Before the default changes, ensure a Jenkins job or distro config passes the flag, or the feature's tests stop running without anyone noticing.

## Reviewer staffing and triage

- **The strongest reviewer goes first, not last.** A cheaper reviewer converging means only that it has run out of things it can see.
- A boundary change (bytes handed to a decoder, markup handed to an importer, or a message handed to the browser) gets one Round-1 reviewer tasked to read and probe the consumer side, not the patch.
- A security-sensitive change gets one attacker-style review in Round 1 by the strongest reviewer, with the decoder inventory ([CEHR-DECODERS-AND-IMPORTERS.md](CEHR-DECODERS-AND-IMPORTERS.md#bytes-handed-to-a-decoder)) in hand and permission to probe libraries outside the repo.
- A cheap reviewer's `APPROVE` on a mechanism is not evidence. Use cheaper reviewers to widen the search, and count a path as checked only when triage names the `file:line` trace.
- Discard reviews of superseded SHAs rather than triaging them.

## Decided-file maintenance

- `collabora-decided/<change>.md` exists from Round 0, even when it holds only the plan's answers. A review job that cannot find it stops and says so.
- Copy triage decisions into the change's decided file the same day; a decision that lives only in a triage report does not exist for the next reviewer.
- A decided entry is a full sentence and is kept true (an entry that is only an identifier from another report cannot be checked). When code moves away from a decision, the same change marks the entry `superseded by <sha>: <new rule>`. Record a finding that is neither fixed nor refused as parked with its reason on triage day.
- Do not grow the decided file by appending reviewer prose; add one rule row with a one-line why.

## Round budget

| Round | Work | Exit |
|---|---|---|
| 0 | Plan with every item in [CEHR-PLANNING.md](CEHR-PLANNING.md), including the tables of [CEHR-RESULT-TYPES.md](CEHR-RESULT-TYPES.md), [CEHR-DECODERS-AND-IMPORTERS.md](CEHR-DECODERS-AND-IMPORTERS.md), [CEHR-RENDERERS.md](CEHR-RENDERERS.md), and [CEHR-STATE-AND-CACHES.md](CEHR-STATE-AND-CACHES.md) that apply and the probes they call for (library, stock importer, producer output); Keith answers the questions | No open question on any mechanism; every table row is `handled`, `deliberate` or `parked` |
| 1 | Implement with the hard tests and every `handled` row; the [author's pre-review pass](CEHR-CODING.md#authors-pre-review-pass); one full-diff review against the matrix and the tables by the strongest reviewer available; test-first fixes | Every `handle` cell and `handled` row has code and a test |
| 2 | Delta review on the landing bar; test-first fixes | No blocker, no high |
| 3 | One full trace of the whole change by the strongest reviewer; then one final amend with every batched message, README, and nit item | `Blocking findings: 0`; land |

- **The author's pre-review pass.** Before the first review, the coder completes the 8-item checklist in [CEHR-CODING.md](CEHR-CODING.md#authors-pre-review-pass).
- **`Blocking findings: 0` ends the loop.** An approval does not queue another job. Nits never count as real bugs for the purpose of another round.
- **Prefer bottom-up.** Work on the lowest moving change first where you can; every amend below forces a restack and a re-review above. Jumping to a higher change is allowed when it is not blocked by the one below. A review of a SHA that has been superseded is discarded, not triaged.
- **Message and documentation edits happen once**, in the final amend after the code has converged, unless a sentence has become false.
- At the limit, land as experimental with the accepted limitations in the commit message, or split the commit. "Not ready" with no finish line is not an outcome.
