from django.apps import apps as global_apps
from django.db import DEFAULT_DB_ALIAS
from django.db.models.signals import post_migrate
from django.dispatch import receiver

from apps.data_migrations.services import run_deferred_data_migrations


def last_post_migrate_app_label() -> str:
    """Label of the last app ``migrate`` sends ``post_migrate`` for (``emit_post_migrate_signal`` order)."""
    return [config for config in global_apps.get_app_configs() if config.models_module is not None][-1].label


@receiver(post_migrate, dispatch_uid="run_deferred_data_migrations")
def run_deferred_data_migrations_after_migrate(sender, app_config, using=DEFAULT_DB_ALIAS, apps=None, **kwargs):
    # post_migrate is sent once per app. Running on the last app's signal means a failing command
    # stops migrate only after every app's other post_migrate handlers (permissions, content types) ran.
    if app_config.label != last_post_migrate_app_label() or using != DEFAULT_DB_ALIAS or apps is None:
        return

    # ``apps`` is the migrated state, which has no table to read when data_migrations is migrated to before 0002.
    try:
        apps.get_model("data_migrations", "DeferredDataMigration")
    except LookupError:
        return

    run_deferred_data_migrations(stdout=kwargs.get("stdout"))
