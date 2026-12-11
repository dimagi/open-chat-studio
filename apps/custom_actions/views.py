import json
import logging
from urllib.parse import quote

import httpx
from django.contrib import messages
from django.contrib.auth.mixins import PermissionRequiredMixin
from django.db import transaction
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views import View
from django.views.generic import CreateView, TemplateView, UpdateView
from django_tables2 import SingleTableView
from waffle import flag_is_active

from apps.custom_actions.forms import CustomActionForm
from apps.custom_actions.models import CustomAction, CustomActionOperation, HealthCheckStatus
from apps.custom_actions.tables import CustomActionTable
from apps.custom_actions.tasks import check_single_custom_action_health
from apps.experiments.models import Experiment
from apps.generics.breadcrumbs import BreadcrumbsMixin, Crumb
from apps.generics.chips import Chip
from apps.generics.referenced_objects import render_referenced_objects_modal
from apps.service_providers.exceptions import ServiceProviderConfigError
from apps.teams.flags import Flags
from apps.teams.mixins import LoginAndTeamRequiredMixin
from apps.teams.utils import section_url
from apps.trace.models import CustomActionRequest

logger = logging.getLogger(__name__)


def _custom_actions_crumbs(team_slug: str) -> list[Crumb]:
    """Custom actions are managed from the "Developers" section of the team settings page."""
    return [
        (_("Team Settings"), reverse("single_team:manage_team", args=[team_slug])),
        (_("Custom Actions"), section_url(team_slug=team_slug, section_key="developer")),
    ]


class CustomActionHome(LoginAndTeamRequiredMixin, TemplateView):
    template_name = "generic/object_home.html"

    def get_context_data(self, **kwargs):
        return {
            "active_tab": "custom_actions",
            "title": "Custom Actions",
            "new_object_url": reverse("custom_actions:new", args=[self.kwargs["team_slug"]]),
            "table_url": reverse("custom_actions:table", args=[self.kwargs["team_slug"]]),
        }


class CustomActionTableView(LoginAndTeamRequiredMixin, PermissionRequiredMixin, SingleTableView):  # ty: ignore[lost-keyword-for-regular-parameter]
    model = CustomAction
    table_class = CustomActionTable
    template_name = "table/single_table.html"
    permission_required = "custom_actions.view_customaction"

    def get_queryset(self):
        return CustomAction.objects.filter(team=self.request.team)


class CreateCustomAction(BreadcrumbsMixin, LoginAndTeamRequiredMixin, PermissionRequiredMixin, CreateView):
    model = CustomAction
    form_class = CustomActionForm
    template_name = "custom_actions/custom_actions_form.html"
    extra_context = {
        "title": "Create Custom Action",
        "button_text": "Create",
        "active_tab": "custom_actions",
    }
    permission_required = "custom_actions.add_customaction"

    def get_breadcrumbs(self) -> list[Crumb]:
        return [*_custom_actions_crumbs(self.request.team.slug), (_("Create"), None)]

    def get_form_kwargs(self):
        return {**super().get_form_kwargs(), "request": self.request}

    def get_success_url(self):
        return section_url(team_slug=self.request.team.slug, section_key="developer")

    def form_valid(self, form):
        form.instance.team = self.request.team
        resp = super().form_valid(form)
        self.object.allowed_operations = list(self.object.get_operations_by_id())
        self.object.save(update_fields=["allowed_operations"])
        check_single_custom_action_health(self.object.id)
        return resp


class EditCustomAction(BreadcrumbsMixin, LoginAndTeamRequiredMixin, PermissionRequiredMixin, UpdateView):
    model = CustomAction
    form_class = CustomActionForm
    template_name = "custom_actions/custom_actions_form.html"
    extra_context = {
        "title": "Update Custom Action",
        "button_text": "Update",
        "active_tab": "custom_actions",
    }
    permission_required = "custom_actions.change_customaction"

    def get_breadcrumbs(self) -> list[Crumb]:
        return [*_custom_actions_crumbs(self.request.team.slug), (self.object.name, None)]

    def get_form_kwargs(self):
        return {**super().get_form_kwargs(), "request": self.request}

    def get_queryset(self):
        return CustomAction.objects.filter(team=self.request.team)

    def get_success_url(self):
        return section_url(team_slug=self.request.team.slug, section_key="developer")


