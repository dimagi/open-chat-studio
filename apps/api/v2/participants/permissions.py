"""Permission classes for the participant endpoints."""

from rest_framework.permissions import BasePermission

from apps.oauth.permissions import token_reaches_all_data


class DeleteRequiresAllData(BasePermission):
    """Refuse deletion by client-credentials (machine) tokens limited to some of the team's chatbots.

    Deleting a participant deletes their sessions and data on every chatbot, so only an application that
    reaches every chatbot may do it.
    """

    message = (
        "Client-credentials tokens can delete participants only when their application has access to all chatbots."
    )

    def has_permission(self, request, view) -> bool:
        return request.method != "DELETE" or token_reaches_all_data(request.auth)
