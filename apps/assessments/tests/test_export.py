import csv
import io
from types import SimpleNamespace

import pytest
from django.urls import reverse
from django.utils.http import content_disposition_header  # ty: ignore[missing-module-member]

from apps.assessments import views as assessment_views
from apps.assessments.score_writers import write_scores_from_evaluation_result
from apps.evaluations.models import EvaluationResult
from apps.human_annotations.models import Annotation, AnnotationStatus
from apps.utils.factories.evaluations import (
    EvaluationConfigFactory,
    EvaluationMessageFactory,
    EvaluationRunFactory,
    EvaluatorFactory,
)
from apps.utils.factories.experiment import ExperimentSessionFactory
from apps.utils.factories.human_annotations import AnnotationItemFactory, AnnotationQueueFactory
from apps.utils.factories.team import MembershipFactory, TeamWithUsersFactory


def _make_concordance_data(team):
    """Create minimal concordance-ready fixtures; return (eval_config, queue, session)."""
    schema = {"verdict": {"type": "choice", "choices": ["yes", "no"], "description": "x"}}
    session = ExperimentSessionFactory.create(team=team, experiment__team=team)

    evaluator = EvaluatorFactory.create(team=team, params={"llm_prompt": "x", "output_schema": schema})
    eval_config = EvaluationConfigFactory.create(team=team)
    eval_config.evaluators.add(evaluator)
    run = EvaluationRunFactory.create(team=team, config=eval_config)
    message = EvaluationMessageFactory.create(session=session)
    result = EvaluationResult.objects.create(
        team=team,
        evaluator=evaluator,
        message=message,
        run=run,
        output={"result": {"verdict": "yes"}},
    )
    write_scores_from_evaluation_result(result)

    queue = AnnotationQueueFactory.create(team=team, schema=schema)
    item = AnnotationItemFactory.create(queue=queue, session=session, team=team)
    Annotation.objects.create(
        team=team,
        item=item,
        reviewer=team.members.first(),
        data={"verdict": "yes"},
        status=AnnotationStatus.SUBMITTED,
    )

    return eval_config, queue, session


@pytest.mark.django_db()
def test_export_concordance_csv(client):
    team = TeamWithUsersFactory.create()
    user = team.members.first()
    client.force_login(user)

    eval_config, queue, _session = _make_concordance_data(team)

    url = reverse("assessments:concordance_export", args=[team.slug])
    response = client.get(url, {"eval": eval_config.id, "queue": queue.id, "field": "verdict", "show": "all"})

    assert response.status_code == 200
    assert response["Content-Type"] == "text/csv"
    assert "attachment" in response["Content-Disposition"]

    reader = csv.DictReader(io.StringIO(response.content.decode()))
    rows = list(reader)
    assert len(rows) >= 1
    first = rows[0]
    assert "kind" in first
    assert "judge_verdict" in first
    assert "human_verdict" in first


@pytest.mark.django_db()
def test_export_concordance_csv_neutralizes_formula_label_values(client):
    # Binary labels are user-controlled and land in the CSV via Score.value_string;
    # a label starting with = would execute as a formula when opened in Excel/Sheets.
    team = TeamWithUsersFactory.create()
    user = team.members.first()
    client.force_login(user)

    formula_label = '=HYPERLINK("http://evil.example","open")'
    schema = {
        "verdict": {
            "type": "binary",
            "description": "x",
            "true_label": formula_label,
            "false_label": "No",
        }
    }
    session = ExperimentSessionFactory.create(team=team, experiment__team=team)
    evaluator = EvaluatorFactory.create(team=team, params={"llm_prompt": "x", "output_schema": schema})
    eval_config = EvaluationConfigFactory.create(team=team)
    eval_config.evaluators.add(evaluator)
    run = EvaluationRunFactory.create(team=team, config=eval_config)
    message = EvaluationMessageFactory.create(session=session)
    result = EvaluationResult.objects.create(
        team=team,
        evaluator=evaluator,
        message=message,
        run=run,
        output={"result": {"verdict": 1}},
    )
    write_scores_from_evaluation_result(result)

    queue = AnnotationQueueFactory.create(team=team, schema=schema)
    item = AnnotationItemFactory.create(queue=queue, session=session, team=team)
    Annotation.objects.create(
        team=team,
        item=item,
        reviewer=user,
        data={"verdict": 1},
        status=AnnotationStatus.SUBMITTED,
    )

    url = reverse("assessments:concordance_export", args=[team.slug])
    response = client.get(url, {"eval": eval_config.id, "queue": queue.id, "field": "verdict", "show": "all"})

    assert response.status_code == 200
    reader = csv.DictReader(io.StringIO(response.content.decode()))
    rows = list(reader)
    assert len(rows) >= 1
    for row in rows:
        for value in (row["judge_verdict"], row["human_verdict"]):
            if value:
                assert not value.startswith("="), f"unneutralized formula value in CSV: {value!r}"
    matched = [row for row in rows if row["kind"] == "matched"]
    assert matched[0]["judge_verdict"] == f"'{formula_label}"
    assert matched[0]["human_verdict"] == f"'{formula_label}"


@pytest.mark.django_db()
def test_export_concordance_csv_missing_params(client):
    team = TeamWithUsersFactory.create()
    user = team.members.first()
    client.force_login(user)

    url = reverse("assessments:concordance_export", args=[team.slug])
    response = client.get(url)
    assert response.status_code == 404


@pytest.mark.django_db()
@pytest.mark.parametrize(
    "url_name",
    [pytest.param("assessments:concordance", id="view"), pytest.param("assessments:concordance_export", id="export")],
)
def test_concordance_requires_evaluation_and_annotation_permissions(client, url_name):
    team = TeamWithUsersFactory.create()
    membership = MembershipFactory.create(team=team, groups=[])
    client.force_login(membership.user)

    response = client.get(reverse(url_name, args=[team.slug]))

    assert response.status_code == 403


@pytest.mark.parametrize(
    ("eval_name", "queue_name"),
    [
        pytest.param('eval "1"; x', "queue\\name", id="quotes-and-backslash"),
        pytest.param("eval\r\nname", "queue", id="crlf"),
        pytest.param("éval", "file_d_attente", id="non-ascii"),
    ],
)
def test_export_concordance_csv_escapes_content_disposition(monkeypatch, eval_name, queue_name):
    eval_config = SimpleNamespace(name=eval_name)
    queue = SimpleNamespace(name=queue_name)
    objects = iter([eval_config, queue])
    monkeypatch.setattr(assessment_views, "get_object_or_404", lambda *args, **kwargs: next(objects))
    monkeypatch.setattr(assessment_views, "_candidate_categorical_fields", lambda *args, **kwargs: ["verdict"])
    monkeypatch.setattr(assessment_views, "_resolve_field_name", lambda *args, **kwargs: "verdict")
    monkeypatch.setattr(
        assessment_views,
        "_build_concordance_rows",
        lambda **kwargs: {"matched": [], "eval_only": [], "human_only": []},
    )

    request = SimpleNamespace(team=SimpleNamespace(), GET={"eval": "1", "queue": "2", "field": "verdict"})
    view_func = assessment_views.export_concordance_csv.__wrapped__.__wrapped__
    response = view_func(request, team_slug="team")

    expected_filename = f"concordance_{eval_name}_{queue_name}_verdict.csv".replace(" ", "_")
    assert response["Content-Disposition"] == content_disposition_header(True, expected_filename)
