from django import forms
from django.test import SimpleTestCase

from apps.service_providers.forms import ObfuscatingMixin


class TestForm(ObfuscatingMixin, forms.Form):
    __test__ = False  # pytest ignore
    obfuscate_fields = ["field_a", "field_b"]

    field_a = forms.CharField()
    field_b = forms.CharField(required=False)
    field_c = forms.CharField()


class TestObfuscatingForm(SimpleTestCase):
    def test_blank_form(self):
        form = TestForm()
        field_values = [f[0].value() for f in form.get_context()["fields"]]
        assert field_values == [None, None, None]

    def test_blank_form_save(self):
        form = TestForm(data={"field_a": "a" * 8, "field_b": "", "field_c": "c" * 8})
        assert form.is_valid()
        assert form.cleaned_data == {"field_a": "a" * 8, "field_b": "", "field_c": "c" * 8}

    def test_initial(self):
        form = TestForm(initial={"field_a": "abcdefghijklmnop", "field_b": "1234", "field_c": "qwerty"})
        field_values = [f[0].value() for f in form.get_context()["fields"]]
        assert field_values == ["abcd...op", "1234...34", "qwerty"]

    def test_update_change(self):
        self._test_update("1" * 8, "2" * 8)

    def test_update_change_end(self):
        """Test that changing only the beginning or end of a field works correctly."""
        self._test_update("1aaaaaaa", "bbbbbbb2")

    def _test_update(self, field_a_new, field_b_new):
        form = TestForm(
            data={"field_a": field_a_new, "field_b": field_b_new, "field_c": "c" * 8},
            initial={"field_a": "a" * 8, "field_b": "b" * 8, "field_c": "c" * 8},
        )
        assert form.is_valid()
        assert form.cleaned_data == {"field_a": field_a_new, "field_b": field_b_new, "field_c": "c" * 8}


class UrlForm(ObfuscatingMixin, forms.Form):
    obfuscate_fields = ["secret"]

    secret = forms.CharField()
    base_url = forms.URLField(required=False)
    default_url = forms.URLField(initial="https://default.example.com")
    name = forms.CharField(required=False)


class TestSecretReentryOnUrlChange(SimpleTestCase):
    initial = {
        "secret": "s" * 16,
        "base_url": "https://api.example.com",
        "default_url": "https://default.example.com",
        "name": "x",
    }

    def _form(self, **overrides):
        data = {"secret": "ssss...ss", "base_url": "https://api.example.com", **overrides}
        data.setdefault("default_url", "https://default.example.com")
        return UrlForm(data=data, initial=self.initial)

    def test_url_change_with_masked_secret_rejected(self):
        form = self._form(base_url="https://evil.example.com")
        assert not form.is_valid()
        assert "secret" in form.errors

    def test_url_change_with_reentered_secret_accepted(self):
        form = self._form(base_url="https://evil.example.com", secret="n" * 16)
        assert form.is_valid()
        assert form.cleaned_data["secret"] == "n" * 16

    def test_non_url_edit_with_masked_secret_accepted(self):
        form = self._form(name="changed")
        assert form.is_valid()
        assert form.cleaned_data["secret"] == "s" * 16

    def test_unset_optional_url_not_a_change(self):
        initial = {**self.initial, "base_url": None}
        form = UrlForm(
            data={"secret": "ssss...ss", "base_url": "", "default_url": "https://default.example.com"},
            initial=initial,
        )
        assert form.is_valid()

    def test_missing_default_url_key_not_a_change(self):
        initial = {k: v for k, v in self.initial.items() if k != "default_url"}
        form = UrlForm(
            data={
                "secret": "ssss...ss",
                "base_url": "https://api.example.com",
                "default_url": "https://default.example.com",
            },
            initial=initial,
        )
        assert form.is_valid()

    def test_empty_stored_secret_skipped(self):
        initial = {**self.initial, "secret": ""}
        form = UrlForm(data={"secret": "", "base_url": "https://new.example.com"}, initial=initial)
        assert "secret" not in form.errors or form.errors["secret"] == ["This field is required."]
