import csv
import json
import logging
from datetime import timedelta
from functools import cached_property
from io import StringIO
from itertools import islice

from django.contrib import messages
from django.contrib.auth.decorators import permission_required
from django.contrib.auth.mixins import PermissionRequiredMixin
from django.db.models import Count, OuterRef, Subquery
from django.db.models.functions import Coalesce
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape
from django.utils.http import content_disposition_header  # ty: ignore[missing-module-member]
from django.utils.translation import gettext as _
from django.views import View
from django.views.decorators.http import require_http_methods, require_POST
from django.views.generic import CreateView, TemplateView, UpdateView
from django_htmx.http import reswap, retarget
from django_tables2 import LazyPaginator, SingleTableView

from apps.annotations.prefetch import attach_chat_tagged_items
from apps.chat.models import ChatMessage
from apps.evaluations.breadcrumbs import datasets_crumbs
from apps.evaluations.dataset_clone import (
    dispatch_clone_task,
    mark_dataset_pending,
    resolve_sessions_to_clone,
)
from apps.evaluations.evaluation_messages import make_evaluation_messages_from_sessions
from apps.evaluations.exceptions import InFlightRunsError
from apps.evaluations.forms import (
    EvaluationDatasetEditForm,
    EvaluationDatasetForm,
    ImportFromAnnotationQueueForm,
)
from apps.evaluations.models import (
    DatasetCreationStatus,
    EvaluationDataset,
    EvaluationMessage,
    EvaluationMessageContent,
    EvaluationMode,
)
from apps.evaluations.session_selection import resolve_dataset_available_sessions
from apps.evaluations.tables import (
    DatasetAutoPopulationRuleTable,
    DatasetMessagesTable,
    EvaluationDatasetTable,
    EvaluationSessionsSelectionTable,
)
from apps.evaluations.tasks import (
    create_dataset_from_sessions_task,
    update_dataset_from_csv_task,
)
from apps.evaluations.utils import (
    generate_csv_column_suggestions,
    normalize_json_quotes,
    parse_history_text,
)
from apps.experiments.filters import (
    ExperimentSessionFilter,
    get_filter_context_data,
)
from apps.experiments.models import ExperimentSession
from apps.files.models import File, FilePurpose
from apps.filters.models import FilterSet
from apps.teams.decorators import login_and_team_required
from apps.teams.mixins import LoginAndTeamRequiredMixin
from apps.utils.csv_export import neutralize_csv_formula
from apps.utils.tables import render_first_table_row
from apps.web.dynamic_filters.datastructures import FilterParams
from apps.web.waf import WafRule, waf_allow

logger = logging.getLogger("ocs.evaluations")


class DatasetHome(LoginAndTeamRequiredMixin, PermissionRequiredMixin, TemplateView):
    permission_required = "evaluations.view_evaluationdataset"
    template_name = "generic/object_home.html"

    def get_context_data(self, team_slug: str, **kwargs):  # ty: ignore[incompatible-method-override]
        return {
            "active_tab": "evaluation_datasets",
            "title": "Datasets",
            "page_title": "Datasets",
            "new_object_url": reverse("evaluations:dataset_new", args=[team_slug]),
            "table_url": reverse("evaluations:dataset_table", args=[team_slug]),
        }


class DatasetTableView(PermissionRequiredMixin, SingleTableView):  # ty: ignore[lost-keyword-for-regular-parameter]
    permission_required = "evaluations.view_evaluationdataset"
    model = EvaluationDataset
    table_class = EvaluationDatasetTable
    template_name = "table/single_table.html"

    def get_queryset(self):
        return (
            EvaluationDataset.objects.filter(team=self.request.team)
            .annotate(message_count=Count("messages"))
            .order_by("-created_at")
        )


