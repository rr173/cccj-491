import urllib.parse

from django import forms

from pontoon.base import utils


class BatchActionsForm(forms.Form):
    """Handles the arguments passed to the batch actions view."""

    locale = forms.CharField()
    action = forms.ChoiceField(
        choices=[
            ("approve", "approve"),
            ("reject", "reject"),
            ("replace", "replace"),
            ("copy_from_locale", "copy_from_locale"),
            ("pretranslate", "pretranslate"),
        ]
    )
    entities = forms.CharField(required=False)
    find = forms.CharField(required=False)
    replace = forms.CharField(required=False)
    other_locale = forms.CharField(required=False)

    def clean_entities(self):
        return utils.split_ints(self.cleaned_data["entities"])

    def decode_field(self, param_name):
        """
        The translate frontend sends quoted form fields to avoid issues with e.g. non breakable spaces.

        Related bug: https://bugzilla.mozilla.org/show_bug.cgi?id=1438575
        """
        field_val = self.cleaned_data.get(param_name, "")
        return urllib.parse.unquote(field_val)

    def clean_find(self):
        return self.decode_field("find")

    def clean_replace(self):
        return self.decode_field("replace")

    def clean_other_locale(self):
        return self.decode_field("other_locale")


class RollbackPreviewForm(forms.Form):
    """Arguments for the rollback preview endpoint.

    ``batch`` is the id of a ``ReplaceBatch`` created by the replace entry.
    ``entities`` is an optional comma-separated list of explicitly selected
    entity ids; when omitted, every item of the batch is previewed.
    """

    batch = forms.IntegerField()
    entities = forms.CharField(required=False)

    def clean_entities(self):
        return utils.split_ints(self.cleaned_data["entities"])


class RollbackExecuteForm(forms.Form):
    """Arguments for the rollback execute endpoint."""

    preview_token = forms.UUIDField()
