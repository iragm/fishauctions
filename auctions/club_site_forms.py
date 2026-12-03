"""Forms for a club's website: its settings and its pages. The rules live in ``club_sites``."""

from __future__ import annotations

from crispy_forms.helper import FormHelper
from crispy_forms.layout import Submit
from django import forms
from django_summernote.widgets import SummernoteWidget

from . import club_sites
from .forms import clean_new_image_upload
from .models import ClubSite, DonationVendor, SiteMenuLink, SiteOfficer, SitePage, SitePost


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
        fields = ["title", "path", "kind", "body", "published", "members_only", "show_in_menu", "menu_order"]
        labels = {
            "path": "Address",
            "kind": "Shows",
            "show_in_menu": "In the menu",
            "menu_order": "Menu position",
        }
        widgets = {"body": SummernoteWidget(attrs={"summernote": {"width": "100%", "height": "400px"}})}

    def __init__(self, *args, site=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.site = site
        self.fields["path"].required = False
        self.fields["path"].help_text = "Blank for the home page."
        self.fields["body"].required = False
        self.fields["kind"].help_text = "Under the text, the club's news, events, board or sponsors."
        self.fields["kind"].required = False
        self.helper = FormHelper()
        self.helper.form_tag = False

    def clean_kind(self):
        return self.cleaned_data.get("kind") or SitePage.KIND_PAGE

    def clean_path(self):
        path, problem = club_sites.normalize_path(self.cleaned_data.get("path"))
        if problem:
            raise forms.ValidationError(problem)
        problem = club_sites.path_problem(self.site, path, self.instance)
        if problem:
            raise forms.ValidationError(problem)
        return path


class _SiteItemForm(forms.ModelForm):
    def __init__(self, *args, site=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.site = site
        self.helper = FormHelper()
        self.helper.form_tag = False


class SitePostForm(_SiteItemForm):
    class Meta:
        model = SitePost
        fields = ["title", "published_on", "body", "published", "members_only"]
        labels = {"published_on": "Date"}
        widgets = {
            "published_on": forms.DateInput(attrs={"type": "date"}),
            "body": SummernoteWidget(attrs={"summernote": {"width": "100%", "height": "400px"}}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["body"].required = False


class SiteOfficerForm(_SiteItemForm):
    class Meta:
        model = SiteOfficer
        fields = ["title", "name", "photo", "email", "show_email", "about", "order"]
        labels = {"title": "Role", "show_email": "Show the email address", "order": "Position"}
        widgets = {"about": forms.Textarea(attrs={"rows": 3})}

    def clean_photo(self):
        return clean_new_image_upload(self.cleaned_data.get("photo"))

    def clean_email(self):
        email = (self.cleaned_data.get("email") or "").strip()
        if email:
            forms.EmailField().clean(email)
        return email


class SiteMenuLinkForm(_SiteItemForm):
    class Meta:
        model = SiteMenuLink
        fields = ["label", "url", "menu_order"]
        labels = {"url": "Link", "menu_order": "Menu position"}

    def clean_url(self):
        url = club_sites.safe_link(self.cleaned_data.get("url"))
        if not url:
            msg = "Use a web address, or a path on the site like /a/auctions/."
            raise forms.ValidationError(msg)
        return url


class SponsorLogoForm(forms.ModelForm):
    class Meta:
        model = DonationVendor
        fields = ["logo"]

    def clean_logo(self):
        return clean_new_image_upload(self.cleaned_data.get("logo"))
