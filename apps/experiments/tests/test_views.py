from contextlib import nullcontext as does_not_raise
from io import BytesIO
from unittest import mock

import jwt
import pytest
from django.contrib.auth.models import Group, Permission
from django.core.exceptions import ValidationError
from django.http import HttpResponse
from django.test import Client, override_settings
from django.urls import reverse

from apps.channels.web_channel import WebChannel
from apps.experiments.const import EMBED_FLOW_SUCCESSOR_URL
from apps.experiments.export import EXPORT_COLUMNS
from apps.experiments.models import (
    Experiment,
    ExperimentSession,
    Participant,
    ParticipantData,
    VoiceResponseBehaviours,
)
from apps.experiments.views.experiment import _verify_user_or_start_session
from apps.files.models import File, FilePurpose
from apps.pipelines.nodes.nodes import LLMResponseWithPrompt
from apps.teams.backends import add_user_to_team
from apps.utils.factories.experiment import (
    ConsentFormFactory,
    ExperimentFactory,
    ExperimentSessionFactory,
    ParticipantFactory,
    SourceMaterialFactory,
)
from apps.utils.factories.pipelines import NodeFactory, PipelineFactory
from apps.utils.factories.service_provider_factories import LlmProviderFactory, LlmProviderModelFactory
from apps.utils.factories.team import MembershipFactory, TeamWithUsersFactory, UserFactory
from apps.utils.prompt import get_root_var, validate_prompt_variables


@override_settings(CELERY_TASK_ALWAYS_EAGER=True)
@pytest.mark.django_db()
def test_create_experiment_creates_first_version(client, team_with_users):
    user = team_with_users.members.first()
    consent_form = ConsentFormFactory.create(team=team_with_users)
    LlmProviderFactory.create(team=team_with_users)
    client.force_login(user)

    post_data = {
        "name": "some name",
        "type": "llm",
        "consent_form": consent_form.id,
        "temperature": 0.7,
        "llm_provider": LlmProviderFactory.create(team=team_with_users).id,
        "llm_provider_model": LlmProviderModelFactory.create(team=team_with_users).id,
        "max_token_limit": 100,
        "voice_response_behaviour": VoiceResponseBehaviours.RECIPROCAL,
    }
    client.post(reverse("chatbots:new", args=[team_with_users.slug]), data=post_data)
    experiments = Experiment.objects.filter(owner=user).all()
    assert len(experiments) == 2
    working_verison = experiments.filter(working_version=None).first()
    versioned_exp = experiments.filter(version_number=1).first()
    assert working_verison is not None
    assert versioned_exp is not None
    assert versioned_exp.is_default_version


@pytest.mark.parametrize(
    ("tools", "source_material", "prompt_str", "expectation"),
    [
        (None, None, "You're an assistant", does_not_raise()),
        (None, "something", "You're an assistant", pytest.raises(ValidationError)),
        (None, "something", "Answer questions from this source: {source_material}", does_not_raise()),
        (None, None, "Answer questions from this source: {source_material}", pytest.raises(ValidationError)),
        (None, None, "Answer questions from this source: {bob}", pytest.raises(ValidationError)),
        (None, "something", "Answer questions from this source: {bob}", pytest.raises(ValidationError)),
        (None, "something", "Source material: {source_material} and {source_material}", pytest.raises(ValidationError)),
        (["one-off-reminder"], None, "", pytest.raises(ValidationError)),
        (["recurring-reminder"], None, "", pytest.raises(ValidationError)),
        (["delete-reminder"], None, "", pytest.raises(ValidationError)),
        (["move-scheduled-message-date"], None, "", pytest.raises(ValidationError)),
        (["move-scheduled-message-date"], None, "{current_datetime}", pytest.raises(ValidationError)),
        (["move-scheduled-message-date"], None, "{participant_data}", pytest.raises(ValidationError)),
        (["update-user-data"], None, "", pytest.raises(ValidationError)),
        (["one-off-reminder"], None, "{current_datetime}", does_not_raise()),
        (["recurring-reminder"], None, "{current_datetime}", does_not_raise()),
        (["delete-reminder"], None, "{participant_data}", does_not_raise()),
        (["move-scheduled-message-date"], None, "{participant_data},{current_datetime}", does_not_raise()),
        (["update-user-data"], None, "{participant_data}", does_not_raise()),
        (None, None, "{participant_data}", does_not_raise()),
        (None, None, "{participant_data.name}", does_not_raise()),
    ],
)
def test_prompt_variable_validation(tools, source_material, prompt_str, expectation):
    with expectation:
        validate_prompt_variables(
            {"source_material": source_material, "prompt_text": prompt_str, "tools": tools},
            prompt_key="prompt_text",
            known_vars={"source_material", "participant_data", "current_datetime"},
        )