class EditDataset(LoginAndTeamRequiredMixin, PermissionRequiredMixin, UpdateView):
    permission_required = "evaluations.change_evaluationdataset"
    model = EvaluationDataset
    form_class = EvaluationDatasetEditForm
    template_name = "evaluations/dataset_edit.html"
    extra_context = {
        "title": "Update Dataset",
        "page_title": "Update Dataset",
        "button_text": "Update",
        "active_tab": "evaluation_datasets",
    }

    def get_queryset(self):
        return EvaluationDataset.objects.filter(team=self.request.team)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["team"] = self.request.team
        kwargs["filter_params"] = ExperimentSessionFilter.restrict_params(
            FilterParams.from_request(self.request), self.request.user
        )
        kwargs["timezone"] = self.request.session.get("detected_tz", None)
        return kwargs

    def _get_filter_context_data(self):
        table_url = (
            reverse("evaluations:dataset_sessions_selection_list", args=[self.request.team.slug])
            + f"?dataset_id={self.object.pk}"
        )
        return get_filter_context_data(
            self.request.team,
            ExperimentSessionFilter.columns(self.request.team, user=self.request.user),
            filter_class=ExperimentSessionFilter,
            table_url=table_url,
            table_container_id="sessions-table",
            table_type=FilterSet.TableType.DATASETS,
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(self._get_filter_context_data())
        context["breadcrumbs"] = [*datasets_crumbs(self.request.team.slug), (self.object.name, None)]
        context["celery_job_id"] = self.object.job_id
        context["auto_population_rules_table"] = DatasetAutoPopulationRuleTable(
            self.object.auto_population_rules.select_related("source_experiment"),
            request=self.request,
        )
        return context

    def form_valid(self, form):
        response = super().form_valid(form)
        messages.success(self.request, "Dataset updated successfully!")
        return response

    def get_success_url(self):
        return reverse("evaluations:dataset_edit", args=[self.request.team.slug, self.object.pk])


class DeleteDataset(LoginAndTeamRequiredMixin, PermissionRequiredMixin, View):
    permission_required = "evaluations.delete_evaluationdataset"

    def delete(self, request, team_slug: str, pk: int):
        """Handle AJAX delete requests."""
        dataset = get_object_or_404(EvaluationDataset, team=request.team, pk=pk)
        try:
            dataset.delete()
        except InFlightRunsError as e:
            return HttpResponse(", ".join(e.messages), status=409)
        return HttpResponse(status=200)


@waf_allow(WafRule.SizeRestrictions_BODY)
class CreateDataset(LoginAndTeamRequiredMixin, PermissionRequiredMixin, CreateView):
    permission_required = "evaluations.add_evaluationdataset"
    template_name = "evaluations/dataset_create_form.html"
    model = EvaluationDataset
    form_class = EvaluationDatasetForm
    extra_context = {
        "title": "Create Dataset",
        "page_title": "Create Dataset",
        "button_text": "Create Dataset",
        "active_tab": "evaluation_datasets",
        "form_attrs": {"id": "dataset-create-form"},
    }

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["team"] = self.request.team
        kwargs["user"] = self.request.user

        # The filter widget rewrites the URL, so a POST to this page carries the filters in its
        # query string — but the form also replicates them as hidden inputs, and those win when
        # present. "All matching filters" resolves the filter server-side, and reading it from the
        # POST body keeps that resolution from silently widening to the whole team if the query
        # string is ever lost (the same bug the Add Sessions view was fixed for).
        if self.request.method == "POST" and any(key.startswith("f_") for key in self.request.POST):
            filter_params = FilterParams(self.request.POST)
        else:
            filter_params = FilterParams.from_request(self.request)
        kwargs["filter_params"] = ExperimentSessionFilter.restrict_params(filter_params, self.request.user)
        kwargs["timezone"] = self.request.session.get("detected_tz", None)

        return kwargs

    def get_initial(self):
        """Support filters from experiment session list via URL parameters.

        Arriving with explicit filters selects the "all matching filters" scope rather than
        pre-filling every matching session id: that hidden input reached ~390 KB of UUIDs at 10k
        sessions (and a POST body that size is rejected by the WAF), and the filter is resolved
        server-side at save time anyway. New-format filters use the f_/op_ prefixes, matching
        FilterParams.from_request; anything else means no filters were applied deliberately.
        """
        initial = super().get_initial()
        if any(key.startswith("f_") for key in self.request.GET):
            initial["session_scope"] = "all_matching"
        return initial

    def _get_filter_context_data(self):
        table_url = reverse("evaluations:dataset_sessions_selection_list", args=[self.request.team.slug])
        return get_filter_context_data(
            self.request.team,
            columns=ExperimentSessionFilter.columns(self.request.team, user=self.request.user),
            filter_class=ExperimentSessionFilter,
            table_url=table_url,
            table_container_id="sessions-table",
            table_type=FilterSet.TableType.DATASETS,
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(self._get_filter_context_data())
        context["breadcrumbs"] = [*datasets_crumbs(self.request.team.slug), (_("Create"), None)]
        return context

    def get_success_url(self):
        return reverse("evaluations:dataset_edit", args=[self.request.team.slug, self.object.pk])

    def form_valid(self, form):
        form.instance.team = self.request.team
        form.instance.created_by = self.request.user
        response = super().form_valid(form)

        mode = form.cleaned_data.get("mode")
        if mode == "manual":
            messages.success(self.request, "Dataset created successfully!")
        else:
            messages.success(self.request, "Dataset created! Messages are being created in the background.")

        return response


class ChatTagPrefetchTableMixin:
    def get_table(self, **kwargs):
        table = super().get_table(**kwargs)
        if getattr(table, "page", None) is not None:
            attach_chat_tagged_items(table.page.object_list)
        return table


class DatasetSessionsSelectionTableView(
    ChatTagPrefetchTableMixin, LoginAndTeamRequiredMixin, PermissionRequiredMixin, SingleTableView
):  # ty: ignore[lost-keyword-for-regular-parameter]
    """Table view for selecting sessions to create a dataset from."""

    model = ExperimentSession
    table_class = EvaluationSessionsSelectionTable
    template_name = "table/single_table_lazy_pagination.html"
    permission_required = "experiments.view_experimentsession"
    paginator_class = LazyPaginator

    def get_queryset(self):
        queryset = get_base_session_queryset(self.request)
        queryset = queryset.annotate(message_count=Coalesce(Count("chat__messages", distinct=True), 0))
        return queryset.select_related("team", "participant__user", "chat", "experiment").order_by("experiment__name")


def get_base_session_queryset(request):
    """Returns a queryset with filtering applied but without any annotations or related model selection."""
    dataset_id = request.GET.get("dataset_id")
    if dataset_id:
        try:
            dataset_id = int(dataset_id)
        except (TypeError, ValueError):
            logger.warning("Ignoring non-integer dataset_id %r on session selection endpoint", dataset_id)
            dataset_id = None
    else:
        dataset_id = None

    return resolve_dataset_available_sessions(
        request.team,
        filter_params=ExperimentSessionFilter.restrict_params(FilterParams.from_request(request), request.user),
        dataset_id=dataset_id,
        timezone=request.session.get("detected_tz", None),
    )


@login_and_team_required
@permission_required("experiments.view_experimentsession")
def dataset_sessions_selection_count(request, team_slug: str):
    """Return how many sessions match the current filters, for the create form's scope toggle.

    Deliberately a count and not the ids: this is re-fetched on every filter change, and the
    id list it replaced was ~390 KB of UUIDs at 10k sessions.
    """
    return JsonResponse({"total": get_base_session_queryset(request).count()})


class DatasetMessagesTableView(LoginAndTeamRequiredMixin, PermissionRequiredMixin, SingleTableView):  # ty: ignore[lost-keyword-for-regular-parameter]
    """Table view for dataset messages with pagination."""

    model = EvaluationMessage
    table_class = DatasetMessagesTable
    table_pagination = {"per_page": 10}
    template_name = "evaluations/dataset_messages_table.html"
    permission_required = "evaluations.view_evaluationdataset"

    @cached_property
    def dataset(self):
        return get_object_or_404(EvaluationDataset, id=self.kwargs["dataset_id"], team=self.request.team)

    def get_queryset(self):
        dataset = self.dataset
        return EvaluationMessage.objects.filter(evaluationdataset=dataset).order_by("id")

    def get_highlight_message_id(self):
        """Extract and validate the message_id query parameter for highlighting."""
        try:
            return int(self.request.GET.get("message_id"))
        except (ValueError, TypeError):
            return None

    def get_table_pagination(self, table):
        """Configure pagination and calculate page for highlighted message."""
        highlight_message_id = self.get_highlight_message_id()
        page_size = self.table_pagination.get("per_page", 10)
        pagination_config = dict(self.table_pagination)

        # On first load with highlight, calculate which page contains the message
        if highlight_message_id and not self.request.GET.get("page"):
            queryset = self.get_queryset()
            messages_before = queryset.filter(id__lt=highlight_message_id).count()

            # Calculate which page contains this message and add to pagination config
            calculated_page = (messages_before // page_size) + 1
            pagination_config["page"] = calculated_page

        return pagination_config

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["highlight_message_id"] = self.get_highlight_message_id()
        context["evaluation_mode"] = self.dataset.evaluation_mode
        return context

    def get_table_kwargs(self):
        kwargs = super().get_table_kwargs()
        kwargs["highlight_message_id"] = self.get_highlight_message_id()
        kwargs["dataset_id"] = self.kwargs["dataset_id"]
        kwargs["evaluation_mode"] = self.dataset.evaluation_mode
        return kwargs


@login_and_team_required
@require_POST
def add_message_to_dataset(request, team_slug: str, dataset_id: int):
    """Add a new message pair to an existing dataset and return updated table."""
    try:
        dataset = get_object_or_404(EvaluationDataset, id=dataset_id, team=request.team)

        # Clear any previous error states when manually adding a message
        if dataset.is_failed or dataset.error_message:
            dataset.error_message = ""
            dataset.status = DatasetCreationStatus.COMPLETED
            dataset.save(update_fields=["error_message", "status"])

        form_data = _get_message_form_data(request)
        errors, data = _get_message_data_and_errors(form_data)
        if errors:
            message = "Errors:\n" + "\n".join([f"{key}: {value}" for key, value in errors.items()])
            return HttpResponse(escape(message), status=400)

        message = EvaluationMessage.objects.create(**data, metadata={"created_mode": "manual"})

        dataset.messages.add(message)

        table_view = DatasetMessagesTableView()
        table_view.request = request
        table_view.kwargs = {"dataset_id": dataset_id}

        queryset = table_view.get_queryset()
        table = table_view.table_class(
            queryset, dataset_id=dataset_id, evaluation_mode=dataset.evaluation_mode, request=request
        )

        return render(request, "table/single_table.html", {"table": table})

    except Exception:
        return HttpResponse("An unknown error ocurred", status=500)


@login_and_team_required
def edit_message_modal(request, team_slug, message_id):
    """Serve the edit modal content with message data"""
    message = get_object_or_404(EvaluationMessage, id=message_id, evaluationdataset__team=request.team)

    # Prepare form data
    form_data = {
        "human": message.input.get("content", ""),
        "ai": message.output.get("content", ""),
        "context": json.dumps(message.context, indent=2) if message.context else "{}",
        "participant_data": json.dumps(message.participant_data, indent=2) if message.participant_data else "{}",
        "session_state": json.dumps(message.session_state, indent=2) if message.session_state else "{}",
        "history_text": message.full_history,
    }

    update_url = reverse("evaluations:update_message", args=[team_slug, message_id])

    return render(
        request,
        "evaluations/edit_message_modal_content.html",
        {
            "message": message,
            "form_data": form_data,
            "update_url": update_url,
        },
    )


@login_and_team_required
@require_POST
def update_message(request, team_slug, message_id):
    """Handle form submission to update message"""
    message = get_object_or_404(EvaluationMessage, id=message_id, evaluationdataset__team=request.team)
    form_data = _get_message_form_data(request)
    errors, data = _get_message_data_and_errors(form_data)

    if errors:
        update_url = reverse("evaluations:update_message", args=[team_slug, message_id])
        return render(
            request,
            "evaluations/edit_message_modal_content.html",
            {
                "message": message,
                "form_data": form_data,
                "update_url": update_url,
                "errors": errors,
            },
            status=200,
        )

    # Update the message
    for attr, val in data.items():
        setattr(message, attr, val)
    message.input_chat_message = None
    message.expected_output_chat_message = None
    message.session = None
    message.metadata = message.metadata or {}
    message.metadata["session_id"] = None
    message.metadata["experiment_id"] = None
    message.save()

    dataset = message.evaluationdataset_set.first()
    if dataset:
        table = DatasetMessagesTable(
            data=[message], dataset_id=dataset.id, evaluation_mode=dataset.evaluation_mode, request=request
        )
        response = render_first_table_row(request, table)
        # Change target to the table row for successful updates
        response = retarget(response, f"#record-{message_id}")
        return reswap(response, "outerHTML")
    return HttpResponse("", status=200)


def _get_message_data_and_errors(form_data: dict) -> tuple[dict, dict]:
    errors = {}
    if not form_data["human"]:
        errors["human"] = "Human message is required"
    if not form_data["ai"]:
        errors["ai"] = "AI message is required"

    def _get_json_var(name):
        json_val = form_data[name]
        if json_val.strip():
            try:
                return json.loads(json_val)
            except json.JSONDecodeError:
                errors[name] = "Invalid JSON format"
                return None
        else:
            return {}

    context = _get_json_var("context")
    participant_data = _get_json_var("participant_data")
    session_state = _get_json_var("session_state")

    # Parse history text if provided
    history_data = []
    if form_data["history_text"]:
        try:
            history_data = parse_history_text(form_data["history_text"])
        except Exception:
            errors["history_text"] = "Invalid history format"

    if errors:
        return errors, {}

    return errors, {
        "input": EvaluationMessageContent(content=form_data["human"], role="human").model_dump(),
        "output": EvaluationMessageContent(content=form_data["ai"], role="ai").model_dump(),
        "context": context,
        "participant_data": participant_data,
        "session_state": session_state,
        "history": history_data,
    }


def _get_message_form_data(request) -> dict:
    return {
        "human": request.POST.get("human_message", "").strip(),
        "ai": request.POST.get("ai_message", "").strip(),
        "history_text": request.POST.get("history_text", "").strip(),
        "context": request.POST.get("context", "{}"),
        "participant_data": request.POST.get("participant_data", "{}"),
        "session_state": request.POST.get("session_state", "{}"),
    }


@login_and_team_required
@require_http_methods(["DELETE"])
def delete_message(request, team_slug, message_id):
    """Delete a message from the dataset"""
    message = get_object_or_404(EvaluationMessage, id=message_id, evaluationdataset__team=request.team)
    try:
        message.delete()
    except InFlightRunsError as e:
        return HttpResponse(", ".join(e.messages), status=409)
    return HttpResponse("", status=200)


@waf_allow(WafRule.SizeRestrictions_BODY)
@login_and_team_required
@require_POST
def parse_csv_columns(request, team_slug: str):
    """Parse uploaded CSV, save to File model, and return column names and sample data."""
    try:
        csv_file = request.FILES.get("csv_file")
        if not csv_file:
            return JsonResponse({"error": "No CSV file provided"}, status=400)

        file_content = csv_file.read().decode("utf-8")
        csv_reader = csv.DictReader(StringIO(file_content))
        columns = csv_reader.fieldnames or []

        sample_rows = list(islice(csv_reader, 3))

        # This is for proper display in the sample
        for row in sample_rows:
            for key, value in row.items():
                if isinstance(value, str):
                    value_stripped = value.strip()
                    if value_stripped.startswith(("{", "[")):
                        row[key] = normalize_json_quotes(value)

        total_rows = len(sample_rows) + sum(1 for _ in csv_reader)

        suggestions = generate_csv_column_suggestions(columns)

        csv_file.seek(0)
        file_instance = File.create(
            filename=csv_file.name,
            file_obj=csv_file,
            team_id=request.team.id,
            metadata={
                "upload_timestamp": timezone.now().isoformat(),
            },
            purpose=FilePurpose.EVALUATION_DATASET,
            expiry_date=timezone.now() + timedelta(days=3),
        )

        return JsonResponse(
            {
                "columns": columns,
                "sample_rows": sample_rows,
                "file_id": file_instance.id,
                "total_rows": total_rows,
                "suggestions": suggestions,
            }
        )

    except Exception:
        logger.warning("Error parsing CSV")
        return JsonResponse({"error": "An error occurred while parsing the CSV file."}, status=400)


def _serialize_value(value):
    """Serialize a value to string, converting dicts/lists to JSON."""
    if isinstance(value, dict | list):
        return json.dumps(value)
    return str(value) if value is not None else ""


def _dataset_csv_row(message, context_keys, participant_data_keys, session_state_keys):
    """Build one formula-guarded CSV row for a dataset message."""
    values = [
        message.input.get("content", ""),
        message.output.get("content", ""),
    ]

    for key in context_keys:
        value = message.context.get(key, "") if message.context else ""
        values.append(_serialize_value(value))

    for key in participant_data_keys:
        value = message.participant_data.get(key, "") if message.participant_data else ""
        values.append(_serialize_value(value))

    for key in session_state_keys:
        value = message.session_state.get(key, "") if message.session_state else ""
        values.append(_serialize_value(value))

    values.append(message.full_history)
    return [message.id, *(neutralize_csv_formula(value) for value in values)]


@login_and_team_required
def download_dataset_csv(request, team_slug: str, pk: int):
    """Download dataset as CSV with expanded context and metadata columns."""
    dataset = get_object_or_404(EvaluationDataset, id=pk, team=request.team)

    filename = f"{dataset.name}_dataset.csv"
    messages = dataset.messages.order_by("id").all()
    if not messages:
        # Return empty CSV with headers
        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = content_disposition_header(True, filename)
        writer = csv.writer(response)
        writer.writerow(["id", "input_content", "output_content", "history"])
        return response

    context_keys = {key for message in messages if message.context for key in message.context}
    participant_data_keys = {
        key for message in messages if message.participant_data for key in message.participant_data
    }
    session_state_keys = {key for message in messages if message.session_state for key in message.session_state}

    context_keys = sorted(context_keys)
    participant_data_keys = sorted(participant_data_keys)
    session_state_keys = sorted(session_state_keys)

    headers = ["id", "input_content", "output_content"]
    headers.extend([f"context.{key}" for key in context_keys])
    headers.extend([f"participant_data.{key}" for key in participant_data_keys])
    headers.extend([f"session_state.{key}" for key in session_state_keys])
    headers.append("history")

    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = content_disposition_header(True, filename)
    writer = csv.writer(response)

    writer.writerow(headers)

    for message in messages:
        writer.writerow(_dataset_csv_row(message, context_keys, participant_data_keys, session_state_keys))

    return response


@login_and_team_required
@require_POST
def upload_dataset_csv(request, team_slug: str, pk: int):
    """Upload CSV to update an existing dataset"""
    dataset = get_object_or_404(EvaluationDataset, id=pk, team=request.team)

    try:
        csv_file = request.FILES.get("csv_file")
        if not csv_file:
            return JsonResponse({"error": "No CSV file provided"}, status=400)

        # Save the CSV file to the Files model for processing
        file_instance = File.create(
            filename=csv_file.name,
            file_obj=csv_file,
            team_id=request.team.id,
            metadata={
                "upload_timestamp": timezone.now().isoformat(),
                "dataset_id": dataset.id,
            },
            purpose=FilePurpose.EVALUATION_DATASET,
            expiry_date=timezone.now() + timedelta(days=3),
        )

        task = update_dataset_from_csv_task.delay(dataset.id, file_instance.id, request.team.id)
        return JsonResponse({"success": True, "task_id": task.id})

    except Exception as e:
        logger.error(f"Error starting CSV upload for dataset {dataset.id}: {e!s}")
        return JsonResponse({"error": "An error occurred while starting the CSV upload"}, status=500)


class AddMessageToDatasetView(LoginAndTeamRequiredMixin, PermissionRequiredMixin, TemplateView):
    permission_required = "documents.change_documentsource"
    template_name = "experiments/components/add_to_dataset_modal.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["datasets"] = EvaluationDataset.objects.filter(team=self.request.team)
        context["session_id"] = self.kwargs.get("session_id")
        return context

    def post(self, request, team_slug: str, session_id: str):
        message_id = request.POST["message_id"]
        dataset = get_object_or_404(EvaluationDataset, id=request.POST["dataset"], team=request.team)

        if not ChatMessage.objects.filter(id=message_id, chat__experiment_session__team=request.team).exists():
            messages.error(request, "Invalid message selected.")
            return HttpResponse(status=400)

        eval_messages = make_evaluation_messages_from_sessions({str(session_id): [int(message_id)]})
        if not eval_messages:
            messages.error(request, "No valid messages found to add to dataset.")
            return HttpResponse(status=400)

        EvaluationMessage.objects.bulk_create(eval_messages)
        dataset.messages.add(*eval_messages)

        messages.success(request, "Messages added to dataset successfully.")
        return HttpResponse(status=204)


class ImportFromAnnotationQueue(LoginAndTeamRequiredMixin, PermissionRequiredMixin, View):
    """Import sessions from an annotation queue into an existing dataset.

    Only available for session-mode datasets. The underlying task is idempotent —
    sessions already present in the dataset are skipped.
    """

    permission_required = "evaluations.change_evaluationdataset"

    def _get_dataset(self, request, pk):
        return get_object_or_404(
            EvaluationDataset,
            id=pk,
            team=request.team,
            evaluation_mode=EvaluationMode.SESSION,
        )

    def _render_form(self, request, dataset, form):
        return render(
            request,
            "evaluations/import_from_annotation_queue.html",
            {
                "dataset": dataset,
                "form": form,
                "active_tab": "evaluation_datasets",
                "breadcrumbs": [
                    *datasets_crumbs(request.team.slug, dataset),
                    (_("Import from Annotation Queue"), None),
                ],
            },
        )

    def get(self, request, team_slug: str, pk: int):
        dataset = self._get_dataset(request, pk)
        form = ImportFromAnnotationQueueForm(team=request.team, user=request.user)
        return self._render_form(request, dataset, form)

    def post(self, request, team_slug: str, pk: int):
        dataset = self._get_dataset(request, pk)
        form = ImportFromAnnotationQueueForm(request.POST, team=request.team, user=request.user)
        if not form.is_valid():
            return self._render_form(request, dataset, form)

        queue = form.cleaned_data["queue"]
        session_external_ids = form.cleaned_data["session_external_ids"]

        # Clear any prior error state before starting the new job.
        if dataset.is_failed or dataset.error_message:
            dataset.error_message = ""
        dataset.status = DatasetCreationStatus.PENDING
        dataset.save(update_fields=["status", "error_message"])

        try:
            task = create_dataset_from_sessions_task.delay(
                dataset.id,
                request.team.id,
                session_external_ids,
            )
        except Exception:
            logger.exception(
                "Failed to enqueue import from annotation queue",
                extra={"dataset_id": dataset.id, "queue_id": queue.id, "team_id": request.team.id},
            )
            dataset.status = DatasetCreationStatus.FAILED
            dataset.error_message = "Could not start the import job. Please try again."
            dataset.save(update_fields=["status", "error_message"])
            messages.error(request, "Could not start import job. Please try again.")
            return redirect("evaluations:dataset_edit", team_slug=team_slug, pk=pk)

        dataset.job_id = task.id
        dataset.save(update_fields=["job_id"])

        messages.success(
            request,
            f'Importing {len(session_external_ids)} session(s) from "{queue.name}". Duplicates will be skipped.',
        )
        return redirect("evaluations:dataset_edit", team_slug=team_slug, pk=pk)


def _get_dataset_available_sessions(request, dataset_pk, filter_params=None):
    """Return filtered team sessions excluding those already in the dataset."""
    if filter_params is None:
        filter_params = FilterParams.from_request(request)
    return resolve_dataset_available_sessions(
        request.team,
        filter_params=ExperimentSessionFilter.restrict_params(filter_params, request.user),
        dataset_id=dataset_pk,
        timezone=request.session.get("detected_tz", None),
    )


@login_and_team_required
@permission_required("experiments.view_experimentsession")
def dataset_sessions_count(request, team_slug: str, pk: int):
    """Return count of available sessions (not already in dataset) matching current filters."""
    get_object_or_404(EvaluationDataset, id=pk, team=request.team)
    count = _get_dataset_available_sessions(request, pk).count()
    return JsonResponse({"total": count})


class EvalDatasetSessionsTableView(
    ChatTagPrefetchTableMixin, LoginAndTeamRequiredMixin, PermissionRequiredMixin, SingleTableView
):  # ty: ignore[lost-keyword-for-regular-parameter]
    """Paginated session table for the 'Add sessions' sub-page."""

    model = ExperimentSession
    table_class = EvaluationSessionsSelectionTable
    template_name = "table/single_table_lazy_pagination.html"
    permission_required = "experiments.view_experimentsession"
    paginator_class = LazyPaginator

    def get_queryset(self):
        # 404 if the dataset isn't in this team (the helper below is team-scoped but
        # wouldn't otherwise reject an unknown/foreign dataset id).
        get_object_or_404(EvaluationDataset, id=self.kwargs["pk"], team=self.request.team)
        qs = _get_dataset_available_sessions(self.request, self.kwargs["pk"])
        msg_count_sq = (
            ChatMessage.objects.filter(chat=OuterRef("chat")).values("chat").annotate(c=Count("id")).values("c")
        )
        return (
            qs.annotate(message_count=Coalesce(Subquery(msg_count_sq), 0))
            .select_related("team", "participant__user", "chat", "experiment")
            .order_by("-last_activity_at")
        )


@waf_allow(WafRule.SizeRestrictions_BODY)
class EvalDatasetAddSessionsView(LoginAndTeamRequiredMixin, PermissionRequiredMixin, View):
    """Dedicated sub-page to add sessions to an existing dataset (clone mode).

    'selected' mode posts one UUID per hand-picked session, which outgrows the WAF's default body
    size limit at a few hundred rows — hence the decorator. NOTE: it only registers the view; the
    generated regexes still have to be pasted into the ocs-deploy waf module (see
    apps/web/management/commands/export_waf_allow_list.py) for the exception to take effect.
    """

    permission_required = "evaluations.change_evaluationdataset"

    def _get_dataset(self, request, pk):
        return get_object_or_404(EvaluationDataset, id=pk, team=request.team)

    def get(self, request, team_slug: str, pk: int):
        dataset = self._get_dataset(request, pk)
        table_url = reverse("evaluations:dataset_add_sessions_table", args=[team_slug, pk])
        count_url = reverse("evaluations:dataset_sessions_count", args=[team_slug, pk])
        filter_context = get_filter_context_data(
            request.team,
            columns=ExperimentSessionFilter.columns(request.team, user=request.user),
            filter_class=ExperimentSessionFilter,
            table_url=table_url,
            table_container_id="sessions-table",
            table_type=FilterSet.TableType.DATASETS,
        )
        return render(
            request,
            "evaluations/add_sessions.html",
            {
                "dataset": dataset,
                "sessions_count_url": count_url,
                "active_tab": "evaluation_datasets",
                "breadcrumbs": [*datasets_crumbs(team_slug, dataset), (_("Add Sessions"), None)],
                **filter_context,
            },
        )

    def post(self, request, team_slug: str, pk: int):
        dataset = self._get_dataset(request, pk)
        # Filter params are submitted in the POST body (the form replicates them as
        # hidden inputs), not the query string, so build FilterParams from request.POST.
        filter_params = ExperimentSessionFilter.restrict_params(FilterParams(request.POST), request.user)
        filter_query = filter_params.to_query()
        base_qs = _get_dataset_available_sessions(request, pk, filter_params=filter_params)
        selection = resolve_sessions_to_clone(
            mode=request.POST.get("mode", "selected"),
            post_data=request.POST,
            base_qs=base_qs,
            team=request.team,
            filter_query=filter_query,
        )
        if not selection.count:
            messages.error(request, "No sessions selected.")
            return redirect("evaluations:dataset_add_sessions", team_slug=team_slug, pk=pk)

        mark_dataset_pending(dataset)
        task = dispatch_clone_task(
            dataset=dataset,
            selection=selection,
            message_scope=request.POST.get("message_scope", "all"),
            filter_query=filter_query,
            timezone=request.session.get("detected_tz", None),
        )
        dataset.job_id = task.id
        dataset.save(update_fields=["job_id"])
        messages.success(
            request,
            f"Adding {selection.count} session(s) to dataset. This may take a moment.",
        )
        return redirect("evaluations:dataset_edit", team_slug=team_slug, pk=pk)
