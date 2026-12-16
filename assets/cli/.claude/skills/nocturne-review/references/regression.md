# Regression risk

Load when the PR changes signatures, removes or renames exports, routes, config keys, events, CLI flags, schema
fields, or default values.

## Check

- **Every consumer** of a changed symbol: `git -C <work>/src grep -n -w <name>` across the whole repository and
  all packages, plus dynamic uses (string keys, routes, DI tokens, serializers, templates, SQL, docs examples).
  The diff only shows the consumers the author updated.
- **Removed or renamed files**: imports, routes, build or CI config, Docker `COPY`, package `exports`/`files`,
  test paths that still reference the old path.
- **Changed return values or exceptions**: callers that destructure, compare, or catch the old shape.
- **Defaults**: a changed default silently changes behavior for every caller that relied on it.
- **External contracts**: API responses, webhooks, events, public package APIs, database columns read by other
  services. Without evidence of who consumes them, report as an *Unverified concern* naming the contract.
- **Feature flags**: the old path still has to work while the flag is off.
- **Tests**: changed tests that were weakened to pass (assertion removed, expectation updated to the new wrong
  value) are a signal to look harder at the code they cover.

## Verify by

Naming one consumer at file:line that breaks, with the call and the reason, at the head commit.