@pytest.mark.parametrize(
    ("input_var", "expected_output"),
    [
        ("participant_data.name", "participant_data"),
        ("participant_data[0]", "participant_data"),
        ("participant_data", "participant_data"),
        ("current_datetime", "current_datetime"),
        ("source_material", "source_material"),
        ("source_material.a", "source_material.a"),
        ("other_var", "other_var"),
        ("other_var[1]", "other_var[1]"),
    ],
)
def test_get_root_var_returns_correct_root_variable(input_var, expected_output):
    assert get_root_var(input_var) == expected_output


@pytest.mark.django_db()
@pytest.mark.parametrize("is_user", [False, True])
@mock.patch("apps.experiments.services.enqueue_static_triggers")
def test_participant_reused_within_team(_trigger_mock, is_user):
    """Within a team, the same external chat id (or participant identifier) should result in the participant being
    reused, and not result in a new participant being created
    """
    experiment1 = ExperimentFactory.create(team=TeamWithUsersFactory.create())
    team = experiment1.team
    identifier = "someone@example.com"
    user = None
    if is_user:
        user = team.members.first()
        identifier = user.email

    session = WebChannel.start_new_session(
        experiment1,
        participant_user=user,
        participant_identifier=identifier,
    )

    assert Participant.objects.filter(team=team, identifier=identifier).count() == 1
    assert ExperimentSession.objects.filter(team=team).count() == 1
    assert session.participant.identifier == identifier

    # user starts a second session in the same team
    experiment2 = ExperimentFactory.create(team=team)

    session = WebChannel.start_new_session(
        experiment2,
        participant_user=user,
        participant_identifier=identifier,
    )

    assert Participant.objects.filter(team=team, identifier=identifier).count() == 1
    assert ExperimentSession.objects.filter(team=team).count() == 2
    assert session.participant.identifier == identifier


@pytest.mark.django_db()
@pytest.mark.parametrize("is_user", [False, True])
@mock.patch("apps.experiments.services.enqueue_static_triggers")
def test_new_participant_created_for_different_teams(_trigger_mock, is_user):
    """A new participant should be created for each team when a user uses the same identifier"""
    experiment1 = ExperimentFactory.create(team=TeamWithUsersFactory.create())
    team = experiment1.team
    identifier = "someone@example.com"
    user = None
    if is_user:
        user = team.members.first()
        identifier = user.email

    session = WebChannel.start_new_session(
        experiment1,
        participant_user=user,
        participant_identifier=identifier,
    )

    assert Participant.objects.filter(team=team, identifier=identifier).count() == 1
    assert ExperimentSession.objects.filter(team=team).count() == 1
    assert session.participant.identifier == identifier

    # user starts a second session in another team
    if is_user:
        new_team = TeamWithUsersFactory.create(member__user=user)
    else:
        new_team = TeamWithUsersFactory.create()

    experiment2 = ExperimentFactory.create(team=new_team)

    session = WebChannel.start_new_session(
        experiment2,
        participant_user=user,
        participant_identifier=identifier,
    )

    assert Participant.objects.filter(team=new_team, identifier=identifier).count() == 1
    assert ExperimentSession.objects.filter(team=new_team).count() == 1

    # There should be two participants with identifier = identifier accross all teams
    assert Participant.objects.filter(identifier=identifier).count() == 2
    assert session.participant.identifier == identifier


