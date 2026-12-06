"""Forms for a club's website: its settings and its pages. The rules live in ``club_sites``."""

from __future__ import annotations

from crispy_forms.helper import FormHelper
from crispy_forms.layout import HTML, Layout, Submit
from django import forms
from django_summernote.widgets import SummernoteWidget

from . import club_sites, site_forms
from .forms import clean_new_image_upload
from .models import (
    ClubEvent,
    ClubSite,
    DonationVendor,
    SiteForm,
    SiteFormField,
    SiteMenuLink,
    SiteOfficer,
    SitePage,
    SitePost,
)


class ThemePicker(forms.RadioSelect):
    """The themes as small pictures of a page in each, coloured with the club's colours as they're picked."""

    template_name = "auctions/club_site/theme_picker.html"


class ClubSiteForm(forms.ModelForm):
    class Meta:
        model = ClubSite
        fields = [
            "theme",
            "primary_color",
            "accent_color",
            "home_announcements",
            "events_upcoming",
            "events_past",
            "subdomain",
        ]
        labels = {
            "subdomain": "Address",
            "theme": "Look",
            "primary_color": "Main colour",
            "accent_color": "Second colour",
            "home_announcements": "Announcements on the home page",
            "events_upcoming": "Upcoming events on an events page",
            "events_past": "Past events on an events page",
        }
        widgets = {
            "theme": ThemePicker,
            "primary_color": forms.TextInput(attrs={"type": "color"}),
            "accent_color": forms.TextInput(attrs={"type": "color"}),
            "home_announcements": forms.NumberInput(attrs={"min": 0, "max": 20}),
            "events_upcoming": forms.NumberInput(attrs={"min": 0, "max": 50}),
            "events_past": forms.NumberInput(attrs={"min": 0, "max": 50}),
        }

    def __init__(self, *args, can_manage=True, **kwargs):
        super().__init__(*args, **kwargs)
        domain = club_sites.site_domain()
        self.fields["subdomain"].help_text = f".{domain}" if domain else ""
        # Only the club's own editors move the site to a new address.
        self.fields["subdomain"].disabled = not can_manage
        self.fields["home_announcements"].help_text = "The latest ones you sent from Announcements; 0 for none."
        self.fields["events_past"].help_text = "0 shows only what's coming up."
        self.helper = FormHelper()
        # The theme picker draws its own little pages; crispy would draw plain radio buttons instead.
        self.helper.layout = Layout(
            HTML(
                '<div class="mb-3"><div class="form-label">Look</div>{{ form.theme }}'
                '{% for error in form.theme.errors %}<div class="text-danger small">{{ error }}</div>{% endfor %}</div>'
            ),
            "primary_color",
            "accent_color",
            "home_announcements",
            "events_upcoming",
            "events_past",
            "subdomain",
        )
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

    def _count(self, field, most):
        value = self.cleaned_data.get(field) or 0
        if value > most:
            msg = f"At most {most}."
            raise forms.ValidationError(msg)
        return value

    def clean_home_announcements(self):
        return self._count("home_announcements", 20)

    def clean_events_upcoming(self):
        return self._count("events_upcoming", 50)

    def clean_events_past(self):
        return self._count("events_past", 50)

    def clean_primary_color(self):
        return self._color("primary_color")

    def clean_accent_color(self):
        return self._color("accent_color")


