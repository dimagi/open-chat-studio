import csv
import io
import json
import re
from datetime import UTC, datetime

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import Client
from django.urls import reverse

from apps.channels.models import ChannelPlatform
from apps.human_annotations.aggregation import compute_aggregates_for_queue
from apps.human_annotations.models import (
    Annotation,
    AnnotationItem,
    AnnotationItemStatus,
    AnnotationQueue,
    AnnotationQueueAggregate,
    AnnotationStatus,
)
from apps.human_annotations.tables import AnnotationSessionsSelectionTable
from apps.human_annotations.views.annotate_views import _build_annotations_context
from apps.human_annotations.views.export_views import ExportAnnotations
from apps.teams.backends import ANNOTATION_REVIEWER_GROUP
from apps.utils.factories.evaluations import EvaluationDatasetFactory, EvaluationMessageFactory
from apps.utils.factories.experiment import ChatMessageFactory, ExperimentSessionFactory
from apps.utils.factories.human_annotations import (
    AnnotationItemFactory,
    AnnotationQueueAggregateFactory,
    AnnotationQueueFactory,
)
from apps.utils.factories.team import MembershipFactory, TeamWithUsersFactory
from apps.utils.factories.user import UserFactory

User = get_user_model()


@pytest.fixture()
def team_with_users(db):
    return TeamWithUsersFactory.create()


@pytest.fixture()
def user(team_with_users):
    return team_with_users.members.first()


@pytest.fixture()
def client(user):
    c = Client()
    c.force_login(user)
    return c


@pytest.fixture()
def queue(team_with_users, user):
    return AnnotationQueueFactory.create(team=team_with_users, created_by=user)


# ===== Queue CRUD =====


@pytest.mark.django_db()
def test_queue_home(client, team_with_users):
    url = reverse("human_annotations:queue_home", args=[team_with_users.slug])
    response = client.get(url)
    assert response.status_code == 200


@pytest.mark.django_db()
def test_queue_detail_breadcrumbs(client, team_with_users, queue):
    response = client.get(reverse("human_annotations:queue_detail", args=[team_with_users.slug, queue.pk]))
    assert response.context["breadcrumbs"] == [
        ("Annotations", reverse("human_annotations:queue_home", args=[team_with_users.slug])),
        (queue.name, None),
    ]


@pytest.mark.django_db()
def test_queue_table(client, team_with_users, queue):
    url = reverse("human_annotations:queue_table", args=[team_with_users.slug])
    response = client.get(url)
    assert response.status_code == 200
    assert queue.name in response.content.decode()


@pytest.mark.django_db()
def test_create_queue(client, team_with_users):
    url = reverse("human_annotations:queue_new", args=[team_with_users.slug])
    data = {
        "name": "New Queue",
        "description": "A test queue",
        "schema": json.dumps({"score": {"type": "int", "description": "Score", "ge": 1, "le": 5}}),
        "num_reviews_required": 2,
    }
    response = client.post(url, data)
    assert response.status_code == 302
    assert AnnotationQueue.objects.filter(name="New Queue", team=team_with_users).exists()


@pytest.mark.django_db()
def test_create_queue_with_optional_field(client, team_with_users):
    """Creating a queue with required=false should persist and load correctly."""
    url = reverse("human_annotations:queue_new", args=[team_with_users.slug])
    schema = {
        "score": {"type": "int", "description": "Score"},
        "notes": {"type": "string", "description": "Notes", "required": False},
    }
    data = {
        "name": "Optional Fields Queue",
        "description": "",
        "schema": json.dumps(schema),
        "num_reviews_required": 1,
    }
    response = client.post(url, data)
    assert response.status_code == 302

    queue = AnnotationQueue.objects.get(name="Optional Fields Queue", team=team_with_users)
    assert queue.schema["notes"]["required"] is False

    # Load the edit page and verify the schema is in the context
    edit_url = reverse("human_annotations:queue_edit", args=[team_with_users.slug, queue.pk])
    response = client.get(edit_url)
    assert response.status_code == 200
    assert response.context["existing_schema"]["notes"]["required"] is False


@pytest.mark.django_db()
def test_create_queue_duplicate_name_shows_form_error(client, team_with_users, queue):
    """Creating a queue with a name that already exists for the team returns a form error, not a 500."""
    url = reverse("human_annotations:queue_new", args=[team_with_users.slug])
    data = {
        "name": queue.name,
        "description": "A test queue",
        "schema": json.dumps({"score": {"type": "int", "description": "Score", "ge": 1, "le": 5}}),
        "num_reviews_required": 1,
    }
    response = client.post(url, data)
    assert response.status_code == 200
    assert not response.context["form"].is_valid()
    assert "already exists" in str(response.context["form"].errors)
    assert AnnotationQueue.objects.filter(name=queue.name, team=team_with_users).count() == 1


@pytest.mark.django_db()
def test_edit_queue_duplicate_name_shows_form_error(client, team_with_users, queue, user):
    """Renaming a queue to collide with another queue's name returns a form error, not a 500."""
    other = AnnotationQueueFactory.create(team=team_with_users, created_by=user, name="Other Queue")
    edit_url = reverse("human_annotations:queue_edit", args=[team_with_users.slug, other.pk])
    response = client.post(
        edit_url,
        {
            "name": queue.name,
            "description": other.description,
            "schema": json.dumps(other.schema),
            "num_reviews_required": other.num_reviews_required,
        },
    )
    assert response.status_code == 200
    assert not response.context["form"].is_valid()
    assert "already exists" in str(response.context["form"].errors)
    other.refresh_from_db()
    assert other.name == "Other Queue"


@pytest.mark.django_db()
def test_edit_queue_saves_optional_field(client, team_with_users, queue):
    """Editing a queue to set required=false should persist via the update view."""
    edit_url = reverse("human_annotations:queue_edit", args=[team_with_users.slug, queue.pk])
    schema = {
        "score": {"type": "int", "description": "Score", "ge": 1, "le": 5},
        "comment": {"type": "string", "description": "Comment", "required": False},
    }
    response = client.post(
        edit_url,
        {
            "name": queue.name,
            "description": queue.description,
            "schema": json.dumps(schema),
            "num_reviews_required": queue.num_reviews_required,
        },
    )
    assert response.status_code == 302

    queue.refresh_from_db()
    assert queue.schema["comment"]["required"] is False

    # Verify the edit page renders the saved value in both context and HTML
    response = client.get(edit_url)
    assert response.context["existing_schema"]["comment"]["required"] is False
    # Check the json_script output in the rendered HTML
    html = response.content.decode()
    assert '"required": false' in html or '"required":false' in html


@pytest.mark.django_db()
def test_edit_queue_schema_locked_but_num_reviews_editable_after_annotations(client, team_with_users, queue, user):
    """After annotations start the schema builder is locked, but num_reviews_required stays editable."""
    item = AnnotationItemFactory.create(queue=queue, team=team_with_users)
    Annotation.objects.create(
        item=item,
        team=team_with_users,
        reviewer=user,
        data={"quality_score": 4, "notes": "OK"},
        status=AnnotationStatus.SUBMITTED,
    )

    url = reverse("human_annotations:queue_edit", args=[team_with_users.slug, queue.pk])
    response = client.get(url)
    assert response.status_code == 200
    form = response.context["form"]
    assert form.fields["schema"].disabled is False
    assert form.fields["num_reviews_required"].disabled is False
    assert response.context["schema_locked"] is True
    assert response.context["annotations_started"] is True


@pytest.mark.django_db()
def test_edit_queue_change_num_reviews_recomputes_item_statuses(client, team_with_users, queue, user):
    """Changing num_reviews_required via the edit view recomputes existing item statuses."""
    item = AnnotationItemFactory.create(queue=queue, team=team_with_users)
    Annotation.objects.create(
        item=item,
        team=team_with_users,
        reviewer=user,
        data={"quality_score": 4, "notes": "OK"},
        status=AnnotationStatus.SUBMITTED,
    )
    item.refresh_from_db()
    assert item.status == AnnotationItemStatus.COMPLETED  # queue default num_reviews_required == 1

    url = reverse("human_annotations:queue_edit", args=[team_with_users.slug, queue.pk])
    response = client.post(
        url,
        {
            "name": queue.name,
            "description": queue.description,
            "schema": json.dumps(queue.schema),
            "num_reviews_required": 3,
        },
    )
    assert response.status_code == 302

    queue.refresh_from_db()
    assert queue.num_reviews_required == 3
    item.refresh_from_db()
    assert item.status == AnnotationItemStatus.IN_PROGRESS


@pytest.mark.django_db()
def test_edit_locked_queue_allows_required_change(client, team_with_users, user):
    """Changing 'required' on schema fields should be allowed after annotations have started."""
    queue = AnnotationQueue.objects.create(
        team=team_with_users,
        name="Locked Queue",
        schema={
            "score": {"type": "int", "description": "Score", "ge": 1, "le": 5},
            "notes": {"type": "string", "description": "Notes"},
        },
        created_by=user,
    )
    item = AnnotationItemFactory.create(queue=queue, team=team_with_users)
    Annotation.objects.create(
        item=item,
        team=team_with_users,
        reviewer=user,
        data={"score": 4, "notes": "OK"},
        status=AnnotationStatus.SUBMITTED,
    )

    # Change 'notes' to optional — should succeed
    new_schema = {
        "score": {"type": "int", "description": "Score", "ge": 1, "le": 5},
        "notes": {"type": "string", "description": "Notes", "required": False},
    }
    url = reverse("human_annotations:queue_edit", args=[team_with_users.slug, queue.pk])
    response = client.post(
        url,
        {
            "name": queue.name,
            "description": "",
            "schema": json.dumps(new_schema),
            "num_reviews_required": queue.num_reviews_required,
        },
    )
    assert response.status_code == 302

    queue.refresh_from_db()
    assert queue.schema["notes"]["required"] is False


@pytest.mark.django_db()
def test_edit_locked_queue_rejects_structural_change(client, team_with_users, user):
    """Changing field structure (type, constraints, etc.) should be rejected after annotations."""
    queue = AnnotationQueue.objects.create(
        team=team_with_users,
        name="Locked Queue",
        schema={
            "score": {"type": "int", "description": "Score", "ge": 1, "le": 5},
        },
        created_by=user,
    )
    item = AnnotationItemFactory.create(queue=queue, team=team_with_users)
    Annotation.objects.create(
        item=item,
        team=team_with_users,
        reviewer=user,
        data={"score": 4},
        status=AnnotationStatus.SUBMITTED,
    )

    url = reverse("human_annotations:queue_edit", args=[team_with_users.slug, queue.pk])

    # Try changing the type from int to float
    bad_schema = {"score": {"type": "float", "description": "Score", "ge": 1, "le": 5}}
    response = client.post(
        url,
        {
            "name": queue.name,
            "description": "",
            "schema": json.dumps(bad_schema),
            "num_reviews_required": queue.num_reviews_required,
        },
    )
    assert response.status_code == 200  # re-renders form with error
    assert "Cannot change" in response.context["form"].errors["schema"][0]


@pytest.mark.django_db()
def test_edit_locked_queue_rejects_adding_field(client, team_with_users, user):
    """Adding a new field should be rejected after annotations."""
    queue = AnnotationQueue.objects.create(
        team=team_with_users,
        name="Locked Queue",
        schema={"score": {"type": "int", "description": "Score"}},
        created_by=user,
    )
    item = AnnotationItemFactory.create(queue=queue, team=team_with_users)
    Annotation.objects.create(
        item=item,
        team=team_with_users,
        reviewer=user,
        data={"score": 4},
        status=AnnotationStatus.SUBMITTED,
    )

    url = reverse("human_annotations:queue_edit", args=[team_with_users.slug, queue.pk])
    bad_schema = {
        "score": {"type": "int", "description": "Score"},
        "notes": {"type": "string", "description": "Notes"},
    }
    response = client.post(
        url,
        {
            "name": queue.name,
            "description": "",
            "schema": json.dumps(bad_schema),
            "num_reviews_required": queue.num_reviews_required,
        },
    )
    assert response.status_code == 200
    assert "Cannot add or remove" in response.context["form"].errors["schema"][0]