@pytest.mark.django_db()
@mock.patch("apps.experiments.services.enqueue_static_triggers")
def test_participant_gets_user_when_they_signed_up(_trigger_mock, client):
    """When a non platform user starts a session, a participant without a user is created. When they then sign up
    and start another session, their participant user should be populated
    """
    experiment = ExperimentFactory.create(team=TeamWithUsersFactory.create())
    assert Participant.objects.filter(team=experiment.team).count() == 0
    email = "test@user.com"
    post_data = {
        "identifier": email,
        "consent_agreement": True,
        "experiment_id": str(experiment.id),
        "participant_id": "",
    }
    url = reverse(
        "experiments:start_session_public",
        kwargs={"team_slug": experiment.team.slug, "experiment_id": experiment.public_id},
    )

    # Non platform user creates a session
    client.post(url, data=post_data)
    participant = Participant.objects.get(team=experiment.team, identifier=email)
    assert participant.user is None

    # Let's create the user by creating another experiment
    user = UserFactory.create(email=email)
    add_user_to_team(experiment.team, user=user)
    # Now the platform user creates a session
    client.login(username=user.username, password="password")
    client.post(url, data=post_data)

    participant = Participant.objects.get(team=experiment.team, identifier=email)
    assert participant.user is not None


@pytest.mark.django_db()
@mock.patch("apps.experiments.services.enqueue_static_triggers")
def test_user_email_used_for_participant_identifier(_trigger_mock, client):
    """With the `capture_identifier` field enabled on the consent record, logged in users' consent form will
    not contain the `identifier` field, so we pass it as initial data to the form. This test simulates a logged
    in user submitting the consent form
    """
    experiment = ExperimentFactory.create(team=TeamWithUsersFactory.create(), consent_form__capture_identifier=True)
    assert Participant.objects.filter(team=experiment.team).count() == 0

    user = experiment.team.members.first()
    client.login(username=user.username, password="password")

    post_data = {"consent_agreement": True, "experiment_id": str(experiment.id), "participant_id": ""}

    url = reverse(
        "experiments:start_session_public",
        kwargs={"team_slug": experiment.team.slug, "experiment_id": experiment.public_id},
    )
    client.post(url, data=post_data)
    assert Participant.objects.filter(team=experiment.team, identifier=user.email).exists()


@pytest.mark.django_db()
@pytest.mark.parametrize(
    ("url_name", "extra_kwargs", "method"),
    [
        pytest.param("experiments:start_session_public_embed", {}, "get", id="start-session"),
        pytest.param(
            "experiments:experiment_session_message_embed",
            {"session_id": "abc123", "version_number": 1},
            "post",
            id="send-message",
        ),
        pytest.param("experiments:poll_messages_embed", {"session_id": "abc123"}, "get", id="poll-messages"),
        pytest.param("chatbots:start_session_public_embed", {}, "get", id="chatbots-start-session"),
        pytest.param("chatbots:chatbot_chat_embed", {"session_id": "abc123"}, "get", id="chatbots-chat-ui"),
    ],
)
def test_legacy_embed_flow_urls_are_gone(url_name, extra_kwargs, method):
    """The legacy embed flow was removed (issue #3540); its URLs answer 410, never a silent 404.

    Legacy callers are cross-origin iframes posting without a CSRF token, so the stub must
    survive CSRF enforcement and stay renderable in a frame — otherwise they get a 403 or a
    blocked frame instead of the message pointing at the widget.
    """
    experiment = ExperimentFactory.create(team=TeamWithUsersFactory.create())
    url = reverse(
        url_name,
        kwargs={"team_slug": experiment.team.slug, "experiment_id": experiment.public_id, **extra_kwargs},
    )
    client = Client(enforce_csrf_checks=True)
    response = getattr(client, method)(url)
    assert response.status_code == 410
    assert EMBED_FLOW_SUCCESSOR_URL in response.content.decode()
    assert "X-Frame-Options" not in response.headers


