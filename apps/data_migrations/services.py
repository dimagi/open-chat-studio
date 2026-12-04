from django.core.exceptions import ImproperlyConfigured
from django.core.management import call_command, get_commands, load_command_class
from django.db import transaction
from django.utils import timezone

from apps.data_migrations.models import DeferredDataMigration


def run_deferred_data_migrations(stdout=None) -> int:
    """
    Run each pending deferred data migration, marking it applied.

    Pending requests run in request order, except that a request waits for any pending command named in
    its command's ``deferred_run_after``. Each command runs in its own transaction with its row locked,
    and the row is marked applied in that transaction, so two concurrent callers cannot both run the same
    request. Stops at the first command that raises, leaving it and the later requests pending so the
    next ``migrate`` (or ``custom_migrations run_pending``) retries them. Returns the number of commands run.
    """
    pending = list(DeferredDataMigration.objects.filter(applied_at__isnull=True).order_by("id"))
    count = 0
    for pk in [deferred.id for deferred in _in_run_order(pending)]:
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


def _in_run_order(pending: list[DeferredDataMigration]) -> list[DeferredDataMigration]:
    """Order requests by id, moving each after any pending command its ``deferred_run_after`` names."""
    remaining = list(pending)
    ordered = []
    while remaining:
        waiting_on = {deferred.command_name for deferred in remaining}
        for deferred in remaining:
            if not (_run_after(deferred.command_name) & (waiting_on - {deferred.command_name})):
                break
        else:
            names = ", ".join(sorted(waiting_on))
            raise ImproperlyConfigured(f"Deferred data migrations have a deferred_run_after cycle: {names}")
        ordered.append(deferred)
        remaining.remove(deferred)
    return ordered


def _run_after(command_name: str) -> set[str]:
    app_name = get_commands().get(command_name)
    if app_name is None:
        # call_command raises the unknown-command error when the request runs.
        return set()
    return set(getattr(load_command_class(app_name, command_name), "deferred_run_after", ()))