@pytest.mark.django_db()
def test_edit_queue_existing_schema_context_follows_field_order(client, team_with_users, user):
    """The edit view's existing_schema must reflect field_order, not raw jsonb key order."""
    queue = AnnotationQueue.objects.create(
        team=team_with_users,
        name="Reorder check",
        schema={
            "score": {"type": "int", "description": "Score"},
            "notes": {"type": "string", "description": "Notes"},
        },
        field_order=["score", "notes"],
        created_by=user,
    )
    queue.refresh_from_db()

    url = reverse("human_annotations:queue_edit", args=[team_with_users.slug, queue.pk])
    response = client.get(url)

    assert response.status_code == 200
    # "score" and "notes" are both 5 chars, so jsonb sorts them bytewise as ("notes", "score");
    # asserting score-before-notes is what proves field_order won over jsonb order.
    assert list(response.context["existing_schema"]) == ["score", "notes"]


@pytest.mark.django_db()
def test_edit_queue_unlocked_renders_reorder_controls(client, team_with_users, queue):
    """The schema builder shows the drag grip and both move buttons on an unlocked queue."""
    url = reverse("human_annotations:queue_edit", args=[team_with_users.slug, queue.pk])
    response = client.get(url)

    assert response.status_code == 200
    html = response.content.decode()
    assert "fa-grip-vertical" in html
    assert "fa-arrow-up" in html
    assert "fa-arrow-down" in html
    assert 'name="field_order"' in html


@pytest.mark.django_db()
def test_edit_queue_locked_still_renders_reorder_controls(client, team_with_users, user):
    """Re-order controls stay usable and promoted on a locked queue; delete stays hidden."""
    queue = AnnotationQueue.objects.create(
        team=team_with_users,
        name="Locked Queue",
        schema={
            "score": {"type": "int", "description": "Score"},
            "notes": {"type": "string", "description": "Notes"},
        },
        created_by=user,
    )
    item = AnnotationItemFactory.create(queue=queue, team=team_with_users)
    Annotation.objects.create(
        item=item,
        team=team_with_users,
        reviewer=user,
        data={"score": 4, "notes": "OK"},
        status=AnnotationStatus.SUBMITTED,
    )

    url = reverse("human_annotations:queue_edit", args=[team_with_users.slug, queue.pk])
    response = client.get(url)

    assert response.status_code == 200
    assert response.context["schema_locked"] is True
    html = response.content.decode()
    assert "fa-grip-vertical" in html
    assert "fa-arrow-up" in html
    assert "fa-arrow-down" in html

    # "border-primary/30" also appears on the pre-existing Required-checkbox :class binding
    # further down the card, so scope the check to the re-order row's own binding by
    # slicing between two anchors unique to that row.
    reorder_row_start = html.index("flex gap-2 items-center mb-1")
    reorder_row_end = html.index('x-model="field.name"')
    reorder_row_html = html[reorder_row_start:reorder_row_end]
    assert "border-primary/30" in reorder_row_html

    # x-show="!locked" also appears on unrelated controls (the choice/binary delete buttons,
    # the "Add Field" button, the Field Name label toggle), so anchor on the delete button's
    # own @click handler, which is unique, to prove *its* binding is still present.
    delete_button_pattern = re.compile(
        r'@click="removeField\(index\)"\s*x-show="!locked"\s*class="btn btn-outline btn-xs btn-error"'
    )
    assert delete_button_pattern.search(html)

    # "re-order" alone also matches the grip's "Drag to re-order" tooltip; assert the
    # locked notice's own wording distinctly from that tooltip.
    assert "You can still re-order fields" in html


@pytest.mark.django_db()
def test_queue_detail_shows_aggregates(client, team_with_users, queue, user):
    item = AnnotationItemFactory.create(queue=queue, team=team_with_users)
    Annotation.objects.create(
        item=item,
        team=team_with_users,
        reviewer=user,
        data={"quality_score": 4, "notes": "Good"},
        status=AnnotationStatus.SUBMITTED,
    )

    # Compute aggregates
    compute_aggregates_for_queue(queue)

    url = reverse("human_annotations:queue_detail", args=[team_with_users.slug, queue.pk])
    response = client.get(url)
    assert response.status_code == 200
    content = response.content.decode()
    assert "Aggregate Scores" in content
    assert "quality_score" in content


@pytest.mark.django_db()
def test_queue_detail_shows_a_count_for_each_binary_label(client, team_with_users, user):
    binary_queue = AnnotationQueueFactory.create(team=team_with_users, created_by=user, binary_schema=True)
    for value in (1, 1, 1, 0):
        item = AnnotationItemFactory.create(queue=binary_queue, team=team_with_users)
        Annotation.objects.create(
            item=item,
            team=team_with_users,
            reviewer=user,
            data={"correct": value},
            status=AnnotationStatus.SUBMITTED,
        )
    compute_aggregates_for_queue(binary_queue)

    url = reverse("human_annotations:queue_detail", args=[team_with_users.slug, binary_queue.pk])
    response = client.get(url)

    content = response.content.decode()
    assert "3/4" in content
    assert "Incorrect:" in content
    assert "1/4" in content


@pytest.mark.django_db()
@pytest.mark.parametrize(
    ("authoritative_count", "unresolved_count", "shows_split"),
    [
        pytest.param(27, 116, True, id="mixed"),
        pytest.param(85, 0, False, id="all_resolved"),
        pytest.param(0, 116, False, id="none_resolved"),
    ],
)
def test_queue_detail_aggregate_count_split(
    client, team_with_users, queue, authoritative_count, unresolved_count, shows_split
):
    count = authoritative_count + unresolved_count
    AnnotationQueueAggregate.objects.create(
        queue=queue,
        team=team_with_users,
        aggregates={
            "quality_score": {
                "type": "numeric",
                "count": count,
                "mean": 3.0,
                "authoritative_count": authoritative_count,
                "unresolved_count": unresolved_count,
            }
        },
    )

    url = reverse("human_annotations:queue_detail", args=[team_with_users.slug, queue.pk])
    content = client.get(url).content.decode()

    assert f"{count} annotations" in content
    split = f"{authoritative_count} authoritative · {unresolved_count} from unresolved items"
    assert (split in content) is shows_split


@pytest.mark.django_db()
def test_aggregates_panel_follows_field_order(client, team_with_users):
    queue = AnnotationQueueFactory.create(
        team=team_with_users,
        schema={
            "score": {"type": "int", "description": "Score"},
            "rating": {"type": "int", "description": "Rating"},
        },
        field_order=["rating", "score"],
    )
    AnnotationQueueAggregateFactory.create(
        team=team_with_users,
        queue=queue,
        aggregates={
            "rating": {"type": "numeric", "count": 1, "mean": 2},
            "score": {"type": "numeric", "count": 1, "mean": 5},
        },
    )
    client.force_login(team_with_users.members.first())

    url = reverse("human_annotations:queue_detail", args=[team_with_users.slug, queue.pk])
    response = client.get(url)

    assert response.status_code == 200
    # jsonb sorts by length first, so schema order is ("score", "rating"); asserting the
    # reverse is what proves field_order won.
    assert [name for name, _ in response.context["aggregates"]] == ["rating", "score"]


@pytest.mark.django_db()
def test_summary_column_follows_field_order(client, team_with_users, user):
    queue = AnnotationQueueFactory.create(
        team=team_with_users,
        created_by=user,
        schema={
            "score": {"type": "int", "description": "Score"},
            "notes": {"type": "string", "description": "Notes"},
        },
        field_order=["score", "notes"],
    )
    item = AnnotationItemFactory.create(queue=queue, team=team_with_users)
    Annotation.objects.create(
        item=item,
        team=team_with_users,
        reviewer=user,
        data={"score": 5, "notes": "good"},
        status=AnnotationStatus.SUBMITTED,
    )

    url = reverse("human_annotations:queue_items_table", args=[team_with_users.slug, queue.pk])
    response = client.get(url)

    assert response.status_code == 200
    content = response.content.decode()
    # "score" and "notes" are both 5 chars, so jsonb sorts them bytewise as ("notes", "score");
    # asserting score-before-notes is what proves field_order won.
    assert content.index("score: 5") < content.index("notes: good")


@pytest.mark.django_db()
def test_queue_items_table_filters_by_status(client, team_with_users, queue):
    pending_item = AnnotationItemFactory.create(queue=queue, team=team_with_users, status=AnnotationItemStatus.PENDING)
    completed_item = AnnotationItemFactory.create(
        queue=queue, team=team_with_users, status=AnnotationItemStatus.COMPLETED
    )
    url = reverse("human_annotations:queue_items_table", args=[team_with_users.slug, queue.pk])

    # Filter by pending using dynamic filter params
    response = client.get(
        url,
        {"f_status": "Pending", "op_status": "any of"},
    )
    assert response.status_code == 200
    content = response.content.decode()
    assert str(pending_item.session.external_id) in content
    assert str(completed_item.session.external_id) not in content

    # Filter by completed
    response = client.get(
        url,
        {"f_status": "Completed", "op_status": "any of"},
    )
    assert response.status_code == 200
    content = response.content.decode()
    assert str(completed_item.session.external_id) in content
    assert str(pending_item.session.external_id) not in content

    # No filter - should contain both
    response = client.get(url)
    assert response.status_code == 200
    content = response.content.decode()
    assert str(pending_item.session.external_id) in content
    assert str(completed_item.session.external_id) in content


@pytest.mark.django_db()
def test_queue_items_table_filters_by_reviewer(client, team_with_users, queue, user):
    item1 = AnnotationItemFactory.create(queue=queue, team=team_with_users)
    item2 = AnnotationItemFactory.create(queue=queue, team=team_with_users)
    Annotation.objects.create(
        item=item1,
        team=team_with_users,
        reviewer=user,
        data={},
        status=AnnotationStatus.SUBMITTED,
    )

    url = reverse("human_annotations:queue_items_table", args=[team_with_users.slug, queue.pk])

    # Filter by reviewer
    response = client.get(
        url,
        {"f_reviewer": str(user.pk), "op_reviewer": "any of"},
    )
    assert response.status_code == 200
    content = response.content.decode()
    assert str(item1.session.external_id) in content
    assert str(item2.session.external_id) not in content


@pytest.mark.django_db()
def test_queue_items_table_filters_by_session_id(client, team_with_users, queue):
    item1 = AnnotationItemFactory.create(queue=queue, team=team_with_users)
    item2 = AnnotationItemFactory.create(queue=queue, team=team_with_users)
    target_id = str(item1.session.external_id)

    url = reverse("human_annotations:queue_items_table", args=[team_with_users.slug, queue.pk])
    response = client.get(
        url,
        {"f_session_id": target_id, "op_session_id": "equals"},
    )
    assert response.status_code == 200
    content = response.content.decode()
    assert target_id in content
    assert str(item2.session.external_id) not in content


@pytest.mark.django_db()
def test_queue_detail_has_filter_context(client, team_with_users, queue):
    url = reverse("human_annotations:queue_detail", args=[team_with_users.slug, queue.pk])
    response = client.get(url)
    assert response.status_code == 200
    assert "df_filter_columns" in response.context
    assert "df_table_type" in response.context


# ===== Assignee Management =====


@pytest.mark.django_db()
def test_manage_assignees_post(client, team_with_users, queue, user):
    url = reverse("human_annotations:queue_manage_assignees", args=[team_with_users.slug, queue.pk])
    response = client.post(url, {"assignees": [user.pk]})
    assert response.status_code == 302
    assert user in queue.assignees.all()


# ===== Annotator UI =====


@pytest.mark.django_db()
def test_annotate_queue_no_items(client, team_with_users, queue):
    url = reverse("human_annotations:annotate_queue", args=[team_with_users.slug, queue.pk])
    response = client.get(url)
    # Should redirect when no items to annotate
    assert response.status_code == 302


@pytest.mark.django_db()
def test_annotate_queue_with_item(client, team_with_users, queue):
    AnnotationItemFactory.create(queue=queue, team=team_with_users)
    url = reverse("human_annotations:annotate_queue", args=[team_with_users.slug, queue.pk])
    response = client.get(url)
    assert response.status_code == 200


@pytest.mark.django_db()
def test_submit_annotation(client, team_with_users, queue, user):
    item = AnnotationItemFactory.create(queue=queue, team=team_with_users)
    url = reverse(
        "human_annotations:submit_annotation",
        args=[team_with_users.slug, queue.pk, item.pk],
    )
    data = {"quality_score": 4, "notes": "Looks good"}
    response = client.post(url, data)
    assert response.status_code == 302

    annotation = Annotation.objects.get(item=item, reviewer=user)
    assert annotation.data["quality_score"] == 4
    assert annotation.status == AnnotationStatus.SUBMITTED

    item.refresh_from_db()
    assert item.review_count == 1
    assert item.status == AnnotationItemStatus.COMPLETED


