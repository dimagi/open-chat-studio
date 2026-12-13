from django.db import migrations

from apps.cost_tracking.migration_utils import load_pricing_data
from apps.data_migrations.utils.migrations import DeferDataMigration


class Migration(migrations.Migration):
    dependencies = [
        ("service_providers", "0111_auto_model_sync_20261210"),
        ("cost_tracking", "0008_rate_update_20260904"),
        ("data_migrations", "0002_deferreddatamigration"),
    ]

    operations = [
        DeferDataMigration("sync_llm_models"),
        load_pricing_data(),
    ]
