from django.urls import include, path
from rest_framework import routers

from apps.api.v2 import views
from apps.api.v2.channels import TriggerBotMessageView
from apps.api.v2.discovery import (
    ChatbotOptionsView,
    PipelineNodeOptionsView,
    PipelineNodesView,
    PipelineNodeView,
    PipelineOptionsView,
)
from apps.api.v2.participants.views import ParticipantDetailView
from apps.api.v2.pipeline_edit.views import PipelineEdgeEditView, PipelineNodeEditView
from apps.api.v2.resources.views import ConsentFormViewSet, SourceMaterialViewSet
from apps.api.v2.sync.views import MessageListView, SessionDetailView, SessionListView
from apps.api.v2.triggers.views import ScheduledTriggerView, StaticTriggerView, TimeoutTriggerView, TriggerView
from apps.api.v2.usage.views import UsageView
from apps.api.v2.versions.views import (
    ChatbotVersionCreateView,
    ChatbotVersionStatusView,
    ChatbotVersionView,
)

app_name = "v2"


def trigger_paths(*, kind: str, view: type[TriggerView]) -> list:
    """The create route and the update/archive route for one kind of trigger."""
    return [
        path(
            f"chatbots/<str:id>/{kind}-triggers/",
            view.as_view(http_method_names=["post", "options"]),
            name=f"chatbot-{kind}-trigger-create",
        ),
        path(
            f"chatbots/<str:id>/{kind}-triggers/<int:trigger_id>/",
            view.as_view(http_method_names=["patch", "delete", "options"]),
            name=f"chatbot-{kind}-trigger-update",
        ),
    ]


router = routers.SimpleRouter()
router.register(r"chatbots", views.ChatbotViewSet, basename="chatbot")
router.register(r"source-material", SourceMaterialViewSet, basename="source-material")
router.register(r"consent-forms", ConsentFormViewSet, basename="consent-form")

# The v2 API surface: the renamed chatbot surface and all new endpoints (e.g. inspect).
# Mounted under the capturing ``v2/`` prefix; unlike v1 there is no unversioned alias.
urlpatterns = [
    path("me/", views.MeView.as_view(), name="me"),
    path("usage/", UsageView.as_view(), name="usage"),
    path("sessions/", SessionListView.as_view(), name="session-list"),
    path("sessions/<str:id>/", SessionDetailView.as_view(), name="session-detail"),
    path("messages/", MessageListView.as_view(), name="message-list"),
    path("participants/<uuid:id>/", ParticipantDetailView.as_view(), name="participant-detail"),
    path("trigger_bot/", TriggerBotMessageView.as_view(), name="trigger_bot"),
    path("chatbot/options/", ChatbotOptionsView.as_view(), name="chatbot-options"),
    path("pipeline/nodes/", PipelineNodesView.as_view(), name="pipeline-nodes"),
    path("pipeline/nodes/<str:node_type>/", PipelineNodeView.as_view(), name="pipeline-node"),
    path("pipeline/options/", PipelineOptionsView.as_view(), name="pipeline-options"),
    path("pipeline/options/<str:node_type>/", PipelineNodeOptionsView.as_view(), name="pipeline-node-options"),
    # Before the router so they win over its ``chatbots/{id}/`` detail route. One view serves both,
    # so each route keeps only the verbs it offers -- else a PATCH to the collection would reach
    # ``patch`` with no ``node_id`` and raise instead of 405ing.
    path(
        "chatbots/<str:id>/pipeline/nodes/",
        PipelineNodeEditView.as_view(http_method_names=["post", "options"]),
        name="pipeline-node-create",
    ),
    path(
        "chatbots/<str:id>/pipeline/nodes/<str:node_id>/",
        PipelineNodeEditView.as_view(http_method_names=["patch", "delete", "options"]),
        name="pipeline-node-update",
    ),
    path(
        "chatbots/<str:id>/pipeline/edges/",
        PipelineEdgeEditView.as_view(http_method_names=["post", "options"]),
        name="pipeline-edge-create",
    ),
    path(
        "chatbots/<str:id>/pipeline/edges/<str:edge_id>/",
        PipelineEdgeEditView.as_view(http_method_names=["delete", "options"]),
        name="pipeline-edge-delete",
    ),
    *trigger_paths(kind="static", view=StaticTriggerView),
    *trigger_paths(kind="timeout", view=TimeoutTriggerView),
    *trigger_paths(kind="scheduled", view=ScheduledTriggerView),
    path(
        "chatbots/<str:id>/versions/",
        ChatbotVersionCreateView.as_view(),
        name="chatbot-version-create",
    ),
    path(
        "chatbots/<str:id>/versions/status/",
        ChatbotVersionStatusView.as_view(),
        name="chatbot-version-status",
    ),
    path(
        "chatbots/<str:id>/versions/<int:version_number>/",
        ChatbotVersionView.as_view(),
        name="chatbot-version",
    ),
    path("", include(router.urls)),
]
