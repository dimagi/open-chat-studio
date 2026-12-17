from apps.utils.factories.experiment import ExperimentFactory, ExperimentSessionFactory
from apps.utils.tests.clients import ApiTestClient


def result_ids(response):
    assert response.status_code == 200, response.content
    return [row["id"] for row in response.json()["results"]]


def make_session(team, **kwargs):
    kwargs.setdefault("experiment", ExperimentFactory.create(team=team))
    return ExperimentSessionFactory.create(team=team, **kwargs)


def machine_token_client(team, allowed_chatbots, **kwargs):
    """A client-credentials token with the sessions scope, limited to ``allowed_chatbots``."""
    return ApiTestClient(
        team.members.first(),
        team,
        auth_method="oauth_client_credentials",
        scopes=["sessions:read"],
        allowed_chatbots=allowed_chatbots,
        **kwargs,
    )