@pytest.mark.django_db()
@mock.patch("apps.experiments.services.enqueue_static_triggers")
def test_timezone_saved_in_participant_data(_trigger_mock):
    """A participant's timezone data should be saved in all ParticipantData records"""
    experiment = ExperimentFactory.create(team=TeamWithUsersFactory.create())
    team = experiment.team
    experiment2 = ExperimentFactory.create(team=team)
    identifier = "someone@example.com"
    participant = Participant.objects.create(identifier=identifier, team=team, platform="web")
    part_data1 = ParticipantData.objects.create(team=team, participant=participant, experiment=experiment)
    part_data2 = ParticipantData.objects.create(team=experiment2.team, participant=participant, experiment=experiment2)

    WebChannel.start_new_session(
        experiment,
        participant_identifier=identifier,
        timezone="Africa/Johannesburg",
    )

    part_data1.refresh_from_db()
    part_data2.refresh_from_db()
    assert part_data1.data["timezone"] == "Africa/Johannesburg"
    assert part_data2.data["timezone"] == "Africa/Johannesburg"


@pytest.mark.django_db()
@pytest.mark.parametrize("version", [Experiment.DEFAULT_VERSION_NUMBER, 1])
@mock.patch("apps.experiments.services.enqueue_static_triggers", mock.Mock())
@mock.patch("apps.experiments.views.experiment.get_response_for_webchat_task.delay")
def test_experiment_session_message_view_creates_files(delay_mock, version, experiment, client):
    task = mock.Mock()
    task.task_id = 1
    delay_mock.return_value = task
    session = ExperimentSessionFactory.create(
        experiment=experiment, participant=ParticipantFactory.create(user=experiment.owner)
    )
    url_kwargs = {
        "team_slug": experiment.team.slug,
        "experiment_id": experiment.public_id,
        "session_id": session.external_id,
        "version_number": version,
    }
    url = reverse("experiments:experiment_session_message", kwargs=url_kwargs)

    client.force_login(experiment.owner)
    file_search_file = BytesIO(b"some content")
    file_search_file.name = "fs.text"
    code_interpreter_file = BytesIO(b"some content")
    code_interpreter_file.name = "ci.text"
    ocs_attachment_file = BytesIO(b"some content")
    ocs_attachment_file.name = "ocs.text"
    data = {
        "message": "Hi there",
        "file_search": [file_search_file],
        "code_interpreter": [code_interpreter_file],
        "ocs_attachments": [ocs_attachment_file],
    }
    client.post(url, data=data)
    # Tool resources are created with the files. Participant uploads are conversation
    # media regardless of which tool they feed.
    ci_resource = session.chat.attachments.get(tool_type="code_interpreter")
    ci_file = ci_resource.files.get(name="ci.text")
    assert ci_file.purpose == FilePurpose.MESSAGE_MEDIA

    fs_resource = session.chat.attachments.get(tool_type="file_search")
    fs_file = fs_resource.files.get(name="fs.text")
    assert fs_file.purpose == FilePurpose.MESSAGE_MEDIA

    ocs_resource = session.chat.attachments.get(tool_type="ocs_attachments")
    ocs_file = ocs_resource.files.get(name="ocs.text")
    assert ocs_file.purpose == FilePurpose.MESSAGE_MEDIA