@pytest.mark.django_db()
def test_submit_annotation_duplicate(client, team_with_users, queue, user):
    item = AnnotationItemFactory.create(queue=queue, team=team_with_users)
    Annotation.objects.create(
        item=item,
        team=team_with_users,
        reviewer=user,
        data={"quality_score": 3, "notes": "First"},
        status=AnnotationStatus.SUBMITTED,
    )
    url = reverse(
        "human_annotations:submit_annotation",
        args=[team_with_users.slug, queue.pk, item.pk],
    )
    response = client.post(url, {"quality_score": 5, "notes": "Second"})
    assert response.status_code == 302
    # Should not create a duplicate
    assert Annotation.objects.filter(item=item, reviewer=user).count() == 1


@pytest.mark.django_db()
def test_skip_item(client, team_with_users, queue):
    item1 = AnnotationItemFactory.create(queue=queue, team=team_with_users)
    item2 = AnnotationItemFactory.create(queue=queue, team=team_with_users)
    # Without skip, should get item1 (oldest)
    url = reverse("human_annotations:annotate_queue", args=[team_with_users.slug, queue.pk])
    response = client.get(url)
    assert response.status_code == 200
    assert response.context["item"].pk == item1.pk

    # With skip=item1, should get item2
    response = client.get(url, {"skip": item1.pk})
    assert response.status_code == 200
    assert response.context["item"].pk == item2.pk


@pytest.mark.django_db()
@pytest.mark.parametrize("second_action", [pytest.param("skip", id="skip"), pytest.param("submit", id="submit")])
def test_skipped_item_not_shown_again_before_other_items(client, team_with_users, queue, second_action):
    item1, item2, item3 = AnnotationItemFactory.create_batch(3, queue=queue, team=team_with_users)
    url = reverse("human_annotations:annotate_queue", args=[team_with_users.slug, queue.pk])
    assert client.get(url, {"skip": item1.pk}).context["item"].pk == item2.pk

    if second_action == "skip":
        response = client.get(url, {"skip": item2.pk})
    else:
        submit_url = reverse("human_annotations:submit_annotation", args=[team_with_users.slug, queue.pk, item2.pk])
        response = client.post(submit_url, {"quality_score": 4, "notes": "Fine"}, follow=True)
        assert Annotation.objects.filter(item=item2).exists()

    assert response.context["item"].pk == item3.pk


@pytest.mark.django_db()
def test_skipped_items_shown_again_once_only_skipped_items_remain(client, team_with_users, queue):
    item1, item2 = AnnotationItemFactory.create_batch(2, queue=queue, team=team_with_users)
    url = reverse("human_annotations:annotate_queue", args=[team_with_users.slug, queue.pk])
    client.get(url, {"skip": item1.pk})

    response = client.get(url, {"skip": item2.pk})

    assert response.context["item"].pk == item1.pk
    # The skip list starts again, so skipping item1 now moves on to item2
    assert client.get(url, {"skip": item1.pk}).context["item"].pk == item2.pk


@pytest.mark.django_db()
def test_skipping_only_remaining_item_shows_it_again(client, team_with_users, queue):
    item = AnnotationItemFactory.create(queue=queue, team=team_with_users)
    url = reverse("human_annotations:annotate_queue", args=[team_with_users.slug, queue.pk])

    response = client.get(url, {"skip": item.pk})

    assert response.status_code == 200
    assert response.context["item"].pk == item.pk


@pytest.mark.django_db()
def test_skipped_items_are_tracked_per_queue(client, team_with_users, queue, user):
    other_queue = AnnotationQueueFactory.create(team=team_with_users, created_by=user)
    item1, _item2 = AnnotationItemFactory.create_batch(2, queue=queue, team=team_with_users)
    other_item1, _other_item2 = AnnotationItemFactory.create_batch(2, queue=other_queue, team=team_with_users)
    client.get(reverse("human_annotations:annotate_queue", args=[team_with_users.slug, queue.pk]), {"skip": item1.pk})

    response = client.get(reverse("human_annotations:annotate_queue", args=[team_with_users.slug, other_queue.pk]))

    assert response.context["item"].pk == other_item1.pk


@pytest.mark.django_db()
def test_invalid_skip_value_is_ignored(client, team_with_users, queue):
    item = AnnotationItemFactory.create(queue=queue, team=team_with_users)
    url = reverse("human_annotations:annotate_queue", args=[team_with_users.slug, queue.pk])

    response = client.get(url, {"skip": "not-a-number"})

    assert response.status_code == 200
    assert response.context["item"].pk == item.pk


@pytest.mark.django_db()
def test_opening_queue_page_forgets_skipped_items(client, team_with_users, queue):
    # Set up two items in one queue. item1 is created first, so it is normally shown first
    item1, item2 = AnnotationItemFactory.create_batch(2, queue=queue, team=team_with_users)
    queue_args = [team_with_users.slug, queue.pk]
    url = reverse("human_annotations:annotate_queue", args=queue_args)

    # Skip item1, so item2 is shown. `client` keeps its session between requests, like a browser
    assert client.get(url, {"skip": item1.pk}).context["item"].pk == item2.pk

    # Go back to the queue page, which has both the "Start Annotating" and "Annotate" buttons
    client.get(reverse("human_annotations:queue_detail", args=queue_args))

    # Start annotating again. The skip has been forgotten, so item1 is shown.
    # `context` holds the values given to the template
    response = client.get(url)
    assert response.context["item"].pk == item1.pk


@pytest.mark.django_db()
def test_annotate_item_specific(client, team_with_users, queue):
    item = AnnotationItemFactory.create(queue=queue, team=team_with_users)
    url = reverse(
        "human_annotations:annotate_item",
        args=[team_with_users.slug, queue.pk, item.pk],
    )
    response = client.get(url)
    assert response.status_code == 200
    assert response.context["item"].pk == item.pk


@pytest.mark.django_db()
def test_annotate_item_already_annotated(client, team_with_users, queue, user):
    item = AnnotationItemFactory.create(queue=queue, team=team_with_users)
    Annotation.objects.create(
        item=item,
        team=team_with_users,
        reviewer=user,
        data={"quality_score": 3},
        status=AnnotationStatus.SUBMITTED,
    )
    url = reverse(
        "human_annotations:annotate_item",
        args=[team_with_users.slug, queue.pk, item.pk],
    )
    response = client.get(url)
    assert response.status_code == 200
    assert response.context["can_annotate"] is False
    assert response.context["form"] is None
    assert len(response.context["annotations"]) == 1
    assert response.context["annotations"][0]["reviewer"] == user


@pytest.mark.django_db()
def test_annotate_item_non_assignee_can_view(client, team_with_users, queue):
    """Non-assignees can view item content but not the annotation form."""
    other_user = User.objects.create_user(username="other", password="test")
    queue.assignees.add(other_user)
    item = AnnotationItemFactory.create(queue=queue, team=team_with_users)
    url = reverse(
        "human_annotations:annotate_item",
        args=[team_with_users.slug, queue.pk, item.pk],
    )
    response = client.get(url)
    assert response.status_code == 200
    assert response.context["can_annotate"] is False
    assert response.context["form"] is None
    assert response.context["annotations"] == []


@pytest.mark.django_db()
def test_flag_item_with_reason(client, team_with_users, queue, user):
    item = AnnotationItemFactory.create(queue=queue, team=team_with_users)
    url = reverse(
        "human_annotations:flag_item",
        args=[team_with_users.slug, queue.pk, item.pk],
    )
    response = client.post(url, {"flag_reason": "Content seems wrong"})
    assert response.status_code == 302
    item.refresh_from_db()
    assert item.status == AnnotationItemStatus.FLAGGED
    assert len(item.flags) == 1
    assert item.flags[0]["reason"] == "Content seems wrong"
    assert item.flags[0]["user_id"] == user.pk
    assert item.flags[0]["user"] != ""


@pytest.mark.django_db()
def test_unflag_item(client, team_with_users, queue):
    item = AnnotationItemFactory.create(queue=queue, team=team_with_users)
    item.status = AnnotationItemStatus.FLAGGED
    item.flags = [{"user": "Test", "user_id": 1, "reason": "Bad data", "timestamp": "2024-01-01T00:00:00"}]
    item.save(update_fields=["status", "flags"])

    url = reverse(
        "human_annotations:unflag_item",
        args=[team_with_users.slug, queue.pk, item.pk],
    )
    response = client.post(url)
    assert response.status_code == 302
    item.refresh_from_db()
    assert item.status == AnnotationItemStatus.PENDING
    assert item.flags == []


@pytest.mark.django_db()
def test_unflag_item_with_reviews(client, team_with_users, queue, user):
    """Unflagging an item with existing reviews should set status to IN_PROGRESS."""
    item = AnnotationItemFactory.create(queue=queue, team=team_with_users)
    Annotation.objects.create(
        item=item,
        team=team_with_users,
        reviewer=user,
        data={"quality_score": 3, "notes": "OK"},
        status=AnnotationStatus.SUBMITTED,
    )
    item.status = AnnotationItemStatus.FLAGGED
    item.flags = [{"user": "Test", "user_id": 1, "reason": "Needs check", "timestamp": "2024-01-01T00:00:00"}]
    item.save(update_fields=["status", "flags"])

    url = reverse(
        "human_annotations:unflag_item",
        args=[team_with_users.slug, queue.pk, item.pk],
    )
    response = client.post(url)
    assert response.status_code == 302
    item.refresh_from_db()
    assert item.status == AnnotationItemStatus.COMPLETED  # num_reviews_required=1
    assert item.flags == []


@pytest.mark.django_db()
def test_flag_item_htmx(client, team_with_users, queue):
    item = AnnotationItemFactory.create(queue=queue, team=team_with_users)
    url = reverse(
        "human_annotations:flag_item",
        args=[team_with_users.slug, queue.pk, item.pk],
    )
    response = client.post(url, HTTP_HX_REQUEST="true")
    assert response.status_code == 204
    assert "HX-Redirect" in response
    item.refresh_from_db()
    assert item.status == AnnotationItemStatus.FLAGGED


# ===== Edit annotation =====


@pytest.mark.django_db()
def test_edit_annotation_updates_data_and_recomputes_aggregates(client, team_with_users, queue, user):
    item = AnnotationItemFactory.create(queue=queue, team=team_with_users)
    annotation = Annotation.objects.create(
        item=item,
        team=team_with_users,
        reviewer=user,
        data={"quality_score": 3, "notes": "Initial"},
        status=AnnotationStatus.SUBMITTED,
    )
    # Creation triggered aggregate compute with quality_score=3
    queue.refresh_from_db()
    assert queue.aggregate.aggregates["quality_score"]["mean"] == 3

    url = reverse(
        "human_annotations:edit_annotation",
        args=[team_with_users.slug, queue.pk, item.pk, annotation.pk],
    )
    response = client.post(url, {"quality_score": 5, "notes": "Updated"})
    assert response.status_code == 302

    annotation.refresh_from_db()
    assert annotation.data == {"quality_score": 5, "notes": "Updated"}

    queue.refresh_from_db()
    assert queue.aggregate.aggregates["quality_score"]["mean"] == 5


@pytest.mark.django_db()
def test_edit_annotation_forbidden_for_other_user(client, team_with_users, queue):
    other_user = team_with_users.members.exclude(id=team_with_users.members.first().id).first()
    item = AnnotationItemFactory.create(queue=queue, team=team_with_users)
    annotation = Annotation.objects.create(
        item=item,
        team=team_with_users,
        reviewer=other_user,
        data={"quality_score": 2, "notes": "Theirs"},
        status=AnnotationStatus.SUBMITTED,
    )
    url = reverse(
        "human_annotations:edit_annotation",
        args=[team_with_users.slug, queue.pk, item.pk, annotation.pk],
    )
    response = client.post(url, {"quality_score": 5, "notes": "Hijacked"})
    assert response.status_code == 403

    annotation.refresh_from_db()
    assert annotation.data == {"quality_score": 2, "notes": "Theirs"}


