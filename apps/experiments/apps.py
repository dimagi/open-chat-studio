from django.apps import AppConfig


class ExperimentAppConfig(AppConfig):
    name = "apps.experiments"
    label = "experiments"
    verbose_name = "Chatbots"

    def ready(self):
        from . import checks  # noqa  F401
        from . import signals  # noqa  F401
        from . import sunsets  # noqa  F401
