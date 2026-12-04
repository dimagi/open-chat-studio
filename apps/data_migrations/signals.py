from django.db import DEFAULT_DB_ALIAS
from django.db.models.signals import post_migrate
from django.dispatch import receiver

from apps.data_migrations.utils.migrations import run_deferred_data_migrations


@receiver(post_migrate, dispatch_uid="run_deferred_data_migrations")
def run_deferred_data_migrations_after_migrate(sender, app_config, using=DEFAULT_DB_ALIAS, apps=None, **kwargs):
    # post_migrate is sent once per installed app; run the queue once, on this app's signal.
    if app_config.label != "data_migrations" or using != DEFAULT_DB_ALIAS or apps is None:
        return

    # ``apps`` is the migrated state, which has no table to read when data_migrations is migrated to before 0002.
    try:
        apps.get_model("data_migrations", "DeferredDataMigration")
    except LookupError:
        return

    run_deferred_data_migrations(stdout=kwargs.get("stdout"))
