from apps.api.permissions import RequiresTeamPermission


class CanViewSessions(RequiresTeamPermission):
    """Session sync needs the permission to view sessions."""

    required_permissions = ["experiments.view_experimentsession"]
