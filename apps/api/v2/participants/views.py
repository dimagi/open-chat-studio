from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema
from rest_framework import status
from rest_framework.generics import GenericAPIView, get_object_or_404
from rest_framework.response import Response

from apps.api.permissions import BASE_PERMISSION_CLASSES, DjangoModelPermissionsWithView
from apps.api.v2.participants.permissions import DeleteRequiresAllData
from apps.experiments.models import Participant
from apps.oauth.permissions import TokenHasOAuthResourceScope


class ParticipantDetailView(GenericAPIView):
    permission_classes = [
        *BASE_PERMISSION_CLASSES,
        DjangoModelPermissionsWithView,
        TokenHasOAuthResourceScope,
        DeleteRequiresAllData,
    ]
    required_scopes = ["participants"]
    http_method_names = ["delete", "options"]

    def get_queryset(self):
        return Participant.objects.filter(team=self.request.team)

    @extend_schema(
        operation_id="participant_delete",
        summary="Delete Participant",
        description=(
            "Permanently delete a participant together with their sessions, messages, participant data and "
            "scheduled messages on every chatbot. This cannot be undone."
        ),
        tags=["Participants"],
        parameters=[
            OpenApiParameter(
                name="id",
                type=OpenApiTypes.UUID,
                location=OpenApiParameter.PATH,
                description="The participant's public id.",
            )
        ],
        request=None,
        responses={
            204: OpenApiResponse(description="The participant was deleted."),
            403: OpenApiResponse(description="The caller may not delete participants."),
            404: OpenApiResponse(description="No such participant in this team."),
        },
    )
    def delete(self, request, id) -> Response:
        participant = get_object_or_404(self.get_queryset(), public_id=id)
        participant.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)
