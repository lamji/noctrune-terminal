# Verification (Stage E)

A candidate becomes a finding only when every answer is yes. Write the evidence for each answer as you go; it is
the finding's *Verification* line.

1. **The code exists**: `pr_review.py locate <work> <path> <start> [end]` shows the claimed lines at the head
   commit. Quote them from that output, not from memory or the diff alone.
2. **Reachable**: a plausible caller or input reaches it in a supported configuration. Name the entry point.
3. **The failure is real**: the semantics of the language, library and version make the claimed failure happen.
   No invented APIs or behavior.
4. **Not prevented**: you searched for guards, validation, types, transactions, constraints, framework
   guarantees and tests, and named what you checked.
5. **Introduced or worsened by this PR**: the base version didn't have it, or the PR makes it reachable or worse.
   Check `git -C <work>/src show <merge-base>:<path>`.
6. **Meaningful impact**: a user, data, security, money, availability or developer cost you can state concretely.
7. **The fix fits**: the recommendation uses the project's own patterns and APIs, and doesn't break other callers.

## Confidence (independent of severity)

- **High**: every item verified by reading the code; the scenario is concrete.
- **Medium**: verified except one item that depends on runtime configuration or code outside the repository,
  which is stated.
- Anything lower is an *Unverified concern*, not a finding.

## Severity (impact and likelihood, not the category)

- **Critical**: credible security compromise, destructive data loss, or catastrophic outage, reachable without
  unusual conditions.
- **High**: material security exposure, significant functional regression, or serious data-integrity failure.
- **Medium**: real correctness, reliability or performance defect with realistic impact.
- **Low**: minor but actionable defect with limited impact.

A severe-sounding category (SQL, auth) with a guarded or unreachable path is not a finding at all.

## Things that are not findings

Personal preference, naming, formatting the linters accept, "consider adding tests" without a specific untested
risk, speculative future requirements, architecture rewrites the PR doesn't motivate, issues in untouched code,
duplicates of a point an existing review already raised and the head already fixed.

## Duplicate check

Before reporting, compare each finding with the others (same root cause → merge) and with existing review
comments in `pr.json` (same point still present → mention it was raised before; already fixed → drop).
