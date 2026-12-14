from uuid import UUID

from apps.pipelines.tests.utils import code_node

_COLLIDING_UUID = UUID("12345678123456781234567812345678")
DRAWS = 4096


def test_unnamed_code_nodes_stay_distinct_when_the_uuid_suffix_collides(monkeypatch):
    """Two unnamed code nodes must not share an id when the uuid suffix repeats."""
    monkeypatch.setattr("apps.pipelines.tests.utils.uuid4", lambda: _COLLIDING_UUID)
    assert code_node()["id"] != code_node()["id"]


def test_many_unnamed_code_nodes_get_distinct_ids():
    """A few thousand unnamed code nodes keep distinct ids."""
    ids = [code_node()["id"] for _ in range(DRAWS)]
    assert len(ids) == len(set(ids))
