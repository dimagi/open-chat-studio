import inspect
import json
from functools import lru_cache

from django.contrib.auth.mixins import PermissionRequiredMixin
from django.db import transaction
from django.db.models import Count, Exists, OuterRef, ProtectedError, QuerySet
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.generic import CreateView, TemplateView, UpdateView, View
from django_tables2 import SingleTableView

from apps.annotations.models import Tag
from apps.evaluations import evaluators
from apps.evaluations.breadcrumbs import evaluators_crumbs
from apps.evaluations.const import (
    EVALUATOR_PROMPT_VARIABLES,
    evaluator_prompt_variable_hints,
    evaluator_prompt_variable_names,
)
from apps.evaluations.evaluator_copy import copy_evaluator
from apps.evaluations.exceptions import InFlightRunsError
from apps.evaluations.forms import EvaluatorForm, EvaluatorTagRuleFormSet
from apps.evaluations.models import EvaluationResult, EvaluationRunAggregate, Evaluator
from apps.evaluations.tables import EvaluatorTable
from apps.service_providers.models import LlmProvider, LlmProviderModel
from apps.service_providers.utils import get_first_llm_provider_by_team, get_first_llm_provider_model
from apps.teams.mixins import LoginAndTeamRequiredMixin
from apps.utils.schema_utils import collapse_optional_types, resolve_references
from apps.utils.tables import render_table_row
from apps.web.waf import WafRule, waf_allow


def annotated_evaluators(team) -> QuerySet[Evaluator]:
    """This team's evaluators annotated with run history and config membership for the table."""
    return Evaluator.objects.filter(team=team).annotate(
        has_history=Exists(EvaluationResult.objects.filter(evaluator=OuterRef("pk")))
        | Exists(EvaluationRunAggregate.objects.filter(evaluator=OuterRef("pk"))),
        config_count=Count("evaluationconfig", distinct=True),
    )


class EvaluatorHome(LoginAndTeamRequiredMixin, PermissionRequiredMixin, TemplateView):
    permission_required = "evaluations.view_evaluator"
    template_name = "generic/object_home.html"

    def get_context_data(self, team_slug: str, **kwargs):  # ty: ignore[incompatible-method-override]
        return {
            "active_tab": "evaluators",
            "title": "Evaluators",
            "page_title": "Evaluators",
            "new_object_url": reverse("evaluations:evaluator_new", args=[team_slug]),
            "table_url": reverse("evaluations:evaluator_table", args=[team_slug]),
        }


class EvaluatorTableView(PermissionRequiredMixin, SingleTableView):  # ty: ignore[lost-keyword-for-regular-parameter]
    permission_required = "evaluations.view_evaluator"
    model = Evaluator
    table_class = EvaluatorTable
    template_name = "table/single_table.html"

    def get_queryset(self):
        """Return this team's evaluators annotated with run history and config membership for the table."""
        return annotated_evaluators(self.request.team)


