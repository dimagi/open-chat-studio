from django.apps import AppConfig


class CustomActionsAppConfig(AppConfig):
    name = "apps.custom_actions"
    label = "custom_actions"
    verbose_name = "Custom actions"

    def ready(self):
        from . import versioning  # noqa: PLC0415, F401 - app registry: binds the operation spec once models are loaded