@pytest.mark.django_db()
@pytest.mark.parametrize(
    ("filename", "content", "reason"),
    [
        pytest.param("setup.exe", b"MZ\x90\x00", "file extension '.exe' not allowed", id="extension"),
        pytest.param(
            "notes.txt",
            b"\x7fELF\x02\x01\x01\x00" + bytes(8) + b"\x02\x00\x3e\x00\x01\x00\x00\x00" + bytes(40),
            "detected: application/x-executable",
            id="detected-type",
        ),
    ],
)
@mock.patch("apps.experiments.services.enqueue_static_triggers", mock.Mock())
@mock.patch("apps.experiments.views.experiment.get_response_for_webchat_task.delay")
def test_experiment_session_message_view_rejects_blocked_file(
    delay_mock, experiment, client, filename, content, reason
):
    session = ExperimentSessionFactory.create(
        experiment=experiment, participant=ParticipantFactory.create(user=experiment.owner)
    )
    url = reverse(
        "experiments:experiment_session_message",
        kwargs={
            "team_slug": experiment.team.slug,
            "experiment_id": experiment.public_id,
            "session_id": session.external_id,
            "version_number": Experiment.DEFAULT_VERSION_NUMBER,
        },
    )
    client.force_login(experiment.owner)
    allowed_file = BytesIO(b"some content")
    allowed_file.name = "notes.md"
    blocked_file = BytesIO(content)
    blocked_file.name = filename

    response = client.post(url, data={"message": "Hi", "ocs_attachments": [allowed_file, blocked_file]})

    assert response.status_code == 400
    assert f"File '{filename}' was rejected" in response.content.decode()
    assert reason in response.content.decode()
    assert not session.chat.attachments.exists()
    assert not File.objects.exists()
    delay_mock.assert_not_called()


@pytest.mark.django_db()
@mock.patch("apps.experiments.services.enqueue_static_triggers", mock.Mock())
@mock.patch("apps.experiments.views.experiment.get_response_for_webchat_task.delay")
def test_experiment_session_message_view_missing_message(delay_mock, experiment, client):
    """A POST without a 'message' field or attachments returns 400 instead of raising."""
    session = ExperimentSessionFactory.create(
        experiment=experiment, participant=ParticipantFactory.create(user=experiment.owner)
    )
    url = reverse(
        "experiments:experiment_session_message",
        kwargs={
            "team_slug": experiment.team.slug,
            "experiment_id": experiment.public_id,
            "session_id": session.external_id,
            "version_number": Experiment.DEFAULT_VERSION_NUMBER,
        },
    )
    client.force_login(experiment.owner)

    response = client.post(url, data={})

    assert response.status_code == 400
    delay_mock.assert_not_called()


@pytest.mark.django_db()
class TestDeleteSourceMaterial:
    def test_user_cannot_delete_a_source_material_in_use(self, client, experiment):
        """Blocked both when a working node references it directly and when only a published version does."""
        experiment.pipeline = PipelineFactory.create(team=experiment.team)
        experiment.save()

        source_material = SourceMaterialFactory.create(team=experiment.team)
        client.force_login(experiment.team.members.first())
        node = NodeFactory.create(
            pipeline=experiment.pipeline,
            type=LLMResponseWithPrompt.__name__,
            params={"source_material_id": str(source_material.id)},
        )
        experiment.create_new_version()

        url = reverse("experiments:source_material_delete", args=[experiment.team.slug, source_material.id])
        # Case 1 - the working pipeline node references it directly
        response = client.delete(url)
        assert response.status_code == 200
        assert response["HX-Retarget"] == "body"
        assert response["HX-Reswap"] == "beforeend"
        source_material.refresh_from_db()
        assert source_material.is_archived is False

        # Case 2 - remove the direct reference; only the published version's node still uses it
        node.params = {}
        node.save()

        response = client.delete(url)
        assert response.status_code == 200
        assert response["HX-Retarget"] == "body"
        assert response["HX-Reswap"] == "beforeend"
        source_material.refresh_from_db()
        assert source_material.is_archived is False

    def test_source_material_is_archived_when_unused(self, client):
        source_material = SourceMaterialFactory.create(team=TeamWithUsersFactory.create())
        client.force_login(source_material.team.members.first())

        url = reverse("experiments:source_material_delete", args=[source_material.team.slug, source_material.id])
        response = client.delete(url)

        assert response.status_code == 200
        source_material.refresh_from_db()
        assert source_material.is_archived