def _find_live_custom_action_references(custom_action):
    """Return (working_pipelines, experiments) that would be silently broken by CASCADE if
    this CustomAction were deleted.

    - Working pipelines with a live op are returned directly (the user can edit them to
      remove the ref).
    - Versioned pipelines with a live op are surfaced as the non-archived Experiment
      version(s) that still reference them, so the user can see exactly which experiment
      version is affected.
    """
    operations = CustomActionOperation.objects.filter(custom_action=custom_action).select_related("node__pipeline")

    working_pipelines = {}
    versioned_pipeline_ids = set()

    for op in operations:
        if op.node_id and op.node and op.node.pipeline_id:
            pipeline = op.node.pipeline
            if pipeline.is_archived:
                continue
            if pipeline.is_working_version:
                working_pipelines[pipeline.id] = pipeline
            else:
                versioned_pipeline_ids.add(pipeline.id)

    experiments = {}
    target_pipeline_ids = set(working_pipelines) | versioned_pipeline_ids
    if target_pipeline_ids:
        for exp in Experiment.objects.filter(pipeline_id__in=target_pipeline_ids, is_archived=False):
            experiments[exp.id] = exp

    return list(working_pipelines.values()), list(experiments.values())


class DeleteCustomAction(LoginAndTeamRequiredMixin, PermissionRequiredMixin, View):
    permission_required = "custom_actions.delete_customaction"

    def delete(self, request, team_slug: str, pk: int):
        # ``CustomActionOperation.custom_action`` is CASCADE (unlike SET_NULL
        # service-provider FKs), so we block while any live pipeline or
        # experiment references the action. Wrap in a transaction with a row-level
        # lock so a concurrent pipeline save can't slip a new ref in between the
        # reference check and the delete.
        with transaction.atomic():
            custom_action = get_object_or_404(CustomAction.objects.select_for_update(), id=pk, team=request.team)
            pipelines, experiments = _find_live_custom_action_references(custom_action)

            if pipelines or experiments:
                return render_referenced_objects_modal(
                    "custom action",
                    pipeline_nodes=[Chip(label=p.name, url=p.get_absolute_url()) for p in pipelines],
                    experiments_with_pipeline_nodes=[Chip(label=str(e), url=e.get_absolute_url()) for e in experiments],
                )

            custom_action.delete()

        messages.success(request, "Custom Action Deleted")
        return HttpResponse()


class CheckCustomActionHealth(LoginAndTeamRequiredMixin, PermissionRequiredMixin, View):
    permission_required = "custom_actions.view_customaction"

    def post(self, request, team_slug: str, pk: int):
        """Trigger an immediate health check for a custom action."""
        action = get_object_or_404(CustomAction, id=pk, team=request.team)

        if action.healthcheck_path:
            check_single_custom_action_health(action.id)
            action.refresh_from_db()
        else:
            messages.warning(request, "No health check path configured for this custom action.")

        return render(
            request,
            "custom_actions/health_status_column.html",
            {"team_slug": team_slug, "record": action},
        )


class CustomActionRequestList(LoginAndTeamRequiredMixin, PermissionRequiredMixin, TemplateView):
    """The latest requests a custom action has made, loaded into its edit page."""

    template_name = "custom_actions/request_list.html"
    permission_required = ("custom_actions.view_customaction", "trace.view_customactionrequest")
    limit = 50

    def get_context_data(self, **kwargs):
        custom_action = get_object_or_404(CustomAction, id=self.kwargs["pk"], team=self.request.team)
        requests = (
            CustomActionRequest.objects.filter(custom_action=custom_action, team=self.request.team)
            .only("trace_id", "method", "url", "status_code", "error", "duration_ms", "created_at")
            .order_by("-created_at")[: self.limit]
        )
        return {"requests": requests, "limit": self.limit}


