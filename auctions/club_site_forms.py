"""Forms for a club's website: its settings and its pages. The rules live in ``club_sites``."""

from __future__ import annotations

from crispy_forms.helper import FormHelper
from crispy_forms.layout import Submit
from django import forms
from django_summernote.widgets import SummernoteWidget

from . import club_sites
from .models import ClubSite, SitePage


class ClubSiteForm(forms.ModelForm):
    class Meta:
        model = ClubSite
        fields = ["subdomain", "theme", "primary_color", "accent_color"]
        labels = {"subdomain": "Address", "primary_color": "Main colour", "accent_color": "Second colour"}
        widgets = {
            "primary_color": forms.TextInput(attrs={"type": "color"}),
            "accent_color": forms.TextInput(attrs={"type": "color"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        domain = club_sites.site_domain()
        self.fields["subdomain"].help_text = f".{domain}" if domain else ""
        self.helper = FormHelper()
        self.helper.add_input(Submit("save", "Save", css_class="btn-success"))

    def clean_subdomain(self):
        label, problem = club_sites.normalize_subdomain(self.cleaned_data.get("subdomain"))
        if problem:
            raise forms.ValidationError(problem)
        if ClubSite.objects.filter(subdomain=label).exclude(pk=self.instance.pk).exists():
            msg = "That name is taken."
            raise forms.ValidationError(msg)
        return label

    def _color(self, field):
        value = (self.cleaned_data.get(field) or "").lower()
        if not club_sites.valid_color(value):
            msg = "Pick a colour."
            raise forms.ValidationError(msg)
        return value

    def clean_primary_color(self):
        return self._color("primary_color")

    def clean_accent_color(self):
        return self._color("accent_color")


class SitePageForm(forms.ModelForm):
    class Meta:
        model = SitePage
        fields = ["title", "path", "body", "published", "members_only", "show_in_menu", "menu_order"]
        labels = {"path": "Address", "show_in_menu": "In the menu", "menu_order": "Menu position"}
        widgets = {"body": SummernoteWidget(attrs={"summernote": {"width": "100%", "height": "400px"}})}

    def __init__(self, *args, site=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.site = site
        self.fields["path"].required = False
        self.fields["path"].help_text = "Blank for the home page."
        self.fields["body"].required = False
        self.helper = FormHelper()
        self.helper.form_tag = False

    def clean_path(self):
        path, problem = club_sites.normalize_path(self.cleaned_data.get("path"))
        if problem:
            raise forms.ValidationError(problem)
        problem = club_sites.path_problem(self.site, path, self.instance)
        if problem:
            raise forms.ValidationError(problem)
        return path