class SitePageForm(forms.ModelForm):
    class Meta:
        model = SitePage
        fields = ["title", "path", "kind", "body", "form", "published", "members_only", "show_in_menu"]
        labels = {
            "path": "Address",
            "kind": "Also shows",
            "form": "Form",
            "published": "Published",
            "members_only": "Members only",
            "show_in_menu": "In the menu",
        }
        widgets = {
            # Off, or a browser fills an auction's title in here from the field of the same name.
            "title": forms.TextInput(attrs={"autocomplete": "off", "placeholder": "About us"}),
            "path": forms.TextInput(attrs={"autocomplete": "off", "placeholder": "about-us"}),
            "body": SummernoteWidget(attrs={"summernote": {"width": "100%", "height": "400px"}}),
        }

    def __init__(self, *args, site=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.site = site
        self.fields["title"].help_text = "The page's heading, and its name in the menu."
        self.fields["path"].required = False
        self.fields["path"].help_text = "The end of the page's web address. Blank for the home page."
        self.fields["body"].required = False
        self.fields["kind"].help_text = "Shown under your text, kept up to date for you."
        self.fields["kind"].required = False
        self.fields["published"].help_text = "Off keeps it a draft that only the website's editors can see."
        self.fields["members_only"].help_text = "Only signed-in club members can see it."
        forms_here = SiteForm.objects.filter(site=site) if site else SiteForm.objects.none()
        self.fields["form"].queryset = forms_here
        self.fields["form"].help_text = "Shown under your text."
        if self.instance.pk is None and site and site.pages.filter(path="").exists():
            # A new page's address is suggested from its title, but not while the site still needs its
            # home page, whose address is blank.
            self.fields["path"].widget.attrs["data-suggest"] = "1"
        if not forms_here.exists():
            self.fields["form"].disabled = True
            self.fields["form"].help_text = "Add a form on the website page first."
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
            "title": forms.TextInput(attrs={"autocomplete": "off", "placeholder": "Spring swap recap"}),
            "published_on": forms.DateInput(attrs={"type": "date"}),
            "body": SummernoteWidget(attrs={"summernote": {"width": "100%", "height": "400px"}}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["body"].required = False


class SiteOfficerForm(_SiteItemForm):
    class Meta:
        model = SiteOfficer
        fields = ["title", "name", "photo", "email", "show_email", "about"]
        labels = {"title": "Role", "show_email": "Show the email address"}
        widgets = {
            "title": forms.TextInput(attrs={"autocomplete": "off", "placeholder": "President"}),
            "name": forms.TextInput(attrs={"autocomplete": "off", "placeholder": "Their name"}),
            "email": forms.TextInput(attrs={"placeholder": "Optional"}),
            "about": forms.Textarea(attrs={"rows": 3, "placeholder": "A line or two about them"}),
        }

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
        fields = ["label", "url"]
        labels = {"label": "Text", "url": "Link"}
        widgets = {
            "label": forms.TextInput(attrs={"autocomplete": "off", "placeholder": "Facebook"}),
            "url": forms.TextInput(attrs={"autocomplete": "off", "placeholder": "https://facebook.com/ourclub"}),
        }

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


class SiteFormForm(_SiteItemForm):
    class Meta:
        model = SiteForm
        fields = ["title", "kind", "intro", "thanks", "notify", "event", "price", "capacity", "is_open"]
        labels = {
            "kind": "For",
            "intro": "Above the questions",
            "thanks": "After sending",
            "notify": "Email answers to",
            "price": "Price",
            "capacity": "Places",
            "is_open": "Open",
        }
        widgets = {
            "title": forms.TextInput(attrs={"autocomplete": "off", "placeholder": "Contact us"}),
            "intro": forms.Textarea(attrs={"rows": 3, "placeholder": "Optional"}),
            "thanks": forms.TextInput(attrs={"placeholder": "Thanks, it's sent."}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        club = self.site.club if self.site else None
        events = ClubEvent.objects.filter(club=club) if club else ClubEvent.objects.none()
        self.fields["event"].queryset = events.order_by("-date_start")
        self.fields["event"].help_text = "Event sign-ups only."
        self.fields["notify"].help_text = "Members' addresses; blank for the club's contact address."
        self.fields["price"].help_text = "Event sign-ups only, in whole dollars, paid by PayPal or Square."
        self.fields["capacity"].help_text = "Event sign-ups only; blank for no limit."

    def clean_notify(self):
        addresses, problem = site_forms.clean_notify(self.cleaned_data.get("notify"), self.site.club)
        if problem:
            raise forms.ValidationError(problem)
        return addresses

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("kind") != SiteForm.KIND_EVENT:
            cleaned["price"] = None
            cleaned["capacity"] = None
            cleaned["event"] = None
        elif cleaned.get("price") and self.site and not site_forms.takes_payment(self.site.club):
            self.add_error("price", "Connect PayPal or Square to take payments, or leave this blank.")
        return cleaned


class SiteFormFieldForm(forms.ModelForm):
    class Meta:
        model = SiteFormField
        fields = ["label", "kind", "required", "choices", "help", "order"]
        labels = {"label": "Question", "kind": "Answer", "choices": "Options", "help": "Hint", "order": "Position"}
        widgets = {"choices": forms.Textarea(attrs={"rows": 2, "placeholder": "One per line"})}

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("kind") in ("choice", "choices") and not cleaned.get("DELETE"):
            if not site_forms.choices_of(SiteFormField(choices=cleaned.get("choices") or "")):
                self.add_error("choices", "Add the options, one per line.")
        return cleaned


SiteFormFieldFormSet = forms.inlineformset_factory(
    SiteForm, SiteFormField, form=SiteFormFieldForm, extra=3, can_delete=True, max_num=50, validate_max=True
)
