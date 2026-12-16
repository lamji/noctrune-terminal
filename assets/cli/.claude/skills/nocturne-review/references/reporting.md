# Reporting

Use `assets/review-report-template.md`. Write it in the conversation; no file unless the user asks for one.

## Rules

- Every location comes from `pr_review.py locate`: path at the head commit, line range, and its commit-pinned
  `link:`. Never a line number guessed from the diff.
- Evidence is quoted code, as short as proves the point.
- IDs `F1`, `F2` … in severity order. Severity and confidence are separate fields.
- Suggested patches only when you're sure they compile and fit the project; otherwise describe the fix.
- Unverified concerns stay out of *Findings*.
- Coverage: list every `gap:` from intake, checkout notes, files skimmed or not reviewed, tools not run.
- Final assessment is exactly one of *Changes recommended* (at least one finding), *No confirmed issues found*,
  *Incomplete review* (access, missing diff or context made the review unreliable). Never "safe", "bug-free" or
  "ready for production".
- Don't paste secrets or large blocks of private code; quote only what's needed.

## Publishing (only when the user asked)

1. Write `<work>/review.json`:
   ```json
   {"body": "summary, final assessment, findings without an inline home",
    "comments": [{"path": "src/a.ts", "start_line": 10, "line": 14, "body": "**F1 · High** … fix …"}]}
   ```
   One comment per finding at its primary location; `start_line` only for ranges.
2. `pr_review.py publish <work> <work>/review.json`: it rechecks the head, moves comments outside the diff into
   the body, drops ones already posted (hidden marker), saves `<work>/publish-preview.json` and prints a
   confirmation code. Show the user what will be posted.
3. After the user confirms, run it again with `--yes <code>`. It posts that exact preview as one review with event
   `COMMENT`; a changed review needs a new preview and a new confirmation. Never approve or request changes; tell
   the user they can do that themselves.
4. Exit code 3: the head moved. Run intake and checkout again, re-verify findings on the changed files, then
   repeat from 1.
