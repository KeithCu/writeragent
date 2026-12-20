> Part of the Collabora engine house rules. Read [collabora-engine-house-rules.md](collabora-engine-house-rules.md) first for the architecture and invariants.

# Commits and Gerrit

- Series shape: keep whole features in one commit or one intentional series; split shared-code helpers/refactors only if a Collabora reviewer asks (e.g. core, rendering, UI command, add-in; Kohei, 21132). Each commit in a stack builds and passes standalone.
- Commit message rules:
  - Prefix the subject with `WIP: ` while not ready for Collabora review or while `TODO:` lines remain, then an area prefix (`sc:`, `kit:`, `wsd:`, `CODA:`, `mocha:`). Record work owed on an unguarded change as `TODO:`.
  - Write plain body paragraphs: what the user saw or missed, cause/mechanism, then a `"Now ..."` paragraph. Aim for ~400–1,000 bytes of prose. After upload, keep edits terse and close to uploaded wording (small word changes, at most one added line per round; Keith, December 2026). Reviewers check truth and listed limitations, not length or shape.
  - State contracts (`"reading a number or text from it is #VALUE!"`, `"decoded to 16 Mpx"`, `"anything else is #VALUE!"`) with their exceptions, or weaken the sentence if exceptions don't fit.
  - Omit reviewer notes (rejected approaches, similar sites), guard bookkeeping, function-by-function narration, minor edge cases, test names, and mentions of earlier patch sets or review rounds.
  - Keep every real limitation and `TODO:` line in full under a short `Limitations:` or `TODO:` block after the prose; never trim them for size.
  - Cap subject plus body at 1690 bytes (under 1800 with trailers for Windows Jenkins). Trim prose, never limitations.
  - Trailers: `Change-Id` and exactly one `Signed-off-by: Keith Curtis` (no `Tests:`, `Co-Authored-By`, or AI attribution).
  - Pre-push check: `python3 /home/keithcu/Desktop/Python/writeragent/scripts/check_collabora_diff.py --commit-msg "$MSG_FILE" --for-push` (or `--check-head-commit` after committing).
- Re-check every sentence against the diff after trimming for the byte cap.
- One push approval covers one push. No Gerrit comments or reviewer adds without approval. Diff the patch-set file list against the previous patch set before pushing.
- Cover letter: issue #16010, experimental/default off, non-goals, residual risk.
- Put reviewer-flagged unrelated work (configure default, parser swap) in its own Gerrit change, not this patch set.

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