@pytest.mark.django_db()
def test_edit_annotation_works_after_item_completed(client, team_with_users, queue, user):
    item = AnnotationItemFactory.create(queue=queue, team=team_with_users)
    annotation = Annotation.objects.create(
        item=item,
        team=team_with_users,
        reviewer=user,
        data={"quality_score": 3, "notes": "First"},
        status=AnnotationStatus.SUBMITTED,
    )
    item.refresh_from_db()
    assert item.status == AnnotationItemStatus.COMPLETED  # queue.num_reviews_required == 1

    url = reverse(
        "human_annotations:edit_annotation",
        args=[team_with_users.slug, queue.pk, item.pk, annotation.pk],
    )
    response = client.post(url, {"quality_score": 4, "notes": "Updated"})
    assert response.status_code == 302
    annotation.refresh_from_db()
    assert annotation.data == {"quality_score": 4, "notes": "Updated"}


# ===== Export =====

# ----- _pivot_annotations -----


def _pivot(queue):
    """Build the same querysets ExportAnnotations.get() does and run the pivot."""
    annotations = Annotation.objects.filter(item__queue=queue, status=AnnotationStatus.SUBMITTED)
    flagged_items = AnnotationItem.objects.filter(queue=queue, status=AnnotationItemStatus.FLAGGED)
    return ExportAnnotations()._pivot_annotations(annotations, flagged_items, list(queue.schema.keys()))


@pytest.mark.django_db()
def test_pivot_single_annotator_single_field():
    queue = AnnotationQueueFactory.create(schema={"quality_score": {"type": "int", "description": "Quality"}})
    item = AnnotationItemFactory.create(queue=queue)
    alice = UserFactory.create(username="alice@example.com", email="alice@example.com")
    Annotation.objects.create(
        item=item, team=queue.team, reviewer=alice, data={"quality_score": 5}, status=AnnotationStatus.SUBMITTED
    )

    fieldnames, rows = _pivot(queue)

    assert fieldnames == [
        "item_id",
        "item_type",
        "session_id",
        "flagged",
        "flags",
        "field",
        "authoritative_annotator",
        "annotated_at",
        "alice@example.com",
    ]
    assert len(rows) == 1
    row = rows[0]
    assert row["item_id"] == item.pk
    assert row["item_type"] == item.item_type
    assert row["field"] == "quality_score"
    assert row["flagged"] is False
    assert row["alice@example.com"] == 5


@pytest.mark.django_db()
def test_pivot_multiple_schema_fields_produces_one_row_per_field():
    queue = AnnotationQueueFactory.create()  # default schema: quality_score, notes
    item = AnnotationItemFactory.create(queue=queue)
    alice = UserFactory.create(username="alice@example.com", email="alice@example.com")
    Annotation.objects.create(
        item=item,
        team=queue.team,
        reviewer=alice,
        data={"quality_score": 5, "notes": "Great"},
        status=AnnotationStatus.SUBMITTED,
    )

    _, rows = _pivot(queue)

    assert len(rows) == 2
    rows_by_field = {r["field"]: r for r in rows}
    assert rows_by_field.keys() == {"quality_score", "notes"}
    assert rows_by_field["quality_score"]["alice@example.com"] == 5
    assert rows_by_field["notes"]["alice@example.com"] == "Great"


@pytest.mark.parametrize(
    ("alice_score", "bob_score"),
    [
        pytest.param(5, 5, id="agreeing"),
        pytest.param(5, 2, id="disagreeing"),
    ],
)
@pytest.mark.django_db()
def test_pivot_two_annotators_values_attributed_to_correct_columns(alice_score, bob_score):
    queue = AnnotationQueueFactory.create(schema={"quality_score": {"type": "int", "description": "Quality"}})
    item = AnnotationItemFactory.create(queue=queue)
    alice = UserFactory.create(username="alice@example.com", email="alice@example.com")
    bob = UserFactory.create(username="bob@example.com", email="bob@example.com")
    Annotation.objects.create(
        item=item,
        team=queue.team,
        reviewer=alice,
        data={"quality_score": alice_score},
        status=AnnotationStatus.SUBMITTED,
    )
    Annotation.objects.create(
        item=item, team=queue.team, reviewer=bob, data={"quality_score": bob_score}, status=AnnotationStatus.SUBMITTED
    )

    _, rows = _pivot(queue)

    assert len(rows) == 1
    row = rows[0]
    assert row["alice@example.com"] == alice_score
    assert row["bob@example.com"] == bob_score


@pytest.mark.django_db()
def test_pivot_three_annotators_each_value_attributed_to_own_column():
    queue = AnnotationQueueFactory.create(schema={"quality_score": {"type": "int", "description": "Quality"}})
    item = AnnotationItemFactory.create(queue=queue)
    alice = UserFactory.create(username="alice@example.com", email="alice@example.com")
    bob = UserFactory.create(username="bob@example.com", email="bob@example.com")
    carol = UserFactory.create(username="carol@example.com", email="carol@example.com")
    Annotation.objects.create(
        item=item, team=queue.team, reviewer=alice, data={"quality_score": 5}, status=AnnotationStatus.SUBMITTED
    )
    Annotation.objects.create(
        item=item, team=queue.team, reviewer=bob, data={"quality_score": 3}, status=AnnotationStatus.SUBMITTED
    )
    Annotation.objects.create(
        item=item, team=queue.team, reviewer=carol, data={"quality_score": 1}, status=AnnotationStatus.SUBMITTED
    )

    fieldnames, rows = _pivot(queue)

    assert fieldnames[8:] == ["alice@example.com", "bob@example.com", "carol@example.com"]
    assert len(rows) == 1
    row = rows[0]
    assert row["alice@example.com"] == 5
    assert row["bob@example.com"] == 3
    assert row["carol@example.com"] == 1


@pytest.mark.django_db()
def test_pivot_authoritative_annotator_populated_when_pick_set():
    queue = AnnotationQueueFactory.create(
        schema={"quality_score": {"type": "int", "description": "Quality"}}, num_reviews_required=1
    )
    item = AnnotationItemFactory.create(queue=queue)
    alice = UserFactory.create(username="alice@example.com", email="alice@example.com")
    # num_reviews_required=1 means a single submitted review auto-marks itself authoritative.
    Annotation.objects.create(
        item=item, team=queue.team, reviewer=alice, data={"quality_score": 5}, status=AnnotationStatus.SUBMITTED
    )

    _, rows = _pivot(queue)

    assert rows[0]["authoritative_annotator"] == "alice@example.com"


@pytest.mark.django_db()
def test_pivot_authoritative_annotator_blank_when_no_pick_set():
    queue = AnnotationQueueFactory.create(
        schema={"quality_score": {"type": "int", "description": "Quality"}}, num_reviews_required=2
    )
    item = AnnotationItemFactory.create(queue=queue)
    alice = UserFactory.create(username="alice@example.com", email="alice@example.com")
    bob = UserFactory.create(username="bob@example.com", email="bob@example.com")
    Annotation.objects.create(
        item=item, team=queue.team, reviewer=alice, data={"quality_score": 5}, status=AnnotationStatus.SUBMITTED
    )
    Annotation.objects.create(
        item=item, team=queue.team, reviewer=bob, data={"quality_score": 2}, status=AnnotationStatus.SUBMITTED
    )

    _, rows = _pivot(queue)

    assert rows[0]["authoritative_annotator"] == ""


@pytest.mark.django_db()
def test_pivot_annotated_at_is_max_created_at_across_item_annotations():
    queue = AnnotationQueueFactory.create(
        schema={"quality_score": {"type": "int", "description": "Quality"}}, num_reviews_required=2
    )
    item = AnnotationItemFactory.create(queue=queue)
    alice = UserFactory.create(username="alice@example.com", email="alice@example.com")
    bob = UserFactory.create(username="bob@example.com", email="bob@example.com")
    earlier = Annotation.objects.create(
        item=item, team=queue.team, reviewer=alice, data={"quality_score": 5}, status=AnnotationStatus.SUBMITTED
    )
    Annotation.objects.filter(pk=earlier.pk).update(created_at=datetime(2024, 1, 1, tzinfo=UTC))
    later = Annotation.objects.create(
        item=item, team=queue.team, reviewer=bob, data={"quality_score": 2}, status=AnnotationStatus.SUBMITTED
    )
    Annotation.objects.filter(pk=later.pk).update(created_at=datetime(2024, 6, 1, tzinfo=UTC))

    _, rows = _pivot(queue)

    assert rows[0]["annotated_at"] == datetime(2024, 6, 1, tzinfo=UTC).isoformat()


@pytest.mark.django_db()
def test_pivot_flagged_item_with_no_annotations_produces_one_blank_row():
    queue = AnnotationQueueFactory.create(schema={"quality_score": {"type": "int", "description": "Quality"}})
    normal_item = AnnotationItemFactory.create(queue=queue)
    alice = UserFactory.create(username="alice@example.com", email="alice@example.com")
    Annotation.objects.create(
        item=normal_item,
        team=queue.team,
        reviewer=alice,
        data={"quality_score": 5},
        status=AnnotationStatus.SUBMITTED,
    )
    flag_reason = "Needs review"
    flagged_item = AnnotationItemFactory.create(
        queue=queue,
        status=AnnotationItemStatus.FLAGGED,
        flags=[{"user": "alice", "user_id": alice.id, "reason": flag_reason, "timestamp": "2024-01-01T00:00:00"}],
    )

    _, rows = _pivot(queue)

    flagged_rows = [r for r in rows if r["item_id"] == flagged_item.pk]
    assert len(flagged_rows) == 1
    row = flagged_rows[0]
    assert row["flagged"] is True
    assert row["field"] == ""
    assert row["authoritative_annotator"] == ""
    assert row["annotated_at"] == ""
    assert row["alice@example.com"] == ""
    assert flag_reason in row["flags"]


@pytest.mark.django_db()
def test_pivot_flagged_item_with_submitted_annotation_produces_single_flagged_row():
    """A flagged item can already have a submitted annotation (flagging doesn't block prior
    submissions). It must not also produce a separate, contradictory blank flagged=True row."""
    queue = AnnotationQueueFactory.create(schema={"quality_score": {"type": "int", "description": "Quality"}})
    alice = UserFactory.create(username="alice@example.com", email="alice@example.com")
    flag_reason = "Needs review"
    item = AnnotationItemFactory.create(
        queue=queue,
        status=AnnotationItemStatus.FLAGGED,
        flags=[{"user": "alice", "user_id": alice.id, "reason": flag_reason, "timestamp": "2024-01-01T00:00:00"}],
    )
    Annotation.objects.create(
        item=item, team=queue.team, reviewer=alice, data={"quality_score": 5}, status=AnnotationStatus.SUBMITTED
    )

    _, rows = _pivot(queue)

    item_rows = [r for r in rows if r["item_id"] == item.pk]
    assert len(item_rows) == 1
    row = item_rows[0]
    assert row["flagged"] is True
    assert row["field"] == "quality_score"
    assert row["alice@example.com"] == 5


@pytest.mark.django_db()
def test_pivot_pending_item_with_no_annotations_produces_no_rows():
    queue = AnnotationQueueFactory.create(schema={"quality_score": {"type": "int", "description": "Quality"}})
    annotated_item = AnnotationItemFactory.create(queue=queue)
    alice = UserFactory.create(username="alice@example.com", email="alice@example.com")
    Annotation.objects.create(
        item=annotated_item,
        team=queue.team,
        reviewer=alice,
        data={"quality_score": 5},
        status=AnnotationStatus.SUBMITTED,
    )
    pending_item = AnnotationItemFactory.create(queue=queue)  # no annotation, not flagged

    _, rows = _pivot(queue)

    assert len(rows) == 1  # only the annotated item's single schema field
    assert all(r["item_id"] != pending_item.pk for r in rows)


@pytest.mark.django_db()
def test_pivot_annotator_columns_sorted_alphabetically_regardless_of_submission_order():
    queue = AnnotationQueueFactory.create(schema={"quality_score": {"type": "int", "description": "Quality"}})
    item = AnnotationItemFactory.create(queue=queue)
    zack = UserFactory.create(username="zack@example.com", email="zack@example.com")
    alice = UserFactory.create(username="alice@example.com", email="alice@example.com")
    mike = UserFactory.create(username="mike@example.com", email="mike@example.com")
    # Submitted in reverse-alphabetical order on purpose.
    Annotation.objects.create(
        item=item, team=queue.team, reviewer=zack, data={"quality_score": 1}, status=AnnotationStatus.SUBMITTED
    )

    other_item = AnnotationItemFactory.create(queue=queue)
    Annotation.objects.create(
        item=other_item, team=queue.team, reviewer=mike, data={"quality_score": 2}, status=AnnotationStatus.SUBMITTED
    )
    Annotation.objects.create(
        item=other_item, team=queue.team, reviewer=alice, data={"quality_score": 3}, status=AnnotationStatus.SUBMITTED
    )

    fieldnames, _ = _pivot(queue)

    annotator_columns = fieldnames[8:]  # everything after the 8 fixed columns
    assert annotator_columns == ["alice@example.com", "mike@example.com", "zack@example.com"]


