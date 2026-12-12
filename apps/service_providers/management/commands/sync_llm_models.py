from django.core.management.base import BaseCommand

from apps.service_providers.llm_service.default_models import update_llm_provider_models


class Command(BaseCommand):
    help = "Sync the global LlmProviderModel rows with DEFAULT_LLM_PROVIDER_MODELS"

    def handle(self, *args, **options):
        update_llm_provider_models()
        self.stdout.write(self.style.SUCCESS("LLM provider models synced"))
