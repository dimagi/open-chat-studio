from django.db import models


class CustomMigration(models.Model):
    """
    Database table to track applied custom migrations.

    This model allows tracking of custom data migrations that run outside
    the standard Django migration framework, ensuring they run exactly once
    across all environments.
    """

    name = models.CharField(max_length=255, unique=True, help_text="Unique identifier for the migration")
    applied_at = models.DateTimeField(auto_now_add=True, help_text="Timestamp when migration was applied")

    class Meta:
        ordering = ["-applied_at"]

    def __str__(self):
        return f"{self.name} (applied at {self.applied_at})"


class DeferredDataMigration(models.Model):
    """
    A management command that a migration asked to run once ``migrate`` has finished.

    Recorded by the ``DeferDataMigration`` operation and run by the ``post_migrate`` receiver in
    ``apps.data_migrations.signals``. ``applied_at`` is null until the command has run.
    """

    command_name = models.CharField(max_length=255)
    command_options = models.JSONField(default=dict, blank=True)
    requested_by = models.CharField(max_length=255, help_text="App label of the migration that requested the run")
    requested_at = models.DateTimeField(auto_now_add=True)
    applied_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["requested_at", "id"]

    def __str__(self):
        status = f"applied at {self.applied_at}" if self.applied_at else "pending"
        return f"{self.command_name} ({status})"