@pytest.mark.django_db()
def test_export_csv(client, team_with_users, queue, user):
    item = AnnotationItemFactory.create(queue=queue, team=team_with_users)
    Annotation.objects.create(
        item=item,
        team=team_with_users,
        reviewer=user,
        data={"quality_score": 5, "notes": "Great"},
        status=AnnotationStatus.SUBMITTED,
    )
    flag_reason = "Incorrect annotation"
    flagged_item = AnnotationItemFactory.create(
        queue=queue,
        team=team_with_users,
        status=AnnotationItemStatus.FLAGGED,
        flags=[{"user": user.username, "user_id": user.id, "reason": flag_reason, "timestamp": "2024-01-01T00:00:00"}],
    )
    # Flagged items have no annotations — flagging skips submission
    url = reverse("human_annotations:queue_export", args=[team_with_users.slug, queue.pk])
    response = client.get(url, {"format": "csv"})
    assert response.status_code == 200
    assert response["Content-Type"] == "text/csv"
    reader = csv.DictReader(io.StringIO(response.content.decode()))
    rows = list(reader)

    # Normal item: one row per schema field, value under the reviewer's email column
    normal_rows = {r["field"]: r for r in rows if r["item_id"] == str(item.pk)}
    assert normal_rows.keys() == {"quality_score", "notes"}
    assert normal_rows["quality_score"][user.email] == "5"
    assert normal_rows["notes"][user.email] == "Great"
    assert normal_rows["quality_score"]["session_id"] == str(item.session.external_id)
    assert normal_rows["quality_score"]["flagged"] == "False"

    # Flagged item: exactly one row, no field, no annotator value
    flagged_rows = [r for r in rows if r["item_id"] == str(flagged_item.pk)]
    assert len(flagged_rows) == 1
    flagged = flagged_rows[0]
    assert flagged["session_id"] == str(flagged_item.session.external_id)
    assert flagged["flagged"] == "True"
    assert flag_reason in flagged["flags"]
    assert flagged["field"] == ""
    assert flagged[user.email] == ""


@pytest.mark.parametrize(
    ("raw_value", "expected_cell"),
    [
        pytest.param("=1+1", "'=1+1", id="equals-prefix"),
        pytest.param("+1+1", "'+1+1", id="plus-prefix"),
        pytest.param("-1+1", "'-1+1", id="minus-prefix"),
        pytest.param("@SUM(A1)", "'@SUM(A1)", id="at-prefix"),
        pytest.param("Great", "Great", id="ordinary-value-untouched"),
    ],
)
@pytest.mark.django_db()
def test_export_csv_neutralizes_formula_injection_in_annotation_values(
    client, team_with_users, queue, user, raw_value, expected_cell
):
    """Annotation values are annotator-controlled free text. A leading =, +, -, or @ would
    execute as a formula if the CSV is opened in spreadsheet software, so it must be neutralized."""
    item = AnnotationItemFactory.create(queue=queue, team=team_with_users)
    Annotation.objects.create(
        item=item,
        team=team_with_users,
        reviewer=user,
        data={"quality_score": 5, "notes": raw_value},
        status=AnnotationStatus.SUBMITTED,
    )
    url = reverse("human_annotations:queue_export", args=[team_with_users.slug, queue.pk])
    response = client.get(url, {"format": "csv"})
    reader = csv.DictReader(io.StringIO(response.content.decode()))
    rows = list(reader)

    notes_row = next(r for r in rows if r["field"] == "notes")
    assert notes_row[user.email] == expected_cell


@pytest.mark.django_db()
def test_export_csv_query_count_does_not_scale_with_annotation_count(
    client, team_with_users, queue, user, django_assert_max_num_queries
):
    other_user = UserFactory.create(username="other@example.com", email="other@example.com")
    for _ in range(3):
        item = AnnotationItemFactory.create(queue=queue, team=team_with_users)
        Annotation.objects.create(
            item=item, team=team_with_users, reviewer=user, data={"quality_score": 5}, status=AnnotationStatus.SUBMITTED
        )
        Annotation.objects.create(
            item=item,
            team=team_with_users,
            reviewer=other_user,
            data={"quality_score": 3},
            status=AnnotationStatus.SUBMITTED,
        )
    # 6 annotations from 2 distinct reviewers. Without select_related("reviewer") on the
    # annotations queryset, accessing ann.reviewer.email in _pivot_annotations issues one
    # query per annotation instead of per distinct reviewer - this bounds it regardless of
    # how many annotations exist. Baseline with the fix in place is 12 (session/auth/permission
    # overhead + queue/annotations/flagged_items lookups); ceiling leaves headroom for
    # unrelated incidental query changes without masking a real N+1 regression.
    url = reverse("human_annotations:queue_export", args=[team_with_users.slug, queue.pk])
    with django_assert_max_num_queries(15):
        response = client.get(url, {"format": "csv"})
    assert response.status_code == 200


@pytest.mark.django_db()
def test_export_jsonl_query_count_does_not_scale_with_annotation_count(
    client, team_with_users, queue, user, django_assert_max_num_queries
):
    other_user = UserFactory.create(username="other@example.com", email="other@example.com")
    for _ in range(3):
        item = AnnotationItemFactory.create(queue=queue, team=team_with_users)
        Annotation.objects.create(
            item=item, team=team_with_users, reviewer=user, data={"quality_score": 5}, status=AnnotationStatus.SUBMITTED
        )
        Annotation.objects.create(
            item=item,
            team=team_with_users,
            reviewer=other_user,
            data={"quality_score": 3},
            status=AnnotationStatus.SUBMITTED,
        )
    # Same N+1 guard as the CSV path: _jsonl_item_record reads ann.reviewer.email, covered by the
    # shared select_related("reviewer") on the annotations queryset. Ceiling matches the CSV test.
    url = reverse("human_annotations:queue_export", args=[team_with_users.slug, queue.pk])
    with django_assert_max_num_queries(15):
        response = client.get(url, {"format": "jsonl"})
    assert response.status_code == 200


@pytest.mark.django_db()
def test_export_jsonl(client, team_with_users, queue, user):
    item = AnnotationItemFactory.create(queue=queue, team=team_with_users)
    Annotation.objects.create(
        item=item,
        team=team_with_users,
        reviewer=user,
        data={"quality_score": 5, "notes": "Great"},
        status=AnnotationStatus.SUBMITTED,
    )
    flag_reason = "Spam content"
    flagged_item = AnnotationItemFactory.create(
        queue=queue,
        team=team_with_users,
        status=AnnotationItemStatus.FLAGGED,
        flags=[{"user": user.username, "user_id": user.id, "reason": flag_reason, "timestamp": "2024-01-01T00:00:00"}],
    )
    # Flagged items have no annotations — flagging skips submission
    experiment_session = ExperimentSessionFactory.create(team=team_with_users)
    chat_message = ChatMessageFactory.create(chat=experiment_session.chat, message_type="human", content="test")
    message_item = AnnotationItemFactory.create(
        queue=queue,
        team=team_with_users,
        session=None,
        item_type="message",
        message=chat_message,
    )
    Annotation.objects.create(
        item=message_item,
        team=team_with_users,
        reviewer=user,
        data={"quality_score": 4, "notes": ""},
        status=AnnotationStatus.SUBMITTED,
    )
    url = reverse("human_annotations:queue_export", args=[team_with_users.slug, queue.pk])
    response = client.get(url, {"format": "jsonl"})
    assert response.status_code == 200
    assert response["Content-Type"] == "application/jsonl"
    records = [json.loads(line) for line in response.content.decode().strip().split("\n")]
    records_by_item = {r["item_id"]: r for r in records}

    # Normal item — one record per item, per-field values keyed by annotator
    normal = records_by_item[item.pk]
    assert normal["fields"]["quality_score"] == {user.email: 5}
    assert normal["session_id"] == str(item.session.external_id)
    assert normal["flagged"] is False
    assert normal["flags"] == []
    assert "annotation" not in normal

    # Flagged item — no annotation, but still appears in export with empty fields
    flagged = records_by_item[flagged_item.pk]
    assert flagged["flagged"] is True
    assert flagged["flags"] == [
        {"user": user.username, "user_id": user.id, "reason": flag_reason, "timestamp": "2024-01-01T00:00:00"}
    ]
    assert flagged["annotated_at"] == ""
    assert flagged["fields"] == {}

    # Message item — session_id falls back to message.chat.experiment_session
    msg = records_by_item[message_item.pk]
    assert msg["session_id"] == str(experiment_session.external_id)


@pytest.mark.django_db()
def test_export_jsonl_pivots_to_one_record_per_item_with_fields_nested(client, team_with_users):
    """Option B: one JSONL record per item, item-level facts once, per-field values keyed by annotator."""
    queue = AnnotationQueueFactory.create(
        team=team_with_users,
        num_reviews_required=2,
        schema={
            "tone": {"type": "string", "description": "Tone"},
            "accuracy": {"type": "string", "description": "Accuracy"},
        },
    )
    item = AnnotationItemFactory.create(queue=queue, team=team_with_users)
    alice = UserFactory.create(username="alice@example.com", email="alice@example.com")
    bob = UserFactory.create(username="bob@example.com", email="bob@example.com")
    Annotation.objects.create(
        item=item,
        team=team_with_users,
        reviewer=alice,
        data={"tone": "friendly and encouraging", "accuracy": "fully accurate"},
        status=AnnotationStatus.SUBMITTED,
    )
    bob_annotation = Annotation.objects.create(
        item=item,
        team=team_with_users,
        reviewer=bob,
        data={"tone": "overly casual", "accuracy": "partially accurate"},
        status=AnnotationStatus.SUBMITTED,
    )
    Annotation.objects.filter(pk=bob_annotation.pk).update(is_authoritative=True)

    url = reverse("human_annotations:queue_export", args=[team_with_users.slug, queue.pk])
    response = client.get(url, {"format": "jsonl"})

    assert response.status_code == 200
    lines = response.content.decode().strip().split("\n")
    assert len(lines) == 1
    record = json.loads(lines[0])

    assert record["item_id"] == item.pk
    assert record["item_type"] == item.item_type
    assert record["flagged"] is False
    assert record["authoritative_annotator"] == "bob@example.com"
    assert record["fields"] == {
        "tone": {"alice@example.com": "friendly and encouraging", "bob@example.com": "overly casual"},
        "accuracy": {"alice@example.com": "fully accurate", "bob@example.com": "partially accurate"},
    }
    # Annotator keys are sorted for deterministic output / stable diffs.
    assert list(record["fields"]["tone"].keys()) == ["alice@example.com", "bob@example.com"]
    assert "is_authoritative" not in record
    assert "annotation" not in record


@pytest.mark.django_db()
def test_export_jsonl_preserves_raw_types_and_nulls_missing_fields(client, team_with_users):
    """Values keep their JSON types (int stays int); a field an annotator didn't answer is null."""
    queue = AnnotationQueueFactory.create(
        team=team_with_users,
        num_reviews_required=2,
        schema={
            "quality_score": {"type": "int", "description": "Quality"},
            "notes": {"type": "string", "description": "Notes"},
        },
    )
    item = AnnotationItemFactory.create(queue=queue, team=team_with_users)
    alice = UserFactory.create(username="alice@example.com", email="alice@example.com")
    bob = UserFactory.create(username="bob@example.com", email="bob@example.com")
    Annotation.objects.create(
        item=item,
        team=team_with_users,
        reviewer=alice,
        data={"quality_score": 5, "notes": "great"},
        status=AnnotationStatus.SUBMITTED,
    )
    Annotation.objects.create(
        item=item,
        team=team_with_users,
        reviewer=bob,
        data={"quality_score": 3},
        status=AnnotationStatus.SUBMITTED,
    )

    url = reverse("human_annotations:queue_export", args=[team_with_users.slug, queue.pk])
    record = json.loads(client.get(url, {"format": "jsonl"}).content.decode().strip())

    assert record["fields"]["quality_score"] == {"alice@example.com": 5, "bob@example.com": 3}
    assert isinstance(record["fields"]["quality_score"]["alice@example.com"], int)
    assert record["fields"]["notes"] == {"alice@example.com": "great", "bob@example.com": None}


