from apps.api.permissions import RequiresTeamPermission


class CanViewSessions(RequiresTeamPermission):
    """Session sync needs the permission to view sessions."""

    required_permissions = ["experiments.view_experimentsession"]


class CanViewMessages(RequiresTeamPermission):
    """Message sync also needs the permission to view chat messages."""

    required_permissions = ["experiments.view_experimentsession", "chat.view_chatmessage"]
