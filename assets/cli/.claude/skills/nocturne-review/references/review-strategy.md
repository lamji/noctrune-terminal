# Review strategy (Stages A–F)

## A · Understand

From the title, description, linked issues, commits and the diff: what is this PR meant to do, which behavior
changes, and which components are touched? Write it down in two sentences; the summary reuses them. If the stated
intent and the code disagree, that may be a finding (the code doesn't do what the PR says).

## Order of work

Review by risk, not by file order:

1. Security boundaries: auth, permissions, input entry points, secrets, crypto.
2. Data writes: migrations, schema, transactions, money, deletion, queues.
3. Public contracts: APIs, events, CLI flags, config keys, exported functions.
4. Core logic changes, concurrency, error handling.
5. Everything else; tests; docs and formatting last (skim).

Pick categories from the reference routing table. A category without a relevant change gets no attention and no
findings.

## B · Investigate

Read each changed hunk with its whole function. Retrieve context (`context-retrieval.md`). Compare with the
merge base when behavior changed. Note what tests cover the change.

## C · Discover

Write candidate issues privately, each as: location · claimed defect · trigger · consequence. Candidates must come
from code you read. Never show candidates to the user.

Typical sources of real defects: changed conditions and boundaries, new inputs reaching sinks, removed checks,
changed defaults, partial updates without transactions, ignored errors, new async paths, changed return shapes,
renamed fields with old readers, migrations that lock or lose data, off-by-one and null handling, cache keys,
time zones and units.

## D · Challenge

For each candidate, try to prove it wrong. Look for: an earlier guard, validation in a schema or middleware, a
type that excludes the bad value, a transaction or lock higher up, a unique constraint, framework escaping or
parameterization, a retry or idempotency key, a feature flag that disables the path, a test that exercises the
exact scenario and passes, a caller that never passes the bad input. Read them; don't assume they exist or don't.

## E · Verify

Apply the checklist in `verification.md`. Keep only candidates that pass every item. Downgrade to *Unverified
concerns* what you couldn't decide with the available code, and say what's missing.

## F · Consolidate

- Merge findings with the same root cause into one, listing every location.
- Drop pre-existing defects the PR didn't touch or worsen. A pre-existing defect the PR makes reachable or
  worse is in scope; say what changed.
- Drop style and preference unless the project's own linters or written conventions require it and the issue has
  a real consequence.
- Order by severity, then confidence.

## Static analysis and tests

Look for the project's own tools (`project-detection.md`). Run only what doesn't execute repository code and
needs nothing installed: e.g. `git diff --check`, `python3 -m py_compile`, `node --check`, `gofmt -l`, a JSON or
YAML parse. Tools whose configuration is code (ESLint flat configs, Babel, Jest, pytest plugins, Gradle, Make,
npm scripts) execute repository code: only with `run tests`, only inside `<work>/src`, never with production
credentials, and with a scrubbed environment so the code can't read the user's tokens from it:
`env -i HOME="<work>/home" PATH="$PATH" LANG=C.UTF-8 <command>` (create `<work>/home` first). That doesn't stop code
from reading files by absolute path; say so in the report. Record every tool as ran / failed / unavailable / skipped, with the reason. A tool's warning is a
candidate, not a finding: it goes through D and E too.