@pytest.mark.django_db()
def test_export_jsonl_does_not_neutralize_formula_like_values(client, team_with_users):
    """CSV formula neutralization must never reach JSONL: a `=`-prefixed value survives verbatim."""
    queue = AnnotationQueueFactory.create(
        team=team_with_users,
        schema={"notes": {"type": "string", "description": "Notes"}},
    )
    item = AnnotationItemFactory.create(queue=queue, team=team_with_users)
    reviewer = UserFactory.create(username="alice@example.com", email="alice@example.com")
    Annotation.objects.create(
        item=item,
        team=team_with_users,
        reviewer=reviewer,
        data={"notes": "=1+1"},
        status=AnnotationStatus.SUBMITTED,
    )

    url = reverse("human_annotations:queue_export", args=[team_with_users.slug, queue.pk])
    record = json.loads(client.get(url, {"format": "jsonl"}).content.decode().strip())

    assert record["fields"]["notes"]["alice@example.com"] == "=1+1"


@pytest.mark.django_db()
def test_export_jsonl_flagged_item_with_annotations_produces_single_record(client, team_with_users):
    """A flagged item that also has annotations gets one record marked flagged, not a duplicate blank."""
    queue = AnnotationQueueFactory.create(
        team=team_with_users,
        num_reviews_required=2,
        schema={"quality_score": {"type": "int", "description": "Quality"}},
    )
    item = AnnotationItemFactory.create(queue=queue, team=team_with_users)
    alice = UserFactory.create(username="alice@example.com", email="alice@example.com")
    Annotation.objects.create(
        item=item,
        team=team_with_users,
        reviewer=alice,
        data={"quality_score": 4},
        status=AnnotationStatus.SUBMITTED,
    )
    AnnotationItem.objects.filter(pk=item.pk).update(status=AnnotationItemStatus.FLAGGED)

    url = reverse("human_annotations:queue_export", args=[team_with_users.slug, queue.pk])
    lines = client.get(url, {"format": "jsonl"}).content.decode().strip().split("\n")

    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["flagged"] is True
    assert record["fields"]["quality_score"] == {"alice@example.com": 4}


# ===== Multi-Review =====


@pytest.mark.django_db()
def test_multi_review_second_user_can_annotate(team_with_users):
    """After user1 annotates all items, user2 should still see them when num_reviews_required > 1."""
    user1 = team_with_users.members.first()
    user2 = team_with_users.members.last()
    assert user1 != user2

    queue = AnnotationQueueFactory.create(team=team_with_users, created_by=user1, num_reviews_required=2)
    item = AnnotationItemFactory.create(queue=queue, team=team_with_users)

    # User 1 submits annotation
    Annotation.objects.create(
        item=item,
        team=team_with_users,
        reviewer=user1,
        data={"quality_score": 4, "notes": "Good"},
        status=AnnotationStatus.SUBMITTED,
    )
    item.refresh_from_db()
    assert item.review_count == 1
    assert item.status == AnnotationItemStatus.IN_PROGRESS

    # User 2 should be able to see and annotate the item
    client2 = Client()
    client2.force_login(user2)
    url = reverse("human_annotations:annotate_queue", args=[team_with_users.slug, queue.pk])
    response = client2.get(url)
    assert response.status_code == 200
    assert response.context["item"].pk == item.pk


@pytest.mark.django_db()
def test_multi_review_item_awaits_resolution_after_enough_reviews(team_with_users):
    """Multi-reviewer items move to AWAITING_RESOLUTION once enough reviews are in;
    COMPLETED requires an authoritative annotation to be picked."""
    user1 = team_with_users.members.first()
    user2 = team_with_users.members.last()

    queue = AnnotationQueueFactory.create(team=team_with_users, created_by=user1, num_reviews_required=2)
    item = AnnotationItemFactory.create(queue=queue, team=team_with_users)

    # First review
    Annotation.objects.create(
        item=item,
        team=team_with_users,
        reviewer=user1,
        data={"quality_score": 4, "notes": "OK"},
        status=AnnotationStatus.SUBMITTED,
    )
    item.refresh_from_db()
    assert item.status == AnnotationItemStatus.IN_PROGRESS

    # Second review - reaches required count without authoritative pick
    Annotation.objects.create(
        item=item,
        team=team_with_users,
        reviewer=user2,
        data={"quality_score": 5, "notes": "Great"},
        status=AnnotationStatus.SUBMITTED,
    )
    item.refresh_from_db()
    assert item.review_count == 2
    assert item.status == AnnotationItemStatus.AWAITING_RESOLUTION


@pytest.mark.django_db()
def test_progress_accounts_for_multiple_reviews(team_with_users):
    """Progress should reflect review-level progress, not just item completion."""
    user1 = team_with_users.members.first()

    queue = AnnotationQueueFactory.create(team=team_with_users, created_by=user1, num_reviews_required=2)
    AnnotationItemFactory.create(queue=queue, team=team_with_users)
    item2 = AnnotationItemFactory.create(queue=queue, team=team_with_users)

    # No reviews yet
    progress = queue.get_progress()
    assert progress["total_items"] == 2
    assert progress["total_reviews_needed"] == 4
    assert progress["reviews_done"] == 0
    assert progress["percent"] == 0

    # One review on item2
    Annotation.objects.create(
        item=item2,
        team=team_with_users,
        reviewer=user1,
        data={"quality_score": 3, "notes": "OK"},
        status=AnnotationStatus.SUBMITTED,
    )
    progress = queue.get_progress()
    assert progress["reviews_done"] == 1
    assert progress["percent"] == 25


# ===== Add Session to Queue from Session Detail =====


@pytest.fixture()
def session(team_with_users):
    return ExperimentSessionFactory.create(
        team=team_with_users, chat__team=team_with_users, experiment__team=team_with_users
    )


@pytest.mark.django_db()
def test_add_session_to_queue_get_lists_active_queues(client, team_with_users, queue, session):
    """GET returns the modal partial listing active queues for the team."""
    url = reverse("human_annotations:session_add_to_queue", args=[team_with_users.slug, session.external_id])
    response = client.get(url)
    assert response.status_code == 200
    assert queue.name in response.content.decode()


@pytest.mark.django_db()
def test_add_session_to_queue_get_shows_already_added(client, team_with_users, queue, session):
    """If the session is already in a queue, that queue shows an 'Already added' badge and its radio is disabled."""
    AnnotationItem.objects.create(
        queue=queue,
        session=session,
        team=team_with_users,
        item_type="session",
    )
    url = reverse("human_annotations:session_add_to_queue", args=[team_with_users.slug, session.external_id])
    response = client.get(url)
    assert response.status_code == 200
    content = response.content.decode()
    assert queue.name in content
    assert "Already added" in content
    assert "disabled" in content


@pytest.mark.django_db()
def test_add_session_to_queue_get_excludes_inactive_queues(client, team_with_users, session):
    """GET only lists ACTIVE queues — paused/archived queues must not appear."""
    paused_queue = AnnotationQueueFactory.create(team=team_with_users, status="paused")
    url = reverse("human_annotations:session_add_to_queue", args=[team_with_users.slug, session.external_id])
    response = client.get(url)
    assert response.status_code == 200
    assert paused_queue.name not in response.content.decode()


@pytest.mark.django_db()
def test_add_session_to_queue_post_creates_item(client, team_with_users, queue, session):
    """POST with a valid queue_id creates an AnnotationItem and returns 200 with queue name."""
    url = reverse("human_annotations:session_add_to_queue", args=[team_with_users.slug, session.external_id])
    response = client.post(url, {"queue_id": queue.pk})
    assert response.status_code == 200
    assert AnnotationItem.objects.filter(queue=queue, session=session).exists()
    assert queue.name in response.content.decode()


@pytest.mark.django_db()
def test_add_session_to_queue_post_duplicate_returns_200(client, team_with_users, queue, session):
    """POST with a session already in the queue returns 200 with an 'already' message (no duplicate row)."""
    AnnotationItem.objects.create(
        queue=queue,
        session=session,
        team=team_with_users,
        item_type="session",
    )
    url = reverse("human_annotations:session_add_to_queue", args=[team_with_users.slug, session.external_id])
    response = client.post(url, {"queue_id": queue.pk})
    assert response.status_code == 200
    assert AnnotationItem.objects.filter(queue=queue, session=session).count() == 1
    assert "already" in response.content.decode().lower()


# ===== AnnotationSessionsSelectionTable =====


@pytest.mark.django_db()
def test_annotation_sessions_selection_table_has_selection_column(team_with_users):
    session = ExperimentSessionFactory.create(team=team_with_users)
    table = AnnotationSessionsSelectionTable([session])
    assert "selection" in table.columns
    assert "experiment" in table.columns
    assert "participant" in table.columns
    assert "message_count" in table.columns


# ===== Queue sessions table & JSON views =====


@pytest.mark.django_db()
def test_queue_sessions_table_only_shows_team_sessions(client, team_with_users, queue):
    own_session = ExperimentSessionFactory.create(team=team_with_users)
    ChatMessageFactory.create(chat=own_session.chat)
    other_session = ExperimentSessionFactory.create()  # different team
    ChatMessageFactory.create(chat=other_session.chat)
    url = reverse("human_annotations:queue_sessions_table", args=[team_with_users.slug, queue.pk])
    response = client.get(url)
    content = response.content.decode()
    assert str(own_session.external_id) in content
    assert str(other_session.external_id) not in content


@pytest.mark.django_db()
def test_queue_sessions_count_returns_total(client, team_with_users, queue):
    sessions = ExperimentSessionFactory.create_batch(3, team=team_with_users)
    for s in sessions:
        ChatMessageFactory.create(chat=s.chat)
    ExperimentSessionFactory.create()  # different team — must not appear
    url = reverse("human_annotations:queue_sessions_count", args=[team_with_users.slug, queue.pk])
    response = client.get(url)
    assert response.status_code == 200
    data = response.json()
    assert "ids" not in data
    assert data["total"] == 3


@pytest.mark.django_db()
def test_queue_sessions_count_requires_login(team_with_users, queue):
    c = Client()  # unauthenticated
    url = reverse("human_annotations:queue_sessions_count", args=[team_with_users.slug, queue.pk])
    response = c.get(url)
    assert response.status_code in (302, 403)


@pytest.mark.django_db()
def test_queue_sessions_table_excludes_sessions_without_messages(client, team_with_users, queue):
    session_with_messages = ExperimentSessionFactory.create(team=team_with_users)
    ChatMessageFactory.create(chat=session_with_messages.chat)
    session_without_messages = ExperimentSessionFactory.create(team=team_with_users)

    url = reverse("human_annotations:queue_sessions_table", args=[team_with_users.slug, queue.pk])
    response = client.get(url)
    content = response.content.decode()
    assert str(session_with_messages.external_id) in content
    assert str(session_without_messages.external_id) not in content


@pytest.mark.django_db()
def test_queue_sessions_table_excludes_evaluation_sessions(client, team_with_users, queue):
    normal_session = ExperimentSessionFactory.create(team=team_with_users)
    ChatMessageFactory.create(chat=normal_session.chat)
    eval_session = ExperimentSessionFactory.create(team=team_with_users, platform=ChannelPlatform.EVALUATIONS)
    ChatMessageFactory.create(chat=eval_session.chat)

    url = reverse("human_annotations:queue_sessions_table", args=[team_with_users.slug, queue.pk])
    response = client.get(url)
    content = response.content.decode()
    assert str(normal_session.external_id) in content
    assert str(eval_session.external_id) not in content


# ===== AddSessionsToQueue GET + POST =====


@pytest.mark.django_db()
def test_add_sessions_get_renders_filter_context(client, team_with_users, queue):
    url = reverse("human_annotations:queue_add_sessions", args=[team_with_users.slug, queue.pk])
    response = client.get(url)
    assert response.status_code == 200
    assert "df_filter_columns" in response.context
    assert "df_filter_data_source_url" in response.context
    assert "sessions_count_url" in response.context


