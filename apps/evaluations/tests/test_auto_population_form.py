from unittest.mock import Mock

import pytest

from apps.evaluations.forms import DatasetAutoPopulationRuleForm
from apps.utils.factories.evaluations import EvaluationDatasetFactory
from apps.utils.factories.experiment import ExperimentFactory

ALL_PERMISSIONS_USER = Mock(has_perm=Mock(return_value=True))


@pytest.mark.django_db()
def test_form_rejects_cross_team_source_experiment():
    dataset = EvaluationDatasetFactory.create(evaluation_mode="session")
    foreign_experiment = ExperimentFactory.create()  # different team

    form = DatasetAutoPopulationRuleForm(
        team=dataset.team,
        dataset=dataset,
        user=ALL_PERMISSIONS_USER,
        data={
            "source_experiment": foreign_experiment.id,
            "filter_query_string": "",
            "is_enabled": True,
        },
    )
    assert not form.is_valid()
    assert "source_experiment" in form.errors


@pytest.mark.django_db()
def test_form_rejects_invalid_filter_query():
    dataset = EvaluationDatasetFactory.create(evaluation_mode="session")
    experiment = ExperimentFactory.create(team=dataset.team)

    form = DatasetAutoPopulationRuleForm(
        team=dataset.team,
        dataset=dataset,
        user=ALL_PERMISSIONS_USER,
        data={
            "source_experiment": experiment.id,
            # Half-formed query (missing operator/value pairs):
            "filter_query_string": "f_tags=tag1",
            "is_enabled": True,
        },
    )
    assert not form.is_valid()
    assert "filter_query_string" in form.errors


@pytest.mark.django_db()
def test_form_rejects_legacy_filter_query():
    dataset = EvaluationDatasetFactory.create(evaluation_mode="session")
    experiment = ExperimentFactory.create(team=dataset.team)

    form = DatasetAutoPopulationRuleForm(
        team=dataset.team,
        dataset=dataset,
        user=ALL_PERMISSIONS_USER,
        data={
            "source_experiment": experiment.id,
            "filter_query_string": "filter_0_column=tags&filter_0_operator=any%20of&filter_0_value=tag1~tag2",
            "is_enabled": True,
        },
    )

    assert not form.is_valid()
    assert "filter_query_string" in form.errors


@pytest.mark.django_db()
def test_form_accepts_valid_input():
    dataset = EvaluationDatasetFactory.create(evaluation_mode="session")
    experiment = ExperimentFactory.create(team=dataset.team)

    form = DatasetAutoPopulationRuleForm(
        team=dataset.team,
        dataset=dataset,
        user=ALL_PERMISSIONS_USER,
        data={
            "source_experiment": experiment.id,
            "filter_query_string": "",
            "is_enabled": True,
        },
    )
    assert form.is_valid(), form.errors
    rule = form.save()
    assert rule.team == dataset.team
    assert rule.dataset == dataset


@pytest.mark.django_db()
@pytest.mark.parametrize(
    ("can_view_queues", "valid"),
    [pytest.param(True, True, id="can-view-queues"), pytest.param(False, False, id="cannot-view-queues")],
)
def test_form_rejects_a_queue_filter_from_a_user_who_cannot_view_queues(can_view_queues, valid):
    dataset = EvaluationDatasetFactory.create(evaluation_mode="session")
    experiment = ExperimentFactory.create(team=dataset.team)

    form = DatasetAutoPopulationRuleForm(
        team=dataset.team,
        dataset=dataset,
        user=Mock(has_perm=Mock(return_value=can_view_queues)),
        data={
            "source_experiment": experiment.id,
            "filter_query_string": "f_annotation_queue=none&op_annotation_queue=any+of",
            "is_enabled": True,
        },
    )

    assert form.is_valid() is valid
