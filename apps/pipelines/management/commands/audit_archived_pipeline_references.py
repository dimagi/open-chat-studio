from functools import reduce
from operator import or_

from django.core.management.base import BaseCommand
from django.db.models import Q

from apps.pipelines.models import Node
from apps.pipelines.versioning import NodeVersionSpec

# collection_indexes (many=True) is handled separately as an M2M check below.
_MIRRORS = [(m.many, m.fk_field) for m in NodeVersionSpec.param_references()]
_SCALAR_FK_FIELDS = tuple(dict.fromkeys(field for many, field in _MIRRORS if field and not many))
_M2M_FK_FIELDS = tuple(dict.fromkeys(field for many, field in _MIRRORS if field and many))
_ARCHIVED_REFERENCE = reduce(
    or_, (Q(**{f"{field}__is_archived": True}) for field in _SCALAR_FK_FIELDS + _M2M_FK_FIELDS)
)


class Command(BaseCommand):
    help = "Read-only: list live pipeline nodes whose collection/source material reference is archived."

    def handle(self, *args, **options):
        degraded_nodes = list(
            Node.objects.filter(_ARCHIVED_REFERENCE)
            .distinct()
            .select_related("pipeline", "pipeline__team", *_SCALAR_FK_FIELDS)
            .prefetch_related("collection_indexes")
        )

        if not degraded_nodes:
            self.stdout.write(self.style.SUCCESS("No live nodes reference an already-archived resource."))
            return

        self.stdout.write(self.style.WARNING(f"Found {len(degraded_nodes)} live node(s) with an archived reference:"))
        for node in degraded_nodes:
            archived_fields = [
                self._describe(node, field) for field in _SCALAR_FK_FIELDS if self._is_archived(node, field)
            ]
            archived_indexes = [index for index in node.collection_indexes.all() if index.is_archived]
            if archived_indexes:
                index_descriptions = ", ".join(self._describe_instance(index) for index in archived_indexes)
                archived_fields.append(f"collection_indexes=[{index_descriptions}]")

            self.stdout.write(
                f"  team={node.pipeline.team.slug} pipeline={node.pipeline.name!r} "
                f"node_id={node.id} node={node.flow_id} fields=[{', '.join(archived_fields)}]"
            )

    @staticmethod
    def _is_archived(node, field_name: str) -> bool:
        related = getattr(node, field_name, None)
        return related is not None and related.is_archived

    @classmethod
    def _describe(cls, node, field_name: str) -> str:
        related = getattr(node, field_name)
        return f"{field_name}={cls._describe_instance(related)}"

    @staticmethod
    def _describe_instance(instance) -> str:
        name = getattr(instance, "name", None) or getattr(instance, "topic", None)
        return f"{instance.id}:{name!r}" if name else str(instance.id)