class CustomActionEndpointTester(LoginAndTeamRequiredMixin, PermissionRequiredMixin, TemplateView):
    """View for testing custom action endpoints."""

    template_name = "custom_actions/endpoint_tester.html"
    permission_required = "custom_actions.view_customaction"

    def dispatch(self, request, *args, **kwargs):
        if not flag_is_active(request, Flags.TESTING_CUSTOM_ACTIONS.slug):
            raise Http404
        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self):
        return CustomAction.objects.filter(team=self.request.team)

    def get_context_data(self, **kwargs):
        custom_action = get_object_or_404(CustomAction, id=self.kwargs["pk"], team=self.request.team)

        operations_data = {}
        for operation in custom_action.operations:
            path_param_values = {p.name: p.get_default_value() for p in operation.path_parameters}
            param_values = {
                p.name: p.get_default_value() for p in operation.query_parameters + operation.body_parameters
            }
            operations_data[operation.operation_id] = {
                "params": param_values,
                "pathParams": path_param_values,
            }

        return {
            "custom_action": custom_action,
            "operations": custom_action.operations,
            "operations_data": operations_data,
            "active_tab": "custom_actions",
            "breadcrumbs": [
                *_custom_actions_crumbs(self.request.team.slug),
                (custom_action.name, custom_action.get_absolute_url()),
                (_("Test Endpoints"), None),
            ],
        }


def _call_action_operation(server_url: str, operation, params: dict, path_params: dict, headers: dict) -> dict:
    """Make an HTTP request to a custom action endpoint.

    Returns a dict with keys: status_code, body, is_json.
    Raises ValueError for unsupported HTTP methods.
    Raises httpx.RequestError on network errors.
    """
    url_path = operation.path
    for param_name, param_value in path_params.items():
        url_path = url_path.replace(f"{{{param_name}}}", quote(str(param_value), safe=""))

    url = server_url.rstrip("/") + url_path
    method = operation.method.upper()
    request_kwargs = {"headers": headers, "timeout": 30.0}

    if method in ("GET", "DELETE"):
        request_kwargs["params"] = params
    elif method in ("POST", "PUT", "PATCH"):
        request_kwargs["json"] = params
    else:
        raise ValueError(f"Unsupported HTTP method: {operation.method}")

    response = getattr(httpx, method.lower())(url, **request_kwargs)

    try:
        body = response.json()
        is_json = True
    except (json.JSONDecodeError, ValueError):
        body = response.text
        is_json = False

    return {"status_code": response.status_code, "body": body, "is_json": is_json}


class TestCustomActionEndpoint(LoginAndTeamRequiredMixin, PermissionRequiredMixin, View):
    """Handle test requests for custom action endpoints."""

    permission_required = "custom_actions.view_customaction"

    def dispatch(self, request, *args, **kwargs):
        if not flag_is_active(request, Flags.TESTING_CUSTOM_ACTIONS.slug):
            raise Http404
        return super().dispatch(request, *args, **kwargs)

    def post(self, request, team_slug: str, pk: int):
        custom_action = get_object_or_404(CustomAction, id=pk, team=request.team)

        try:
            body = json.loads(request.body)
            operation_id = body.get("operation_id")
            params = body.get("params", {})
            path_params = body.get("path_params", {})
        except (json.JSONDecodeError, TypeError):
            return JsonResponse({"error": "Invalid request body"}, status=400)

        operations_by_id = custom_action.get_operations_by_id()
        operation = operations_by_id.get(operation_id)
        if not operation:
            return JsonResponse({"error": f"Operation {operation_id} not found"}, status=404)

        try:
            auth_service = custom_action.get_auth_service()
            headers = auth_service.get_auth_headers() if auth_service else {}
            result = _call_action_operation(custom_action.server_url, operation, params, path_params, headers)

            is_health_endpoint = operation.path == custom_action.healthcheck_path
            server_was_down_previously = custom_action.health_status in [
                HealthCheckStatus.DOWN,
                HealthCheckStatus.UNKNOWN,
            ]
            server_is_healthy_now = 200 <= result["status_code"] < 300
            # Only update health status from down→up here; down transitions are managed
            # by the dedicated health check task so the tester doesn't clobber its state.
            if is_health_endpoint and server_was_down_previously and server_is_healthy_now:
                custom_action.health_status = HealthCheckStatus.UP
                custom_action.save(update_fields=["health_status"])

            return JsonResponse(result)

        except (ValueError, ServiceProviderConfigError) as e:
            return JsonResponse({"error": str(e)}, status=400)
        except httpx.RequestError as e:
            return JsonResponse({"error": f"Request failed: {e!s}"}, status=500)
        except Exception:
            logger.exception("Unexpected error testing endpoint pk=%s", pk)
            return JsonResponse({"error": "An unexpected error occurred"}, status=500)