class EvaluatorFormsetMixin:
    """Shared formset plumbing for Create/Edit evaluator views."""

    def _build_tag_rule_formset(self, instance, data=None):
        return EvaluatorTagRuleFormSet(
            data=data,
            instance=instance,
            team=self.request.team,
            output_schema=(instance.params or {}).get("output_schema", {}) if instance else {},
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if "tag_rule_formset" not in context:
            context["tag_rule_formset"] = self._build_tag_rule_formset(context.get("object"))
        context["available_tags"] = list(
            Tag.objects.filter(team=self.request.team, is_system_tag=False)
            .order_by("name")
            .values_list("name", flat=True)
        )
        return context

    def post(self, request, *args, **kwargs):
        self.object = self.get_object_or_none()

        initial_instance = self.object or Evaluator(team=request.team)
        form = self.get_form()

        if form.is_valid():
            evaluator = form.save(commit=False)
            evaluator.team = request.team
            # Re-bind formset against the pending-save evaluator so nested validation has team + schema.
            formset = EvaluatorTagRuleFormSet(
                data=request.POST,
                instance=evaluator,
                team=request.team,
                output_schema=(form.cleaned_data.get("params") or {}).get("output_schema", {}),
            )
            if formset.is_valid():
                with transaction.atomic():
                    evaluator.save()
                    formset.instance = evaluator
                    formset.save()
                return redirect(self.get_success_url())
        else:
            # Rebuild against the user's submitted output_schema (best effort) so
            # per-row tag-rule errors reference the new schema, not the stored one.
            formset = EvaluatorTagRuleFormSet(
                data=request.POST,
                instance=initial_instance,
                team=request.team,
                output_schema=_submitted_output_schema(form, initial_instance),
            )
            formset.is_valid()  # surface errors in the template

        return self.render_to_response(self.get_context_data(form=form, tag_rule_formset=formset))

    def get_object_or_none(self):
        return None

    def _get_evaluator_form_context(self, form):
        llm_providers = list(
            LlmProvider.objects.filter(team=self.request.team).text_generating().values("id", "name", "type")
        )
        llm_provider_models = list(LlmProviderModel.objects.for_team(self.request.team).chat())
        return {
            "evaluator_schemas": _evaluator_schemas(),
            "parameter_values": _evaluator_parameter_values(self.request.team, llm_providers, llm_provider_models),
            "llm_provider_selection": _initial_llm_provider_selection(form, self.request.team),
            # Both modes up front: the form switches between them client-side.
            "prompt_variables_by_mode": {
                mode: {
                    "autocomplete": evaluator_prompt_variable_names(mode),
                    "hints": evaluator_prompt_variable_hints(mode),
                }
                for mode in EVALUATOR_PROMPT_VARIABLES
            },
        }


@waf_allow(WafRule.SizeRestrictions_BODY)
class CreateEvaluator(LoginAndTeamRequiredMixin, PermissionRequiredMixin, EvaluatorFormsetMixin, CreateView):
    permission_required = "evaluations.add_evaluator"
    template_name = "evaluations/evaluator_form.html"
    model = Evaluator
    form_class = EvaluatorForm
    extra_context = {
        "title": "Create Evaluator",
        "page_title": "Create Evaluator",
        "button_text": "Create",
        "active_tab": "evaluators",
    }

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(self._get_evaluator_form_context(context["form"]))
        context["breadcrumbs"] = [*evaluators_crumbs(self.request.team.slug), (_("Create"), None)]
        return context

    def get_form_kwargs(self):
        return {**super().get_form_kwargs(), "team": self.request.team}

    def get_success_url(self):
        return reverse("evaluations:evaluator_home", args=[self.request.team.slug])


@waf_allow(WafRule.SizeRestrictions_BODY)
class EditEvaluator(LoginAndTeamRequiredMixin, PermissionRequiredMixin, EvaluatorFormsetMixin, UpdateView):
    permission_required = "evaluations.change_evaluator"
    model = Evaluator
    form_class = EvaluatorForm
    template_name = "evaluations/evaluator_form.html"
    extra_context = {
        "title": "Update Evaluator",
        "page_title": "Update Evaluator",
        "button_text": "Update",
        "active_tab": "evaluators",
    }

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(self._get_evaluator_form_context(context["form"]))
        context["breadcrumbs"] = [*evaluators_crumbs(self.request.team.slug), (self.object.name, None)]
        return context

    def get_queryset(self):
        return Evaluator.objects.filter(team=self.request.team)

    def get_form_kwargs(self):
        return {**super().get_form_kwargs(), "team": self.request.team}

    def get_object_or_none(self):
        return self.get_object()

    def get_success_url(self):
        return reverse("evaluations:evaluator_home", args=[self.request.team.slug])


class DeleteEvaluator(LoginAndTeamRequiredMixin, PermissionRequiredMixin, View):
    permission_required = "evaluations.delete_evaluator"

    def delete(self, request, team_slug: str, pk: int):
        """Archive the evaluator if it has history, else delete it; 409 while a related run is in flight."""
        evaluator = get_object_or_404(annotated_evaluators(request.team), pk=pk)
        try:
            archived = _delete_or_archive(evaluator)
        except InFlightRunsError as e:
            return HttpResponse(", ".join(e.messages), status=409)
        if not archived:
            return HttpResponse(status=200)
        return render_table_row(request, EvaluatorTable, evaluator)


def _delete_or_archive(evaluator: Evaluator) -> bool:
    """Archive the evaluator when it has history, else delete it; returns True when archived.

    `evaluator` carries the `has_history` annotation from `annotated_evaluators`. A result
    can still land between that check and the delete, in which case the protected foreign
    keys refuse the delete and the evaluator is archived instead.
    """
    if evaluator.has_history:
        evaluator.archive()
        return True
    try:
        evaluator.delete()
    except ProtectedError:
        evaluator.archive()
        return True
    return False


class UnarchiveEvaluator(LoginAndTeamRequiredMixin, PermissionRequiredMixin, View):
    permission_required = "evaluations.delete_evaluator"

    def post(self, request, team_slug: str, pk: int):
        """Restore an archived evaluator and return its re-rendered row."""
        evaluator = get_object_or_404(Evaluator, team=request.team, pk=pk)
        evaluator.unarchive()
        row = annotated_evaluators(request.team).get(pk=evaluator.pk)
        return render_table_row(request, EvaluatorTable, row)


class CopyEvaluator(LoginAndTeamRequiredMixin, PermissionRequiredMixin, View):
    permission_required = ("evaluations.add_evaluator", "evaluations.change_evaluator")

    def post(self, request, team_slug: str, pk: int):
        """Duplicate the evaluator and send the client to the copy's edit page."""
        source = get_object_or_404(Evaluator, team=request.team, pk=pk)
        duplicate = copy_evaluator(source)
        response = HttpResponse(status=200)
        response["HX-Redirect"] = reverse("evaluations:evaluator_edit", args=[team_slug, duplicate.id])
        return response


def _submitted_output_schema(form, instance) -> dict:
    """Best-effort output_schema from submitted params, falling back to the stored schema."""
    schema = _output_schema_from_form_params(form)
    if isinstance(schema, dict):
        return schema
    if instance and instance.pk:
        return (instance.params or {}).get("output_schema") or {}
    return {}


def _output_schema_from_form_params(form):
    """Return the submitted output_schema, or None when params can't be parsed."""
    params = getattr(form, "cleaned_data", {}).get("params")
    if isinstance(params, str):
        try:
            params = json.loads(params)
        except (TypeError, ValueError, json.JSONDecodeError):
            return None
    if not isinstance(params, dict):
        return None
    return params.get("output_schema")


@lru_cache(maxsize=1)
def _evaluator_schemas():
    """Returns schemas for all available evaluator classes."""
    schemas = []

    evaluator_classes = [
        cls
        for _, cls in inspect.getmembers(evaluators, inspect.isclass)
        if issubclass(cls, evaluators.BaseEvaluator) and cls != evaluators.BaseEvaluator
    ]

    schemas.extend(_get_evaluator_schema(evaluator_class) for evaluator_class in evaluator_classes)

    return schemas


def _get_evaluator_schema(evaluator_class):
    """Get schema for a single evaluator class."""
    schema = resolve_references(evaluator_class.model_json_schema())
    schema.pop("$defs", None)

    # The provider ids are not params — they live on the Evaluator FK columns and the form edits
    # them through its own fields. The flag is what tells the UI to render that picker.
    schema["requires_llm_provider"] = issubclass(evaluator_class, evaluators.LLMResponseMixin)
    for field_name in evaluators.LLM_PROVIDER_FIELDS:
        schema["properties"].pop(field_name, None)
    schema["required"] = [name for name in schema.get("required", []) if name not in evaluators.LLM_PROVIDER_FIELDS]

    collapse_optional_types(schema)

    evaluator_schema = evaluator_class.model_config.get("evaluator_schema")
    if evaluator_schema:
        schema["label"] = evaluator_schema.label
        schema["icon"] = evaluator_schema.icon

    return schema


def _evaluator_parameter_values(team, llm_providers, llm_provider_models):
    """Returns the possible values for evaluator parameters."""

    def _option(value, label, type_=None, max_token_limit=None):
        data = {"value": value, "label": label}
        data = data | ({"type": type_} if type_ else {})
        return data | ({"max_token_limit": max_token_limit} if max_token_limit else {})

    return {
        "LlmProviderId": [_option(provider["id"], provider["name"], provider["type"]) for provider in llm_providers],
        "LlmProviderModelId": [
            _option(provider.id, str(provider), provider.type, provider.max_token_limit)
            for provider in llm_provider_models
        ],
    }


def _initial_llm_provider_selection(form, team) -> dict:
    """Which provider and model the picker starts on.

    Only a brand new evaluator is given a default. An existing one shows exactly what it has,
    even when that is nothing (its provider was deleted), and so does a re-rendered submit:
    a default filled in there reads as answered, and one Update away from silently repointing
    the evaluator at a provider the user never chose.
    """
    selection = {
        "llm_provider_id": form["llm_provider"].value(),
        "llm_provider_model_id": form["llm_provider_model"].value(),
    }
    if form.is_bound or form.instance.pk:
        return selection
    return _default_llm_provider_selection(team)


def _default_llm_provider_selection(team) -> dict:
    """The team's first provider and that provider's default model, seeded the same way a new chatbot is."""
    provider = get_first_llm_provider_by_team(team.id)
    model = get_first_llm_provider_model(provider, team.id) if provider else None
    return {
        "llm_provider_id": provider.id if provider else None,
        "llm_provider_model_id": model.id if model else None,
    }
