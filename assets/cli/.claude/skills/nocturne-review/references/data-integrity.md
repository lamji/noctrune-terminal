# Data integrity

Load when the PR writes data, changes transactions, migrations or schemas, handles money, or adds concurrency or
queues.

## Transactions

- Several writes that must succeed together, outside a transaction or across services without compensation.
- Read-then-write (check-then-act) without a lock, a conditional update, or a unique constraint: double spend,
  overselling, duplicate records.
- Side effects (emails, payments, events, cache writes) issued inside a transaction that can still roll back,
  or before commit.
- Verify the framework's default first: some wrap every request in a transaction (Django `ATOMIC_REQUESTS`,
  Rails controller actions are **not** wrapped, Spring `@Transactional` only on proxied public calls).

## Concurrency

- Shared mutable state across requests, threads or workers; non-atomic increments; lost updates.
- Idempotency: retried jobs, webhooks delivered twice, at-least-once queues processing a message again.
- Ordering assumptions on events or async callbacks.

## Migrations and schema

- Destructive changes (drop, rename, type narrowing) while running code still reads the old shape; no
  expand/contract.
- Locks on large tables (adding a non-null column with default on old engines, index without `CONCURRENTLY`).
- Backfills that miss rows, run unbounded, or aren't re-runnable; down migrations that lose data.
- New constraints that existing rows violate.

## Money and quantities

Floats for currency, rounding at the wrong step, currency mixing, negative quantities, overflow, missing
validation of amounts from the client.

## Verify by

Writing the interleaving or failure step by step (request A reads, request B reads, A writes, B writes …) and
pointing to the missing control. Check for a database constraint or lock before reporting.
