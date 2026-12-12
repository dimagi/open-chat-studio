from django.apps import AppConfig


class EventsConfig(AppConfig):
    name = "apps.events"

    def ready(self):
        from . import versioning  # noqa: PLC0415, F401 - app registry: binds the trigger specs once models are loaded
