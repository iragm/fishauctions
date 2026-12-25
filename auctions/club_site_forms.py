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
            "home_events",
            "home_events_first",
            "home_buttons",
            "events_upcoming",
            "events_past",
            "subdomain",
            "google_analytics_id",
            "secondary_color",
            "success_color",
            "info_color",
            "warning_color",
            "danger_color",
        ]
        labels = {
            "subdomain": "Address",
            "theme": "Look",
            "primary_color": "Main colour",
            "accent_color": "Second colour",
            "home_announcements": "Announcements on the home page",
            "home_events": "Coming up on the home page",
            "home_events_first": "Coming up before the home page's text",
            "home_buttons": "Current auction and Join buttons on the home page",
            "events_upcoming": "Upcoming events on an events page",
            "events_past": "Past events on an events page",
            "google_analytics_id": "Google Analytics",
            "secondary_color": "Secondary buttons",
            "success_color": "Go buttons",
            "info_color": "Info buttons",
            "warning_color": "Warning buttons",
            "danger_color": "Danger buttons",
        }
        widgets = {
            "theme": ThemePicker,
            "primary_color": forms.TextInput(attrs={"type": "color"}),
            "accent_color": forms.TextInput(attrs={"type": "color"}),
            **{f"{kind}_color": forms.TextInput(attrs={"type": "color"}) for kind in club_sites.BUTTON_KINDS[1:]},
            "home_announcements": forms.NumberInput(attrs={"min": 0, "max": 20}),
            "home_events": forms.NumberInput(attrs={"min": 0, "max": 20}),
            "events_upcoming": forms.NumberInput(attrs={"min": 0, "max": 50}),
            "events_past": forms.NumberInput(attrs={"min": 0, "max": 50}),
        }

    def __init__(self, *args, can_manage=True, **kwargs):
        super().__init__(*args, **kwargs)
        domain = club_sites.site_domain()
        self.fields["subdomain"].help_text = f".{domain}" if domain else ""
        own = club_sites.primary_host(self.instance) if self.instance.pk else ""
        if own:
            self.fields["subdomain"].help_text += f" Most visitors will use {own} instead."
        if self.instance.pk and can_manage:
            from django.urls import reverse

            self.fields["subdomain"].widget.attrs["data-address-check"] = reverse(
                "club_site_address_check", kwargs={"slug": self.instance.club.slug}
            )
        # Only the club's own editors move the site to a new address, or send its visitors' numbers elsewhere.
        self.fields["subdomain"].disabled = not can_manage
        self.fields["google_analytics_id"].disabled = not can_manage
        self.fields["google_analytics_id"].widget.attrs["placeholder"] = "G-XXXXXXXXXX"
        self.fields["google_analytics_id"].help_text = "Your own measurement ID, if you use Google Analytics."
        self.fields["home_announcements"].help_text = "The latest ones you sent from Announcements; 0 for none."
        self.fields["home_events"].help_text = "How many events; 0 for none."
        self.fields["home_events"].required = False
        self.fields["events_upcoming"].help_text = "On a page set to show events."
        self.fields["events_past"].help_text = "0 shows only what's coming up."
        # A colour left blank is the theme's default; show what it is, and keep it blank if it isn't changed.
        if self.instance.pk:
            shown = club_sites.button_colors(self.instance)
            for kind in club_sites.BUTTON_KINDS[1:]:
                self.initial[f"{kind}_color"] = shown[kind]
        for kind in club_sites.BUTTON_KINDS[1:]:
            self.fields[f"{kind}_color"].required = False
        self.fields["secondary_color"].help_text = "Text on every button is picked to stay readable."
        self.helper = FormHelper()
        # The theme picker draws its own little pages; crispy would draw plain radio buttons instead.
        self.helper.layout = Layout(
            HTML(
                '<div class="mb-3"><div class="form-label">Look</div>{{ form.theme }}'
                '{% for error in form.theme.errors %}<div class="text-danger small">{{ error }}</div>{% endfor %}</div>'
            ),
            "primary_color",
            "accent_color",
            HTML('<div class="d-flex flex-wrap column-gap-4">'),
            *[f"{kind}_color" for kind in club_sites.BUTTON_KINDS[1:]],
            HTML("</div>"),
            "home_announcements",
            "home_events",
            "home_events_first",
            "home_buttons",
            # Says the two checkboxes above were on the page posted: an unticked one isn't sent at all.
            HTML('<input type="hidden" name="layout_shown" value="1">'),
            "events_upcoming",
            "events_past",
            "subdomain",
            "google_analytics_id",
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

    def clean_google_analytics_id(self):
        value = (self.cleaned_data.get("google_analytics_id") or "").strip().upper()
        if value and not club_sites.valid_analytics_id(value):
            msg = "That isn't a measurement ID. It starts with G-."
            raise forms.ValidationError(msg)
        return value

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

    def _shown_flag(self, name):
        if "layout_shown" not in self.data:
            # A page from before these settings: unticked here means "not on the page", not "off".
            return getattr(self.instance, name)
        return self.cleaned_data.get(name)

    def clean_home_events_first(self):
        return self._shown_flag("home_events_first")

    def clean_home_buttons(self):
        return self._shown_flag("home_buttons")

    def clean_home_events(self):
        if "home_events" not in self.data:
            # Left out of a post (an older page, or a script): unchanged, not "none".
            return self.instance.home_events
        return self._count("home_events", 20)

    def clean_events_upcoming(self):
        return self._count("events_upcoming", 50)

    def clean_events_past(self):
        return self._count("events_past", 50)

    def clean_primary_color(self):
        return self._color("primary_color")

    def clean_accent_color(self):
        return self._color("accent_color")

    def clean(self):
        cleaned = super().clean()
        # A button colour that is a theme's default is stored blank, so it follows the theme.
        for kind in club_sites.BUTTON_KINDS[1:]:
            name = f"{kind}_color"
            value = (cleaned.get(name) or "").lower()
            if value and not club_sites.valid_color(value):
                self.add_error(name, "Pick a colour.")
                continue
            if value in (club_sites.BUTTON_DEFAULTS[kind], club_sites.BUTTON_DEFAULTS_DARK[kind]):
                value = ""
            cleaned[name] = value
        return cleaned


class SitePageForm(forms.ModelForm):
    """A page's settings. Its text is changed on the page itself, in the editor there (club_site_edit.js)."""

    class Meta:
        model = SitePage
        fields = ["title", "path", "kind", "form", "published", "members_only", "show_in_menu"]
        labels = {
            "path": "Address",
            "kind": "Automatically updated content",
            "form": "Form",
            "published": "Published",
            "members_only": "Members only",
            "show_in_menu": "In the menu",
        }
        widgets = {
            # Off, or a browser fills an auction's title in here from the field of the same name.
            "title": forms.TextInput(attrs={"autocomplete": "off", "placeholder": "About us"}),
            "path": forms.TextInput(attrs={"autocomplete": "off", "placeholder": "about-us"}),
        }

    def __init__(self, *args, site=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.site = site
        self.fields["title"].help_text = "The page's heading, and its name in the menu."
        self.fields["path"].required = False
        self.fields["path"].help_text = "The end of the page's web address. Blank for the home page."
        self.fields[
            "kind"
        ].help_text = "Shown under your text and kept up to date for you, like your events or your board."
        self.fields["kind"].required = False
        self.fields["published"].help_text = "Off keeps it a draft that only the website's editors can see."
        self.fields["members_only"].help_text = "Only signed-in club members can see it."
        forms_here = SiteForm.objects.filter(site=site) if site else SiteForm.objects.none()
        self.fields["form"].queryset = forms_here
        self.fields["form"].empty_label = "No form"
        self.fields["form"].help_text = "Shown under your text."
        if self.instance.pk is None and site and site.pages.filter(path="").exists():
            # A new page's address is suggested from its title, but not while the site still needs its
            # home page, whose address is blank.
            self.fields["path"].widget.attrs["data-suggest"] = "1"
        if not forms_here.exists():
            self.fields["form"].disabled = True
            if site:
                from django.urls import reverse
                from django.utils.html import format_html

                self.fields["form"].help_text = format_html(
                    '<a href="{}">Add a form</a> first.', reverse("club_site_forms", kwargs={"slug": site.club.slug})
                )
        self.helper = FormHelper()
        self.helper.form_tag = False

    def clean_kind(self):
        kind = self.cleaned_data.get("kind") or SitePage.KIND_PAGE
        # Only a page turning into the board: a site that already had two keeps working.
        if kind == SitePage.KIND_BOARD and self.site and self.instance.kind != SitePage.KIND_BOARD:
            other = club_sites.other_board_page(self.site, self.instance)
            if other is not None:
                msg = f"{other.title} already shows the board. A site has one board page."
                raise forms.ValidationError(msg)
        return kind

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
        fields = ["member", "title", "name", "photo", "email", "show_email", "about"]
        labels = {"member": "Club member", "title": "Role", "show_email": "Show the email address"}
        widgets = {
            "title": forms.TextInput(attrs={"autocomplete": "off", "placeholder": "President"}),
            "name": forms.TextInput(attrs={"autocomplete": "off", "placeholder": "Their name"}),
            "email": forms.TextInput(attrs={"placeholder": "Optional"}),
            "about": forms.Textarea(attrs={"rows": 3, "placeholder": "A line or two about them"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Only members the board list offers (a club permission), so the list can't be read by guessing.
        from django.db.models import Q

        from .models import ClubMember

        any_permission = Q()
        for flag, _role in club_sites.PERMISSION_ROLES:
            any_permission |= Q(**{flag: True})
        members = ClubMember.objects.none()
        if self.site:
            members = ClubMember.objects.filter(any_permission, club=self.site.club, is_deleted=False).order_by("name")
            if self.instance.member_id:
                members = ClubMember.objects.filter(Q(pk__in=members) | Q(pk=self.instance.member_id)).order_by("name")
        self.fields["member"].queryset = members
        self.fields["member"].required = False
        self.fields["member"].empty_label = "Someone else"
        self.fields["member"].help_text = "Pick one to fill in their name and role."
        self.fields["name"].required = False
        self.fields["title"].required = False
        if not members.exists():
            del self.fields["member"]

    def clean(self):
        cleaned = super().clean()
        member = cleaned.get("member")
        if member is not None:
            if not cleaned.get("name"):
                cleaned["name"] = (member.name or "Club member")[:100]
            if not cleaned.get("title"):
                cleaned["title"] = next(
                    (label for flag, label in club_sites.PERMISSION_ROLES if getattr(member, flag)), ""
                )
        if not cleaned.get("name"):
            self.add_error("name", "Who is it?")
        if not cleaned.get("title"):
            self.add_error("title", "What do they do? President, Treasurer...")
        return cleaned

    def clean_photo(self):
        return club_sites.shrink_upload(clean_new_image_upload(self.cleaned_data.get("photo")), 800)

    def clean_email(self):
        email = (self.cleaned_data.get("email") or "").strip()
        if email:
            forms.EmailField().clean(email)
        return email


class SiteMenuLinkForm(_SiteItemForm):
    class Meta:
        model = SiteMenuLink
        fields = ["label", "url"]
        labels = {"label": "Text", "url": "Goes to"}
        widgets = {
            "label": forms.TextInput(attrs={"autocomplete": "off", "placeholder": "Facebook"}),
            "url": forms.TextInput(attrs={"autocomplete": "off", "placeholder": "https://facebook.com/ourclub"}),
        }

    def clean_url(self):
        url = club_sites.safe_link(self.cleaned_data.get("url"))
        if not url:
            msg = "Use a web address, or one of your pages like /about/."
            raise forms.ValidationError(msg)
        return url

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["url"].help_text = "A web address, or pick one of your pages."
        self.fields["url"].widget.attrs["list"] = "site-page-addresses"


class SponsorLogoForm(forms.ModelForm):
    class Meta:
        model = DonationVendor
        fields = ["logo"]

    def clean_logo(self):
        return club_sites.shrink_upload(clean_new_image_upload(self.cleaned_data.get("logo")), 800)


class SponsorForm(_SiteItemForm):
    """A sponsor added by hand. It's a donor in donation tracking too, marked as having given today."""

    class Meta:
        model = DonationVendor
        fields = ["name", "website", "logo", "last_donated_on"]
        labels = {"name": "Name", "website": "Their website", "last_donated_on": "When they gave"}
        widgets = {
            "name": forms.TextInput(attrs={"autocomplete": "off", "placeholder": "Aquarium Shop"}),
            "website": forms.TextInput(attrs={"autocomplete": "off", "placeholder": "https://aquariumshop.com"}),
            "last_donated_on": forms.DateInput(attrs={"type": "date"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["last_donated_on"].required = False
        self.fields[
            "last_donated_on"
        ].help_text = f"They're thanked for {club_sites.SPONSOR_DAYS // 365} year after this."

    def clean_website(self):
        raw = (self.cleaned_data.get("website") or "").strip()
        if raw and not club_sites.safe_link(raw):
            msg = "That isn't a web address."
            raise forms.ValidationError(msg)
        return club_sites.safe_link(raw)

    def clean_logo(self):
        return club_sites.shrink_upload(clean_new_image_upload(self.cleaned_data.get("logo")), 800)

    def save(self, commit=True):
        from django.utils import timezone

        vendor = super().save(commit=False)
        vendor.club = self.site.club
        vendor.show_on_site = True
        if not vendor.last_donated_on:
            vendor.last_donated_on = timezone.localdate()
        if not vendor.pk:
            vendor.status = DonationVendor.STATUS_RECEIVED
            # Already received, so save() keeps the date typed here rather than dating it today.
            vendor._loaded_status = DonationVendor.STATUS_RECEIVED
        if commit:
            vendor.save()
        return vendor


class FooterForm(forms.Form):
    """The footer: its own line, the calendar links, and whether the club's Facebook, Discord and Instagram
    show. Those addresses are the club's own (its General page), so here they are only shown or not."""

    footer_text = forms.CharField(
        label="Footer text",
        required=False,
        max_length=500,
        widget=forms.Textarea(attrs={"rows": 2, "placeholder": "Meets the second Tuesday of the month"}),
    )
    footer_calendar = forms.BooleanField(label="Calendar links", required=False)
    footer_facebook = forms.BooleanField(label="Facebook", required=False)
    footer_discord = forms.BooleanField(label="Discord", required=False)
    footer_instagram = forms.BooleanField(label="Instagram", required=False)

    #: Each checkbox, and the club setting it shows.
    SOCIAL = (
        ("footer_facebook", "facebook_page"),
        ("footer_discord", "discord_invite_link"),
        ("footer_instagram", "instagram"),
    )
    FIELDS = ("footer_text", "footer_calendar", "footer_facebook", "footer_discord", "footer_instagram")

    def __init__(self, data=None, *args, site=None, can_manage=True, **kwargs):
        from django.urls import reverse
        from django.utils.html import format_html

        self.site = site
        # Also on a POST, so changed_data (and the history line) compares against what is stored.
        if site is not None and "initial" not in kwargs:
            kwargs["initial"] = {name: getattr(site, name) for name in self.FIELDS}
        super().__init__(data, *args, **kwargs)
        if site is None:
            return
        club = site.club
        setup = reverse("club_edit", kwargs={"slug": club.slug})
        for name, setting in self.SOCIAL:
            field = self.fields[name]
            if club_sites.safe_link(getattr(club, setting)):
                continue
            field.disabled = True
            self.initial[name] = False
            # Club setup is for the club's own editors; a website-only editor gets the words without the link.
            field.help_text = (
                format_html('Not set yet: add it in <a href="{}">club setup</a>.', setup)
                if can_manage
                else "Not set yet: add it in club setup."
            )

    def save(self):
        site = self.site
        site.footer_text = self.cleaned_data["footer_text"].strip()
        for name in self.FIELDS[1:]:
            if not self.fields[name].disabled:
                setattr(site, name, self.cleaned_data[name])
        site.save(update_fields=list(self.FIELDS))


class SiteFormForm(_SiteItemForm):
    """A website form's settings. Event sign-up is a checkbox, not a kind to pick: its fields show only once it's ticked."""

    sign_up = forms.BooleanField(required=False, label="This form lets people sign up for an event")

    class Meta:
        model = SiteForm
        fields = ["title", "kind", "event", "price", "capacity", "intro", "thanks", "notify", "is_open"]
        labels = {
            "title": "Name",
            "kind": "What it does",
            "event": "Event",
            "intro": "Text above the questions",
            "thanks": "Message after sending",
            "notify": "Send each answer to",
            "price": "Price",
            "capacity": "Places",
            "is_open": "Taking answers",
        }
        widgets = {
            "title": forms.TextInput(attrs={"autocomplete": "off", "placeholder": "Contact us"}),
            "intro": forms.Textarea(attrs={"rows": 3, "placeholder": "Optional"}),
            "thanks": forms.TextInput(attrs={"placeholder": "Thanks, it's sent."}),
            "notify": forms.TextInput(attrs={"placeholder": "The club's contact address"}),
        }

    def __init__(self, *args, **kwargs):
        from crispy_forms.layout import Div
        from dal import autocomplete, forward

        super().__init__(*args, **kwargs)
        club = self.site.club if self.site else None
        events = ClubEvent.objects.filter(club=club, is_deleted=False) if club else ClubEvent.objects.none()
        if club and self.instance.event_id:
            from django.db.models import Q

            events = ClubEvent.objects.filter(Q(pk__in=events) | Q(pk=self.instance.event_id), club=club)
        self.fields["event"].queryset = events.order_by("-date_start")
        self.fields["event"].widget = autocomplete.ModelSelect2(
            url="club-event-autocomplete",
            forward=(forward.Const(club.slug if club else "", "club_slug"),),
            attrs={"data-placeholder": "Search the club's events", "style": "width: 100%"},
        )
        self.fields["event"].widget.choices = self.fields["event"].choices
        self.fields["kind"].choices = [choice for choice in SiteForm.KIND_CHOICES if choice[0] != SiteForm.KIND_EVENT]
        self.fields["kind"].required = False
        self.fields["kind"].help_text = (
            "Contact and Other email each answer and keep it under Answers. Join the club signs them up as a member. "
            "Mailing list asks them to confirm by email, then adds them to your Mailchimp or Brevo list."
        )
        self.fields["sign_up"].initial = self.instance.kind == SiteForm.KIND_EVENT
        self.fields[
            "sign_up"
        ].help_text = "Answers are kept under Answers and emailed, and it closes once the places are taken."
        self.fields["event"].help_text = "Shown with the form."
        self.fields["notify"].help_text = "Up to five addresses of the club or its members, separated by commas."
        self.fields["price"].help_text = "Per person, in whole dollars, paid by PayPal or Square. Blank for free."
        self.fields["capacity"].help_text = "Blank for no limit."
        self.fields["is_open"].help_text = "Off keeps the form on the page but stops new answers."
        self.helper.layout = Layout(
            "title",
            "sign_up",
            Div("event", "price", "capacity", css_id="sign-up-fields"),
            Div("kind", css_id="kind-field"),
            "intro",
            "thanks",
            "notify",
            "is_open",
        )

    def clean_notify(self):
        addresses, problem = site_forms.clean_notify(self.cleaned_data.get("notify"), self.site.club)
        if problem:
            raise forms.ValidationError(problem)
        return addresses

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("sign_up"):
            cleaned["kind"] = SiteForm.KIND_EVENT
        else:
            if not cleaned.get("kind") or cleaned.get("kind") == SiteForm.KIND_EVENT:
                cleaned["kind"] = SiteForm.KIND_CONTACT
            cleaned["price"] = None
            cleaned["capacity"] = None
            cleaned["event"] = None
        if cleaned["kind"] == SiteForm.KIND_EVENT and cleaned.get("price") and self.site:
            if not site_forms.takes_payment(self.site.club):
                self.add_error("price", "Connect PayPal or Square to take payments, or leave this blank.")
        return cleaned


class SiteFormFieldForm(forms.ModelForm):
    """One question. Its position comes from where it was dragged to (club_site_form_editor.js)."""

    class Meta:
        model = SiteFormField
        fields = ["label", "kind", "required", "choices", "help", "order"]
        labels = {"label": "Question", "kind": "Answer", "choices": "Options", "help": "Hint"}
        widgets = {
            "choices": forms.Textarea(attrs={"rows": 2, "placeholder": "One per line"}),
            "order": forms.HiddenInput(attrs={"data-question-order": "1"}),
        }

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("kind") in ("choice", "choices") and not cleaned.get("DELETE"):
            if not site_forms.choices_of(SiteFormField(choices=cleaned.get("choices") or "")):
                self.add_error("choices", "Add the options, one per line.")
        return cleaned


SiteFormFieldFormSet = forms.inlineformset_factory(
    SiteForm, SiteFormField, form=SiteFormFieldForm, extra=1, can_delete=True, max_num=50, validate_max=True
)
