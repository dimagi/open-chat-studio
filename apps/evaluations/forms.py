import csv
import importlib
import json
from io import StringIO

from django import forms
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import Q
from django.forms.models import construct_instance
from django.forms.widgets import RadioSelect
from django.http import QueryDict
from pydantic import ValidationError as PydanticValidationError

from apps.annotations.models import Tag
from apps.chatbots.version_resolver import VersionSelectionRule
from apps.evaluations.dataset_clone import SessionSelection
from apps.evaluations.exceptions import HistoryParseException
from apps.evaluations.models import (
    ConditionType,
    DatasetAutoPopulationRule,
    DatasetCreationStatus,
    EvaluationConfig,
    EvaluationDataset,
    EvaluationMessage,
    EvaluationMessageContent,
    EvaluationMode,
    Evaluator,
    EvaluatorTagRule,
)
from apps.evaluations.rule_validation import validate_condition, validate_field_in_schema
from apps.evaluations.session_selection import resolve_dataset_available_sessions
from apps.evaluations.tasks import (
    create_dataset_from_csv_task,
    create_dataset_from_session_messages_task,
    create_dataset_from_sessions_task,
)
from apps.evaluations.utils import parse_history_text
from apps.experiments.filters import ExperimentSessionFilter
from apps.experiments.models import Experiment, ExperimentSession
from apps.files.models import File
from apps.human_annotations.models import AnnotationQueue, QueueStatus
from apps.service_providers.models import LlmProvider, LlmProviderModel, LlmProviderTypes
from apps.web.dynamic_filters.datastructures import FilterParams


class EvaluatorCheckboxWidget(forms.CheckboxSelectMultiple):
    """CheckboxSelectMultiple that adds data-evaluation-mode to each option for Alpine.js filtering."""

    def __init__(self, *args, evaluator_queryset=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._evaluator_queryset = evaluator_queryset
        self._evaluator_by_id = {}

    def optgroups(self, name, value, attrs=None):
        if self._evaluator_queryset is not None:
            self._evaluator_by_id = {str(e.id): e for e in self._evaluator_queryset}
        return super().optgroups(name, value, attrs)

    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex, attrs)
        evaluator = self._evaluator_by_id.get(str(value))
        if evaluator is None:
            return option
        option["attrs"]["data-evaluation-mode"] = evaluator.evaluation_mode
        if evaluator.is_archived:
            option["label"] = f"{label} (archived)"
        return option


class StyledRadioSelect(RadioSelect):
    def __init__(self, attrs=None, x_model="mode"):
        default_attrs = {"class": "space-y-1"}
        if attrs:
            default_attrs.update(attrs)
        super().__init__(attrs=default_attrs)
        self.x_model = x_model

    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex, attrs)

        option["attrs"]["class"] = "radio radio-primary mr-2"
        if self.x_model:
            option["attrs"]["x-model"] = self.x_model
        return option


def get_experiment_version_choices(experiment_queryset):
    """
    Get experiment version choices including sentinel values and specific versions.
    Returns consistent (value, label) tuples that can be used by both forms and views.
    """
    choices = [
        (VersionSelectionRule.LATEST_WORKING.value, VersionSelectionRule.LATEST_WORKING.label),
        (VersionSelectionRule.LATEST_PUBLISHED.value, VersionSelectionRule.LATEST_PUBLISHED.label),
    ]

    # Add specific versions if queryset provided
    if experiment_queryset is not None:
        for version in experiment_queryset:
            label = str(version)
            if version.working_version_id is None:  # This is the working version
                continue  # Ignore it as we have "LATEST_WORKING" as a special value
            elif version.is_default_version:  # This is the default published version
                label = f"{label} (Current published version)"

            choices.append((version.id, label))

    return choices


def span_selecting_evaluator_names(evaluators) -> list[str]:
    return sorted(e.name for e in evaluators if (e.params or {}).get("span_type", "reply") != "reply")


class ExperimentChoiceField(forms.ChoiceField):
    def __init__(self, queryset, *args, **kwargs):
        self.queryset = queryset
        kwargs["choices"] = get_experiment_version_choices(queryset)
        super().__init__(*args, **kwargs)


