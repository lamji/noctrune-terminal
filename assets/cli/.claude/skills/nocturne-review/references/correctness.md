# Correctness

Load when logic, conditions, error handling or API behavior changed.

## Look for

- **Conditions and boundaries**: inverted or widened conditions, `<` vs `<=`, `&&` vs `||`, missing `else`,
  early returns that skip cleanup or side effects, switch/match without the new case.
- **Null, empty and missing**: optional values dereferenced, empty collections, `0` / `""` / `false` treated as
  missing (JS truthiness, Python `or` defaults), missing keys, `NaN`.
- **Types and units**: integer division, float money, string vs number comparison, time zones (naive vs aware,
  UTC vs local), milliseconds vs seconds, encodings, locale-dependent parsing or formatting.
- **State**: mutation of shared or input objects, stale closures, caches not invalidated, React state set from
  stale values, effects with missing or wrong dependencies, global state across requests.
- **Async**: missing `await`, unhandled rejections, promises in `forEach`, fire-and-forget writes, ordering
  assumptions, cancellation and timeouts ignored.
- **Errors**: swallowed exceptions, catch-all that hides a bug, errors turned into success values, wrong status
  codes, retries of non-idempotent operations, partial failure leaving inconsistent state.
- **Business logic**: the change does what the PR and linked issues say, for every case they name (roles,
  plans, currencies, regions, feature flags). Don't invent rules beyond the stated ones.
- **Contracts**: a function's new return shape or exception vs what its callers handle (`regression.md`).

## Verify by

Walking one concrete input through the changed code at the head and at the merge base, naming the value at
each step. If you can't name a realistic input that breaks it, it isn't a finding.