@pytest.mark.django_db()
class TestPublicSessions:
    def test_stored_allowlist_no_longer_hides_the_legacy_link(self, client):
        experiment = ExperimentFactory.create(participant_allowlist=["+27123456789"])
        url = reverse(
            "experiments:start_session_public",
            kwargs={"team_slug": experiment.team.slug, "experiment_id": experiment.public_id},
        )
        assert client.get(url).status_code == 200

    @pytest.mark.parametrize("is_user", [False, True])
    @mock.patch("apps.experiments.services.enqueue_static_triggers")
    def test_start_session_public_with_emtpy_identifier(self, _trigger_mock, is_user, client):
        """Identifiers can be empty if we choose not to capture it. In this case, use the logged in user's email or in
        the case where it's an external user, use a UUID as the identifier"""
        experiment = ExperimentFactory.create(
            team=TeamWithUsersFactory.create(), consent_form__capture_identifier=False
        )
        assert Participant.objects.filter(team=experiment.team).count() == 0

        user = None
        if is_user:
            user = experiment.team.members.first()
            client.login(username=user.username, password="password")

        post_data = {
            "identifier": "",
            "consent_agreement": True,
            "experiment_id": str(experiment.id),
            "participant_id": "",
        }

        url = reverse(
            "experiments:start_session_public",
            kwargs={"team_slug": experiment.team.slug, "experiment_id": experiment.public_id},
        )
        client.post(url, data=post_data)
        assert Participant.objects.filter(team=experiment.team).count() == 1
        if is_user:
            assert Participant.objects.filter(team=experiment.team, identifier=user.email).exists()

    @pytest.mark.parametrize(("capture_identifier", "expect_user_verified"), [(True, True), (False, False)])
    @mock.patch("apps.experiments.views.experiment._verify_user_or_start_session")
    def test_user_is_verified_if_identifier_is_captured_and_participant_data_injected(
        self, verify_user, capture_identifier, expect_user_verified, client
    ):
        verify_user.return_value = HttpResponse()
        experiment = ExperimentFactory.create(
            team=TeamWithUsersFactory.create(), consent_form__capture_identifier=capture_identifier
        )
        post_data = {
            "identifier": "someone@gmail.com",
            "consent_agreement": True,
            "experiment_id": str(experiment.id),
            "participant_id": "",
        }

        url = reverse(
            "experiments:start_session_public",
            kwargs={"team_slug": experiment.team.slug, "experiment_id": experiment.public_id},
        )
        client.post(url, data=post_data)
        if expect_user_verified:
            verify_user.assert_called()
        else:
            verify_user.assert_not_called()

    @mock.patch("apps.experiments.views.experiment._record_consent_and_redirect")
    def test_do_not_verify_authenticated_users(self, record_consent_and_redirect_mock, request):
        experiment_session = ExperimentSessionFactory.create()
        request.user = experiment_session.experiment.owner

        _verify_user_or_start_session("something", request, experiment_session.experiment, experiment_session)
        record_consent_and_redirect_mock.assert_called()

    @pytest.mark.parametrize(("participant_match"), [True, False])
    @mock.patch("apps.experiments.models.ExperimentSession.requires_participant_data")
    @mock.patch("apps.experiments.views.experiment.send_chat_link_email")
    @mock.patch("apps.experiments.views.experiment._record_consent_and_redirect")
    @mock.patch("apps.experiments.views.experiment.get_chat_session_access_cookie_data")
    def test_user_has_session_cookie(
        self,
        get_chat_session_access_cookie_data,
        record_consent_and_redirect_mock,
        send_chat_link_email,
        requires_participant_data,
        participant_match,
        request,
    ):
        """
        When a signed-out user wants to chat to a bot and has a session cookie from a prior chat, the following
        scenarios are expected:
        - If the specified email match that of the participant in the session, the user's email should not be verified
            again.
        - If the specified email do not match that of the participant in the session, it should be verified
        """
        requires_participant_data.return_value = True
        request_user = mock.Mock()
        request_user.is_authenticated = False
        request.user = request_user
        experiment_session = ExperimentSessionFactory.create()
        participant = experiment_session.participant
        get_chat_session_access_cookie_data.return_value = {
            "participant_id": participant.id if participant_match else participant.id + 1
        }
        _verify_user_or_start_session(
            identifier=participant.identifier,
            request=request,
            experiment=experiment_session.experiment,
            session=experiment_session,
        )

        if participant_match:
            record_consent_and_redirect_mock.assert_called()
            send_chat_link_email.assert_not_called()
        else:
            record_consent_and_redirect_mock.assert_not_called()
            send_chat_link_email.assert_called()

    @pytest.mark.parametrize(("participant_data_injected"), [True, False])
    @mock.patch("apps.experiments.views.experiment._record_consent_and_redirect")
    @mock.patch("apps.experiments.views.experiment.send_chat_link_email")
    @mock.patch("apps.experiments.views.experiment.get_chat_session_access_cookie_data")
    def test_user_does_not_have_session_cookie(
        self,
        get_chat_session_access_cookie_data,
        send_chat_link_email,
        _record_consent_and_redirect,
        participant_data_injected,
        request,
    ):
        """
        When a signed-out user wants to chat to a bot and does not have a session cookie from a prior chat, we should
        verify the specified email first.
        """
        get_chat_session_access_cookie_data.return_value = None
        prompt = "Data: {participant_data}" if participant_data_injected else "Data"
        request_user = mock.Mock()
        request_user.is_authenticated = False
        request.user = request_user

        pipeline = PipelineFactory.create()
        NodeFactory.create(pipeline=pipeline, type="LLMResponseWithPrompt", params={"prompt": prompt})
        session = ExperimentSessionFactory.create(experiment__pipeline=pipeline)
        assert session.requires_participant_data() == participant_data_injected

        _verify_user_or_start_session(
            identifier="someone@gmail.com",
            request=request,
            experiment=session.experiment,
            session=session,
        )
        if participant_data_injected:
            _record_consent_and_redirect.assert_not_called()
            send_chat_link_email.assert_called()
        else:
            send_chat_link_email.assert_not_called()
            _record_consent_and_redirect.assert_called()