class EvaluationConfigForm(forms.ModelForm):
    # Add a helper field for selecting the base chatbot first
    experiment = forms.ModelChoiceField(
        queryset=Experiment.objects.none(),
        required=False,
        empty_label="Select a chatbot for generation...",
        help_text="(Optional) Select the chatbot to run generation against",
        widget=forms.Select(attrs={"class": "select w-full"}),
        label="Chatbot",
    )
    run_generation = forms.BooleanField(
        required=False,
        initial=False,
        label="Run generation step before evaluation",
        widget=forms.CheckboxInput(attrs={"x-model": "runGeneration"}),
    )
    experiment_version = None  # Created dynamically based on the queryset

    class Meta:
        model = EvaluationConfig
        fields = [
            "name",
            "evaluators",
            "dataset",
            "experiment_version",
            "run_generation",
            "base_experiment",
            "auto_run_on_append",
        ]
        widgets = {
            "evaluators": EvaluatorCheckboxWidget(),
        }

    def __init__(self, team, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.team = team

        self.fields["dataset"].queryset = EvaluationDataset.objects.filter(team=team)
        evaluator_qs = self._pickable_evaluators(team)
        self.fields["evaluators"].queryset = evaluator_qs
        if isinstance(self.fields["evaluators"].widget, EvaluatorCheckboxWidget):
            self.fields["evaluators"].widget._evaluator_queryset = evaluator_qs
        self.fields["experiment"].queryset = (
            Experiment.objects.working_versions_queryset().filter(team=team).order_by("name")
        )

        experiment_version_queryset = None

        if self.instance and self.instance.pk:
            self.initial["run_generation"] = self.instance.experiment_version or self.instance.base_experiment

            if self.instance.experiment_version:
                # For specific version, set experiment field based on the experiment_version
                if working_experiment := self.instance.experiment_version.get_working_version():
                    self.initial["experiment"] = working_experiment
                    # Filter the experiment_version queryset to only show versions for this experiment
                    experiment_version_queryset = self._get_version_choices(working_experiment.id)

            elif self.instance.base_experiment:
                # For sentinel values, set experiment and convert sentinel type to string
                self.initial["experiment"] = self.instance.base_experiment
                # Filter the experiment_version queryset to only show versions for this experiment
                experiment_version_queryset = self._get_version_choices(self.instance.base_experiment.id)
                if self.instance.version_selection_type == VersionSelectionRule.LATEST_WORKING:
                    self.initial["experiment_version"] = VersionSelectionRule.LATEST_WORKING.value
                elif self.instance.version_selection_type == VersionSelectionRule.LATEST_PUBLISHED:
                    self.initial["experiment_version"] = VersionSelectionRule.LATEST_PUBLISHED.value
        elif experiment_id := self.data.get("experiment"):
            experiment_version_queryset = self._get_version_choices(experiment_id)

        self.fields["experiment_version"] = ExperimentChoiceField(
            queryset=experiment_version_queryset,
            required=False,
            widget=forms.Select(attrs={"class": "select w-full"}),
            label="Chatbot version",
            help_text="Choose a chatbot version",
        )

    def _get_version_choices(self, experiment_id: int):
        """Get all versions for a specific experiment including working version"""
        return Experiment.objects.all_versions_queryset(experiment_id).filter(team=self.team)

    def _pickable_evaluators(self, team):
        """Active evaluators, plus the archived ones already on this config so they can be unticked."""
        pickable = Q(is_archived=False)
        if self.instance.pk:
            pickable |= Q(id__in=self.instance.evaluators.values("id"))
        return Evaluator.objects.filter(team=team).filter(pickable)

    def clean(self):
        cleaned_data = super().clean()

        dataset = cleaned_data.get("dataset")
        evaluators = cleaned_data.get("evaluators")
        if dataset and evaluators:
            mismatched = [e for e in evaluators if e.evaluation_mode != dataset.evaluation_mode]
            if mismatched:
                names = ", ".join(e.name for e in mismatched)
                self.add_error(
                    "evaluators",
                    f"The following evaluators have a different evaluation mode than the dataset: {names}. "
                    f"Dataset mode is '{dataset.evaluation_mode}', but these evaluators are set to a different mode.",
                )

        if dataset and dataset.evaluation_mode == EvaluationMode.SESSION and cleaned_data.get("run_generation"):
            self.add_error("evaluators", "Generation is not supported for session-mode datasets.")
            cleaned_data["run_generation"] = False

        self._refuse_span_selectors_without_generation(cleaned_data, evaluators)

        experiment_version = cleaned_data.get("experiment_version")
        experiment = cleaned_data.get("experiment")

        if cleaned_data.get("run_generation") and not experiment:
            self.add_error("experiment", "Please select a version")
        elif not cleaned_data.get("run_generation"):
            cleaned_data["experiment"] = experiment = None

        if experiment and not experiment_version:
            self.add_error("experiment_version", "Please select a version")
            return cleaned_data

        if experiment_version in {
            VersionSelectionRule.LATEST_WORKING,
            VersionSelectionRule.LATEST_PUBLISHED,
        }:
            if experiment_version == VersionSelectionRule.LATEST_WORKING:
                cleaned_data["version_selection_type"] = VersionSelectionRule.LATEST_WORKING
                cleaned_data["experiment_version"] = None
            elif experiment_version == VersionSelectionRule.LATEST_PUBLISHED:
                cleaned_data["version_selection_type"] = VersionSelectionRule.LATEST_PUBLISHED
                cleaned_data["experiment_version"] = None
        elif not experiment:
            cleaned_data["version_selection_type"] = VersionSelectionRule.SPECIFIC
            cleaned_data["experiment_version"] = None
        else:
            cleaned_data["version_selection_type"] = VersionSelectionRule.SPECIFIC
            try:
                if experiment.id == int(experiment_version):
                    cleaned_data["experiment_version"] = Experiment.objects.get(team=self.team, id=experiment_version)
                else:
                    cleaned_data["experiment_version"] = Experiment.objects.get(
                        team=self.team, working_version_id=experiment.id, id=experiment_version
                    )
            except Experiment.DoesNotExist:
                self.add_error("experiment_version", "This experiment version was not found")

        return cleaned_data

    def _refuse_span_selectors_without_generation(self, cleaned_data, evaluators):
        if not evaluators or cleaned_data.get("run_generation"):
            return
        selecting = span_selecting_evaluator_names(evaluators)
        if selecting:
            self.add_error(
                "evaluators",
                f"These evaluators select a span, which needs the generation step: {', '.join(selecting)}",
            )

    def save(self, commit=True):
        instance = super().save(commit=False)
        cleaned_data = self.cleaned_data
        instance.version_selection_type = cleaned_data["version_selection_type"]
        instance.experiment_version = cleaned_data["experiment_version"]

        # Set base_experiment for sentinel values
        experiment = cleaned_data.get("experiment")
        if experiment and cleaned_data["version_selection_type"] in [
            VersionSelectionRule.LATEST_WORKING,
            VersionSelectionRule.LATEST_PUBLISHED,
        ]:
            instance.base_experiment = experiment
        else:
            instance.base_experiment = None

        if commit:
            instance.save()
            self.save_m2m()
        return instance


class EvaluatorForm(forms.ModelForm):
    class Meta:
        model = Evaluator
        fields = ("name", "type", "params", "evaluation_mode", "llm_provider", "llm_provider_model")
        widgets = {
            "type": forms.HiddenInput(),
            "params": forms.HiddenInput(),
            "evaluation_mode": forms.RadioSelect(choices=EvaluationMode.choices),
        }
        # The provider picker is rendered by the template rather than by these fields' widgets,
        # so the team-scoped querysets set in __init__ are what reject another team's provider.
        # These are the messages the user sees when they do.
        error_messages = {
            "llm_provider": {"invalid_choice": "The selected LLM provider is not available to this team"},
            "llm_provider_model": {"invalid_choice": "The selected LLM model is not available to this team"},
        }

    def __init__(self, team, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.team = team
        self.fields["llm_provider"].queryset = LlmProvider.objects.filter(team=team).text_generating()
        self.fields["llm_provider_model"].queryset = LlmProviderModel.objects.for_team(team).chat()

    def clean(self):
        cleaned_data = super().clean()

        evaluator_type = self.cleaned_data.get("type")
        if not evaluator_type:
            raise forms.ValidationError("Missing evaluator type")

        evaluators_module = importlib.import_module("apps.evaluations.evaluators")
        evaluator_class = _get_evaluator_class(evaluators_module, evaluator_type)

        params = _clean_params(self.cleaned_data.get("params"), evaluators_module.LLM_PROVIDER_FIELDS)
        cleaned_data["params"] = params

        selects_span = params.get("span_type", "reply") != "reply"
        if selects_span and self.cleaned_data.get("evaluation_mode") == EvaluationMode.SESSION:
            self.add_error(None, "Selecting a span needs a generation, which session mode does not run")
            return cleaned_data

        if issubclass(evaluator_class, evaluators_module.LLMResponseMixin):
            self._validate_llm_provider_selection()
            if self.errors:
                # The evaluator cannot be constructed without the ids it takes from the FKs,
                # so there is nothing more to say until the selection is fixed.
                return cleaned_data
            params = params | {
                "llm_provider_id": self.cleaned_data["llm_provider"].id,
                "llm_provider_model_id": self.cleaned_data["llm_provider_model"].id,
            }

        _validate_evaluator_params(evaluator_class, params)
        return cleaned_data

    def _validate_llm_provider_selection(self):
        """Require a provider and model for an LLM evaluator, and reject pairings it can't serve."""
        provider = self.cleaned_data.get("llm_provider")
        provider_model = self.cleaned_data.get("llm_provider_model")

        if provider is None and "llm_provider" not in self.errors:
            self.add_error("llm_provider", "Select an LLM provider for this evaluator")
        if provider_model is None and "llm_provider_model" not in self.errors:
            self.add_error("llm_provider_model", "Select an LLM model for this evaluator")

        # The picker only offers models matching the chosen provider's type (see
        # ``_evaluator_parameter_values``), so a mismatch means the ids were not submitted
        # through the UI. Left unchecked it fails at run time inside get_llm_service.
        if provider is not None and provider_model is not None and provider.type != provider_model.type:
            self.add_error(
                "llm_provider_model",
                f"The selected LLM model is for {_provider_type_label(provider_model.type)} providers, "
                f"but the selected provider is {_provider_type_label(provider.type)}",
            )


def _get_evaluator_class(evaluators_module, evaluator_type: str):
    """The evaluator class named by the form's hidden ``type`` field."""
    try:
        return getattr(evaluators_module, evaluator_type)
    except AttributeError as err:
        raise forms.ValidationError(f"Unknown evaluator type: {evaluator_type}") from err


def _clean_params(params, provider_field_names) -> dict:
    """Parse the hidden params JSON.

    A stale tab may still post the provider ids inside params; the FK fields are the record
    now, so drop them rather than storing a copy that nothing reads.
    """
    if isinstance(params, str):
        try:
            params = json.loads(params) or {}
        except json.JSONDecodeError as err:
            raise forms.ValidationError("Invalid JSON format for parameters") from err
    return {key: value for key, value in params.items() if key not in provider_field_names}


def _validate_evaluator_params(evaluator_class, params: dict) -> None:
    """Report pydantic's complaints about the params as a form error."""
    try:
        evaluator_class(**params)
    except PydanticValidationError as err:
        error_messages = []
        for error in err.errors():
            message = error["msg"].removeprefix("Value error, ")
            if not error["loc"]:
                error_messages.append(message)
                continue
            error_messages.append(f"{str(error['loc'][0]).replace('_', ' ').title()}: {message}")
        raise forms.ValidationError(", ".join(error_messages)) from err


def _provider_type_label(provider_type: str) -> str:
    """Human label for an LLM provider type slug, falling back to the slug itself."""
    try:
        return str(LlmProviderTypes[provider_type].label)
    except KeyError:
        return provider_type


class EvaluatorTagRuleForm(forms.ModelForm):
    """Per-row form for the tag-rule formset on the evaluator edit page.

    Accepts a free-text `tag_name` that resolves to (or creates) an
    EVALUATIONS-category system tag in the evaluator's team.
    """

    tag_name = forms.CharField(max_length=100, required=False, label="Tag name")
    condition_value_single = forms.CharField(required=False, label="Value")
    condition_value_min = forms.CharField(required=False, label="Min")
    condition_value_max = forms.CharField(required=False, label="Max")

    class Meta:
        model = EvaluatorTagRule
        fields = ("field_name", "condition_type")
        widgets = {
            "condition_type": forms.Select(choices=ConditionType.choices),
        }

    def __init__(self, *args, team=None, output_schema=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.team = team
        self.output_schema = output_schema or {}
        # Defer Tag.objects.get_or_create to save(); clean() stashes the resolved
        # tag name here for save() to pick up.
        self._resolved_tag_name: str | None = None
        if self.instance and self.instance.pk and self.instance.tag_id:
            self.fields["tag_name"].initial = self.instance.tag.name
        if self.instance and self.instance.pk and isinstance(self.instance.condition_value, dict):
            cv = self.instance.condition_value
            if self.instance.condition_type == ConditionType.EQUALS:
                self.fields["condition_value_single"].initial = cv.get("value", "")
            elif self.instance.condition_type == ConditionType.RANGE:
                self.fields["condition_value_min"].initial = cv.get("min", "")
                self.fields["condition_value_max"].initial = cv.get("max", "")

    def _row_has_content(self, cleaned_data: dict) -> bool:
        return bool(
            cleaned_data.get("tag_name")
            or cleaned_data.get("field_name")
            or cleaned_data.get("condition_value_single")
            or cleaned_data.get("condition_value_min")
            or cleaned_data.get("condition_value_max")
        )

    def clean(self):
        cleaned = super().clean()
        if self.cleaned_data.get("DELETE"):
            return cleaned
        if not self._row_has_content(cleaned):
            return cleaned

        tag_name = self._clean_required_row_fields(cleaned)
        self._clean_condition_value(cleaned)
        if self.errors:
            return cleaned

        if not self._validate_against_schema(cleaned):
            return cleaned

        self._resolved_tag_name = tag_name
        self.instance.condition_value = cleaned["condition_value"]
        return cleaned

    def _clean_required_row_fields(self, cleaned: dict) -> str:
        """Add errors for missing tag_name/field_name and return the stripped tag name."""
        tag_name = (cleaned.get("tag_name") or "").strip()
        if not tag_name:
            self.add_error("tag_name", "Tag name is required.")
        if not cleaned.get("field_name"):
            self.add_error("field_name", "Field is required.")
        return tag_name

    def _clean_condition_value(self, cleaned: dict) -> None:
        """Populate cleaned['condition_value'] for the selected condition_type, adding errors on failure."""
        condition_type = cleaned.get("condition_type")
        field_schema = self.output_schema.get(cleaned.get("field_name") or "", {}) or {}
        field_type = field_schema.get("type")
        if condition_type == ConditionType.EQUALS:
            self._clean_equals_value(cleaned, field_type)
        elif condition_type == ConditionType.RANGE:
            self._clean_range_value(cleaned)

    def _clean_equals_value(self, cleaned: dict, field_type: str | None) -> None:
        value = cleaned.get("condition_value_single")
        if not value:
            self.add_error("condition_value_single", "Value is required for 'equals'.")
            return
        try:
            coerced = ConditionType.coerce_value(value, field_type)
        except (TypeError, ValueError):
            msg = "Value must be an integer." if field_type in ("int", "binary") else "Value must be numeric."
            self.add_error("condition_value_single", msg)
            return
        if not self.errors:
            cleaned["condition_value"] = {"value": coerced}

    def _clean_range_value(self, cleaned: dict) -> None:
        lo = cleaned.get("condition_value_min")
        hi = cleaned.get("condition_value_max")
        if lo in (None, "") or hi in (None, ""):
            self.add_error("condition_value_min", "Min and max are required for 'range'.")
            return
        try:
            cleaned["condition_value"] = {"min": float(lo), "max": float(hi)}
        except (TypeError, ValueError):
            self.add_error("condition_value_min", "Min/max must be numeric.")

    def _validate_against_schema(self, cleaned: dict) -> bool:
        """Run schema-level validation; return False when errors were added."""
        try:
            field_def = validate_field_in_schema(cleaned["field_name"], self.output_schema)
            validate_condition(cleaned.get("condition_type"), cleaned["condition_value"], field_def)
        except DjangoValidationError as err:
            for field, messages in err.message_dict.items():
                target = field if field in self.fields else None
                for msg in messages:
                    self.add_error(target, msg)
            return False
        return True

    def save(self, commit=True):
        if self._resolved_tag_name:
            self.instance.tag, _ = Tag.objects.get_or_create(
                team=self.team,
                name=self._resolved_tag_name,
                is_system_tag=False,
                category="",
            )
        return super().save(commit=commit)

    def _post_clean(self):
        # Our clean() runs the cross-field validation (validate_field_in_schema,
        # validate_condition) directly against the current output_schema. Re-running
        # the model's clean() here would double-report errors and would fail on
        # rows whose condition_value wasn't set by form.clean() because of an
        # earlier in-row error. Skip model.clean(); the model's own clean() still
        # runs when rules are created outside the form (e.g. Django admin).
        opts = self._meta
        try:
            self.instance = construct_instance(self, self.instance, opts.fields, opts.exclude)
        except DjangoValidationError as err:
            self._update_errors(err)


class BaseEvaluatorTagRuleFormSet(forms.BaseInlineFormSet):
    """Inline formset that treats entirely-empty rows as 'delete me' instead of errors."""

    def __init__(self, *args, team=None, output_schema=None, **kwargs):
        self.team = team
        self.output_schema = output_schema or {}
        super().__init__(*args, **kwargs)

    def _construct_form(self, i, **kwargs):
        kwargs["team"] = self.team
        kwargs["output_schema"] = self.output_schema
        return super()._construct_form(i, **kwargs)

    def clean(self):
        """Block save when a DB rule absent from this POST is incompatible with the schema.

        Rows present in the POST are validated per-row against the output_schema
        (including deletes and renames in the same submit). Rules missing from the
        POST entirely (stale tab, concurrent edit) would otherwise silently survive
        a schema change that breaks them, so check them here.
        """
        super().clean()
        if not (self.instance and self.instance.pk):
            return
        submitted_pks = {form.instance.pk for form in self.forms if form.instance.pk}
        errors = []
        for rule in self.instance.tag_rules.exclude(pk__in=submitted_pks):
            try:
                field_def = validate_field_in_schema(rule.field_name, self.output_schema)
                validate_condition(rule.condition_type, rule.condition_value, field_def)
            except DjangoValidationError as err:
                errors.append(
                    f"Tag rule on field '{rule.field_name}' is incompatible with the updated "
                    f"output schema: {err.messages[0] if err.messages else err}"
                )
        if errors:
            raise forms.ValidationError(errors)

    @property
    def empty_form(self):
        form = self.form(
            auto_id=self.auto_id,
            prefix=self.add_prefix("__prefix__"),
            empty_permitted=True,
            use_required_attribute=False,
            team=self.team,
            output_schema=self.output_schema,
        )
        self.add_fields(form, None)
        return form

    def save(self, commit=True):
        instances = []
        for form in self.forms:
            if not hasattr(form, "cleaned_data"):
                continue
            if form.cleaned_data.get("DELETE"):
                if form.instance.pk:
                    form.instance.delete()
                continue
            if not form._row_has_content(form.cleaned_data):
                if form.instance.pk:
                    form.instance.delete()
                continue
            form.instance.evaluator = self.instance
            form.instance.team = self.team
            instance = form.save(commit=commit)
            instances.append(instance)
        return instances


EvaluatorTagRuleFormSet = forms.inlineformset_factory(
    Evaluator,
    EvaluatorTagRule,
    form=EvaluatorTagRuleForm,
    formset=BaseEvaluatorTagRuleFormSet,
    extra=0,
    can_delete=True,
)


class EvaluationMessageForm(forms.ModelForm):
    class Meta:
        model = EvaluationMessage
        fields = ("input", "output", "context")


class EvaluationDatasetBaseForm(forms.ModelForm):
    """Base form with common fields and methods for dataset forms."""

    MODE_CHOICES = [
        ("clone", "Clone from sessions"),
        ("annotation_queue", "Import from annotation queue"),
        ("manual", "Create manually"),
        ("csv", "Upload CSV file"),
    ]

    mode = forms.ChoiceField(choices=MODE_CHOICES, widget=StyledRadioSelect(), label="Dataset creation mode")

    session_ids = forms.CharField(
        widget=forms.HiddenInput(attrs={"x-ref": "sessionIds"}),
        required=False,
    )

    session_scope = forms.ChoiceField(
        choices=[
            ("selected", "Only the sessions I selected"),
            ("all_matching", "All sessions matching the current filters"),
        ],
        initial="selected",
        required=False,
        widget=forms.HiddenInput(attrs={"x-ref": "sessionScope"}),
    )

    evaluation_mode = forms.ChoiceField(
        choices=[(EvaluationMode.MESSAGE, "Message level"), (EvaluationMode.SESSION, "Session level")],
        initial=EvaluationMode.MESSAGE,
        widget=StyledRadioSelect(x_model=None),
        label="Evaluation level",
        help_text="Message level evaluates individual message pairs. Session level evaluates entire conversations.",
    )

    class Meta:
        model = EvaluationDataset
        fields = ("name", "evaluation_mode")

    def __init__(self, team, *args, **kwargs):
        self.filter_params = kwargs.pop("filter_params", None)
        self.timezone = kwargs.pop("timezone", None)
        super().__init__(*args, **kwargs)
        self.team = team

    def _clean_clone(self) -> SessionSelection:
        """Resolve what clone mode should pull in: hand-picked sessions, or a filter."""
        if self.cleaned_data.get("session_scope") == "all_matching":
            return self._clean_clone_all_matching()
        return self._clean_clone_selected()

    def _clean_clone_selected(self) -> SessionSelection:
        """Validate the hand-picked session IDs for clone mode."""
        session_ids_str = self.data.get("session_ids", "")
        session_ids = {sid for sid in session_ids_str.split(",") if sid}

        if not session_ids:
            return SessionSelection(count=0, external_ids=[])

        existing_sessions = ExperimentSession.objects.filter(team=self.team, external_id__in=session_ids).values_list(
            "external_id", flat=True
        )
        missing_sessions = session_ids - set(str(sid) for sid in existing_sessions)
        if missing_sessions:
            raise forms.ValidationError(
                "The following sessions do not exist or you don't have permission to access them: "
                f"{', '.join(sorted(missing_sessions))}"
            )
        return SessionSelection(count=len(session_ids), external_ids=sorted(session_ids))

    def _clean_clone_all_matching(self) -> SessionSelection:
        """Resolve "every session matching the current filters" without going through the browser.

        Both modes keep the filter and re-resolve it inside the task, so no ids are materialised
        at all — the ~390 KB of UUIDs that used to be posted (and rejected by the WAF above a few
        hundred sessions) is the problem this mode exists to solve.
        """
        available = resolve_dataset_available_sessions(
            self.team,
            filter_params=self.filter_params,
            dataset_id=self.instance.pk,
            timezone=self.timezone,
        )
        filter_query = self.filter_params.to_query() if self.filter_params else ""
        return SessionSelection(count=available.count(), filter_query=filter_query)

    @staticmethod
    def _complete_empty_clone(dataset):
        """Nothing to clone, so no job will report completion — close the dataset out here.

        Both modes may be created empty and filled later — session-mode by an auto-population
        rule, either mode from the Add Sessions page — and without this they would sit at
        PENDING forever.
        """
        dataset.status = DatasetCreationStatus.COMPLETED
        dataset.save(update_fields=["status"])

    def _save_session_messages_clone(self, dataset):
        """Dispatch async task to clone messages from sessions."""
        selection = self.cleaned_data.get("session_selection")
        if not selection or not selection.count:
            self._complete_empty_clone(dataset)
            return

        # A worker from the previous release does not accept session_filter_query, so it is only sent when set.
        extra_kwargs = {"session_filter_query": selection.filter_query} if selection.filter_query is not None else {}
        task = create_dataset_from_session_messages_task.delay(
            dataset.id,
            self.team.id,
            list(selection.external_ids or []),
            [],  # filtered_session_ids: the create form has no per-row filtered selection
            None,  # filter_query: the create form has no per-row filtered selection
            self.timezone,
            **extra_kwargs,
        )
        dataset.job_id = task.id
        dataset.save(update_fields=["job_id"])

    def _save_sessions_clone(self, dataset):
        """Dispatch async task to create session-mode messages."""
        selection = self.cleaned_data.get("session_selection")
        if not selection or not selection.count:
            self._complete_empty_clone(dataset)
            return
        task = create_dataset_from_sessions_task.delay(
            dataset.id,
            self.team.id,
            list(selection.external_ids) if selection.external_ids else None,
            selection.filter_query,
            self.timezone,
        )
        dataset.job_id = task.id
        dataset.save(update_fields=["job_id"])


class EvaluationDatasetForm(EvaluationDatasetBaseForm):
    """Form for creating evaluation datasets."""

    annotation_queue = forms.ModelChoiceField(
        queryset=AnnotationQueue.objects.none(),
        required=False,
        label="Annotation queue",
        help_text="All sessions in the selected queue will be added to the dataset.",
        widget=forms.Select(attrs={"class": "select w-full"}),
    )

    messages_json = forms.CharField(
        widget=forms.HiddenInput(),
        required=False,
    )

    column_mapping = forms.CharField(
        widget=forms.HiddenInput(),
        required=False,
    )

    csv_file_id = forms.CharField(
        widget=forms.HiddenInput(),
        required=False,
    )

    populate_history = forms.BooleanField(
        required=False,
        initial=False,
        label="Automatically populate history",
        help_text="When enabled, each message will include the conversation history from previous rows in the CSV.",
    )

    history_column = forms.CharField(
        widget=forms.HiddenInput(),
        required=False,
    )

    def __init__(self, team, *args, user, **kwargs):
        super().__init__(team, *args, **kwargs)
        self.user = user
        self.fields["annotation_queue"].queryset = (
            AnnotationQueue.objects.visible_to(user, team)
            .filter(items__session__isnull=False)
            .exclude(status=QueueStatus.ARCHIVED)
            .distinct()
            .order_by("name")
        )

    def clean_name(self):
        name = self.cleaned_data.get("name")
        if name and EvaluationDataset.objects.filter(name=name, team=self.team).exists():
            raise forms.ValidationError("A dataset with this name already exists in your team.")

        return name

    def clean(self):
        cleaned_data = super().clean()
        mode = cleaned_data.get("mode")
        evaluation_mode = cleaned_data.get("evaluation_mode")

        if evaluation_mode == EvaluationMode.SESSION and mode not in {"clone", "annotation_queue"}:
            raise forms.ValidationError(
                {
                    "mode": (
                        "Session-mode datasets can only be created by cloning from sessions or importing from a queue."
                    )
                }
            )

        if mode == "clone":
            cleaned_data["session_selection"] = self._clean_clone()
        elif mode == "annotation_queue":
            cleaned_data["session_selection"] = self._clean_annotation_queue()
        elif mode == "manual":
            cleaned_data["message_pairs"] = self._clean_manual()
        elif mode == "csv":
            csv_file, column_mapping, history_column = self._clean_csv()
            cleaned_data["csv_file"] = csv_file
            cleaned_data["column_mapping"] = column_mapping
            cleaned_data["history_column"] = history_column
        return cleaned_data

    def _clean_annotation_queue(self) -> SessionSelection:
        """Validates the selected queue and returns the session external IDs to import."""
        queue = self.cleaned_data.get("annotation_queue")
        if not queue:
            raise forms.ValidationError({"annotation_queue": "Please select an annotation queue."})

        session_external_ids = set(
            queue.items.filter(session__isnull=False, session__team=self.team)
            .values_list("session__external_id", flat=True)
            .distinct()
        )
        if not session_external_ids:
            raise forms.ValidationError({"annotation_queue": "The selected queue does not contain any sessions."})
        external_ids = sorted(str(sid) for sid in session_external_ids)
        return SessionSelection(count=len(external_ids), external_ids=external_ids)

    def _clean_manual(self):
        messages_json = self.data.get("messages_json", "")
        if not messages_json:
            raise forms.ValidationError("At least one message pair must be added when creating manually.")

        message_pairs = _clean_json_field("Message data", messages_json)

        if not isinstance(message_pairs, list) or len(message_pairs) == 0:
            raise forms.ValidationError("At least one message pair must be added.")

        validated_pairs = []
        for i, pair in enumerate(message_pairs):
            if not isinstance(pair, dict):
                raise forms.ValidationError(f"Message pair {i + 1} is not a valid object.")
            if not pair.get("human", "").strip():
                raise forms.ValidationError(f"Message pair {i + 1} is missing human message content.")
            if not pair.get("ai", "").strip():
                raise forms.ValidationError(f"Message pair {i + 1} is missing AI message content.")

            context = _get_message_pair_value("Context", i, pair.get("context"))
            participant_data = _get_message_pair_value("Participant data", i, pair.get("participant_data"))
            session_state = _get_message_pair_value("Session state", i, pair.get("session_state"))

            # Parse history text if provided
            history = []
            if history_text := pair.get("history_text", "").strip():
                try:
                    history = parse_history_text(history_text)
                except Exception as err:
                    raise forms.ValidationError(f"History for pair {i + 1} has invalid format") from err

            validated_pairs.append(
                {
                    "human": EvaluationMessageContent(content=pair.get("human", "").strip(), role="human").model_dump(),
                    "ai": EvaluationMessageContent(content=pair.get("ai", "").strip(), role="ai").model_dump(),
                    "context": context,
                    "history": history,
                    "participant_data": participant_data,
                    "session_state": session_state,
                }
            )
        return validated_pairs

    def _clean_csv(self):  # noqa: C901 - validator: one branch per CSV column-mapping failure mode
        column_mapping_str = self.data.get("column_mapping", "")
        csv_file_id_str = self.data.get("csv_file_id", "")
        history_column = self.data.get("history_column", "").strip()
        populate_history = self.data.get("populate_history") == "on"

        if not csv_file_id_str:
            raise forms.ValidationError("Please upload a CSV file.")

        try:
            csv_file_id = int(csv_file_id_str)
            csv_file = File.objects.get(id=csv_file_id, team=self.team)
        except (ValueError, File.DoesNotExist) as err:
            raise forms.ValidationError("Invalid or missing CSV file.") from err

        try:
            file_content = csv_file.read_bytes().decode("utf-8")
            csv_reader = csv.DictReader(StringIO(file_content))
            csv_columns = set(csv_reader.fieldnames or [])
        except Exception as err:
            raise forms.ValidationError(f"Error reading CSV file: {err!s}") from err

        column_mapping = {}
        if column_mapping_str:
            try:
                column_mapping = json.loads(column_mapping_str)
            except json.JSONDecodeError as err:
                raise forms.ValidationError("Invalid column mapping data.") from err

        if not csv_columns:
            raise forms.ValidationError("CSV data appears to be empty or invalid.")

        if not column_mapping.get("input") or not column_mapping.get("output"):
            raise forms.ValidationError("Both input and output columns must be mapped.")

        if populate_history and history_column:
            raise forms.ValidationError(
                "Cannot both automatically populate history and use a history column. Please choose one option."
            )

        mapped_columns = set()
        if input_col := column_mapping.get("input"):
            mapped_columns.add(input_col)
        if output_col := column_mapping.get("output"):
            mapped_columns.add(output_col)

        for field_type in ["context", "participant_data", "session_state"]:
            if field_mapping := column_mapping.get(field_type):
                if isinstance(field_mapping, dict):
                    mapped_columns.update(field_mapping.values())

        if history_column:
            mapped_columns.add(history_column)

        missing_columns = mapped_columns - csv_columns
        if missing_columns:
            raise forms.ValidationError(f"Columns not found in CSV file: {', '.join(sorted(missing_columns))}")

        # Validate field names for all nested structures
        field_type_labels = {
            "context": "Context",
            "participant_data": "Participant data",
            "session_state": "Session state",
        }
        for field_type in ["context", "participant_data", "session_state"]:
            if field_mapping := column_mapping.get(field_type):
                for field_name in field_mapping:
                    if not self._is_valid_python_identifier(field_name):
                        label = field_type_labels.get(field_type, field_type)
                        raise forms.ValidationError(
                            f"{label} field '{field_name}' is not a valid Python identifier. "
                            "Field names must start with a letter or underscore and contain only letters, digits, "
                            "and underscores."
                        )

        input_col = column_mapping.get("input", "")
        output_col = column_mapping.get("output", "")
        valid_rows = 0

        for i, row in enumerate(csv_reader):
            input_content = row.get(input_col, "").strip()
            output_content = row.get(output_col, "").strip()
            if input_content and output_content:
                valid_rows += 1

            if history_column and history_column in row:
                history_text = row[history_column].strip()
                if history_text:
                    try:
                        parse_history_text(history_text)
                    except HistoryParseException as exc:
                        raise forms.ValidationError(f"Invalid history in row: {i}") from exc

        if valid_rows == 0:
            raise forms.ValidationError("No valid message pairs found in CSV data.")

        return csv_file, column_mapping, history_column

    def _is_valid_python_identifier(self, name):
        """Check if a string is a valid Python identifier."""
        if not name:
            return False
        return name.isidentifier()

    def save(self, commit=True):
        """Create dataset based on the selected mode."""
        dataset = super().save(commit=False)

        if not commit:
            return dataset

        dataset.status = DatasetCreationStatus.PENDING
        dataset.save()

        mode = self.cleaned_data.get("mode")

        if mode == "manual":
            # Manual mode is synchronous as there are a small number of items
            self._save_manual(dataset)
            dataset.status = DatasetCreationStatus.COMPLETED
            dataset.save(update_fields=["status"])
            return dataset

        if mode in {"clone", "annotation_queue"}:
            if dataset.evaluation_mode == EvaluationMode.SESSION:
                self._save_sessions_clone(dataset)
            else:
                self._save_session_messages_clone(dataset)
        elif mode == "csv":
            self._save_csv(dataset)

        return dataset

    def _save_manual(self, dataset):
        """Create messages from manual input synchronously."""
        message_pairs = self.cleaned_data.get("message_pairs", [])

        evaluation_messages = [
            EvaluationMessage(
                input=pair["human"],
                output=pair["ai"],
                context=pair["context"],
                history=pair.get("history", []),
                participant_data=pair.get("participant_data", {}),
                session_state=pair.get("session_state", {}),
                metadata={"created_mode": "manual"},
            )
            for pair in message_pairs
        ]

        dataset.add_messages(evaluation_messages)

    def _save_csv(self, dataset):
        """Dispatch async task to create messages from CSV."""
        column_mapping = self.cleaned_data.get("column_mapping", {})
        populate_history = self.cleaned_data.get("populate_history", False)
        history_column = self.cleaned_data.get("history_column", "")
        csv_file = self.cleaned_data["csv_file"]

        task = create_dataset_from_csv_task.delay(
            dataset.id, csv_file.id, self.team.id, column_mapping, history_column, populate_history
        )
        dataset.job_id = task.id
        dataset.save(update_fields=["job_id"])


def _get_message_pair_value(field_name: str, pair_index: int, field_value: str) -> dict:
    return _clean_json_field(f"{field_name} for pair {pair_index + 1}", field_value)


def _clean_json_field(field_name: str, field_value: str) -> dict:
    if not field_value.strip():
        return {}
    try:
        return json.loads(field_value)
    except json.JSONDecodeError as err:
        raise forms.ValidationError(f"{field_name} is not valid JSON") from err


class EvaluationDatasetEditForm(EvaluationDatasetBaseForm):
    """Form for editing existing evaluation datasets."""

    class Meta(EvaluationDatasetBaseForm.Meta):
        fields = ("name",)

    def __init__(self, team, *args, **kwargs):
        super().__init__(team, *args, **kwargs)
        self.fields["mode"].label = "Add messages mode"
        self.fields["mode"].required = False
        # Edit page has a dedicated entry point for annotation-queue imports, so
        # drop it from the inline mode radio to avoid an unhandled submit path.
        self.fields["mode"].choices = [c for c in self.fields["mode"].choices if c[0] != "annotation_queue"]
        # evaluation_mode is immutable after creation
        if "evaluation_mode" in self.fields:
            del self.fields["evaluation_mode"]

    def clean_name(self):
        name = self.cleaned_data.get("name")
        if name:
            duplicate_query = EvaluationDataset.objects.filter(name=name, team=self.team)
            if self.instance.pk:
                duplicate_query = duplicate_query.exclude(pk=self.instance.pk)

            if duplicate_query.exists():
                raise forms.ValidationError("A dataset with this name already exists in your team.")

        return name

    def clean(self):
        cleaned_data = super().clean()
        mode = cleaned_data.get("mode")
        if mode == "clone":
            cleaned_data["session_selection"] = self._clean_clone()
        return cleaned_data

    def save(self, commit=True):
        """Save the dataset and clone messages if mode is 'clone'."""
        dataset = super().save(commit=commit)

        if commit:
            # Clear any previous error states on any save
            if dataset.is_failed or dataset.error_message:
                dataset.error_message = ""
                # If not cloning (which sets its own status), mark as completed
                mode = self.cleaned_data.get("mode")
                if mode != "clone":
                    dataset.status = DatasetCreationStatus.COMPLETED
                dataset.save(update_fields=["error_message", "status"])

            if self.cleaned_data.get("mode") == "clone":
                dataset.status = DatasetCreationStatus.PENDING
                dataset.save(update_fields=["status"])
                if dataset.evaluation_mode == EvaluationMode.SESSION:
                    self._save_sessions_clone(dataset)
                else:
                    self._save_session_messages_clone(dataset)

        return dataset


class ImportFromAnnotationQueueForm(forms.Form):
    """Form to pick an annotation queue to import sessions from into a dataset."""

    queue = forms.ModelChoiceField(
        queryset=AnnotationQueue.objects.none(),
        label="Annotation Queue",
        help_text="Select an annotation queue. Only queues containing sessions are listed.",
    )

    def __init__(self, *args, team, user, **kwargs):
        super().__init__(*args, **kwargs)
        self.team = team
        self.user = user
        self.fields["queue"].queryset = (
            AnnotationQueue.objects.visible_to(user, team)
            .filter(items__session__isnull=False)
            .exclude(status=QueueStatus.ARCHIVED)
            .distinct()
            .order_by("name")
        )

    def clean(self):
        cleaned_data = super().clean()
        queue = cleaned_data.get("queue")
        if not queue:
            return cleaned_data

        session_external_ids = list(
            queue.items.filter(session__isnull=False, session__team=self.team)
            .values_list("session__external_id", flat=True)
            .distinct()
        )
        if not session_external_ids:
            raise forms.ValidationError({"queue": "The selected queue does not contain any sessions."})

        cleaned_data["session_external_ids"] = [str(sid) for sid in session_external_ids]
        return cleaned_data


class DatasetAutoPopulationRuleForm(forms.ModelForm):
    class Meta:
        model = DatasetAutoPopulationRule
        fields = ["source_experiment", "filter_query_string", "is_enabled"]
        widgets = {
            "filter_query_string": forms.HiddenInput(),
        }

    def __init__(self, *args, team, dataset, user, **kwargs):
        super().__init__(*args, **kwargs)
        self.team = team
        self.dataset = dataset
        self.user = user
        self.fields["source_experiment"].queryset = (
            Experiment.objects.working_versions_queryset().filter(team=team).order_by("name")
        )

    def clean_filter_query_string(self):
        raw = self.cleaned_data.get("filter_query_string", "")
        if not raw:
            return raw
        try:
            params = FilterParams(QueryDict(raw))
        except Exception as e:  # noqa: BLE001 - surface as a form error
            raise forms.ValidationError(f"Invalid filter query: {e}") from e
        if not params.filters:
            raise forms.ValidationError("Filter query is malformed: no complete column/operator/value triples found.")
        permitted = ExperimentSessionFilter.restrict_params(params, self.user)
        if len(permitted.filters) != len(params.filters):
            raise forms.ValidationError("The filter uses a column you do not have permission to filter on.")
        return permitted.to_query()

    def clean_source_experiment(self):
        experiment = self.cleaned_data.get("source_experiment")
        if experiment and experiment.team_id != self.team.id:
            raise forms.ValidationError("Source chatbot must belong to your team.")
        return experiment

    def save(self, commit=True):
        instance = super().save(commit=False)
        instance.team = self.team
        instance.dataset = self.dataset
        if commit:
            instance.save()
        return instance
