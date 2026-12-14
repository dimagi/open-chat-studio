from unittest.mock import patch

from django.core.management import call_command


def test_sync_llm_models_syncs_global_models():
    with patch("apps.service_providers.management.commands.sync_llm_models.update_llm_provider_models") as mock_sync:
        call_command("sync_llm_models")

    mock_sync.assert_called_once_with()
