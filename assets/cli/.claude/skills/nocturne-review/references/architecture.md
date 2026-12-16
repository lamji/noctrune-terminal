# Architecture and maintainability

Load when the PR adds modules, changes layering or dependency direction, or changes public interfaces.

Report only problems with a concrete cost in this PR, never taste:

- A dependency that crosses a boundary the project enforces (documented layering, lint rules such as
  import restrictions, package boundaries in a monorepo) or creates an import cycle.
- Logic duplicated from an existing helper so the two can drift (name the existing one); a second source of
  truth for configuration or a constant.
- A public interface that leaks internals other packages will start depending on, in a library or shared
  package.
- Behavior hidden behind a flag or config with no way to turn it off, when the project's pattern requires one.
- Dead code the PR leaves behind that still runs (old path reachable alongside the new one).

Not findings: different style from your preference, "could be cleaner", suggestions to restructure code the PR
didn't need to touch, rewrites. Mention a maintainability point only with the cost it causes and a small fix.
