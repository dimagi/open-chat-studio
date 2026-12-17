"""The version spec of the operation rows a node owns. Imported from `CustomActionsAppConfig.ready`."""

from apps.custom_actions.schema_utils import get_standalone_schema_for_action_operation
from apps.experiments.versioning import VersionSpec


class CustomActionOperationVersionSpec(VersionSpec):
    """How an operation travels: under the node being made, with the schema it resolves against frozen on
    the version; a copy resolves it live, as the working row does."""

    class Meta:
        model = "custom_actions.CustomActionOperation"
        identity_fields = frozenset({"id", "created_at", "updated_at", "working_version", "is_archived", "node"})
        owner_field = "node"

    def on_publish(self, working, version, **options) -> None:
        version.operation_schema = get_standalone_schema_for_action_operation(version)