@pytest.mark.django_db()
def test_add_sessions_post_creates_items_from_external_ids(client, team_with_users, queue):
    sessions = ExperimentSessionFactory.create_batch(2, team=team_with_users)
    session_ids = ",".join(str(s.external_id) for s in sessions)
    url = reverse("human_annotations:queue_add_sessions", args=[team_with_users.slug, queue.pk])
    response = client.post(url, {"session_ids": session_ids})
    assert response.status_code == 302
    assert response["Location"] == reverse("human_annotations:queue_detail", args=[team_with_users.slug, queue.pk])
    assert AnnotationItem.objects.filter(queue=queue).count() == 2


@pytest.mark.django_db()
def test_add_sessions_post_skips_duplicates(client, team_with_users, queue):
    item = AnnotationItemFactory.create(queue=queue, team=team_with_users)
    existing_session = item.session
    new_session = ExperimentSessionFactory.create(team=team_with_users)
    session_ids = ",".join([str(existing_session.external_id), str(new_session.external_id)])
    url = reverse("human_annotations:queue_add_sessions", args=[team_with_users.slug, queue.pk])
    client.post(url, {"session_ids": session_ids})
    assert AnnotationItem.objects.filter(queue=queue).count() == 2  # 1 old + 1 new


@pytest.mark.django_db()
def test_add_sessions_post_empty_redirects_with_error(client, team_with_users, queue):
    url = reverse("human_annotations:queue_add_sessions", args=[team_with_users.slug, queue.pk])
    response = client.post(url, {"session_ids": ""})
    assert response.status_code == 302
    assert AnnotationItem.objects.filter(queue=queue).count() == 0


@pytest.mark.django_db()
def test_add_sessions_post_ignores_other_team_sessions(client, team_with_users, queue):
    other_session = ExperimentSessionFactory.create()  # different team
    url = reverse("human_annotations:queue_add_sessions", args=[team_with_users.slug, queue.pk])
    client.post(url, {"session_ids": str(other_session.external_id)})
    assert AnnotationItem.objects.filter(queue=queue).count() == 0


# ===== AddSessionsToQueue: all_matching mode =====


@pytest.mark.django_db()
def test_add_sessions_all_matching_adds_all_sessions_with_messages(client, team_with_users, queue):
    sessions = ExperimentSessionFactory.create_batch(3, team=team_with_users)
    for s in sessions:
        ChatMessageFactory.create(chat=s.chat)
    # Session without messages should be excluded
    ExperimentSessionFactory.create(team=team_with_users)

    url = reverse("human_annotations:queue_add_sessions", args=[team_with_users.slug, queue.pk])
    response = client.post(url, {"mode": "all_matching"})
    assert response.status_code == 302
    assert AnnotationItem.objects.filter(queue=queue).count() == 3


@pytest.mark.django_db()
def test_add_sessions_all_matching_skips_already_queued(client, team_with_users, queue):
    sessions = ExperimentSessionFactory.create_batch(3, team=team_with_users)
    for s in sessions:
        ChatMessageFactory.create(chat=s.chat)
    # Pre-add one session to the queue
    AnnotationItemFactory.create(queue=queue, team=team_with_users, session=sessions[0])

    url = reverse("human_annotations:queue_add_sessions", args=[team_with_users.slug, queue.pk])
    response = client.post(url, {"mode": "all_matching"})
    assert response.status_code == 302
    # 2 new + 1 existing = 3 total items, but only 2 newly created
    assert AnnotationItem.objects.filter(queue=queue).count() == 3


@pytest.mark.django_db()
def test_add_sessions_all_matching_empty_results(client, team_with_users, queue):
    url = reverse("human_annotations:queue_add_sessions", args=[team_with_users.slug, queue.pk])
    response = client.post(url, {"mode": "all_matching"})
    assert response.status_code == 302
    assert AnnotationItem.objects.filter(queue=queue).count() == 0


# ===== AddSessionsToQueue: sample mode =====


@pytest.mark.django_db()
def test_add_sessions_sample_adds_subset(client, team_with_users, queue):
    sessions = ExperimentSessionFactory.create_batch(10, team=team_with_users)
    for s in sessions:
        ChatMessageFactory.create(chat=s.chat)

    url = reverse("human_annotations:queue_add_sessions", args=[team_with_users.slug, queue.pk])
    response = client.post(url, {"mode": "sample", "sample_percent": "50"})
    assert response.status_code == 302
    count = AnnotationItem.objects.filter(queue=queue).count()
    assert 1 <= count <= 10  # Should be ~5 but random


@pytest.mark.django_db()
def test_add_sessions_sample_100_percent_adds_all(client, team_with_users, queue):
    sessions = ExperimentSessionFactory.create_batch(5, team=team_with_users)
    for s in sessions:
        ChatMessageFactory.create(chat=s.chat)

    url = reverse("human_annotations:queue_add_sessions", args=[team_with_users.slug, queue.pk])
    response = client.post(url, {"mode": "sample", "sample_percent": "100"})
    assert response.status_code == 302
    assert AnnotationItem.objects.filter(queue=queue).count() == 5


@pytest.mark.django_db()
def test_add_sessions_sample_clamps_invalid_percent(client, team_with_users, queue):
    sessions = ExperimentSessionFactory.create_batch(5, team=team_with_users)
    for s in sessions:
        ChatMessageFactory.create(chat=s.chat)

    url = reverse("human_annotations:queue_add_sessions", args=[team_with_users.slug, queue.pk])
    # Percent > 100 should be clamped to 100
    response = client.post(url, {"mode": "sample", "sample_percent": "200"})
    assert response.status_code == 302
    assert AnnotationItem.objects.filter(queue=queue).count() == 5


@pytest.mark.django_db()
def test_add_sessions_sample_empty_results(client, team_with_users, queue):
    url = reverse("human_annotations:queue_add_sessions", args=[team_with_users.slug, queue.pk])
    response = client.post(url, {"mode": "sample", "sample_percent": "50"})
    assert response.status_code == 302
    assert AnnotationItem.objects.filter(queue=queue).count() == 0


# ===== Sessions JSON endpoint =====


# ===== Annotation Reviewer Role =====


@pytest.fixture()
def reviewer_membership(team_with_users):
    """A team membership with only the Annotation Reviewer role."""

    reviewer_group = Group.objects.get(name=ANNOTATION_REVIEWER_GROUP)
    return MembershipFactory.create(team=team_with_users, groups=[reviewer_group])


@pytest.fixture()
def reviewer_client(reviewer_membership):
    c = Client()
    c.force_login(reviewer_membership.user)
    return c


@pytest.mark.django_db()
def test_reviewer_can_view_queue_home(reviewer_client, team_with_users):
    url = reverse("human_annotations:queue_home", args=[team_with_users.slug])
    response = reviewer_client.get(url)
    assert response.status_code == 200
    # No "new queue" button for reviewers
    assert "new_object_url" not in response.context


@pytest.mark.django_db()
def test_reviewer_queue_table_only_shows_assigned_queues(reviewer_client, reviewer_membership, team_with_users, user):
    assigned_queue = AnnotationQueueFactory.create(team=team_with_users, created_by=user)
    assigned_queue.assignees.add(reviewer_membership.user)
    unassigned_queue = AnnotationQueueFactory.create(team=team_with_users, created_by=user)
    unassigned_queue.assignees.add(user)  # assigned to someone else

    url = reverse("human_annotations:queue_table", args=[team_with_users.slug])
    response = reviewer_client.get(url)
    assert response.status_code == 200
    queues = response.context["object_list"]
    assert queues.filter(pk=assigned_queue.pk).exists()
    assert not queues.filter(pk=unassigned_queue.pk).exists()


@pytest.mark.django_db()
def test_reviewer_queue_table_hides_unassigned_queues(reviewer_client, team_with_users, user):
    """Queues with no assignees are NOT visible to reviewers — only directly assigned queues are."""
    open_queue = AnnotationQueueFactory.create(team=team_with_users, created_by=user)
    assert not open_queue.assignees.exists()

    url = reverse("human_annotations:queue_table", args=[team_with_users.slug])
    response = reviewer_client.get(url)
    assert response.status_code == 200
    assert not response.context["object_list"].filter(pk=open_queue.pk).exists()


@pytest.mark.django_db()
def test_reviewer_can_annotate_assigned_queue(reviewer_client, reviewer_membership, team_with_users, user, queue):
    queue.assignees.add(reviewer_membership.user)
    AnnotationItemFactory.create(queue=queue, team=team_with_users)
    url = reverse("human_annotations:annotate_queue", args=[team_with_users.slug, queue.pk])
    response = reviewer_client.get(url)
    assert response.status_code == 200
    assert response.context["can_annotate"] is True


@pytest.mark.django_db()
def test_reviewer_cannot_annotate_unassigned_queue(reviewer_client, team_with_users, user, queue):
    """If queue has assignees and reviewer is not one of them, they are redirected."""
    queue.assignees.add(user)  # reviewer is not in assignees
    AnnotationItemFactory.create(queue=queue, team=team_with_users)
    url = reverse("human_annotations:annotate_queue", args=[team_with_users.slug, queue.pk])
    response = reviewer_client.get(url)
    assert response.status_code == 302


@pytest.mark.django_db()
def test_reviewer_cannot_create_queue(reviewer_client, team_with_users):
    url = reverse("human_annotations:queue_new", args=[team_with_users.slug])
    response = reviewer_client.get(url)
    assert response.status_code == 403


@pytest.mark.django_db()
def test_reviewer_cannot_add_sessions_to_queue(reviewer_client, team_with_users, queue):
    url = reverse("human_annotations:queue_add_sessions", args=[team_with_users.slug, queue.pk])
    response = reviewer_client.get(url)
    assert response.status_code == 403


@pytest.mark.django_db()
def test_reviewer_cannot_manage_assignees(reviewer_client, team_with_users, queue):
    url = reverse("human_annotations:queue_manage_assignees", args=[team_with_users.slug, queue.pk])
    response = reviewer_client.get(url)
    assert response.status_code == 403


@pytest.mark.django_db()
def test_reviewer_cannot_export_annotations(reviewer_client, team_with_users, queue):
    url = reverse("human_annotations:queue_export", args=[team_with_users.slug, queue.pk])
    response = reviewer_client.get(url)
    assert response.status_code == 403


@pytest.mark.django_db()
def test_reviewer_detail_url_returns_404_for_unassigned_queue(reviewer_client, team_with_users, user):
    """Reviewer cannot access queue detail directly by PK if not assigned."""
    unassigned_queue = AnnotationQueueFactory.create(team=team_with_users, created_by=user)
    url = reverse("human_annotations:queue_detail", args=[team_with_users.slug, unassigned_queue.pk])
    response = reviewer_client.get(url)
    assert response.status_code == 404


@pytest.mark.django_db()
def test_reviewer_detail_url_returns_200_for_assigned_queue(
    reviewer_client, reviewer_membership, team_with_users, user
):
    """Reviewer can access queue detail directly if assigned."""
    assigned_queue = AnnotationQueueFactory.create(team=team_with_users, created_by=user)
    assigned_queue.assignees.add(reviewer_membership.user)
    url = reverse("human_annotations:queue_detail", args=[team_with_users.slug, assigned_queue.pk])
    response = reviewer_client.get(url)
    assert response.status_code == 200


@pytest.mark.django_db()
def test_reviewer_items_table_returns_empty_for_unassigned_queue(reviewer_client, team_with_users, user):
    """Reviewer gets an empty items table (not 404) when accessing an unassigned queue's items by PK."""
    unassigned_queue = AnnotationQueueFactory.create(team=team_with_users, created_by=user)
    AnnotationItemFactory.create(queue=unassigned_queue, team=team_with_users)
    url = reverse("human_annotations:queue_items_table", args=[team_with_users.slug, unassigned_queue.pk])
    response = reviewer_client.get(url)
    assert response.status_code == 200
    assert unassigned_queue.name not in response.content.decode()


# ===== Remove Session from Queue =====


@pytest.mark.django_db()
def test_remove_session_get_shows_confirmation(client, team_with_users, queue, user):
    """GET returns the confirmation modal partial with annotation data."""
    item = AnnotationItemFactory.create(queue=queue, team=team_with_users)
    Annotation.objects.create(
        item=item,
        team=team_with_users,
        reviewer=user,
        data={"quality_score": 4, "notes": "Good"},
        status=AnnotationStatus.SUBMITTED,
    )
    url = reverse("human_annotations:queue_remove_item", args=[team_with_users.slug, queue.pk, item.pk])
    response = client.get(url)
    assert response.status_code == 200
    content = response.content.decode()
    assert "Remove Session from Queue" in content
    assert "quality_score" in content


