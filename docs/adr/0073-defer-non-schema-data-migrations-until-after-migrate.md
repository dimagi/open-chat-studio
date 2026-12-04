# ADR-0073: Defer non-schema data migrations until after migrate

<span class="adr-status adr-status-proposed">PROPOSED</span>

<p class="adr-meta">Author: Open Chat Studio · Created: 2026-12-04</p>

## Context

Some Django migrations exist only to run work on deploy, not to change the schema: syncing the global LLM model list, notifying teams about deprecated or deleted models, and announcing widget releases. `RunDataMigration` and `llm_model_migration()` ran this work inline, at that migration's position in the graph.

Inline runs caused three problems:

- The management commands import the current models, so on a fresh database an old migration runs them against a schema that is behind the code.
- `llm_model_migration()` runs against historical models, so the sync code carries guards for older app states.
- Each deploy should run the work once, so every new model migration had to strip the same calls from the earlier migrations.

## Decision

We will record such work during `migrate` and run it once all migrations have been applied:

- A `DeferDataMigration(command, command_options)` operation writes a pending row to a new `DeferredDataMigration` table instead of calling the command.
- A `post_migrate` receiver runs the pending commands on the last app's signal, after every other `post_migrate` handler, with the current models against the final schema.
- A request with the same command and options as a pending one is not recorded again, so the command runs once per `migrate`.
- Pending commands run in request order, except that a command waits for any pending command named in its `deferred_run_after`; the model notification and removal commands name the model sync.
- Each command runs in its own transaction, which locks its row and marks it applied.
- The LLM model sync becomes the `sync_llm_models` command, deferred like the others.

Backfills that a later migration relies on keep using `RunDataMigration`, as in [ADR-0013](0013-dual-write-scores-from-evaluations-and-annotations.md).

## Consequences

- Earlier migrations that request the same command no longer need editing.
- Ordering between commands is declared on the command, so it holds however migrations in one deploy order their requests.
- A migration using the operation must depend on `("data_migrations", "0002_deferreddatamigration")`.
- A failing command fails `migrate` after the schema changes have committed; it stays pending and `custom_migrations run_pending` or the next `migrate` retries it.
- Side effects outside the database, such as sent emails, are not rolled back with a failed command and repeat on the retry.
- Migrations already applied in production keep their inline `RunDataMigration` and `llm_model_migration()` calls, which still run when building a fresh database.

## Alternatives considered

- Add pending-request columns to `CustomMigration`: rejected, because older migrations insert `CustomMigration` rows through the current model, so new columns break migrating a fresh database.
- Hold pending requests in memory until `post_migrate`: rejected, because a crash after the requesting migration commits would lose the request.
- Order by request position alone, keeping either the first or the latest of a repeated request: rejected, because each choice breaks one sequence; with the first, an older notify runs before a newer sync, and with the latest, a repeated sync moves behind an older removal that needs the replacement model it seeds.
- Continue stripping calls from earlier migrations by hand: rejected, as every model change repeated the edit and a missed one repeated the work on each deploy.
