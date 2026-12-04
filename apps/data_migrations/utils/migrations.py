from contextlib import ContextDecorator, ExitStack

from django.core.exceptions import ImproperlyConfigured
from django.core.management import call_command
from django.db import transaction
from django.db.migrations.operations import base as migration_ops_base
from django.db.migrations.operations.base import OperationCategory
from django.utils import timezone

from apps.data_migrations.models import CustomMigration, DeferredDataMigration


class RunDataMigration(migration_ops_base.Operation):
    """
    Custom migration operation to run a data migration management command.

    Example:
        from apps.data_migrations.utils.migrations import RunDataMigration

        class Migration(migrations.Migration):
            operations = [
                # Basic usage
                RunDataMigration("my_migration"),

                # With command options
                RunDataMigration("my_migration", command_options={"force": True}),

                # With verbosity
                RunDataMigration("my_migration", command_options={"verbosity": 2}),
            ]
    """

    reversible = False
    reduces_to_sql = False
    category = OperationCategory.PYTHON

    def __init__(self, command_name, command_options=None, elidable=False):
        self.command_name = command_name
        self.command_options = command_options or {}
        self.elidable = elidable

    def state_forwards(self, app_label, state):
        pass

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        call_command(self.command_name, **self.command_options)

    def describe(self):
        if self.command_options:
            opts_str = ", ".join(f"{k}={v}" for k, v in self.command_options.items())
            return f"Run data migration: {self.command_name} ({opts_str})"
        return f"Run data migration: {self.command_name}"

    def deconstruct(self):
        kwargs = {}
        if self.command_options:
            kwargs["command_options"] = self.command_options
        if self.elidable:
            kwargs["elidable"] = self.elidable
        return (
            self.__class__.__qualname__,
            [self.command_name],
            kwargs,
        )


class DeferDataMigration(RunDataMigration):
    """
    Record a request to run a data migration management command once ``migrate`` has finished.

    The command runs from the ``post_migrate`` signal (``run_deferred_data_migrations``), so it uses
    the current models against the fully migrated schema rather than the schema at this point in the
    migration graph. A request that matches one already pending (same command and options) replaces
    it, so the command runs once per ``migrate`` however many migrations ask for it, in the position of
    the latest request.

    Use it for commands that act on data but are not part of a schema change, such as notifications
    or removing deprecated LLM models. A backfill that a later migration relies on still needs
    ``RunDataMigration``.

    The command runs in a transaction that also marks it applied, so its database changes and the
    applied mark commit together. Side effects outside the database, such as sent emails, are not rolled
    back if the command fails, and the command runs again on the next ``migrate``.

    The migration must depend on ``("data_migrations", "0002_deferreddatamigration")``.

    Example:
        operations = [
            DeferDataMigration("notify_deprecated_models", command_options={"force": True}),
        ]
    """

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        try:
            model = to_state.apps.get_model("data_migrations", "DeferredDataMigration")
        except LookupError:
            raise ImproperlyConfigured(
                f"A migration in '{app_label}' uses DeferDataMigration('{self.command_name}') but does not "
                "depend on ('data_migrations', '0002_deferreddatamigration')."
            ) from None

        queryset = model.objects.using(schema_editor.connection.alias)
        # A repeated request replaces the pending one, so the command runs once, in the position of the
        # latest request: a newer migration's sync-then-notify order wins over an older notify.
        queryset.filter(
            applied_at__isnull=True, command_name=self.command_name, command_options=self.command_options
        ).delete()
        queryset.create(command_name=self.command_name, command_options=self.command_options, requested_by=app_label)

    def describe(self):
        return f"Defer until after migrate: {super().describe()}"