@pytest.mark.django_db()
def test_remove_session_confirm_follows_field_order(client, team_with_users, user):
    queue = AnnotationQueueFactory.create(
        team=team_with_users,
        created_by=user,
        schema={
            "score": {"type": "int", "description": "Score"},
            "notes": {"type": "string", "description": "Notes"},
        },
        field_order=["score", "notes"],
    )
    item = AnnotationItemFactory.create(queue=queue, team=team_with_users)
    Annotation.objects.create(
        item=item,
        team=team_with_users,
        reviewer=user,
        data={"score": 5, "notes": "good"},
        status=AnnotationStatus.SUBMITTED,
    )

    url = reverse("human_annotations:queue_remove_item", args=[team_with_users.slug, queue.pk, item.pk])
    response = client.get(url)

    assert response.status_code == 200
    content = response.content.decode()
    # "score" and "notes" are both 5 chars, so jsonb sorts them bytewise as ("notes", "score");
    # asserting score-before-notes is what proves field_order won.
    assert content.index("score: 5") < content.index("notes: good")


@pytest.mark.django_db()
def test_remove_session_get_no_annotations(client, team_with_users, queue):
    """GET for an item with no annotations shows the empty state."""
    item = AnnotationItemFactory.create(queue=queue, team=team_with_users)
    url = reverse("human_annotations:queue_remove_item", args=[team_with_users.slug, queue.pk, item.pk])
    response = client.get(url)
    assert response.status_code == 200
    assert "No annotations" in response.content.decode()


@pytest.mark.django_db()
def test_remove_session_delete_removes_item(client, team_with_users, queue):
    """DELETE removes the annotation item from the queue."""
    item = AnnotationItemFactory.create(queue=queue, team=team_with_users)
    url = reverse("human_annotations:queue_remove_item", args=[team_with_users.slug, queue.pk, item.pk])
    response = client.delete(url)
    assert response.status_code == 200
    assert not AnnotationItem.objects.filter(pk=item.pk).exists()


@pytest.mark.django_db()
def test_remove_session_delete_cascades_annotations(client, team_with_users, queue, user):
    """DELETE also removes all associated annotations."""
    item = AnnotationItemFactory.create(queue=queue, team=team_with_users)
    annotation = Annotation.objects.create(
        item=item,
        team=team_with_users,
        reviewer=user,
        data={"quality_score": 4, "notes": "Good"},
        status=AnnotationStatus.SUBMITTED,
    )
    url = reverse("human_annotations:queue_remove_item", args=[team_with_users.slug, queue.pk, item.pk])
    client.delete(url)
    assert not Annotation.objects.filter(pk=annotation.pk).exists()


@pytest.mark.django_db()
def test_remove_session_wrong_queue_returns_404(client, team_with_users, queue, user):
    """DELETE with item from a different queue returns 404."""
    other_queue = AnnotationQueueFactory.create(team=team_with_users, created_by=user)
    item = AnnotationItemFactory.create(queue=other_queue, team=team_with_users)
    url = reverse("human_annotations:queue_remove_item", args=[team_with_users.slug, queue.pk, item.pk])
    response = client.delete(url)
    assert response.status_code == 404
    assert AnnotationItem.objects.filter(pk=item.pk).exists()


@pytest.mark.django_db()
def test_reviewer_cannot_remove_session(reviewer_client, team_with_users, queue):
    """Reviewers (without delete_annotationitem perm) cannot remove sessions."""
    item = AnnotationItemFactory.create(queue=queue, team=team_with_users)
    url = reverse("human_annotations:queue_remove_item", args=[team_with_users.slug, queue.pk, item.pk])
    response = reviewer_client.delete(url)
    assert response.status_code == 403
    assert AnnotationItem.objects.filter(pk=item.pk).exists()


# ===== Import from Dataset =====


@pytest.mark.django_db()
def test_import_from_dataset_get_renders_form(client, team_with_users, queue):
    url = reverse("human_annotations:queue_import_from_dataset", args=[team_with_users.slug, queue.pk])
    response = client.get(url)
    assert response.status_code == 200
    assert "form" in response.context
    assert "queue" in response.context


@pytest.mark.django_db()
def test_import_from_dataset_get_requires_permission(reviewer_client, reviewer_membership, team_with_users, queue):
    url = reverse("human_annotations:queue_import_from_dataset", args=[team_with_users.slug, queue.pk])
    response = reviewer_client.get(url)
    assert response.status_code == 403


@pytest.mark.django_db()
def test_import_from_dataset_post_creates_annotation_items(client, team_with_users, queue):
    session = ExperimentSessionFactory.create(team=team_with_users)
    msg = EvaluationMessageFactory.create(session=session)
    dataset = EvaluationDatasetFactory.create(team=team_with_users, messages=[msg])

    url = reverse("human_annotations:queue_import_from_dataset", args=[team_with_users.slug, queue.pk])
    response = client.post(url, {"dataset": dataset.pk})

    assert response.status_code == 302
    assert AnnotationItem.objects.filter(queue=queue, session=session).exists()


@pytest.mark.django_db()
def test_import_from_dataset_post_skips_existing_sessions(client, team_with_users, queue):
    session = ExperimentSessionFactory.create(team=team_with_users)
    msg = EvaluationMessageFactory.create(session=session)
    dataset = EvaluationDatasetFactory.create(team=team_with_users, messages=[msg])
    AnnotationItemFactory.create(queue=queue, team=team_with_users, session=session)

    url = reverse("human_annotations:queue_import_from_dataset", args=[team_with_users.slug, queue.pk])
    response = client.post(url, {"dataset": dataset.pk})

    assert response.status_code == 302
    assert AnnotationItem.objects.filter(queue=queue).count() == 1


@pytest.mark.django_db()
def test_import_from_dataset_post_no_sessions_redirects_with_error(client, team_with_users, queue):
    msg = EvaluationMessageFactory.create()  # no session FK
    dataset = EvaluationDatasetFactory.create(team=team_with_users, messages=[msg])

    url = reverse("human_annotations:queue_import_from_dataset", args=[team_with_users.slug, queue.pk])
    response = client.post(url, {"dataset": dataset.pk})

    assert response.status_code == 302
    assert AnnotationItem.objects.filter(queue=queue).count() == 0


@pytest.mark.django_db()
def test_import_from_dataset_post_invalid_form_rerenders(client, team_with_users, queue):
    url = reverse("human_annotations:queue_import_from_dataset", args=[team_with_users.slug, queue.pk])
    response = client.post(url, {"dataset": ""})
    assert response.status_code == 200
    assert "form" in response.context
    assert response.context["form"].errors


@pytest.mark.django_db()
def test_import_from_dataset_post_all_duplicates_creates_no_new_items(client, team_with_users, queue):
    session1 = ExperimentSessionFactory.create(team=team_with_users)
    session2 = ExperimentSessionFactory.create(team=team_with_users)
    msg1 = EvaluationMessageFactory.create(session=session1)
    msg2 = EvaluationMessageFactory.create(session=session2)
    dataset = EvaluationDatasetFactory.create(team=team_with_users, messages=[msg1, msg2])
    AnnotationItemFactory.create(queue=queue, team=team_with_users, session=session1)
    AnnotationItemFactory.create(queue=queue, team=team_with_users, session=session2)

    url = reverse("human_annotations:queue_import_from_dataset", args=[team_with_users.slug, queue.pk])
    response = client.post(url, {"dataset": dataset.pk})

    assert response.status_code == 302
    assert AnnotationItem.objects.filter(queue=queue).count() == 2


@pytest.mark.django_db()
def test_queue_detail_shows_awaiting_resolution_callout(client, team_with_users, user):
    user2 = User.objects.create(username="r2-detail", email="r2-detail@e.com")
    MembershipFactory.create(team=team_with_users, user=user2)
    queue = AnnotationQueueFactory.create(team=team_with_users, created_by=user, num_reviews_required=2)
    item = AnnotationItemFactory.create(queue=queue, team=team_with_users)
    Annotation.objects.create(
        item=item, team=team_with_users, reviewer=user, data={}, status=AnnotationStatus.SUBMITTED
    )
    Annotation.objects.create(
        item=item, team=team_with_users, reviewer=user2, data={}, status=AnnotationStatus.SUBMITTED
    )
    item.refresh_from_db()
    assert item.status == AnnotationItemStatus.AWAITING_RESOLUTION

    url = reverse("human_annotations:queue_detail", args=[team_with_users.slug, queue.pk])
    response = client.get(url)

    assert response.status_code == 200
    assert b"1 awaiting resolution" in response.content
    # And confirm the renamed label is present too.
    assert b"items resolved" in response.content


@pytest.mark.django_db()
def test_export_csv_includes_authoritative_annotator(client, team_with_users, user):
    queue = AnnotationQueueFactory.create(team=team_with_users, created_by=user, num_reviews_required=1)
    item = AnnotationItemFactory.create(queue=queue, team=team_with_users)
    Annotation.objects.create(
        item=item, team=team_with_users, reviewer=user, data={"score": 5}, status=AnnotationStatus.SUBMITTED
    )

    url = reverse("human_annotations:queue_export", args=[team_with_users.slug, queue.pk])
    response = client.get(url + "?format=csv")

    assert response.status_code == 200
    content = response.content.decode()
    reader = csv.DictReader(io.StringIO(content))
    fieldnames = reader.fieldnames
    assert fieldnames is not None
    assert "authoritative_annotator" in fieldnames
    assert "is_authoritative" not in fieldnames
    rows = list(reader)
    assert rows[0]["authoritative_annotator"] == user.email


@pytest.mark.django_db()
def test_export_jsonl_includes_authoritative_annotator(client, team_with_users, user):
    queue = AnnotationQueueFactory.create(team=team_with_users, created_by=user, num_reviews_required=1)
    item = AnnotationItemFactory.create(queue=queue, team=team_with_users)
    Annotation.objects.create(
        item=item, team=team_with_users, reviewer=user, data={"score": 5}, status=AnnotationStatus.SUBMITTED
    )

    url = reverse("human_annotations:queue_export", args=[team_with_users.slug, queue.pk])
    response = client.get(url + "?format=jsonl")

    assert response.status_code == 200
    lines = response.content.decode().strip().splitlines()
    record = json.loads(lines[0])
    assert record["authoritative_annotator"] == user.email
    assert "is_authoritative" not in record


@pytest.mark.django_db()
def test_export_csv_columns_follow_field_order(client, team_with_users):
    queue = AnnotationQueueFactory.create(
        team=team_with_users,
        schema={
            "score": {"type": "int", "description": "Score"},
            "notes": {"type": "string", "description": "Notes"},
        },
        field_order=["score", "notes"],
    )
    item = AnnotationItemFactory.create(queue=queue, team=team_with_users)
    user = team_with_users.members.first()
    Annotation.objects.create(
        item=item,
        team=team_with_users,
        reviewer=user,
        data={"score": 5, "notes": "good"},
        status=AnnotationStatus.SUBMITTED,
    )
    client.force_login(user)

    url = reverse("human_annotations:queue_export", args=[team_with_users.slug, queue.pk])
    response = client.get(url)

    assert response.status_code == 200
    rows = list(csv.DictReader(response.content.decode().splitlines()))
    assert [row["field"] for row in rows] == ["score", "notes"]


@pytest.mark.django_db()
def test_prior_reviews_panel_follows_field_order(team_with_users):
    queue = AnnotationQueueFactory.create(
        team=team_with_users,
        schema={
            "score": {"type": "int", "description": "Score"},
            "notes": {"type": "string", "description": "Notes"},
        },
        field_order=["score", "notes"],
    )
    item = AnnotationItemFactory.create(queue=queue, team=team_with_users)
    user = team_with_users.members.first()
    Annotation.objects.create(
        item=item,
        team=team_with_users,
        reviewer=user,
        data={"score": 5, "notes": "good"},
        status=AnnotationStatus.SUBMITTED,
    )
    queue.refresh_from_db()

    context = _build_annotations_context(item, user, queue)

    assert [name for name, _ in context[0]["fields"]] == ["score", "notes"]
