import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from apps.events.forms import StaticTriggerForm
from apps.events.models import EventActionType, StaticTriggerType
from apps.events.services import TriggerForms
from apps.utils.factories.events import EventActionFactory, StaticTriggerFactory
from apps.utils.factories.experiment import ExperimentFactory


@pytest.mark.django_db()
def test_editing_a_trigger_locks_it_before_writing_its_action():
    """A snapshot locks a trigger and then its action, so an edit has to take them in the same order."""
    experiment = ExperimentFactory()
    trigger = StaticTriggerFactory(
        experiment=experiment,
        type=StaticTriggerType.CONVERSATION_END,
        action=EventActionFactory(action_type=EventActionType.LOG),
    )
    forms = TriggerForms.bind(
        StaticTriggerForm,
        data={"type": StaticTriggerType.CONVERSATION_START, "action_type": "log"},
        team_id=experiment.team_id,
        experiment_id=experiment.id,
        trigger=trigger,
    )
    assert forms.is_valid()

    with CaptureQueriesContext(connection) as queries:
        forms.save()

    statements = [query["sql"] for query in queries]
    lock = next(i for i, sql in enumerate(statements) if "events_statictrigger" in sql and "FOR UPDATE" in sql)
    write = next(i for i, sql in enumerate(statements) if sql.startswith('UPDATE "events_eventaction"'))
    assert lock < write
    trigger.refresh_from_db()
    assert trigger.type == StaticTriggerType.CONVERSATION_START
