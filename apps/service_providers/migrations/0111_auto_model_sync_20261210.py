from django.db import migrations

from apps.cost_tracking.migration_utils import load_pricing_data
from apps.data_migrations.utils.migrations import DeferDataMigration


class Migration(migrations.Migration):
    dependencies = [
        ("service_providers", "0110_auto_model_sync_20261204"),
        ("cost_tracking", "0008_rate_update_20260904"),
        ("data_migrations", "0002_deferreddatamigration"),
    ]

    operations = [
        DeferDataMigration("sync_llm_models"),
        DeferDataMigration("notify_deprecated_models", command_options={"force": True}),
        load_pricing_data(),
    ]
