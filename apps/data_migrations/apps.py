from django.apps import AppConfig


class DataMigrationsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.data_migrations"
    label = "data_migrations"

    def ready(self):
        from . import signals  # noqa: F401, PLC0415 - lazy: signal registration belongs in ready()
