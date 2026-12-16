from django.db import migrations

from apps.data_migrations.utils.migrations import DeferDataMigration


class Migration(migrations.Migration):
    dependencies = [
        ("service_providers", "0112_auto_model_sync_20261212"),
        ("data_migrations", "0002_deferreddatamigration"),
    ]

    operations = [
        DeferDataMigration("sync_llm_models"),
        DeferDataMigration("notify_deprecated_models", command_options={"force": True}),
    ]
