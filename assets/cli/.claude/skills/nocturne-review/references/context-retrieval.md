# Context retrieval

The diff shows what changed; the defect is often where the changed code meets unchanged code. Retrieve context
progressively: start at the change, widen only while a question about behavior is still open.

## For each meaningful change, ask and answer

- **Definition**: what does the changed function, class, type or config key do in full, not just in the hunk?
  Read the whole function at the head, and at the merge base when behavior changed.
- **Callers and consumers**: who calls it, with what arguments, and what do they do with the result or error?
  `git -C <work>/src grep -n -w <name>`; for exports, also search re-exports, string-based lookups (routes,
  DI tokens, event names, reflection) and other packages of a monorepo.
- **Callees**: what it relies on; did a contract of a callee change in this PR?
- **Types and interfaces**: changed fields, optionality, enums, schemas (OpenAPI, GraphQL, protobuf, JSON
  Schema, Zod, Pydantic) and every place that builds or parses them.
- **Guards**: middleware, decorators, route-level auth, policies, validators, feature flags that run before the
  changed code. Find them by following the route or entry point, not by assuming.
- **Data**: models, migrations, constraints, indexes, transactions and isolation, triggers, background jobs that
  touch the same rows.
- **Error paths**: what happens on exception, timeout, null, empty, partial failure, retry.
- **Configuration**: defaults, env variables, per-environment overrides, flags.
- **Tests**: tests for the changed behavior (added, changed or missing), and what they actually assert.

## Tools

- Prefer language-aware navigation when the session has it (LSP, go-to-definition, a type checker's output).
- Otherwise deterministic search in the clone: `git grep -n -w`, `git grep -n -E`, `git log -L` for history of
  a function, `git log --follow` for renames, `git show <merge-base>:<path>` for the old version.
- Read only the needed range of large files.

## Limits

- Stop widening when the behavior is understood, a finding is verified or refuted, or about three hops from the
  change without new information. Quick mode: one hop.
- Never load the whole repository. No indexing service, no vector store.
- Record what could not be obtained (generated code not in the repo, private packages, services outside the
  repository, runtime config) in *Coverage and Limitations*.