@pytest.mark.django_db()
class TestVerifyPublicChatToken:
    @override_settings(SECRET_KEY="test_key_that_is_at_least_32_bytes_long")
    @mock.patch("apps.experiments.views.experiment._record_consent_and_redirect")
    def test_valid_token_redirects_to_chat(self, record_consent_and_redirect, client):
        record_consent_and_redirect.return_value = HttpResponse()
        session = ExperimentSessionFactory.create()
        experiment = session.experiment
        token = jwt.encode(
            {
                "session": str(session.external_id),
            },
            "test_key_that_is_at_least_32_bytes_long",
            algorithm="HS256",
        )
        client.get(
            reverse("experiments:verify_public_chat_token", args=(session.team.slug, experiment.public_id, token))
        )
        record_consent_and_redirect.assert_called()

    @mock.patch("apps.experiments.views.experiment._record_consent_and_redirect")
    def test_invalid_token_redirects_to_consent_form(self, record_consent_and_redirect, experiment, client):
        team_slug = experiment.team.slug
        token = "blah"
        expected_redirect_url = reverse("experiments:start_session_public", args=(team_slug, experiment.public_id))
        response = client.get(
            reverse("experiments:verify_public_chat_token", args=(team_slug, experiment.public_id, token))
        )
        assert response.url == expected_redirect_url
        record_consent_and_redirect.assert_not_called()


@pytest.mark.django_db()
@mock.patch("apps.experiments.views.experiment.async_export_chat.delay")
def test_generate_chat_export_enqueues_serializable_query_params(delay_mock, experiment, client):
    """The task args must survive Celery's JSON serializer.

    A QueryDict is serialized into a plain dict, which has no ``.getlist()``, so the view
    passes the raw query string and the task rebuilds the QueryDict itself.
    """
    delay_mock.return_value = "task-123"  # rendered into the template as the progress task id
    current_url = "https://example.com/sessions?f_participant=alice&op_participant=equals"
    client.force_login(experiment.team.members.first())

    response = client.post(
        reverse("experiments:generate_chat_export", args=[experiment.team.slug, experiment.id]),
        HTTP_HX_REQUEST="true",
        HTTP_HX_CURRENT_URL=current_url,
    )

    assert response.status_code == 200
    query_params = delay_mock.call_args.kwargs["query_params"]
    assert isinstance(query_params, str)
    assert query_params == "f_participant=alice&op_participant=equals"


