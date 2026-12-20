> Part of the Collabora engine house rules. Read [collabora-engine-house-rules.md](collabora-engine-house-rules.md) first for the architecture and invariants.

# Orchestration, briefs, and round budget

## Prompt and card routing

- Include [collabora-engine-house-rules.md](collabora-engine-house-rules.md) plus only the cards for that job (domain cards are compiled into the plan in Round 0). Attach [CEHR-TESTING.md](CEHR-TESTING.md) alongside [CEHR-CODING.md](CEHR-CODING.md) whenever adding or editing tests.
- Include `collabora-decided/<change>.md` in every review brief, including "fresh" ones (quote settled/dropped items with one-line reasons). Fresh means unseen prior findings, not ignorant of decisions.
- Name the review angles for the change kind ([CEHR-RESULT-TYPES.md](CEHR-RESULT-TYPES.md), [CEHR-DECODERS-AND-IMPORTERS.md](CEHR-DECODERS-AND-IMPORTERS.md), [CEHR-RENDERERS.md](CEHR-RENDERERS.md), [CEHR-STATE-AND-CACHES.md](CEHR-STATE-AND-CACHES.md)) and permit outside-repo probes when needed.
- After rework, pass the previously reviewed SHA.
- Omit message/doc nits from fix prompts unless a sentence became false; batch them into the final amend ([Round budget](#round-budget)).
- Never forbid a test in a fix prompt; note expensive tests with reasons in the plan.
- Experimental features are opt-in in `configure.ac` on both engine and Online (`--enable-x`, default off). Before changing the default, verify a Jenkins job or distro config passes the flag so tests keep running.

## Reviewer staffing and triage

- **Run the strongest reviewer first, not last.** A cheaper reviewer converging only means it ran out of things it can see.
- Boundary changes (bytes to decoder, markup to importer, message to browser) get one Round-1 reviewer reading and probing the consumer side, not the patch.
- Security-sensitive changes get one attacker-style Round-1 review by the strongest reviewer with the decoder inventory ([CEHR-DECODERS-AND-IMPORTERS.md](CEHR-DECODERS-AND-IMPORTERS.md#bytes-handed-to-a-decoder)) and permission to probe external libraries.
- A cheaper reviewer's `APPROVE` is not evidence on a mechanism; use cheaper reviewers to widen search and count paths checked only when triage names the `file:line` trace.
- Discard reviews of superseded SHAs without triaging.

## Decided-file maintenance

- Supervisor and Keith create and maintain `collabora-decided/<change>.md` (never planner, coder, or reviewer), initializing it after Round 0 from `PLAN.md` and Keith's answers. Attach `RECONSIDER-collabora.md` (optional cross-change parked/reconsider log) only when relevant.
- Record triage decisions the same day—decisions left only in triage reports don't exist for the next reviewer.
- Write each entry as a verifiable full sentence (no bare IDs). On divergence, mark `superseded by <sha>: <new rule>`. Mark unfixed, unrefused findings as parked with reason on triage day.
- Add one rule row with a one-line why; never append reviewer prose.

## Round budget

| Round | Work | Exit |
|---|---|---|
| 0 | Plan per [CEHR-PLANNING.md](CEHR-PLANNING.md), including triggered domain tables ([CEHR-RESULT-TYPES.md](CEHR-RESULT-TYPES.md), [CEHR-DECODERS-AND-IMPORTERS.md](CEHR-DECODERS-AND-IMPORTERS.md), [CEHR-RENDERERS.md](CEHR-RENDERERS.md), [CEHR-STATE-AND-CACHES.md](CEHR-STATE-AND-CACHES.md)) and probes (library, stock importer, producer output); Keith answers questions | No open mechanism questions; every row `handled`, `deliberate`, or `parked` |
| 1 | Implement hard tests and every `handled` row; [author's pre-review pass](CEHR-CODING.md#authors-pre-review-pass); full-diff review by strongest reviewer; test-first fixes | Every `handle` cell and `handled` row has code and a test |
| 2 | Delta review on landing bar; test-first fixes | No blocker, no high |
| 3 | One full trace by strongest reviewer; final amend with batched message, README, and nit items | `Blocking findings: 0`; land |

- **`Blocking findings: 0` ends the loop.** Approvals don't queue another job, and nits never trigger another round.
- **Work bottom-up** where possible; amending a lower change forces restack and re-review above. Jump higher when unblocked.
- At round limit, land as experimental with accepted limitations in the commit message, or split the commit. "Not ready" with no finish line is not an outcome.
