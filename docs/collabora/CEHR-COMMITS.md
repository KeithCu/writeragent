> Part of the Collabora engine house rules. Read [collabora-engine-house-rules.md](collabora-engine-house-rules.md) first for the architecture and invariants.

# Commits and Gerrit

- Series shape: keep whole features together in one commit or one intentional feature series; do not split out small shared-code helpers or refactors unless a Collabora reviewer asks (e.g. core, rendering, UI command, add-in; Kohei, 21132). Stack dependent features cleanly so each commit builds and passes on its own.
- Commit message rules:
  - The subject starts with `WIP: ` on every change not yet ready for Collabora's review (and while open `TODO:` lines remain), followed by an area prefix (`sc:`, `kit:`, `wsd:`, `CODA:`, `mocha:`). Work still owed on an unguarded change is a `TODO:` line.
  - The body is plain paragraphs: what the user saw or what was missing, then the cause or mechanism, then a "Now ..." paragraph with what the patch does. Aim for about 400 to 1,000 bytes of prose. Once a message has been uploaded, it stays terse and close to its uploaded wording: small word changes and at most one added line per round (Keith, December 2026). A reviewer checks that each sentence is true and that real limitations are listed; length and shape are not findings.
  - A sentence that states the feature's contract ("reading a number or text from it is #VALUE!", "decoded to 16 Mpx", "anything else is #VALUE!") is written with its exceptions, because reviewers test every site against it. If the exceptions do not fit, weaken the sentence.
  - Leave out reviewer notes (why another approach would not help, lists of other places that look similar), guard bookkeeping, function-by-function narration, minor edge cases, test names, and any mention of earlier patch sets or review rounds.
  - Real limitations and `TODO:` lines are always kept in full, in a short `Limitations:` or `TODO:` block after the prose. They are how future work items are tracked, so never cut them to make the size target.
  - Subject plus body is at most 1690 bytes (stays under 1800 with trailers for Windows Jenkins). If limitations push it over, shorten the prose, not the limitations.
  - Trailers are `Change-Id` and exactly one `Signed-off-by: Keith Curtis` (no `Tests:`, `Co-Authored-By`, or AI attribution).
  - Pre-push check: `python3 /home/keithcu/Desktop/Python/writeragent/scripts/check_collabora_diff.py --commit-msg "$MSG_FILE" --for-push` (or `--check-head-commit` after committing).
- Every sentence in the message is true of the diff. After trimming for the byte cap, read each remaining sentence against the diff again.
- One push approval covers one push. No Gerrit comments or reviewer adds without approval. Diff the patch-set file list against the previous one before pushing.
- Cover letter: issue #16010, experimental and default off, non-goals, residual risk.
- Work a Collabora reviewer calls unrelated to the patch (a configure default, a parser swap) goes up as its own Gerrit change; it is not added to the patch set under review.

Commit without Cursor's trailer:

```bash
# index already has what you want (git add / git add -u)
MSG_FILE=$(mktemp)
# write the intended message into $MSG_FILE: body, Change-Id, Signed-off-by; nothing else
export GIT_AUTHOR_NAME='Keith Curtis' GIT_AUTHOR_EMAIL='keithcu@gmail.com'
export GIT_AUTHOR_DATE="$(date -R)"          # or: git log -1 --format=%aD  when replacing HEAD
export GIT_COMMITTER_NAME='Keith Curtis' GIT_COMMITTER_EMAIL='keithcu@gmail.com'
TREE=$(git write-tree)
PARENT=$(git rev-parse HEAD)                 # new commit on top of HEAD
# PARENT=$(git rev-parse HEAD^)              # instead: replace HEAD (new Gerrit patch set)
NEW=$(git commit-tree "$TREE" -p "$PARENT" -F "$MSG_FILE")
git reset --soft "$NEW"
rm -f "$MSG_FILE"
python3 /home/keithcu/Desktop/Python/writeragent/scripts/check_collabora_diff.py --check-head-commit --for-push
git push cogerrit HEAD:refs/for/main
```