@pytest.mark.django_db()
@mock.patch("apps.experiments.views.experiment.async_export_chat.delay")
@pytest.mark.parametrize(
    ("post_data", "expected_columns"),
    [
        pytest.param(
            {"columns": ["message_id", "message_content", "participant_data"]},
            ["message_id", "message_content", "participant_data"],
            id="selected_columns",
        ),
        pytest.param({}, [column.key for column in EXPORT_COLUMNS], id="no_columns_field_means_all"),
    ],
)
def test_generate_chat_export_passes_selected_columns(delay_mock, post_data, expected_columns, experiment, client):
    delay_mock.return_value = "task-123"
    client.force_login(experiment.team.members.first())

    response = client.post(
        reverse("experiments:generate_chat_export", args=[experiment.team.slug, experiment.id]),
        data=post_data,
        HTTP_HX_REQUEST="true",
        HTTP_HX_CURRENT_URL="https://example.com/sessions",
    )

    assert response.status_code == 200
    assert delay_mock.call_args.kwargs["columns"] == expected_columns


def _member_who_can_only_export(team):
    """A team member whose only permission is downloading chats."""
    group = Group.objects.create(name="Chat exporter")
    group.permissions.add(Permission.objects.get(content_type__app_label="experiments", codename="download_chats"))
    return MembershipFactory.create(team=team, groups=[group]).user


@pytest.mark.django_db()
@mock.patch("apps.experiments.views.experiment.async_export_chat.delay")
@pytest.mark.parametrize(
    ("can_view_queues", "expected_query"),
    [
        pytest.param(
            True,
            "f_participant=alice&op_participant=equals&f_annotation_queue=none&op_annotation_queue=any+of",
            id="can-view-queues",
        ),
        pytest.param(False, "f_participant=alice&op_participant=equals", id="cannot-view-queues"),
    ],
)
def test_generate_chat_export_drops_filters_the_user_cannot_use(
    delay_mock, can_view_queues, expected_query, experiment, client
):
    delay_mock.return_value = "task-123"
    team = experiment.team
    client.force_login(team.members.first() if can_view_queues else _member_who_can_only_export(team))
    current_url = (
        "https://example.com/sessions?f_participant=alice&op_participant=equals"
        "&f_annotation_queue=none&op_annotation_queue=any+of"
    )

    response = client.post(
        reverse("experiments:generate_chat_export", args=[team.slug, experiment.id]),
        HTTP_HX_REQUEST="true",
        HTTP_HX_CURRENT_URL=current_url,
    )

    assert response.status_code == 200
    assert delay_mock.call_args.kwargs["query_params"] == expected_query


@pytest.mark.django_db()
@mock.patch("apps.experiments.views.experiment.async_export_chat.delay")
def test_export_modal_always_submits_required_columns(delay_mock, experiment, client):
    """Required columns are posted as hidden inputs, so a "Clear all" selection is never an empty POST."""
    delay_mock.return_value = "task-123"
    client.force_login(experiment.team.members.first())

    response = client.post(
        reverse("experiments:generate_chat_export", args=[experiment.team.slug, experiment.id]),
        HTTP_HX_REQUEST="true",
        HTTP_HX_CURRENT_URL="https://example.com/sessions",
    )

    content = response.content.decode()
    for column in EXPORT_COLUMNS:
        if column.required:
            assert f'<input type="hidden" name="columns" value="{column.key}">' in content
        else:
            assert f'name="columns" value="{column.key}" checked>' in content
