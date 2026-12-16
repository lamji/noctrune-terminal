# Performance and resources

Load when the PR adds loops over data, queries, network or file I/O, caching, hot paths, or long-lived
resources.

## Look for

- **N+1**: queries or HTTP calls inside loops or per-item resolvers; ORM lazy loading in a loop (missing
  `select_related` / `prefetch_related` / `include` / `joinedload`).
- **Unbounded work**: loading whole tables or files into memory, missing pagination or limits on user-controlled
  sizes, regexes open to catastrophic backtracking on user input, recursion on user data.
- **Indexes**: new query filters or sorts on columns without an index, in a table that is large (evidence:
  migrations, comments, domain); new uniqueness checks done in code instead of a constraint.
- **Blocking**: synchronous I/O or CPU-heavy work in an async event loop or request thread; sleeps; locks held
  across I/O.
- **Resources**: files, sockets, DB connections, cursors, transactions, subscriptions, timers or listeners not
  closed on every path (including errors); goroutines or tasks without cancellation; growing caches without
  eviction.
- **Front end**: re-render loops, effects that refetch on every render, large bundles imported eagerly on hot
  routes, missing memoization only where it causes measured or obvious cost.

## Severity

Performance findings need a realistic data size or traffic from the code or domain. "Could be slow" without a
scale is not a finding. A per-request N+1 on a list endpoint is usually Medium; a full-table load on a hot path
can be High.