def run_deferred_data_migrations(stdout=None) -> int:
    """
    Run each pending deferred data migration in request order, marking it applied.

    Each command runs in its own transaction with its row locked, and the row is marked applied in that
    transaction, so two concurrent callers cannot both run the same request. Stops at the first command
    that raises, leaving it and the later requests pending so the next ``migrate`` (or
    ``custom_migrations run_pending``) retries them. Returns the number of commands run.
    """
    count = 0
    pending_ids = list(
        DeferredDataMigration.objects.filter(applied_at__isnull=True).order_by("id").values_list("id", flat=True)
    )
    for pk in pending_ids:
        with transaction.atomic():
            # Blocks while another caller holds the row; it is then no longer pending and is skipped.
            deferred = DeferredDataMigration.objects.select_for_update().filter(id=pk, applied_at__isnull=True).first()
            if deferred is None:
                continue
            if stdout:
                stdout.write(f"Running deferred data migration: {deferred.command_name}")
            call_command(deferred.command_name, **deferred.command_options)
            deferred.applied_at = timezone.now()
            deferred.save(update_fields=["applied_at"])
        count += 1
    return count


def is_migration_applied(name: str) -> bool:
    """
    Check if a custom migration has been applied.

    Args:
        name: Unique migration identifier

    Returns:
        Boolean indicating if migration exists in database
    """
    return CustomMigration.objects.filter(name=name).exists()


@transaction.atomic()
def mark_migration_applied(name: str) -> CustomMigration:
    """
    Mark a custom migration as applied.

    Uses get_or_create() to handle race conditions when multiple
    processes might try to mark the same migration simultaneously.

    Args:
        name: Unique migration identifier

    Returns:
        CustomMigration instance (created or existing)
    """
    migration, _created = CustomMigration.objects.get_or_create(name=name)
    return migration


@transaction.atomic()
def update_migration_timestamp(name: str) -> None:
    """
    Update the applied_at timestamp for an existing migration to the current time.

    Used when re-running a migration with --force flag to track when it was last executed.

    Args:
        name: Unique migration identifier
    """
    CustomMigration.objects.filter(name=name).update(applied_at=timezone.now())


class run_once(ContextDecorator):
    """
    Context manager and decorator to ensure code runs only once.

    Can be used as a decorator or context manager. Marks the migration as applied on success.
    If `atomic` is True, it also wraps the code in a transaction.

    Args:
        name: Unique migration identifier

    Example as decorator:
        @run_once("my_migration_2024_11_21")
        def my_migration_function():
            # Migration logic here
            pass

    Example as context manager:
        with run_once("my_migration_2024_11_21"):
            # Migration logic here
            pass
    """

    def __init__(self, name: str, *, atomic=True):
        self.name = name
        self.should_run = False
        self.atomic = atomic
        self.stack = ExitStack()

    def __enter__(self):
        self.stack.__enter__()
        if self.atomic:
            self.stack.enter_context(transaction.atomic())

        if is_migration_applied(self.name):
            self.should_run = False
        else:
            self.should_run = True

        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if exc_type is None and self.should_run:
            mark_migration_applied(self.name)

        return self.stack.__exit__(exc_type, exc_val, exc_tb)


def check_migration_in_django_migration(apps, name: str) -> bool:
    """
    Check migration status from within a Django migration.

    Must use apps.get_model() instead of direct import because
    the model may not be fully loaded during migrations.

    Args:
        apps: Django apps registry from migration
        name: Migration identifier

    Returns:
        Boolean indicating if migration has been applied
    """
    CustomMigrationModel = apps.get_model("data_migrations", "CustomMigration")
    return CustomMigrationModel.objects.filter(name=name).exists()


@transaction.atomic()
def mark_migration_in_django_migration(apps, name: str) -> None:
    """
    Mark migration as applied from within a Django migration.

    Must use apps.get_model() instead of direct import because
    the model may not be fully loaded during migrations.

    Args:
        apps: Django apps registry from migration
        name: Migration identifier
    """
    CustomMigrationModel = apps.get_model("data_migrations", "CustomMigration")
    CustomMigrationModel.objects.get_or_create(name=name)
