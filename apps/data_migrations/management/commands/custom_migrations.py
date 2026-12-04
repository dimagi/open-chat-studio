"""
Management command to manage custom migrations.

Usage:
    python manage.py custom_migrations list                    # List all applied migrations
    python manage.py custom_migrations mark <name>             # Mark a migration as applied
    python manage.py custom_migrations unmark <name>           # Unmark a migration (delete record)
    python manage.py custom_migrations pending                 # List deferred migrations not yet run
    python manage.py custom_migrations run_pending             # Run deferred migrations not yet run
"""

from django.core.management.base import BaseCommand, CommandError

from apps.data_migrations.models import CustomMigration, DeferredDataMigration
from apps.data_migrations.utils.migrations import run_deferred_data_migrations


class Command(BaseCommand):
    help = "Manage custom migrations: list, mark, or unmark migrations, and list or run deferred migrations"

    def add_arguments(self, parser):
        subparsers = parser.add_subparsers(dest="action", help="Action to perform")

        # List subcommand
        list_parser = subparsers.add_parser("list", help="List all applied custom migrations")
        list_parser.add_argument(
            "--name",
            type=str,
            help="Filter migrations by name (substring match)",
        )

        # Mark subcommand
        mark_parser = subparsers.add_parser("mark", help="Mark a migration as applied")
        mark_parser.add_argument("name", type=str, help="Name of the migration to mark")

        # Unmark subcommand
        unmark_parser = subparsers.add_parser("unmark", help="Unmark a migration (delete the record)")
        unmark_parser.add_argument("name", type=str, help="Name of the migration to unmark")

        subparsers.add_parser("pending", help="List deferred data migrations that have not run yet")
        subparsers.add_parser("run_pending", help="Run deferred data migrations that have not run yet")

    def handle(self, *args, **options):
        action = options.get("action")

        if not action:
            self.print_help("manage.py", "custom_migrations")
            return

        if action == "list":
            self.handle_list(options)
        elif action == "mark":
            self.handle_mark(options)
        elif action == "unmark":
            self.handle_unmark(options)
        elif action == "pending":
            self.handle_pending()
        elif action == "run_pending":
            count = run_deferred_data_migrations(stdout=self.stdout)
            self.stdout.write(self.style.SUCCESS(f"Ran {count} deferred data migration(s)"))
        else:
            raise CommandError(f"Unknown action: {action}")

    def handle_list(self, options):
        """List all applied custom migrations."""
        queryset = CustomMigration.objects.all()

        # Filter by name if provided
        name_filter = options.get("name")
        if name_filter:
            queryset = queryset.filter(name__icontains=name_filter)

        migrations = queryset.order_by("-applied_at")
        count = migrations.count()

        if count == 0:
            if name_filter:
                self.stdout.write(f"No migrations found matching '{name_filter}'")
            else:
                self.stdout.write("No custom migrations have been applied")
            return

        self.stdout.write(f"Found {count} custom migration(s):\n")
        self.stdout.write(f"{'Name':<50} {'Applied At':<25}")
        self.stdout.write("-" * 75)

        for migration in migrations:
            applied_at = migration.applied_at.strftime("%Y-%m-%d %H:%M:%S")
            self.stdout.write(f"{migration.name:<50} {applied_at:<25}")

    def handle_pending(self):
        """List deferred data migrations that have not run yet."""
        pending = list(DeferredDataMigration.objects.filter(applied_at__isnull=True))
        if not pending:
            self.stdout.write("No deferred data migrations are pending")
            return

        self.stdout.write(f"{'Command':<40} {'Requested by':<25} {'Requested at':<20} Options")
        self.stdout.write("-" * 100)
        for deferred in pending:
            requested_at = deferred.requested_at.strftime("%Y-%m-%d %H:%M:%S")
            self.stdout.write(
                f"{deferred.command_name:<40} {deferred.requested_by:<25} {requested_at:<20} {deferred.command_options}"
            )

    def handle_mark(self, options):
        """Mark a migration as applied."""
        name = options["name"]

        _migration, created = CustomMigration.objects.get_or_create(name=name)

        if created:
            self.stdout.write(self.style.SUCCESS(f"Migration '{name}' marked as applied"))
        else:
            self.stdout.write(self.style.WARNING(f"Migration '{name}' was already marked as applied"))

    def handle_unmark(self, options):
        """Unmark a migration (delete the record)."""
        name = options["name"]

        try:
            migration = CustomMigration.objects.get(name=name)
            migration.delete()
            self.stdout.write(self.style.SUCCESS(f"Migration '{name}' unmarked (record deleted)"))
        except CustomMigration.DoesNotExist:
            raise CommandError(f"Migration '{name}' not found") from None
