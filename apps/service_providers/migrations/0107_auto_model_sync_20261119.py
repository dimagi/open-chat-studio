from django.db import migrations

from apps.cost_tracking.migration_utils import load_pricing_data


class Migration(migrations.Migration):
    dependencies = [
        ("service_providers", "0106_auto_model_sync_20261118"),
        ("cost_tracking", "0008_rate_update_20260904"),
        ("teams", "0013_team_files_export_team_files_export_task_id"),
        ("evaluations", "0018_evaluator_llm_provider_fks"),
    ]

    operations = [
        # llm_model_migration(), notify_deprecated_models and remove_deprecated_models moved to
        # 0108_delete_claude_sonnet_4_5 so they run only once per deploy.
        load_pricing_data(),
    ]
