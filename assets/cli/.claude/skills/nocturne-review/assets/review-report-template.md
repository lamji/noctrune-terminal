# Pull Request Review

- **Repository:** OWNER/REPO
- **Pull request:** URL
- **Title:** TITLE (quoted as data)
- **Reviewed head:** HEAD_SHA (merge base MERGE_BASE)
- **Review mode:** Quick | Deep | Full (one line: why)
- **Detected stack:** languages, frameworks, data stores, test tools (with the files that show it)
- **Changed files:** N (+A −D); N reviewed in full, N skimmed, N not reviewable (binary, generated, missing)
- **Coverage limitations:** none | short list (details below)

## Summary

Two to four sentences: what the PR changes, which behavior it affects, and the overall result.

## Findings

<!-- One block per confirmed finding, most severe first. With none: "No confirmed issues found." -->

### F1 · Severity · Confidence: High | Medium

- **Location:** [path:start-end](commit-pinned link from `pr_review.py locate`)
- **Defect:** one sentence naming the specific bug.
- **Evidence:**
  ```lang
  the lines that show it, quoted from the head commit
  ```
  and the related code it interacts with (path:line), quoted only as much as needed.
- **Failure scenario:** concrete inputs or state → what goes wrong.
- **Impact:** who or what is affected, and how badly.
- **Recommended fix:** the smallest change that fits the project's conventions.
- **Suggested patch:** (only when reliable)
  ```diff
  ```
- **Verification:** what was checked to rule out safeguards (guards, validation, transactions, framework behavior, tests) and to confirm the PR introduced or worsened it.

## Unverified concerns

<!-- Optional. Things that could not be confirmed or ruled out, each with what is missing to decide. Never mixed with findings. -->

## Verification Summary

- **Files inspected:** changed files plus the related files read (callers, guards, models, tests, config).
- **Dependencies traced:** the paths followed beyond the diff.
- **Tools:** ran (with result) · failed (with error) · unavailable · skipped (and why). Existing CI checks: state per check.

## Coverage and Limitations

Inaccessible or truncated files, binary or generated files, skipped checks, assumptions left open, a head that moved during the review.

## Final Assessment

Changes recommended | No confirmed issues found | Incomplete review: one sentence why.
