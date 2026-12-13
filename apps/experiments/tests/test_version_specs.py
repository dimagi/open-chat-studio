"""The experiment app's specs: a chatbot's is exercised by the model tests; a source material and a
consent form travel whole."""

import pytest

from apps.experiments.checks import check_spec
from apps.experiments.models import ConsentForm
from apps.experiments.versioning import ConsentFormVersionSpec, ExperimentVersionSpec, SourceMaterialVersionSpec
from apps.utils.factories.experiment import SourceMaterialFactory
from apps.utils.factories.team import TeamFactory
from apps.utils.tests.versioning_helpers import assert_family, assert_snapshot


@pytest.mark.parametrize(
    "spec_cls",
    [ExperimentVersionSpec, SourceMaterialVersionSpec, ConsentFormVersionSpec],
    ids=lambda spec_cls: spec_cls.__name__,
)
def test_the_spec_is_clean(spec_cls):
    assert check_spec(spec_cls) == []


@pytest.mark.django_db()
def test_a_source_material_version_carries_its_content():
    material = SourceMaterialFactory.create(topic="Rivers", material="The Nile is long.")

    version = material.create_new_version()

    assert_family(version, material)
    assert_snapshot(material, version)


@pytest.mark.django_db()
def test_a_consent_form_version_is_never_the_default():
    """The team factory makes the team's default form; a version of it is never the default."""
    form = ConsentForm.get_default(TeamFactory.create())

    version = form.create_new_version()
    form.refresh_from_db()

    assert (version.is_default, form.is_default) == (False, True)
    assert_family(version, form)
    assert_snapshot(form, version)
