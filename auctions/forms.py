"""Every form on the site.

* ``configure_species_field`` sets up every species picker: a self-opening picker on the lot form,
  none on quick-add pages (a single certain match in a hidden input), a dal picker in the admin lot
  editor.
* ``ChangeUserPreferencesForm`` and ``ChangeUserNotificationsForm`` partition ``UserData`` fields.
  Distances are stored in miles; the notifications form converts in ``__init__`` and ``clean()``.
  A field on neither form is unreachable by ``update_preferences``.
* A field removed from a model must come off every form in the same commit, or ``urls.py`` fails to
  import.
* ``clean_summernote`` and the image validators are the trust boundary for public input.
"""

import datetime
import json
import logging
import re
from decimal import ROUND_HALF_UP, Decimal
from io import BytesIO
from pathlib import Path
from urllib.parse import quote

# from django.core.exceptions import ValidationError
from allauth.account.forms import ResetPasswordForm, SignupForm

# from bootstrap_datepicker_plus import DateTimePickerInput
from bootstrap_datepicker_plus.widgets import (
    DateTimePickerInput,
)  # https://github.com/monim67/django-bootstrap-datepicker-plus/issues/66
from crispy_forms.bootstrap import Div, Field, PrependedAppendedText
from crispy_forms.helper import FormHelper
from crispy_forms.layout import HTML, Fieldset, Layout, Submit
from dal import autocomplete, forward
from django import forms
from django.conf import settings
from django.contrib.auth.models import User
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import UploadedFile
from django.core.validators import MaxValueValidator, MinValueValidator, URLValidator
from django.db.models import Q
from django.forms import (
    HiddenInput,
    modelform_factory,
)
from django.template.defaultfilters import pluralize
from django.urls import reverse
from django.utils import timezone
from django.utils.functional import cached_property
from django.utils.html import escape, format_html
from django.utils.safestring import mark_safe
from django_recaptcha.fields import ReCaptchaField
from django_recaptcha.widgets import ReCaptchaV2Invisible
from django_summernote.widgets import SummernoteWidget
from easy_thumbnails.exceptions import EasyThumbnailsError
from PIL import Image, ImageFile, ImageOps, UnidentifiedImageError

from . import auction_form_layout
from .helper_functions import get_currency_symbol
from .html_sanitize import sanitize_summernote_html
from .models import (
    Auction,
    AuctionDropdown,
    AuctionRandomOption,
    AuctionTOS,
    BapAward,
    Category,
    ChatSubscription,
    Club,
    ClubAnnouncement,
    ClubBapCategoryOverride,
    ClubBapGenusOverride,
    ClubEvent,
    ClubMember,
    ClubMoney,
    DonationVendor,
    Invoice,
    InvoiceAdjustment,
    Lot,
    LotImage,
    MobileDevice,
    PayPalSeller,
    PickupLocation,
    Speaker,
    SpeakerComment,
    SpeakerTopic,
    Species,
    SpeciesCommonName,
    SquareSeller,
    UserData,
    UserLabelPrefs,
    VolunteerJob,
    clean_email_address,
    normalize_species_name,
)
from .services import (
    auction_to_copy,
    bidder_number_conflict,
    bidder_number_taken_message,
    clone_lot_hints,
    clone_lot_values,
    member_holding_bidder_number,
    promotion_problem,
    user_can_clone_lot,
)
from .site_setup import SINGLE_CLUB_DEFAULT_MANAGE_MODE, get_single_club
from .species_matching import (
    species_already_named,
    species_carrying_common_name,
    split_scientific_name,
    visible_species,
)
from .validators import validate_username_no_at_symbol

# Distance conversion constant
MILES_TO_KM = 1.60934


logger = logging.getLogger(__name__)


class LiteralHTML(HTML):
    """Crispy's ``HTML`` without the template engine: the markup goes onto the page exactly as given.

    ``HTML(s)`` renders ``s`` as a Django template, so a lot name reading ``{% debug %}`` or
    ``{{ csrf_token }}`` interpolated into it would run. Anything carrying text a person typed is
    built with ``format_html`` and wrapped in this instead.
    """

    def render(self, form, context, template_pack=None, **kwargs):
        return mark_safe(str(self.html))  # noqa: S308 - callers build it with format_html/escape


def recaptcha_is_configured():
    return bool(getattr(settings, "RECAPTCHA_ENABLED", False))


def round_to_whole_dollar(value):
    """Round a Decimal currency amount to the nearest whole dollar."""
    return value.quantize(Decimal(1), rounding=ROUND_HALF_UP)


def apply_price_input_constraints(fields, field_names, only_whole_dollar_bids):
    """Set min/step attributes for price fields based on whole-dollar setting."""
    min_value, step = ("1", "1") if only_whole_dollar_bids else ("0.01", "0.01")
    for field_name in field_names:
        fields[field_name].widget.attrs["min"] = min_value
        fields[field_name].widget.attrs["step"] = step


def limit_number_field(field, min_value=None, max_value=None):
    """``min_value``/``max_value`` for a model form's field after construction, where setting the
    attributes alone validates nothing: adds the validators and the browser's own min/max.
    """
    if min_value is not None:
        field.min_value = min_value
        field.validators.append(MinValueValidator(min_value))
        field.widget.attrs.setdefault("min", min_value)
    if max_value is not None:
        field.max_value = max_value
        field.validators.append(MaxValueValidator(max_value))
        field.widget.attrs.setdefault("max", max_value)


#: The empty species option. "No species" is a legitimate answer, not an omission.
NO_SPECIES_LABEL = "No species"


#: The manual species search under the picker: one delegated script per page, querying ``species-
#: autocomplete?varieties=1``. A pick adds and selects the option, so the posted value is still a
#: Species pk.
SPECIES_SEARCH_SCRIPT = """
<script>
if (!window.speciesSearchWired) {
  window.speciesSearchWired = true;
  (function () {
    var timer = null;
    function results(box) { return box.querySelector('[data-species-search-results]'); }
    function choose(box, id, text) {
      var select = document.getElementById(box.dataset.speciesSearch);
      if (!select) { return; }
      if (!select.querySelector('option[value="' + id + '"]')) {
        var option = document.createElement('option');
        option.value = id;
        option.textContent = text;
        select.appendChild(option);
      }
      select.value = id;
      // Marks it as a person's choice, so a later lot-name edit can't quietly replace it.
      select.dataset.userChosen = '1';
      $(select).trigger('change');
      results(box).innerHTML = '';
      box.querySelector('input').value = '';
    }
    function run(box) {
      var query = box.querySelector('input').value.trim();
      var list = results(box);
      if (query.length < 3) { list.innerHTML = ''; return; }
      $.getJSON('/api/species-autocomplete/', {q: query, varieties: '1'}, function (data) {
        var rows = (data && data.results) || [];
        list.innerHTML = '';
        if (!rows.length) {
          // The end of the road, so offer the way off it where there is one.  Without this an
          // auction admin looking at a fish the list has never heard of has nothing to click:
          // the gaps page is superusers only, so /species/new/ is unreachable from here.
          var empty = document.createElement('div');
          empty.className = 'list-group-item text-muted small';
          empty.textContent = 'No species found. ';
          var words = query.split(/\\s+/).length;
          if (box.dataset.speciesCreate && words >= 2 && words <= 3) {
            // A scientific name the list lacks: one click adds it, for this seller only until reviewed.
            var create = document.createElement('button');
            create.type = 'button';
            create.className = 'btn btn-link btn-sm p-0 align-baseline';
            create.dataset.speciesCreate = query;
            create.textContent = 'Add ' + query;
            empty.appendChild(create);
          } else if (box.dataset.speciesAdd) {
            var add = document.createElement('a');
            add.href = '/species/new/?lot_name=' + encodeURIComponent(query)
                     + '&next=' + encodeURIComponent(window.location.pathname);
            add.target = '_blank';
            add.rel = 'noopener';
            add.textContent = 'Add it to the list';
            empty.appendChild(add);
          }
          list.appendChild(empty);
          return;
        }
        rows.slice(0, 20).forEach(function (row) {
          var item = document.createElement('button');
          item.type = 'button';
          item.className = 'list-group-item list-group-item-action py-1 small';
          item.textContent = row.text;
          item.dataset.speciesId = row.id;
          list.appendChild(item);
        });
      });
    }
    $(document).on('input', '[data-species-search] input', function () {
      var box = this.closest('[data-species-search]');
      clearTimeout(timer);
      timer = setTimeout(function () { run(box); }, 250);
    });
    $(document).on('click', '[data-species-search-results] button[data-species-id]', function () {
      choose(this.closest('[data-species-search]'), this.dataset.speciesId, this.textContent);
    });
    $(document).on('click', '[data-species-search-results] button[data-species-create]', function () {
      var button = this;
      var box = button.closest('[data-species-search]');
      var form = box.closest('form');
      var token = form && form.querySelector('[name=csrfmiddlewaretoken]');
      button.disabled = true;
      function refused(message) { button.replaceWith(document.createTextNode(message || 'Could not add it.')); }
      $.post(box.dataset.speciesCreate, {
        scientific_name: button.dataset.speciesCreate,
        csrfmiddlewaretoken: token ? token.value : ''
      }).done(function (data) {
        // A signed-out session answers with the login page, not JSON.
        if (data && data.id) { choose(box, data.id, data.text); } else { refused(); }
      }).fail(function (xhr) {
        refused(xhr.responseJSON && xhr.responseJSON.error);
      });
    });
  })();
}
</script>
"""


class SpeciesSelect(forms.Select):
    """A ``<select>`` rendering only the chosen option plus "No species"; suggestions fill in as the lot
    name is typed. Validation is still a ``ModelChoiceField`` over the whole table.

    ``searchable`` adds a search box for species the matcher can't reach from the name. Off by default.
    """

    def __init__(self, attrs=None, choices=(), *, searchable=False, can_add=False, can_create=False):
        super().__init__(attrs, choices)
        self.searchable = searchable
        self.can_add = can_add
        self.can_create = can_create

    def optgroups(self, name, value, attrs=None):
        chosen = [str(item) for item in value if item not in ("", None)]
        choices = [("", NO_SPECIES_LABEL)]
        if chosen:
            species = Species.objects.filter(pk__in=[pk for pk in chosen if pk.isdigit()]).first()
            if species:
                choices.append((str(species.pk), species.label))
        self.choices = choices
        return super().optgroups(name, value, attrs)

    def render(self, name, value, attrs=None, renderer=None):
        html = super().render(name, value, attrs, renderer)
        if not self.searchable:
            return html
        select_id = (attrs or {}).get("id") or f"id_{name}"
        add = ' data-species-add="1"' if self.can_add else ""
        if self.can_create:
            add += f' data-species-create="{escape(reverse("species_quick_create"))}"'
        return mark_safe(  # noqa: S308 - the only interpolation is an id Django built
            html
            + f'<div class="species-search mt-1" data-species-search="{escape(select_id)}"{add}>'
            + '<input type="search" class="form-control form-control-sm"'
            + ' placeholder="Not in the list?  Search every species…" autocomplete="off">'
            + '<div class="list-group mt-1" data-species-search-results></div>'
            + "</div>"
            + SPECIES_SEARCH_SCRIPT
        )


def narrow_categories(field, auction, keep=None):
    """Offer only ``auction``'s categories (:meth:`Auction.lot_categories`) in a category picker.

    ``keep`` is the category a lot already has, so editing a lot filed before its club narrowed its
    list doesn't make it pick a new one.
    """
    allowed = auction.lot_categories() if auction else None
    if allowed is None:
        return
    if keep is not None:
        allowed = Category.objects.filter(Q(pk__in=allowed.values("pk")) | Q(pk=keep.pk)).order_by("name")
    field.queryset = allowed


def configure_species_field(
    fields,
    auction,
    field_name="species",
    *,
    always_render=False,
    searchable=False,
    can_add=False,
    can_create=False,
    picker=True,
    dal_for=None,
):
    """Set up the scientific-name picker on a lot form, or hide it.

    Hidden (not removed) when the auction has the field off; ``clean_species_for_auction`` ignores
    posted values. ``always_render`` is for the form where the auction is chosen in the form.
    ``can_add`` offers "add to the list" and assumes an auction-admin audience. ``can_create`` offers a
    one-click add of a typed scientific name the search can't find (``SpeciesQuickCreate``). ``picker=False`` is the
    quick-add pages: a hidden input filled from one certain match, still validated.
    """
    field = fields.get(field_name)
    if field is None:
        return
    field.required = False
    field.label = "Scientific name"
    field.empty_label = NO_SPECIES_LABEL
    if not always_render and (not auction or not auction.use_scientific_name):
        field.widget = HiddenInput()
        field.help_text = ""
        return
    if not picker:
        field.widget = HiddenInput(attrs={"data-species-input": "1"})
        field.help_text = ""
        return
    if dal_for is not None:
        # The admin editor: one search box over all species, strains included, and no guessing.
        # Reversed URL because it carries a query string.
        field.widget = autocomplete.ModelSelect2(
            url=f"{reverse('species-autocomplete')}?varieties=1",
            attrs={
                "data-placeholder": "Search every species…",
                "style": "width: 100%",
                "data-species-select": "1",
            },
        )
        # Re-assigning the queryset rebinds widget.choices (see SpeciesAdminForm). The auction's club
        # makes that club's unapproved species pickable.
        field.queryset = visible_species(dal_for, getattr(auction, "club", None))
        field.help_text = "Search by scientific name, common name or strain.  Leave blank for equipment and mixed lots."
        return
    field.widget = SpeciesSelect(
        attrs={"class": "form-select species-select", "data-species-select": "1"},
        searchable=searchable,
        can_add=can_add,
        can_create=can_create,
    )
    field.help_text = "Suggested from the lot name.  Pick No species for equipment and mixed lots."
    if searchable:
        field.help_text += "  Search below if what you're selling isn't offered."


def note_category_chosen_by_person(instance, cleaned_data, field_name="species_category"):
    """Clear ``category_automatically_added`` when the submitted category differs from the stored one, so
    ``Lot._do_save`` doesn't revert a person's choice. Only a change counts.
    """
    if instance is None or field_name not in cleaned_data:
        return
    chosen = cleaned_data.get(field_name)
    if getattr(chosen, "pk", None) != getattr(instance, f"{field_name}_id", None):
        instance.category_automatically_added = False


def clean_species_for_auction(cleaned_data, auction, field_name="species", *, derive_category=False, instance=None):
    """Ignore a posted species when the auction doesn't use scientific names, keeping the stored value.

    ``derive_category``: the form hides its category once a species is picked, so the posted category is
    a leftover and the species' category replaces it. ``instance`` supplies the stored species and the
    lot to record a human category choice on.
    """
    if not auction or not auction.use_scientific_name:
        cleaned_data[field_name] = getattr(instance, field_name, None)
        note_category_chosen_by_person(instance, cleaned_data)
        return cleaned_data
    species = cleaned_data.get(field_name)
    # The hidden category isn't a person's answer.
    if derive_category and species and "species_category" in cleaned_data:
        # A cultivar inherits its parent's category.
        category = species.category or (species.parent.category if species.parent_id else None)
        if category and category.name != "Uncategorized":
            cleaned_data["species_category"] = category
            if instance is not None:
                instance.category_automatically_added = True
        return cleaned_data
    note_category_chosen_by_person(instance, cleaned_data)
    return cleaned_data


def add_bootstrap_classes(form):
    """Apply Bootstrap-friendly classes to visible form widgets."""
    for field in form.fields.values():
        if isinstance(field.widget, (forms.CheckboxInput, forms.CheckboxSelectMultiple, forms.RadioSelect)):
            css_class = "form-check-input"
        elif isinstance(field.widget, (forms.Select, forms.SelectMultiple)):
            css_class = "form-select"
        else:
            css_class = "form-control"
        existing_class = field.widget.attrs.get("class", "")
        field.widget.attrs["class"] = f"{existing_class} {css_class}".strip()


def validate_image_url(url, fetch=True):
    """Validate that `url` is http(s) with an image extension, and that it comes back as a picture.

    The fetch is :func:`auctions.image_links.problem` (public addresses only), off with
    ``CHECK_IMAGE_LINKS``, as the test suite runs, and skipped with ``fetch=False`` when an edit
    form posts back the link it already had.
    """
    from urllib.parse import urlparse

    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        msg = "Image URL must use http or https."
        raise forms.ValidationError(msg)
    image_extensions = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".svg")
    if not any(parsed.path.lower().endswith(ext) for ext in image_extensions):
        msg = (
            "URL does not appear to point to an image. Please use a URL ending in .jpg, .jpeg, .png, .gif, .webp, etc."
        )
        raise forms.ValidationError(msg)
    if fetch and getattr(settings, "CHECK_IMAGE_LINKS", True):
        from auctions import image_links

        problem = image_links.problem(url)
        if problem:
            raise forms.ValidationError(problem, code="image_link")
    return url


# The uploader's problem: bad format, corrupt data, decompression bomb. Bare OSError is deliberately
# excluded: writing the resized file can raise it for server problems, which must 500.
IMAGE_PROCESSING_EXCEPTIONS = (
    UnidentifiedImageError,
    Image.DecompressionBombError,
    EasyThumbnailsError,  # includes InvalidImageFormatError
    SyntaxError,
    EOFError,
)


def validate_uploaded_image(uploaded_image):
    """Confirm `uploaded_image` fully decodes, as easy_thumbnails will on save, so a bad file is a field
    error instead of a 500. Resets the read position.
    """
    try:
        uploaded_image.seek(0)
    except (AttributeError, OSError):
        pass
    previous_truncated_setting = ImageFile.LOAD_TRUNCATED_IMAGES
    try:
        # Match easy_thumbnails' tolerance.
        ImageFile.LOAD_TRUNCATED_IMAGES = True
        with Image.open(uploaded_image) as img:
            img.load()
    except (*IMAGE_PROCESSING_EXCEPTIONS, ValueError, OSError) as e:
        # Reading only: an OSError means bad image data.
        logger.info("Rejected uploaded image: %s", e)
        msg = (
            "We couldn't read that image -- it may be corrupt or in a format we don't support. "
            "Please try a different photo (JPEG, PNG, GIF, or WEBP)."
        )
        raise forms.ValidationError(msg) from e
    finally:
        ImageFile.LOAD_TRUNCATED_IMAGES = previous_truncated_setting
        try:
            uploaded_image.seek(0)
        except (AttributeError, OSError):
            pass
    return uploaded_image


def jpeg_safe_upload(uploaded_image):
    """`uploaded_image` re-encoded as JPEG when Pillow couldn't write it as one (animated GIF, MPO).

    easy_thumbnails resizes to JPEG on every save, and a palette image raises ``cannot write mode P as
    JPEG``. Converted once on the way in: the first frame, transparency flattened onto white. Returns a
    `ContentFile` when converted, otherwise the file unchanged.
    """
    if not isinstance(uploaded_image, UploadedFile):
        return uploaded_image
    previous_truncated_setting = ImageFile.LOAD_TRUNCATED_IMAGES
    try:
        # easy_thumbnails' tolerance.
        ImageFile.LOAD_TRUNCATED_IMAGES = True
        uploaded_image.seek(0)
        with Image.open(uploaded_image) as img:
            if img.format == "JPEG" and img.mode in ("RGB", "L", "CMYK") and getattr(img, "n_frames", 1) == 1:
                return uploaded_image
            # Re-encoding drops EXIF, so apply its rotation.
            img = ImageOps.exif_transpose(img)
            if img.mode in ("P", "PA", "RGBA", "LA"):
                img = img.convert("RGBA")
                img = Image.alpha_composite(Image.new("RGBA", img.size, (255, 255, 255, 255)), img)
            converted = BytesIO()
            img.convert("RGB").save(converted, format="JPEG", quality=95)
    except (*IMAGE_PROCESSING_EXCEPTIONS, ValueError, OSError) as e:
        # Reading only: the file is unusable.
        logger.info("Could not convert uploaded image to JPEG: %s", e)
        return uploaded_image
    finally:
        ImageFile.LOAD_TRUNCATED_IMAGES = previous_truncated_setting
        try:
            uploaded_image.seek(0)
        except (AttributeError, OSError):
            pass
    name = f"{Path(uploaded_image.name or 'image').stem}.jpg"
    return ContentFile(converted.getvalue(), name=name)


def clean_new_image_upload(image):
    """A form's ``clean_<image field>``: a fresh upload fully decoded, so a broken file is a field error
    rather than a 500 (ImageField only checks headers), and made JPEG-safe. Anything else as it was.
    """
    if isinstance(image, UploadedFile):
        validate_uploaded_image(image)
        image = jpeg_safe_upload(image)
    return image


def clean_summernote(html, max_length=16383):
    """Sanitize and shorten a summernote field."""
    html = sanitize_summernote_html(html)
    if html is None:
        return ""
    if len(html) > max_length:
        html = _truncate_html(html, max_length)
    return html


def _truncate_html(html, max_length):
    """Cut sanitised HTML to max_length, keeping its formatting: never inside a tag or an entity, and
    re-sanitised so open tags are closed. Shrinks by the closing tags' length until it fits; if that
    fails, the old fallback strips every tag but ``<br>``.
    """
    cut = max_length
    for _ in range(5):
        piece = html[:cut]
        if piece.rfind("<") > piece.rfind(">"):
            piece = piece[: piece.rfind("<")]
        if piece.rfind("&") > piece.rfind(";"):
            piece = piece[: piece.rfind("&")]
        result = sanitize_summernote_html(piece) or ""
        if len(result) <= max_length:
            return result
        cut = len(piece) - (len(result) - max_length)
        if cut <= 0:
            break
    return re.sub(r"(?!<br\s*/?>)<.*?>", "", html)[:max_length]


# The AuctionTOS fields quick-add edits; QuickAddTOS configures is_club_member, so it needs exactly
# these. Shared with the palette's add_person.
QUICK_ADD_TOS_FIELDS = (
    "bidder_number",
    "name",
    "email",
    "phone_number",
    "address",
    "pickup_location",
    "is_club_member",
)


class QuickAddTOS(forms.ModelForm):
    """Add a new user to an auction by filling out only the most important fields"""

    class Meta:
        model = AuctionTOS
        # The constant, not a copy of it: __init__ configures is_club_member, so leaving it out
        # made the class raise KeyError on its own. Nothing noticed because the only caller is a
        # modelformset_factory that passes QUICK_ADD_TOS_FIELDS as ``fields`` and overrides this.
        fields = list(QUICK_ADD_TOS_FIELDS)
        widgets = {
            "address": forms.Textarea(attrs={"rows": 2}),
        }

    def __init__(self, *args, **kwargs):
        self.auction = kwargs.pop("auction")
        self.bidder_numbers_on_this_form = kwargs.pop("bidder_numbers_on_this_form")
        super().__init__(*args, **kwargs)
        self.fields["bidder_number"].help_text = ""
        self.fields["name"].help_text = ""
        self.fields["email"].help_text = ""
        self.fields["phone_number"].help_text = ""
        self.fields["address"].help_text = ""
        self.fields["pickup_location"].queryset = self.auction.location_qs
        if not self.auction.multi_location:
            self.fields["pickup_location"].initial = self.auction.location_qs.first()
            self.fields["pickup_location"].widget = HiddenInput()
        self.fields["is_club_member"].label = self.auction.alternative_split_label
        if self.auction.alternate_split_mode != "custom":
            # Off: no alternate split. Club member discount: managed automatically.
            self.fields["is_club_member"].disabled = True
            self.fields["is_club_member"].widget = HiddenInput()

    def clean(self):
        cleaned_data = super().clean()
        bidder_number = cleaned_data.get("bidder_number")
        if bidder_number:
            pk = cleaned_data.get("pk")
            existing_tos = AuctionTOS.objects.filter(pk=pk).first() if pk else None
            if not pk:
                self.bidder_numbers_on_this_form.append(bidder_number)
            # services.bidder_number_conflict covers the club scope too, which matters here: in a
            # club-managed auction the number belongs to the ClubMember and is copied to every
            # auction, so one free in this auction alone would displace somebody on the next sync.
            holder = bidder_number_conflict(bidder_number, auction=self.auction, exclude_tos=existing_tos)
            if holder:
                self.add_error("bidder_number", bidder_number_taken_message(holder))
            elif self.bidder_numbers_on_this_form.count(bidder_number) > 1:
                self.add_error("bidder_number", "This bidder number is used twice on this form")
        if cleaned_data.get("email") and not cleaned_data.get("pk"):
            # duplicate email check for new users only
            existing_tos = (
                AuctionTOS.objects.filter(email=cleaned_data.get("email"), auction=self.auction)
                .order_by("-createdon")
                .first()
            )
            if existing_tos:
                self.add_error("email", "This email address is already in use")
        name = cleaned_data.get("name")
        if not name:
            self.add_error("name", "Name is required")
        return cleaned_data


# The Lot fields quick-add edits (QuickAddLot needs exactly these). Shared with the palette's add_lot.
QUICK_ADD_LOT_FIELDS = (
    "lot_name",
    "summernote_description",
    "species",
    "species_category",
    "i_bred_this_fish",
    "quantity",
    "donation",
    "reserve_price",
    "buy_now_price",
    "custom_checkbox",
    "custom_field_1",
    "custom_dropdown",
)


class QuickAddLot(forms.ModelForm):
    """Add a new lot by filling out only the most important fields"""

    #: The species the page filled in for this row's name, so the seller clearing it counts
    #: (species_matching.record_choice).
    species_offered = forms.IntegerField(required=False, widget=HiddenInput())

    class Meta:
        model = Lot
        fields = [
            # "custom_lot_number",
            "lot_name",
            # "summernote_description",
            "species",
            "species_category",
            "i_bred_this_fish",
            "quantity",
            "donation",
            "reserve_price",
            "buy_now_price",
            "custom_checkbox",
            "custom_field_1",
            "custom_dropdown",
        ]
        widgets = {}

    def __init__(self, *args, **kwargs):
        self.auction = kwargs.pop("auction")
        self.is_admin = kwargs.pop("is_admin")
        self.tos = kwargs.pop("tos")
        self.new_lot_count = 0
        super().__init__(*args, **kwargs)
        # self.fields["custom_lot_number"].help_text = ""
        self.fields["lot_name"].label = "Lot name"
        self.fields["lot_name"].widget.attrs.update({"class": "auto-image-check"})
        self.fields["lot_name"].help_text = ""
        if True:  # hide category field, it's automatically set now
            self.fields["species_category"].widget = HiddenInput()
        self.fields["species_category"].label = "Category"
        self.fields["species_category"].help_text = ""
        # No picker; see configure_species_field.
        configure_species_field(self.fields, self.auction, picker=False)
        if self.instance.pk and "species" in self.fields:
            # The name its species was worked out from: tabbing through the box mustn't redo it.
            self.fields["species"].widget.attrs["data-last-query"] = self.instance.lot_name
        if self.auction.use_custom_checkbox_field and self.auction.custom_checkbox_name:
            self.fields["custom_checkbox"].label = self.auction.custom_checkbox_name
        else:
            self.fields["custom_checkbox"].widget = HiddenInput()
        if self.auction.custom_field_1 != "disable" and self.auction.custom_field_1_name:
            self.fields["custom_field_1"].label = self.auction.custom_field_1_name
            if self.auction.custom_field_1 == "required":
                self.fields["custom_field_1"].required = True
        else:
            self.fields["custom_field_1"].widget = HiddenInput()
        self.fields["i_bred_this_fish"].label = "Breeder points"
        self.fields["i_bred_this_fish"].help_text = ""
        self.fields["quantity"].help_text = ""
        self.fields["donation"].help_text = ""
        self.fields["reserve_price"].help_text = ""
        self.fields["buy_now_price"].help_text = ""
        self.fields["species_category"].initial = Category.objects.filter(name="Uncategorized").first()
        apply_price_input_constraints(
            self.fields, ("reserve_price", "buy_now_price"), self.auction.only_whole_dollar_bids
        )
        if not self.auction.use_quantity_field:
            self.fields["quantity"].initial = 1
            self.fields["quantity"].widget = HiddenInput()
            # self.fields["description"].widget = HiddenInput()
            self.fields["summernote_description"].widget = HiddenInput()
            # self.fields["custom_lot_number"].widget = HiddenInput()
        # self.fields["description"].help_text = ""
        self.fields["summernote_description"].help_text = ""
        if self.auction.reserve_price == "disable":
            self.fields["reserve_price"].widget = HiddenInput()
            self.fields["reserve_price"].initial = self.auction.minimum_bid
        if self.auction.reserve_price == "required":
            self.fields["reserve_price"].required = True
        if self.auction.buy_now == "disable":
            self.fields["buy_now_price"].widget = HiddenInput()
        if self.auction.buy_now == "required":
            self.fields["buy_now_price"].required = True
        if not self.auction.use_custom_checkbox_field or not self.auction.custom_checkbox_name:
            self.fields["custom_checkbox"].widget = HiddenInput()
        if self.auction.custom_field_1 == "disable" or not self.auction.custom_field_1_name:
            self.fields["custom_field_1"].widget = HiddenInput()
        else:
            if self.auction.custom_field_1 == "required":
                self.fields["custom_field_1"].required = True
        custom_dropdown_options = list(
            AuctionDropdown.objects.filter(auction=self.auction).order_by("createdon").values_list("value", flat=True)
        )
        if (
            self.auction.use_custom_dropdown_field != "disable"
            and self.auction.custom_dropdown_name
            and len(custom_dropdown_options) >= 2
        ):
            self.fields["custom_dropdown"].widget = forms.Select(
                choices=[("", "---------")] + [(value, value) for value in custom_dropdown_options]
            )
            self.fields["custom_dropdown"].label = self.auction.custom_dropdown_name
            self.fields["custom_dropdown"].required = self.auction.use_custom_dropdown_field == "required"
        else:
            self.fields["custom_dropdown"].widget = HiddenInput()
        if not self.auction.use_quantity_field:
            self.fields["quantity"].widget = HiddenInput()
        if not self.auction.use_donation_field:
            self.fields["donation"].widget = HiddenInput()
        if not self.auction.use_i_bred_this_fish_field:
            self.fields["i_bred_this_fish"].widget = HiddenInput()

    def clean(self):
        cleaned_data = super().clean()
        clean_species_for_auction(cleaned_data, self.auction, derive_category=True, instance=self.instance)
        if not self.is_admin:
            # The bulk formset posts every existing row, so only a row the seller actually changed is
            # refused; otherwise one sold lot would block adding new ones.
            if self.instance.pk and self.has_changed() and self.instance.cannot_be_edited_reason:
                self.add_error(None, f"{self.instance.lot_name}: {self.instance.cannot_be_edited_reason}")
            if self.auction.reserve_price == "disable":
                cleaned_data["reserve_price"] = self.auction.minimum_bid
            if self.auction.buy_now == "disable" and cleaned_data.get("buy_now_price"):
                cleaned_data["buy_now_price"] = None
            # The stored choice is "required"; comparing with "require" never matched.
            if (self.auction.buy_now == "required") and not cleaned_data.get("buy_now_price"):
                self.add_error("buy_now_price", "Buy Now price is required in this auction")
            if (
                self.auction.custom_field_1 == "required" and self.auction.custom_field_1_name
            ) and not cleaned_data.get("custom_field_1"):
                self.add_error("custom_field_1", "Required in this auction")
        if self.auction.only_whole_dollar_bids:
            reserve_price = cleaned_data.get("reserve_price")
            if reserve_price is not None and reserve_price != reserve_price.to_integral_value():
                self.add_error("reserve_price", "This auction only allows whole dollar amounts.")
            buy_now_price = cleaned_data.get("buy_now_price")
            if buy_now_price is not None and buy_now_price != buy_now_price.to_integral_value():
                self.add_error("buy_now_price", "This auction only allows whole dollar amounts.")
        if self.auction.use_custom_dropdown_field != "disable" and self.auction.custom_dropdown_name:
            custom_dropdown_options = list(
                AuctionDropdown.objects.filter(auction=self.auction).values_list("value", flat=True)
            )
            selected_dropdown = cleaned_data.get("custom_dropdown", "")
            if len(custom_dropdown_options) >= 2:
                if self.auction.use_custom_dropdown_field == "required" and not selected_dropdown:
                    self.add_error(
                        "custom_dropdown", f"{self.auction.custom_dropdown_name} is required in this auction"
                    )
                if selected_dropdown and selected_dropdown not in custom_dropdown_options:
                    self.add_error("custom_dropdown", "Select a valid option")
            else:
                cleaned_data["custom_dropdown"] = ""
        else:
            cleaned_data["custom_dropdown"] = ""
        # we need to make sure users can't add extra lots
        if not self.is_admin and self.auction.max_lots_per_user:
            existing_lots = self.tos.unbanned_lot_qs
            if self.auction.allow_additional_lots_as_donation:
                existing_lots = existing_lots.exclude(donation=True)
            # The formset posts the pk as lot_number; the palette edits through the instance alone, and
            # counting that edit as a new lot refused every change to a seller already at the limit.
            existing_lot = cleaned_data.get("lot_number") or (self.instance if self.instance.pk else None)
            if not existing_lot:
                # new lots only. ``>=``, not ``>``: the lot being validated isn't in either count yet,
                # so ``>`` let every seller add exactly one over the limit. ``CreateLotForm`` has
                # always counted it this way; this form is the palette's and /mcp/'s, and an auction's
                # own rule has to mean the same number whichever door a lot comes through.
                total_lots = existing_lots.count() + self.new_lot_count
                if total_lots >= self.auction.max_lots_per_user:
                    if self.auction.allow_additional_lots_as_donation:
                        if not cleaned_data.get("donation"):
                            self.add_error("donation", "Any additional lots need to be a donation")
                    else:
                        self.add_error("lot_name", "You can't add more lots to this auction")
                # increment counter of unsaved lots
                if self.auction.allow_additional_lots_as_donation:
                    if not cleaned_data.get("donation"):
                        self.new_lot_count += 1
                else:
                    self.new_lot_count += 1
            else:
                is_saved = Lot.objects.filter(pk=existing_lot.pk, donation=True).first()
                if is_saved and self.auction.allow_additional_lots_as_donation and not cleaned_data.get("donation"):
                    lot_count = (
                        Lot.objects.exclude(is_deleted=True)
                        .filter(
                            auctiontos_seller=self.tos,
                            donation=False,
                            banned=False,
                        )  # .exclude(pk=cleaned_data.get("lot_number").pk)
                        .count()
                    )
                    if lot_count >= self.auction.max_lots_per_user:
                        self.add_error(
                            "donation",
                            "This needs to be a donation due to the max lots per user allowed in this auction",
                        )
        return cleaned_data


def quick_add_lot_form_class():
    """The concrete quick-add lot form. Instantiating QuickAddLot directly raises KeyError."""
    return modelform_factory(Lot, form=QuickAddLot, fields=QUICK_ADD_LOT_FIELDS)


def quick_add_tos_form_class():
    """The concrete quick-add participant form. Instantiating QuickAddTOS directly raises KeyError."""
    return modelform_factory(AuctionTOS, form=QuickAddTOS, fields=QUICK_ADD_TOS_FIELDS)


class TOSFormSetHelper(FormHelper):
    def __init__(self, *args, **kwargs):
        # self.auction = kwargs['auction']
        super().__init__(*args, **kwargs)
        self.form_method = "post"

        self.template = "auctions/bulk_add_users_row.html"


class LotFormSetHelper(FormHelper):
    def __init__(self, *args, **kwargs):
        # self.auction = kwargs['auction']
        super().__init__(*args, **kwargs)
        self.form_method = "post"

        self.template = "auctions/bulk_add_lots_row.html"


class InvoiceAdjustmentForm(forms.ModelForm):
    class Meta:
        model = InvoiceAdjustment
        fields = ["adjustment_type", "amount", "notes"]

    def __init__(self, *args, **kwargs):
        self.invoice = kwargs.pop("invoice")
        result = super().__init__(*args, **kwargs)
        if not self.is_bound and not self.instance.pk:
            self.initial["amount"] = ""
        self.fields["notes"].widget.attrs = {"placeholder": "ex: membership fee"}
        # Spell out the direction in the choice itself: "Discount" alone was read as either sign.
        self.fields["adjustment_type"].choices = [
            ("ADD", "Charge extra (+, they owe more)"),
            ("DISCOUNT", "Discount (-, they owe less)"),
        ]
        self.fields["adjustment_type"].help_text = ""
        self.fields["amount"].help_text = "Whole dollars only"
        # Invoice.calculated_total is max_digits=10: past it every recalculate() raised DataError.
        limit_number_field(self.fields["amount"], max_value=99999)

        return result

    def clean(self):
        cleaned_data = super().clean()
        # something = cleaned_data.get("something")
        return cleaned_data


class WinnerLot(forms.Form):
    """Quickly set lot winners. Not a ModelForm."""

    # CharFields: ChoiceFields fail validation on submit.

    lot = forms.CharField(
        widget=autocomplete.Select2(
            url="lot-autocomplete",
            forward=["auction"],
            attrs={
                "data-html": True,
                "data-container-css-class": "",
            },
        )
    )
    winner = forms.CharField(
        widget=autocomplete.Select2(
            url="auctiontos-autocomplete",
            forward=["auction", "invoice"],
            attrs={
                "data-html": True,
                "data-container-css-class": "",
            },
        )
    )
    winning_price = forms.DecimalField(label="Sell price", min_value=0, required=False, decimal_places=2, max_digits=10)
    invoice = forms.CharField(label="Invoice", max_length=100)
    auction = forms.CharField(label="Auction", max_length=100)

    def __init__(self, auction, *args, **kwargs):
        self.auction_pk = auction.pk
        self.only_whole_dollar_bids = getattr(auction, "only_whole_dollar_bids", True)
        super().__init__(*args, **kwargs)
        # Get currency symbol from auction creator
        currency_symbol = auction.currency_symbol if auction else "$"
        # Show ".00" suffix only for whole-dollar auctions
        price_suffix = ".00" if self.only_whole_dollar_bids else ""
        if self.only_whole_dollar_bids:
            self.fields["winning_price"].widget.attrs["step"] = "1"
        else:
            self.fields["winning_price"].widget.attrs["step"] = "0.01"
        self.helper = FormHelper()
        self.helper.form_method = "post"
        self.helper.form_class = "form"
        self.helper.form_id = "lot-form"
        self.helper.form_tag = True
        self.helper.layout = Layout(
            "invoice",
            "auction",
            "lot",
            "winner",
            PrependedAppendedText("winning_price", currency_symbol, price_suffix),
            Div(
                HTML('<button type="submit" class="btn btn-success text-dark ms-2">Save</button>'),
                css_class="row",
            ),
        )
        self.fields["auction"].initial = self.auction_pk
        self.fields["auction"].widget = HiddenInput()
        self.fields["invoice"].widget = HiddenInput()
        self.fields["invoice"].initial = "True"
        self.fields["lot"].widget.attrs["autocomplete"] = "off"
        self.fields["winning_price"].widget.attrs["autocomplete"] = "off"
        self.fields["winner"].widget.attrs["autocomplete"] = "off"

    def clean_winning_price(self):
        winning_price = self.cleaned_data.get("winning_price")
        if winning_price is not None and self.only_whole_dollar_bids:
            if winning_price != winning_price.to_integral_value():
                msg = "This auction only allows whole dollar amounts."
                raise forms.ValidationError(msg)
        return winning_price

    class Meta:
        fields = [
            "auction",
            "lot",
            "winner",
            "winning_price",
        ]


class WinnerLotSimple(WinnerLot):
    """Simplified form using char fields instead of autocomplete fields"""

    lot = forms.CharField(max_length=20, required=False)
    winner = forms.CharField(max_length=20, required=False)


class WinnerLotSimpleImages(WinnerLotSimple):
    """Horizontal layout"""

    def __init__(self, auction, *args, **kwargs):
        super().__init__(auction, *args, **kwargs)
        # Get currency symbol from auction creator
        currency_symbol = auction.currency_symbol if auction else "$"
        price_suffix = ".00" if getattr(auction, "only_whole_dollar_bids", True) else ""
        self.helper = FormHelper()
        self.helper.form_method = "post"
        self.helper.form_class = "form"
        self.helper.form_id = "lot-form"
        self.helper.form_tag = True
        self.helper.layout = Layout(
            "invoice",
            "auction",
            Div(
                Div("lot", css_class="col-md-3"),
                Div(
                    PrependedAppendedText("winning_price", currency_symbol, price_suffix),
                    css_class="col-md-4",
                ),
                Div("winner", css_class="col-md-3"),
                Div(
                    HTML("""
                         <div class="btn-group mt-4" role="group" aria-label="Save">
                            <button type="submit" class="btn btn-success form-control">Save</button>
                            <div class="btn-group" role="group">
                                <button id="btnGroupDrop2" type="button" class="btn btn-success dropdown-toggle" data-bs-toggle="dropdown" aria-haspopup="true" aria-expanded="false"></button>
                                <div class="dropdown-menu" aria-labelledby="btnGroupDrop2" style="">
                                <a id='mark_unsold' class="dropdown-item" href="#">End lot unsold</a>
                                <script>
                                    $(document).ready(function() {
                                        $('#mark_unsold').click(function(event) {
                                            $('#id_winning_price').val(0);
                                            $(this).closest('form').submit();
                                        });
                                    });
                                </script>
                                <span id='make_online_bidder_winner'></span>
                                </div>
                            </div>
                            </div>
                         """),
                    css_class="col-md-2 form-group",
                ),
                css_class="row",
            ),
        )
        self.fields["auction"].initial = self.auction_pk
        self.fields["auction"].widget = HiddenInput()
        self.fields["invoice"].widget = HiddenInput()
        self.fields["invoice"].initial = "True"


class MultiAuctionTOSPrintLabelForm(forms.Form):
    print_only_unprinted = forms.BooleanField(
        required=False,
        initial=True,
        label="Only print labels that haven't been printed yet",
        help_text="Uncheck if you hate trees",
    )

    def __init__(self, *args, **kwargs):
        auctiontos = kwargs.pop("auctiontos", AuctionTOS.objects.none())
        super().__init__(*args, **kwargs)
        for tos in auctiontos:
            if tos.unprinted_labels_count == 0:
                help_text = f"All {tos.lots_count} label(s) printed"
            elif tos.unprinted_labels_count == tos.lots_count:
                help_text = f'{tos.lots_count} lot(s) added, <span class="text-warning">no label(s) printed</span>'
            else:
                help_text = f'{tos.lots_count} lot(s) added, <span class="text-warning">{tos.unprinted_labels_count}</span> label(s) unprinted'

            self.fields[f"tos_{tos.pk}"] = forms.BooleanField(
                required=False,
                label=f"{tos.bidder_number} - {tos.name}",
                help_text=help_text,
            )

        self.helper = FormHelper()
        self.helper.form_method = "post"
        self.helper.add_input(Submit("submit", "Print"))
        layout = [
            "print_only_unprinted",
            HTML("<h5>Check all the users you want to print labels for:</h5>"),
        ]

        # Dynamically add fields to layout
        for field_name in self.fields:
            if field_name != "print_only_unprinted":
                layout.append(Field(field_name, css_class="form-group"))

        # Set the layout to FormHelper
        self.helper.layout = Layout(*layout)


class DeleteAuctionTOS(forms.Form):
    """For deleting auctionTOS and optionally merging lots, admins only"""

    delete_lots = forms.BooleanField(required=False)
    merge_with = forms.CharField(
        widget=autocomplete.Select2(
            url="auctiontos-autocomplete",
            forward=["auction", "exclude_auctiontos"],
            attrs={
                "data-html": True,
                "data-container-css-class": "",
            },
        )
    )
    auction = forms.CharField(label="Auction", max_length=100)
    exclude_auctiontos = forms.IntegerField(required=False)

    def __init__(self, auctiontos, auction, *args, **kwargs):
        self.auction = auction
        self.auctiontos = auctiontos
        super().__init__(*args, **kwargs)
        self.helper = FormHelper()
        self.helper.form_method = "post"
        self.helper.form_class = "form"
        self.helper.form_id = "auctiontos-delete-form"
        self.helper.form_tag = True
        self.helper.layout = Layout(
            "auction",
            "exclude_auctiontos",
            Div(
                "delete_lots",
                css_class="row",
            ),
            Div(
                Div(
                    "merge_with",
                    css_class="col-sm-12",
                ),
                css_class="row",
                css_id="merge_selection",
            ),
            Div(
                HTML('<a class="btn btn-secondary" href="javascript:window.history.back();">Keep this user</a>'),
                HTML('<button type="submit" class="btn btn-danger">Delete</button>'),
                css_class="modal-footer",
            ),
        )
        self.fields["auction"].widget = HiddenInput()
        self.fields["auction"].initial = self.auctiontos.auction.pk
        self.fields["exclude_auctiontos"].widget = HiddenInput()
        self.fields["exclude_auctiontos"].initial = self.auctiontos.pk
        self.fields["merge_with"].required = False
        existing_lots = self.auctiontos.unbanned_lot_count
        bought_lots = self.auctiontos.bought_lots_qs.count()
        self.lots_exist = True
        if not existing_lots and not bought_lots:
            self.lots_exist = False
            self.fields["delete_lots"].widget = HiddenInput()
        else:
            self.fields[
                "delete_lots"
            ].label = f"Also delete {existing_lots} lot(s) for this user and mark {bought_lots} lot(s) that this user won as unsold"
            self.fields[
                "delete_lots"
            ].help_text = "Uncheck if this is a duplicate user.  Lot numbers will not be changed."
            self.fields["merge_with"].label = "To keep these lots, select a user to assign them to"
        # Deleting would cascade away invoice history; only a merge is allowed.
        self.invoice_exists = Invoice.objects.filter(auctiontos_user=self.auctiontos).exists()
        if self.invoice_exists:
            self.fields["delete_lots"].widget = HiddenInput()
            self.fields["delete_lots"].initial = False
            self.fields["merge_with"].label = (
                "This user has an invoice, so their payment history can't be deleted. "
                "Select another user to merge them into — their lots, adjustments, and payments move to that user."
            )

    def clean(self):
        cleaned_data = super().clean()
        delete_lots = cleaned_data.get("delete_lots")
        merge_with = cleaned_data.get("merge_with")
        if self.invoice_exists and (delete_lots or not merge_with):
            # Force the merge path.
            self.add_error(
                "merge_with",
                "This user has an invoice. Select another user to merge them into so their payment history is preserved.",
            )
        if not delete_lots:
            if not merge_with:
                if self.lots_exist:
                    self.add_error("merge_with", "Select a new user to preserve this user's data")
            else:
                target = AuctionTOS.objects.filter(pk=merge_with).first() if str(merge_with).isdigit() else None
                if not target or target.auction_id != self.auctiontos.auction_id:
                    self.add_error("merge_with", "Select a user in this auction")
                elif target == self.auctiontos:
                    self.add_error("merge_with", "You can't select the user you're about to delete")
        return cleaned_data


class AuctionTOSMergeTargetForm(forms.Form):
    target = forms.CharField(
        widget=autocomplete.Select2(
            url="auctiontos-autocomplete",
            forward=["auction", "exclude_auctiontos"],
            attrs={
                "data-html": True,
                "data-container-css-class": "",
            },
        )
    )
    auction = forms.CharField(label="Auction", max_length=100)
    exclude_auctiontos = forms.IntegerField(required=False)

    def __init__(self, auctiontos, auction, *args, **kwargs):
        self.auction = auction
        self.auctiontos = auctiontos
        super().__init__(*args, **kwargs)
        self.fields["target"].label = f"Merge {self.auctiontos.name} with"
        self.fields["auction"].widget = HiddenInput()
        self.fields["auction"].initial = self.auction.pk
        self.fields["exclude_auctiontos"].widget = HiddenInput()
        self.fields["exclude_auctiontos"].initial = self.auctiontos.pk

    def clean_target(self):
        target_pk = self.cleaned_data["target"]
        try:
            target = AuctionTOS.objects.get(pk=target_pk, auction=self.auction)
        except (AuctionTOS.DoesNotExist, ValueError) as exc:
            msg = "Select a user from this auction to keep"
            raise forms.ValidationError(msg) from exc
        if target == self.auctiontos:
            msg = "You can't select the user you're about to delete"
            raise forms.ValidationError(msg)
        return target


class AuctionTOSMergeReviewForm(forms.ModelForm):
    class Meta:
        model = AuctionTOS
        fields = ["name", "email", "phone_number", "address", "pickup_location"]

    def __init__(self, *args, auction, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["pickup_location"].queryset = auction.location_qs
        add_bootstrap_classes(self)


class EditLot(forms.ModelForm):
    """HTMX lot editing for auction admins. Updates only; never creates."""

    def __init__(self, user, lot, auction, *args, **kwargs):
        self.user = user
        self.auction = auction
        self.lot = lot
        super().__init__(*args, **kwargs)
        post_url = reverse("auctionlotadmin", kwargs={"pk": lot.pk})
        self.helper = FormHelper()
        self.helper.form_method = "post"
        self.helper.form_class = "form"
        self.helper.form_id = "lot-form"
        self.helper.form_tag = True
        # Turned-off fields become HiddenInputs; a hidden field left in the layout still renders an
        # empty column. The layout is built at the end without them, and this renders their inputs.
        self.helper.render_hidden_fields = True
        self.fields["auction"].initial = self.lot.auction
        self.fields["lot_name"].initial = self.lot.lot_name
        # self.fields["description"].initial = self.lot.description
        self.fields["summernote_description"].initial = self.lot.summernote_description
        self.fields["quantity"].initial = self.lot.quantity
        self.fields["donation"].initial = self.lot.donation
        self.fields["winning_price"].initial = self.lot.winning_price
        if not self.auction.use_description:
            self.fields["summernote_description"].widget = HiddenInput()
        if not self.auction.use_categories:
            self.fields["species_category"].widget = HiddenInput()
        if not self.auction.use_quantity_field:
            self.fields["quantity"].widget = HiddenInput()
        if not self.auction.use_donation_field:
            self.fields["donation"].widget = HiddenInput()
        if not self.auction.use_i_bred_this_fish_field:
            self.fields["i_bred_this_fish"].widget = HiddenInput()
        self.fields["species_category"].initial = self.lot.species_category
        narrow_categories(self.fields["species_category"], self.auction, keep=self.lot.species_category)
        # A dal picker, no guessing (see configure_species_field). LotAdmin is auction-admin only.
        configure_species_field(self.fields, self.auction, dal_for=self.user)
        self.fields["species"].initial = self.lot.species
        self.fields["i_bred_this_fish"].initial = self.lot.i_bred_this_fish
        self.fields["buy_now_price"].initial = self.lot.buy_now_price
        self.fields["reserve_price"].initial = self.lot.reserve_price
        self.fields["buy_now_price"].help_text = ""
        self.fields["reserve_price"].help_text = ""
        apply_price_input_constraints(
            self.fields, ("reserve_price", "buy_now_price", "winning_price"), self.auction.only_whole_dollar_bids
        )

        self.fields["custom_checkbox"].initial = self.lot.custom_checkbox
        self.fields["custom_checkbox"].help_text = ""
        self.fields["custom_field_1"].initial = self.lot.custom_field_1
        self.fields["custom_field_1"].custom_field_1 = ""
        if self.auction.use_custom_checkbox_field and self.auction.custom_checkbox_name:
            self.fields["custom_checkbox"].label = self.auction.custom_checkbox_name
        else:
            self.fields["custom_checkbox"].widget = HiddenInput()
        if self.auction.custom_field_1 != "disable" and self.auction.custom_field_1_name:
            self.fields["custom_field_1"].label = self.auction.custom_field_1_name
            if self.auction.custom_field_1 == "required":
                self.fields["custom_field_1"].required = True
        else:
            self.fields["custom_field_1"].widget = HiddenInput()
        custom_dropdown_options = list(
            AuctionDropdown.objects.filter(auction=self.auction).order_by("createdon").values_list("value", flat=True)
        )
        current_dropdown_value = self.lot.custom_dropdown
        if current_dropdown_value and current_dropdown_value not in custom_dropdown_options:
            custom_dropdown_options.append(current_dropdown_value)
        self.fields["custom_dropdown"].initial = current_dropdown_value
        if (
            self.auction.use_custom_dropdown_field != "disable"
            and self.auction.custom_dropdown_name
            and len(custom_dropdown_options) >= 2
        ):
            self.fields["custom_dropdown"].widget = forms.Select(
                choices=[("", "---------")] + [(value, value) for value in custom_dropdown_options]
            )
            self.fields["custom_dropdown"].label = self.auction.custom_dropdown_name
            self.fields["custom_dropdown"].required = self.auction.use_custom_dropdown_field == "required"
            self.fields["custom_dropdown"].help_text = ""
        else:
            self.fields["custom_dropdown"].widget = HiddenInput()
        self.fields["banned"].initial = self.lot.banned
        # Scoped to this auction: the dal widget's forward=["auction"] filters the dropdown only, so
        # without this a POST could name any AuctionTOS on the site and bill a stranger for this lot.
        self.fields["auctiontos_winner"].queryset = AuctionTOS.objects.filter(auction=self.auction)
        self.fields["auctiontos_winner"].initial = self.lot.auctiontos_winner
        # and some housekeeping on labels and help text
        self.fields["winning_price"].label = "Sell price"
        self.fields["winning_price"].help_text = ""
        # A negative sell price turned into a credit on the winner's invoice.
        limit_number_field(self.fields["winning_price"], min_value=0)
        self.fields["lot_name"].help_text = ""
        self.fields["species_category"].help_text = ""
        self.fields["auctiontos_winner"].label = "Winner"
        winner_help_test = ""
        if lot.high_bidder:
            # Crispy renders help_text with |safe, and high_bidder_for_admins is the bidder's own
            # typed name -- the same thing the AuctionTOS table escapes.
            winner_help_test = format_html(
                "High bidder: <span class='text-warning'>{}</span> Bid: <span class='text-warning'>${}</span> {}",
                lot.high_bidder_for_admins,
                lot.high_bid,
                lot.auction_show_high_bidder_template,
            )
        self.fields["auctiontos_winner"].help_text = winner_help_test
        self.fields["quantity"].help_text = ""
        self.fields["donation"].help_text = ""
        self.fields["i_bred_this_fish"].label = "Breeder points"
        self.fields["i_bred_this_fish"].help_text = ""

        self.helper.layout = Layout("auction", *self._layout_rows(post_url))

    def _hidden(self, field_name):
        """True when the auction has this field off."""
        return isinstance(self.fields[field_name].widget, HiddenInput)

    def _column(self, field_name, css_class, *extra):
        """A grid column for one field, or None when it's off."""
        if self._hidden(field_name):
            return None
        return Div(field_name, *extra, css_class=css_class)

    @staticmethod
    def _row(*columns, css_class="row"):
        """A row of the surviving columns, or None."""
        kept = [column for column in columns if column is not None]
        return Div(*kept, css_class=css_class) if kept else None

    def _species_block(self):
        """Category and scientific name behind a Change button: one line summarizing the current answer, and the
        controls on demand (as lot_form.html does). Bootstrap's delegated collapse works in an HTMX modal.
        """
        category = self._column("species_category", "col-sm-5")
        # New tabs, so the modal's edits survive; the lot name goes with them. Naming an existing
        # species comes first, since a duplicate species is the mistake to avoid.
        lot_list = reverse("auction_lot_list", kwargs={"slug": self.auction.slug})
        buttons = HTML(
            f'<a class="btn btn-sm btn-primary mb-2" target="_blank" rel="noopener" '
            f'href="{reverse("species_name_create")}?lot_name={quote(self.lot.lot_name or "")}'
            f'&next={quote(lot_list)}">'
            '<i class="bi bi-tag"></i> Name an existing species</a> '
            f'<a class="btn btn-sm btn-primary mb-2" target="_blank" rel="noopener" '
            f'href="{reverse("species_create")}?lot_name={quote(self.lot.lot_name or "")}'
            f'&next={quote(lot_list)}">'
            '<i class="bi bi-plus-lg"></i> New species</a>'
        )
        species = self._column("species", "col-sm-7", buttons)
        fields = self._row(category, species)
        if fields is None:
            return None
        summary = []
        if category is not None:
            summary.append(f"Category: <strong>{escape(self.lot.species_category or 'Uncategorized')}</strong>")
        if species is not None:
            # full_scientific_name, never scientific_name.
            name = self.lot.species.full_scientific_name if self.lot.species else ""
            summary.append(f"Scientific name: <strong>{escape(name or 'none')}</strong>")
        return Div(
            LiteralHTML(
                '<div class="d-flex flex-wrap align-items-center gap-3 mb-3">'
                f'<span class="text-muted">{" &middot; ".join(summary)}</span>'
                '<button class="btn btn-sm btn-primary" type="button" '
                'data-bs-toggle="collapse" data-bs-target="#lot-species-fields" '
                'aria-expanded="false" aria-controls="lot-species-fields">Change</button>'
                "</div>"
            ),
            # Open on re-render, when there's a validation error to see.
            Div(
                fields,
                css_class="col-sm-12 collapse" + (" show" if self.is_bound else ""),
                css_id="lot-species-fields",
            ),
            css_class="col-sm-12",
        )

    def _layout_rows(self, post_url):
        """The whole form, minus whatever this auction has turned off."""
        rows = (
            self._row(self._column("quantity", "col-sm-5")),
            self._row(
                self._column("lot_name", "col-sm-12"),
                self._species_block(),
                self._column("custom_field_1", "col-sm-9"),
                self._column("custom_checkbox", "col-sm-3"),
                self._column("custom_dropdown", "col-sm-3"),
                self._column("i_bred_this_fish", "col-sm-3"),
                self._column("donation", "col-sm-3"),
                self._column("buy_now_price", "col-sm-3"),
                self._column("reserve_price", "col-sm-3"),
                self._column("summernote_description", "col-sm-12"),
            ),
            self._row(
                self._column("auctiontos_winner", "col-sm-6"),
                self._column("winning_price", "col-sm-6"),
            ),
            Div(
                HTML(
                    f'<a class="btn btn-primary me-2" href="{reverse("single_lot_label", kwargs={"pk": self.lot.pk})}"><i class="bi bi-tag"></i> {"Reprint label" if self.lot.label_printed else "Print label"}</a>'
                    if self.lot.label_can_be_printed
                    else ""
                ),
                HTML(
                    '<button type="button" class="btn btn-secondary me-auto" onmousedown="event.preventDefault()" onclick="closeModal()">Cancel</button>'
                ),
                HTML(
                    f'<button hx-post="{post_url}" hx-target="#modals-here" type="submit" class="btn btn-success text-dark ms-2">Save</button>'
                ),
                css_class="modal-footer",
            ),
        )
        return [row for row in rows if row is not None]

    class Meta:
        model = Lot
        fields = [
            "lot_name",
            # "custom_lot_number",
            "auction",
            "species",
            "species_category",
            # "description",
            "summernote_description",
            # 'auctiontos_seller',
            "quantity",
            "donation",
            "i_bred_this_fish",
            "buy_now_price",
            "reserve_price",
            "banned",
            "auctiontos_winner",
            "winning_price",
            "custom_checkbox",
            "custom_field_1",
            "custom_dropdown",
        ]
        widgets = {
            "summernote_description": SummernoteWidget(attrs={"summernote": {"width": "100%", "height": "300px"}}),
            "auctiontos_winner": autocomplete.ModelSelect2(
                url="auctiontos-autocomplete",
                forward=["auction"],
                attrs={"data-html": True, "data-container-css-class": ""},
            ),
            "auction": HiddenInput(),
        }

    def clean(self):
        cleaned_data = super().clean()
        # The lot's own auction, never the posted hidden field: that could name another auction the
        # user runs and skip this one's rules. LotAdmin doesn't save it either.
        auction = self.auction
        clean_species_for_auction(cleaned_data, auction, instance=self.instance)
        if auction:
            if not auction.permission_check(self.user):
                self.add_error(None, "You can only edit lots in your own auctions")
            if auction.only_whole_dollar_bids:
                reserve_price = cleaned_data.get("reserve_price")
                if reserve_price is not None and reserve_price != reserve_price.to_integral_value():
                    self.add_error("reserve_price", "This auction only allows whole dollar amounts.")
                buy_now_price = cleaned_data.get("buy_now_price")
                if buy_now_price is not None and buy_now_price != buy_now_price.to_integral_value():
                    self.add_error("buy_now_price", "This auction only allows whole dollar amounts.")
                winning_price = cleaned_data.get("winning_price")
                if winning_price is not None and winning_price != winning_price.to_integral_value():
                    self.add_error("winning_price", "This auction only allows whole dollar amounts.")
        # Belt and braces with the queryset above: a winner from another auction would put this lot's
        # charge on their invoice there, because Invoice is keyed on the AuctionTOS.
        winner = cleaned_data.get("auctiontos_winner")
        if winner and auction and winner.auction_id != auction.pk:
            self.add_error("auctiontos_winner", "That bidder is not in this auction")
        if not cleaned_data.get("auctiontos_winner") and cleaned_data.get("winning_price"):
            self.add_error("auctiontos_winner", "You need to set a winner")
        if cleaned_data.get("auctiontos_winner") and not cleaned_data.get("winning_price"):
            self.add_error("winning_price", "You need to set a sell price")
        return cleaned_data


class CreateEditAuctionTOS(forms.ModelForm):
    """Used for HTMX calls to update AuctionTOS.  For auction admins only."""

    def __init__(self, is_edit_form, auctiontos, auction, *args, **kwargs):
        self.is_edit_form = is_edit_form
        self.auction = auction
        self.auctiontos = auctiontos
        super().__init__(*args, **kwargs)
        problem_button_html = ""
        delete_button_html = ""
        if self.is_edit_form:
            problems_url = reverse(
                "auction_no_show",
                kwargs={
                    "slug": self.auction.slug,
                    "tos": self.auctiontos.bidder_number,
                },
            )
            problem_button_html = f"<a href={problems_url} class='btn text-dark bg-warning d-none d-md-inline'><i class='bi bi-exclamation-circle'></i> Problems</a>"
            post_url = reverse("auctiontosadmin", kwargs={"pk": self.auctiontos.pk})
            delete_url = reverse("auctiontosdelete", kwargs={"pk": self.auctiontos.pk})
            delete_button_html = f"<a href={delete_url} class='btn btn-danger d-none d-md-inline'><i class='bi bi-person-fill-x'></i> Delete</a>"
        else:
            post_url = reverse("auctiontos_create", kwargs={"slug": self.auction.slug})
        self.helper = FormHelper()
        self.helper.form_method = "post"
        self.helper.form_class = "form"
        self.helper.form_id = "user-form"
        self.helper.form_tag = True
        self.helper.layout = Layout(
            Div(
                Div(
                    "bidder_number",
                    css_class="col-sm-4",
                ),
                Div(
                    "memo",
                    css_class="col-sm-8",
                ),
                css_class="row",
            ),
            "name",
            Div(
                Div(
                    "email",
                    css_class="col-sm-6",
                ),
                Div(
                    "phone_number",
                    css_class="col-sm-6",
                ),
                css_class="row",
            ),
            "address",
            "pickup_location",
            "selling_allowed",
            "bidding_allowed",
            Div(
                Div(
                    "is_club_member",
                    css_class="col-sm-6",
                ),
                Div(
                    "is_admin",
                    css_class="col-sm-6",
                ),
                css_class="row",
            ),
            Div(
                HTML(
                    f'{problem_button_html}{delete_button_html}<button type="button" class="btn btn-secondary" onmousedown="event.preventDefault()" onclick="closeModal()">Cancel</button>'
                ),
                HTML(
                    f'<button hx-post="{post_url}" hx-target="#modals-here" type="submit" class="btn btn-success text-dark">Save</button>'
                ),
                css_class="modal-footer",
            ),
        )
        self.fields["name"].required = True
        self.fields["pickup_location"].queryset = auction.location_qs
        if self.is_edit_form:
            # hide fields if editing
            self.fields["bidder_number"].initial = self.auctiontos.bidder_number
            if self.auctiontos.unbanned_lot_count and self.auction.use_seller_dash_lot_numbering:
                self.fields[
                    "bidder_number"
                ].help_text = f"<span class=''>This user has already added {self.auctiontos.unbanned_lot_count} lots.</span> Changing this will not update lot numbers, but invoices will still be accurate"
            self.fields["memo"].initial = self.auctiontos.memo
            self.fields["name"].initial = self.auctiontos.name
            self.fields["email"].initial = self.auctiontos.email
            if self.auctiontos.pk and self.auctiontos.email_address_status == "BAD":
                # The address is whatever an organizer typed, and crispy renders help_text with |safe.
                self.fields["email"].help_text = format_html(
                    "<span class='text-warning'>Emails sent to {} have bounced</span>,"
                    " try to get an updated email from this user.",
                    self.auctiontos.email,
                )
            self.fields["phone_number"].initial = getattr(
                self.auctiontos, "phone_as_string", self.auctiontos.phone_number
            )
            self.fields["address"].initial = self.auctiontos.address
            self.fields["pickup_location"].initial = self.auctiontos.pickup_location.pk
            self.fields["is_admin"].initial = self.auctiontos.is_admin
            self.fields["is_club_member"].initial = self.auctiontos.is_club_member
            self.fields["selling_allowed"].initial = self.auctiontos.selling_allowed
            self.fields["bidding_allowed"].initial = self.auctiontos.bidding_allowed
            if auction.online_bidding == "disable" and not self.auctiontos:
                self.fields["bidding_allowed"].widget = HiddenInput()
            if auction.online_bidding == "disable" and self.auctiontos and self.auctiontos.bidding_allowed:
                self.fields["bidding_allowed"].widget = HiddenInput()
        else:
            self.fields["is_admin"].widget = HiddenInput()
            self.fields["bidding_allowed"].widget = HiddenInput()
            # special rule: default to the default location
            if auction.location_qs.count() == 1:
                self.fields["pickup_location"].initial = auction.location_qs.first()
        if auction.location_qs.count() == 1:
            self.fields["pickup_location"].widget = HiddenInput()
        if not auction.only_approved_sellers and not self.auctiontos:
            self.fields["selling_allowed"].widget = HiddenInput()
        if not auction.only_approved_sellers and self.auctiontos and self.auctiontos.selling_allowed:
            self.fields["selling_allowed"].widget = HiddenInput()
        help_text = "Check to take a cut of "
        if self.auction.lot_entry_fee_for_club_members:
            help_text += f"${self.auction.lot_entry_fee_for_club_members}"
        if self.auction.lot_entry_fee_for_club_members and self.auction.winning_bid_percent_to_club_for_club_members:
            help_text += " plus "
        if self.auction.winning_bid_percent_to_club_for_club_members:
            help_text += f"{self.auction.winning_bid_percent_to_club_for_club_members}%"
        if (
            not self.auction.lot_entry_fee_for_club_members
            and not self.auction.winning_bid_percent_to_club_for_club_members
        ):
            help_text = (
                "Check to charge <span class='text-warning'>no selling fees</span>.  Are your rules set up correctly?"
            )
        else:
            help_text += " instead of the standard fee for sold lots"
        self.fields["is_club_member"].help_text = help_text
        self.fields["is_club_member"].label = self.auction.alternative_split_label.capitalize()
        self.fields["memo"].help_text = None
        self.fields["bidder_number"].help_text = None
        self.fields["memo"].widget.attrs["placeholder"] = "Only visible to admins"
        self.fields["bidder_number"].widget.attrs["placeholder"] = "Auto generate"
        if self.auction.alternate_split_mode != "custom":
            # Off: no alternate split. Club member discount: managed automatically.
            self.fields["is_club_member"].disabled = True
            self.fields["is_club_member"].widget = HiddenInput()
        if self.auction.is_club_managed:
            # Club-managed: these live on ClubMember.
            for field_name in ("bidder_number", "bidding_allowed", "selling_allowed", "is_admin", "is_club_member"):
                self.fields[field_name].disabled = True
                self.fields[field_name].widget = HiddenInput()

    class Meta:
        model = AuctionTOS
        fields = [
            "bidder_number",
            "pickup_location",
            "is_admin",
            "name",
            "email",
            "phone_number",
            "address",
            "selling_allowed",
            "bidding_allowed",
            "is_club_member",
            "memo",
        ]
        widgets = {"address": forms.Textarea(attrs={"rows": 3})}

    def clean(self):
        # No "did you change the auction" check here: ``auction`` is not one of Meta.fields, so it
        # was never in cleaned_data and the check never ran -- it only referenced a ``self.user``
        # this form does not set, which would have raised the day anybody added the field.
        cleaned_data = super().clean()
        bidder_number = cleaned_data.get("bidder_number")
        # Club scope as well as auction scope: see services.bidder_number_conflict. Editing a row that
        # is a club member's shadow never collides with that member's own number.
        holder = bidder_number_conflict(bidder_number, auction=self.auction, exclude_tos=self.auctiontos)
        if holder:
            self.add_error("bidder_number", bidder_number_taken_message(holder))
        email = cleaned_data.get("email")
        if email:
            other_emails = AuctionTOS.objects.filter(auction=self.auction, email=email)
            if self.auctiontos:
                other_emails = other_emails.exclude(pk=self.auctiontos.pk)
            if other_emails.exists():
                self.add_error("email", "This email is already in this auction")
        return cleaned_data


class AuctionNoShowForm(forms.Form):
    """ban, refund lots.  Confirmation dialog for auction admins only"""

    refund_sold_lots = forms.BooleanField(required=False)
    refund_bought_lots = forms.BooleanField(required=False)
    leave_negative_feedback = forms.BooleanField(required=False)
    ban_this_user = forms.BooleanField(required=False)

    def __init__(self, auction, tos, *args, **kwargs):
        self.auction = auction
        self.tos = tos
        submit_button_html = f'<button hx-post="{reverse("auction_no_show_dialog", kwargs={"slug": self.auction.slug, "tos": self.tos.bidder_number})}" hx-target="#modals-here" type="submit" class="btn btn-success text-dark">Take actions</button>'
        super().__init__(*args, **kwargs)
        self.helper = FormHelper()
        self.helper.form_method = "post"
        self.helper.form_class = "form"
        self.helper.form_id = "ban-form"
        self.helper.form_tag = True
        self.helper.layout = Layout(
            Div(
                Div(
                    "refund_sold_lots",
                    css_class="col-sm-12",
                ),
                Div(
                    "refund_bought_lots",
                    css_class="col-sm-12",
                ),
                Div(
                    "leave_negative_feedback",
                    css_class="col-sm-12",
                ),
                Div(
                    "ban_this_user",
                    css_class="col-sm-12",
                ),
                css_class="row",
            ),
            Div(
                HTML(
                    '<button type="button" class="btn btn-secondary me-auto" onmousedown="event.preventDefault()" onclick="closeModal()">Cancel</button>'
                ),
                HTML(submit_button_html),
                css_class="modal-footer",
            ),
        )
        sold_lot_count = self.tos.lots_qs.filter(winning_price__isnull=False).count()
        unsold_lot_count = self.tos.lots_qs.filter(winning_price__isnull=True).count()
        bought_lots_count = self.tos.bought_lots_qs.count()
        self.fields[
            "refund_sold_lots"
        ].help_text = f"Issue a 100% refund to the buyers for {sold_lot_count} sold lot(s), and remove {unsold_lot_count} unsold lot(s).  You will need to send money to any users whose invoice is not open."
        self.fields[
            "refund_bought_lots"
        ].help_text = f"Issue a 100% refund for to the sellers for {bought_lots_count} lots this user won.  You will need to send money to any users whose invoice is not open."
        self.fields[
            "leave_negative_feedback"
        ].help_text = "Leave negative feedback about this user on all lots this seller sold or won, to warn other people about them in the future."
        self.fields["ban_this_user"].help_text = "Block this user from joining any of your future auctions."

    class Meta:
        fields = [
            "refund_sold_lots",
            "refund_sold_lots",
            "leave_negative_feedback",
            "ban_this_user",
        ]


class BulkSellLotsToOnlineHighBidder(forms.Form):
    """confirmation dialog for auction admins only"""

    got_it = forms.BooleanField(required=True, label="Yes, I understand this cannot be undone")

    def __init__(self, auction, query, queryset, *args, **kwargs):
        self.auction = auction
        self.queryset = queryset
        # The query is whatever was typed in the filter box, so it goes through format_html and LiteralHTML.
        submit_button_html = format_html(
            '<button hx-vals="{}" hx-post="{}" hx-target="#modals-here" type="submit" '
            'class="btn btn-success text-dark">Mark {} lots sold</button>',
            json.dumps({"query": query}),
            reverse("bulk_set_lots_won", kwargs={"slug": self.auction.slug}),
            self.queryset.count(),
        )
        super().__init__(*args, **kwargs)
        self.helper = FormHelper()
        self.helper.form_method = "post"
        self.helper.form_class = "form"
        self.helper.form_id = "lots-form"
        self.helper.form_tag = True
        self.helper.layout = Layout(
            Div(
                Div(
                    "got_it",
                    css_class="col-sm-12",
                ),
                css_class="row",
            ),
            Div(
                HTML(
                    '<button type="button" class="btn btn-secondary me-auto" onmousedown="event.preventDefault()" onclick="closeModal()">Cancel</button>'
                ),
                LiteralHTML(submit_button_html),
                css_class="modal-footer",
            ),
        )

    class Meta:
        fields = [
            "got_it",
        ]


class ChangeInvoiceStatusForm(forms.Form):
    """confirmation dialog for auction admins only"""

    send_invoice_ready_notification_emails = forms.BooleanField(required=False)

    def __init__(self, auction, invoice_count, show_checkbox, post_target_url, *args, **kwargs):
        self.auction = auction
        self.invoice_count = invoice_count
        submit_button_html = ""
        self.show_checkbox = show_checkbox
        if self.invoice_count:
            submit_button_html = f'<button hx-post="{reverse(post_target_url, kwargs={"slug": self.auction.slug})}" hx-target="#modals-here" type="submit" class="btn btn-success text-dark">Change invoices</button>'
        super().__init__(*args, **kwargs)
        self.helper = FormHelper()
        self.helper.form_method = "post"
        self.helper.form_class = "form"
        self.helper.form_id = "invoices-form"
        self.helper.form_tag = True
        self.helper.layout = Layout(
            Div(
                Div(
                    "send_invoice_ready_notification_emails",
                    css_class="col-sm-12",
                ),
                css_class="row",
            ),
            Div(
                HTML(
                    '<button type="button" class="btn btn-secondary me-auto" onmousedown="event.preventDefault()" onclick="closeModal()">Cancel</button>'
                ),
                HTML(submit_button_html),
                css_class="modal-footer",
            ),
        )
        self.fields["send_invoice_ready_notification_emails"].initial = self.auction.email_users_when_invoices_ready
        self.fields[
            "send_invoice_ready_notification_emails"
        ].help_text = "Users get a link to view their invoice.  You probably want to check this."
        if not self.show_checkbox:
            self.fields["send_invoice_ready_notification_emails"].widget = HiddenInput()

    class Meta:
        fields = [
            "send_invoice_ready_notification_emails",
        ]


class EnableBiddingForAllForm(forms.Form):
    """Confirmation for bulk-enabling bidding on the auction users page."""

    def __init__(self, auction, user_count, *args, **kwargs):
        self.auction = auction
        self.user_count = user_count
        super().__init__(*args, **kwargs)
        submit_button_html = ""
        if user_count:
            post_url = reverse("auction_enable_bidding_for_all", kwargs={"slug": auction.slug})
            submit_button_html = (
                f'<button hx-post="{post_url}" hx-target="#modals-here" type="submit" '
                'class="btn btn-success text-dark">Enable bidding</button>'
            )
        self.helper = FormHelper()
        self.helper.form_method = "post"
        self.helper.form_class = "form"
        self.helper.form_id = "enable-bidding-form"
        self.helper.form_tag = True
        self.helper.layout = Layout(
            Div(
                HTML(
                    '<button type="button" class="btn btn-secondary me-auto" '
                    'onmousedown="event.preventDefault()" onclick="closeModal()">Cancel</button>'
                ),
                HTML(submit_button_html),
                css_class="modal-footer",
            ),
        )


class LotRefundForm(forms.ModelForm):
    """Show the status of existing invoices and allow partial or full refunds"""

    class Meta:
        model = Lot
        fields = [
            "partial_refund_percent",
            "banned",
        ]

    def clean(self):
        cleaned_data = super().clean()
        return cleaned_data

    def __init__(self, *args, **kwargs):
        self.lot = kwargs.pop("lot")
        super().__init__(*args, **kwargs)
        if not self.lot.sold:
            self.fields["partial_refund_percent"].widget = HiddenInput()
        else:
            self.fields["banned"].widget = HiddenInput()

        square_refund_msg = ""
        provider = self.lot.card_refund_provider
        if provider:
            square_refund_msg = f'<div class="alert alert-info mt-3"><strong>{provider} refund will be automatically issued</strong> when you save this form.</div>'

        save_button_html = f'<button hx-post="{reverse("lot_refund", kwargs={"pk": self.lot.pk})}" hx-target="#modals-here" type="submit" class="btn btn-success text-dark ms-2">Save</button>'
        self.helper = FormHelper()
        self.helper.form_method = "post"
        self.helper.form_class = "form"
        self.helper.form_id = "invoices-form"
        self.helper.form_tag = True
        self.helper.layout = Layout(
            Div(
                PrependedAppendedText(
                    "partial_refund_percent",
                    "",
                    "%",
                    wrapper_class="col-lg-3",
                ),
                css_class="col-md-12",
            ),
            HTML(square_refund_msg) if square_refund_msg else Div(),
            Div(
                Div(
                    "banned",
                    css_class="col-md-12",
                ),
            ),
            Div(
                HTML(
                    '<button type="button" class="btn btn-secondary me-auto" onmousedown="event.preventDefault()" onclick="closeModal()">Cancel</button>'
                ),
                HTML(save_button_html),
                css_class="modal-footer",
            ),
        )
        self.fields["partial_refund_percent"].initial = self.lot.partial_refund_percent
        self.fields["banned"].initial = self.lot.banned
        self.fields["partial_refund_percent"].label = "Refund percent"
        self.fields["banned"].label = "Remove this lot from the auction"
        self.fields[
            "banned"
        ].help_text = (
            "Users will no longer be able to see this lot, it will be set to unsold, and the seller will not be paid."
        )


class AuctionJoin(forms.ModelForm):
    hold_for_second_pickup = forms.BooleanField(
        required=False, label="Hold lots purchased at my location for the second pickup time"
    )

    def __init__(self, user, auction, next_url=None, *args, joined=False, **kwargs):
        self.user = user
        self.auction = auction
        super().__init__(*args, **kwargs)
        self.helper = FormHelper()
        self.helper.form_method = "post"
        self.helper.form_class = "form-inline"
        self.helper.form_id = "rule-form"
        self.helper.form_tag = True
        self.helper.form_action = reverse("auction_main", kwargs={"slug": auction.slug})
        if next_url:
            # Carry ?next= through the POST for get_success_url().
            from urllib.parse import quote

            self.helper.form_action = f"{self.helper.form_action}?next={quote(next_url, safe='')}"
        # Joined, the button only goes on to the lots, or saves a newly picked location (the script below).
        submit = Submit(
            "submit", "View lots" if joined else "Join auction", css_class="agree_tos btn-success text-dark"
        )
        if user and user.is_authenticated and not joined:
            # Joining would be refused for a missing detail, so link to where it is added instead.
            link = self._missing_detail_link(user, auction)
            if link is not None:
                submit = link
        from auctions.signals import fill_name_from_rows

        # Nameless, with no club row to take a name from: Join opens a dialog that asks for it, here.
        # Where a link replaces Join, the contact page asks for the name along with the rest.
        self.asks_name = bool(
            user
            and user.is_authenticated
            and not joined
            and isinstance(submit, Submit)
            and not fill_name_from_rows(user)
            and not AuctionTOS.objects.filter(user=user, auction=auction).exists()
        )
        if self.asks_name:
            # Hidden, so a refusal becomes a message (form_invalid); the dialog renders the real input.
            self.fields["name"] = forms.CharField(max_length=150, required=False, widget=HiddenInput())
            submit = HTML(
                format_html(
                    '<button type="button" class="btn btn-success text-dark" id="submit-id-submit">Join auction</button>'
                    '<div class="modal fade" id="join-name-modal" tabindex="-1" aria-labelledby="join-name-label"'
                    ' aria-hidden="true"><div class="modal-dialog"><div class="modal-content"><div class="modal-body">'
                    '<label for="id_name" class="form-label" id="join-name-label">{}</label>'
                    '<input type="text" name="name" id="id_name" class="form-control" maxlength="150"'
                    ' placeholder="Mike Smith" autocomplete="name"></div><div class="modal-footer">'
                    '<button type="button" class="btn btn-secondary" data-bs-dismiss="modal">Cancel</button>'
                    '<input type="submit" name="submit" value="Join auction" class="btn btn-success text-dark">'
                    "</div></div></div></div>"
                    "<script>(function () {{"
                    "var form = document.getElementById('rule-form');"
                    "var modal = document.getElementById('join-name-modal');"
                    "var input = document.getElementById('id_name');"
                    "document.getElementById('submit-id-submit').addEventListener('click', function () {{"
                    "input.required = false;"
                    "if (!window.bootstrap) {{ form.requestSubmit(); }}"
                    "else if (form.reportValidity()) {{ bootstrap.Modal.getOrCreateInstance(modal).show(); }}"
                    "}});"
                    "modal.addEventListener('shown.bs.modal', function () {{ input.required = true; input.focus(); }});"
                    "modal.addEventListener('hidden.bs.modal', function () {{ input.required = false; }});"
                    "}})();</script>",
                    "Enter your name to join this auction",
                )
            )
        # Pressing Join is the agreement to the rules; there is no checkbox.
        self.helper.layout = Layout(
            "time_spent_reading_rules",
            "pickup_location",
            submit,
        )
        if joined:
            # Opens auction.html's leave dialog.
            self.helper.layout.append(
                HTML(
                    '<button type="button" class="btn btn-outline-danger ms-1" data-bs-toggle="modal" '
                    'data-bs-target="#leave-auction-modal"><i class="bi bi-x-lg"></i> Leave</button>'
                )
            )
            if auction.all_location_count > 1:
                self.helper.layout.append(
                    HTML(
                        "<script>(function () {"
                        "var select = document.getElementById('id_pickup_location');"
                        "var button = document.querySelector('#rule-form [name=submit]');"
                        "if (!select || !button) { return; }"
                        "var saved = select.value;"
                        "select.addEventListener('change', function () {"
                        "button.value = select.value === saved ? 'View lots' : 'Change pickup location';"
                        "});"
                        "})();</script>"
                    )
                )
        self.fields["pickup_location"].queryset = auction.location_qs
        self.fields["time_spent_reading_rules"].widget = HiddenInput()
        # Offered for the locations with a second pickup time; the script shows it when one is picked.
        hold_locations = []
        if auction.is_online and auction.multi_location:
            hold_locations = [
                pk
                for pk, second, by_mail in auction.location_qs.values_list("pk", "second_pickup_time", "pickup_by_mail")
                if second and not by_mail
            ]
        if hold_locations:
            tos = (
                AuctionTOS.objects.filter(user=user, auction=auction).first()
                if user and user.is_authenticated
                else None
            )
            if tos:
                self.fields["hold_for_second_pickup"].initial = tos.hold_for_second_pickup
                # A seller has to be there at the first pickup: once they have lots it can only be unchecked.
                if not tos.hold_for_second_pickup and tos.lots_qs.exists():
                    self.fields["hold_for_second_pickup"].disabled = True
            self.helper.layout.insert(
                3,
                Div(
                    "hold_for_second_pickup",
                    HTML(
                        '<div class="form-text">I accept the risks of longer transport times for my lots</div>'
                        '<div class="form-text mb-2">Checking this will prevent you from selling in this auction</div>'
                    ),
                    css_id="hold-for-second-pickup",
                    data_locations=json.dumps(hold_locations),
                ),
            )
            self.helper.layout.append(
                HTML(
                    "<script>(function () {"
                    "var box = document.getElementById('hold-for-second-pickup');"
                    "var select = document.getElementById('id_pickup_location');"
                    "if (!box || !select) { return; }"
                    "var locations = JSON.parse(box.dataset.locations);"
                    "function show() { box.hidden = locations.indexOf(parseInt(select.value, 10)) === -1; }"
                    "select.addEventListener('change', show); show();"
                    "})();</script>"
                )
            )
        else:
            del self.fields["hold_for_second_pickup"]
        # Counting mail too: one place and mail is still a choice to make.
        if self.auction.all_location_count > 1:
            self.fields["pickup_location"].label = "Yes, I will be at "
        else:
            self.fields["pickup_location"].widget = HiddenInput()
            if self.auction.all_location_count == 1:
                self.fields["pickup_location"].initial = auction.locations[0]

    def _missing_detail_link(self, user, auction):
        """A link to the contact page in place of Join when a missing phone or mailing address would refuse it,
        or a missing name where the auction requires a phone (the contact page asks for both).

        Phone wins when both are missing. The server checks in ``services`` remain the guard.
        """
        from auctions.signals import fill_name_from_rows

        userdata = getattr(user, "userdata", None)
        if userdata is None:
            return None
        if auction.require_phone_number and not userdata.phone_number:
            label = "Add your phone number to join"
        elif (
            auction.require_phone_number
            and not fill_name_from_rows(user)
            and not AuctionTOS.objects.filter(user=user, auction=auction).exists()
        ):
            label = "Add your name to join"
        elif auction.all_location_count == 1 and auction.location_qs[0].pickup_by_mail and not userdata.address:
            label = "Add your address to join"
        else:
            return None
        auction_url = reverse("auction_main", kwargs={"slug": auction.slug})
        return HTML(
            format_html(
                '<a class="btn btn-success text-dark" href="{}?next={}%23join">{}</a>',
                reverse("contact_info"),
                quote(auction_url, safe=""),
                label,
            )
        )

    class Meta:
        model = AuctionTOS
        fields = [
            "pickup_location",
            "time_spent_reading_rules",
        ]

    def clean_name(self):
        name = " ".join(self.cleaned_data.get("name", "").split())
        if not name:
            msg = "Enter your name to join this auction"
            raise forms.ValidationError(msg)
        return name

    def name_parts(self):
        """Two words are a first and last name; anything else is all first name."""
        name = self.cleaned_data["name"]
        words = name.split(" ")
        if len(words) == 2:
            return words[0][:150], words[1][:150]
        return name[:150], ""


class PickupLocationForm(forms.ModelForm):
    MAIL_CHOICES = [
        (False, "This is an in-person pickup location"),
        (True, "Lots will be mailed (or emailed) to the winner"),
    ]
    mail_or_not = forms.ChoiceField(
        choices=MAIL_CHOICES,
        widget=forms.RadioSelect,
        label="",
        help_text="It's up to you to calculate any shipping charges after the auction ends",
        required=False,
    )

    class Meta:
        model = PickupLocation
        exclude = [
            "user",
            "latitude",
            "longitude",
            "is_default",
            "pickup_location_contact_name",
            "pickup_location_contact_phone",
            "pickup_location_contact_email",
        ]
        widgets = {
            "pickup_time": DateTimePickerInput(),
            "second_pickup_time": DateTimePickerInput(),
            "description": forms.Textarea,
            "auction": forms.HiddenInput,
        }

    def __init__(self, user, auction, *args, **kwargs):
        timezone.activate(kwargs.pop("user_timezone"))
        self.is_edit_form = kwargs.pop("is_edit_form")
        self.pickup_location = kwargs.pop("pickup_location")
        super().__init__(*args, **kwargs)
        self.user = user
        self.auction = auction
        self.fields["description"].widget.attrs["rows"] = 3
        show_name_contact_fields = True
        if self.auction.all_location_count < 2:
            show_name_contact_fields = False
        if self.auction.all_location_count > 0 and not self.is_edit_form:
            show_name_contact_fields = True
        if not show_name_contact_fields:
            self.fields["name"].widget = forms.HiddenInput()
            self.fields["contact_person"].widget = forms.HiddenInput()
        if not self.auction.multi_location:
            # Single-location auctions hide the second pickup time.
            self.fields["second_pickup_time"].widget = forms.HiddenInput()
        self.fields["mail_or_not"].initial = "False"
        if self.instance.pk:
            if self.instance.pickup_by_mail:
                self.fields["mail_or_not"].initial = "True"
        if not self.auction.is_online:
            # hide several fields for in-person auctions
            self.fields["mail_or_not"].widget = forms.HiddenInput()
            self.fields["users_must_coordinate_pickup"].widget = forms.HiddenInput()
            self.fields["pickup_time"].widget = forms.HiddenInput()
            self.fields[
                "description"
            ].help_text = "Directions or notes about this location.  This text will be shown to users."

        self.fields["contact_person"].queryset = self.auction.auction_admins_qs
        self.fields["contact_person"].label_from_instance = lambda obj: f"{obj.name}"
        delete_button_html = ""
        if self.is_edit_form:
            delete_button_html = f"<a href='{reverse('delete_pickup', kwargs={'pk': self.pickup_location.pk})}' class='btn btn-danger ms-2'>Delete this location</a>"
        self.helper = FormHelper()
        self.helper.form_method = "post"
        self.helper.form_id = "location-form"
        self.helper.form_class = "form"
        self.helper.form_tag = True
        self.fields["auction"].initial = auction
        self.helper.layout = Layout(
            "mail_or_not",
            Div(
                Div(
                    Div(
                        "name",
                        css_class="col-md-6",
                    ),
                    Div(
                        "contact_person",
                        css_class="col-md-6",
                    ),
                    css_class="row",
                ),
                "auction",
                Div(
                    Div(
                        "users_must_coordinate_pickup",
                        css_class="col-md-4",
                    ),
                    Div(
                        "pickup_time",
                        css_class="col-md-4",
                    ),
                    Div(
                        "second_pickup_time",
                        css_class="col-md-4",
                    ),
                    css_class="row",
                ),
                "address",
                "location_coordinates",
                Div(
                    HTML(
                        "The pin on the map must be at the <span class='text-warning'>exact location of the pickup location!</span><br><small>People will get directions based on this pin, and will get lost if it's not in the right place</small>"
                    ),
                ),
                css_id="non-mail",
            ),
            "description",
            HTML(f"{delete_button_html}"),
            Submit("submit", "Save", css_class="bg-success ms-2"),
        )

    def clean(self):
        cleaned_data = super().clean()
        # The auction the view passed, not the posted hidden field: the views save to self.auction, and
        # a posted blank or other auction counted the wrong mail locations.
        auction = self.auction
        if auction:
            if not auction.permission_check(self.user):
                self.add_error("auction", "You can only add pickup locations to your own auctions")
        if cleaned_data.get("mail_or_not") == "False":
            if not cleaned_data.get("location_coordinates"):
                self.add_error("address", "Search here to set the location on the map below")
        else:
            existing_mail_locations = (
                PickupLocation.objects.exclude(pk=self.instance.pk).filter(auction=auction, pickup_by_mail=True).count()
            )
            if existing_mail_locations:
                self.add_error("mail_or_not", "You can't have more than one mail location")
        return cleaned_data


class NewFileWinsInput(forms.ClearableFileInput):
    """A file input whose "clear" box never fights a new upload: picking a new file replaces the old one,
    where Django's own widget refuses the form with "contradiction"."""

    def value_from_datadict(self, data, files, name):
        value = super().value_from_datadict(data, files, name)
        if value is forms.widgets.FILE_INPUT_CONTRADICTION:
            return files.get(name)
        return value


class CreateImageForm(forms.ModelForm):
    class Meta:
        model = LotImage
        fields = [
            "image",
            "url",
            "image_source",
            "caption",
        ]
        exclude = [
            "is_primary",
            "lot_number",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["image"].help_text = (
            "Select an image to upload, or paste one from your clipboard (Ctrl+V) anywhere on this "
            "page.  Only upload photos you took yourself, or that you have permission to use."
        )
        # accept="image/*" lets the app's WebView offer the camera; no `capture`, so the library stays.
        self.fields["image"].widget = NewFileWinsInput(attrs={"accept": "image/*"})
        self.helper = FormHelper()
        self.helper.form_method = "post"
        self.helper.form_id = "auction-form"
        self.helper.form_class = "form"
        self.helper.form_tag = True
        self.helper.layout = Layout(
            "image",
            HTML(
                '<div id="pasted-image-preview" class="d-none mb-3">'
                '<img src="" alt="Preview of selected image" class="img-thumbnail" style="max-height: 200px;">'
                '<div class="text-muted small">Click Save to upload this image</div>'
                "</div>"
            ),
            "url",
            Div(
                Div(
                    "image_source",
                    css_class="col-md-4",
                ),
                Div(
                    "caption",
                    css_class="col-md-8",
                ),
                css_class="row",
            ),
            Submit("submit", "Save", css_class="create-update-image btn-success"),
        )

    def clean_url(self):
        """Validate that the URL points to an image"""
        url = self.cleaned_data.get("url")
        if not url:
            return url
        return validate_image_url(url, fetch=url != (self.instance.url if self.instance.pk else None))

    def clean_image(self):
        """Fully decode a new upload so a broken image is a field error rather than a 500 (ImageField only
        checks headers).
        """
        return clean_new_image_upload(self.cleaned_data.get("image"))

    def clean(self):
        cleaned_data = super().clean()
        image = cleaned_data.get("image")
        url = cleaned_data.get("url")
        if not image and not url:
            if self.errors:
                # The upload or the link was refused above, and says why.
                return cleaned_data
            if self.data.get("image-clear"):
                msg = "A lot image needs a photo or a link. To remove this one, delete it from the lot."
            else:
                msg = "No photo reached us. Pick the photo again, or paste a link to one."
            self.add_error("image", msg)
        return cleaned_data


class CreateAuctionForm(forms.ModelForm):
    """Simplified form with just date, online, and name fields"""

    is_online = forms.BooleanField(required=False, widget=forms.HiddenInput())
    cloned_from = forms.CharField(required=False, widget=forms.HiddenInput())

    class Meta:
        model = Auction
        fields = [
            "date_start",
            "title",
        ]
        widgets = {
            "date_start": DateTimePickerInput(),
            # 'is_online': HiddenInput(),
        }

    def __init__(self, *args, **kwargs):
        self.user = kwargs.pop("user")
        self.auction = None  # # the Auction to clone from
        self.cloned_from = kwargs.pop("cloned_from")  # slug only at this point
        timezone.activate(kwargs.pop("user_timezone"))
        super().__init__(*args, **kwargs)

        last_auction = "the last auction I created"
        last_auction_tooltip = (
            "You haven't created any auctions on this site yet. Once you have, you can easily reuse rules!"
        )
        last_auction_state = "disabled"  # class of the copy my last auction button
        self.auction = None
        if self.cloned_from:
            # Only an auction this user created.
            self.auction = Auction.objects.exclude(is_deleted=True).filter(slug=self.cloned_from).first()
            if self.auction:
                if not self.auction.permission_check(self.user):
                    self.auction = None
        if not self.auction:
            # No ?copy, or not theirs.
            self.auction = auction_to_copy(self.user)
        if self.auction:
            self.fields["cloned_from"].initial = str(self.auction.slug)
            last_auction = str(self.auction)
            last_auction_tooltip = "Same rules and locations, but with new dates and users."
            last_auction_state = ""
            self._seed_picker_time_from(self.auction)

        if self.instance.pk:
            # editing existing auction
            logger.debug("wait, no, we should never get here!!!")
        self.helper = FormHelper()
        self.helper.form_method = "post"
        self.helper.form_id = "auction-form"
        self.helper.form_class = "form"
        self.helper.form_tag = True
        # ?copy= names an auction this user may copy: copying it is then the only choice offered.
        copy_only = bool(
            self.cloned_from and self.auction and str(self.auction.slug).lower() == self.cloned_from.lower()
        )
        type_choices = [
            HTML("<div id='auction_type_fields'><h5>What kind of auction is this?</h5>"),
            Submit(
                "online",
                "Create online auction",
                css_id="auction-online",
                css_class="submit-button create-auction bg-success text-dark",
            ),
            Div(
                HTML(
                    "<span class='text-muted'><ul><li>An auction where bidding ends automatically at a specified time.</li><li>Users will create an account on this site to join your auction.</li><li>Lots will be brought to one or more locations for exchange after bidding ends.</li></span>"
                ),
            ),
            Submit(
                "offline",
                value="Create in-person auction",
                css_id="auction-offline",
                css_class="submit-button bg-success text-dark",
            ),
            Div(
                HTML(
                    "<span class='text-muted'><ul><li>You or your auctioneer will manually set the winners of lots.</li><li>All lots will be brought to your auction's location before bidding starts.</li></ul></span></div>"
                ),
            ),
        ]
        self.helper.layout = Layout(
            "is_online",
            "cloned_from",
            "date_start",
            "title",
            *([] if copy_only else type_choices),
            Submit(
                "clone",
                "Copy " + last_auction,
                css_id="auction-copy",
                css_class="submit-button btn-info " + last_auction_state,
            ),
            Div(
                HTML("<span class='text-muted'><ul><li>" + last_auction_tooltip + "</li></ul></span>"),
            ),
        )

    def _seed_picker_time_from(self, auction):
        """Open the date picker today at *auction*'s start time. ``viewDate`` sets the opening moment,
        ``selectDay`` keeps its time, and ``useCurrent: false`` leaves the field blank until a day is picked.
        """
        if not auction.date_start:
            return
        start = timezone.localtime(auction.date_start)
        seed = timezone.localtime(timezone.now()).replace(hour=start.hour, minute=start.minute, second=0, microsecond=0)
        self.fields["date_start"].widget = DateTimePickerInput(
            options={"useCurrent": False, "viewDate": seed.strftime("%Y-%m-%dT%H:%M:%S")}
        )


class AuctionEditForm(forms.ModelForm):
    """Make changes to an auction"""

    #: Labels the rules page shows in place of the model's verbose names. The help guides name rules by
    #: these (``help_tags.rule``), so a rename here is a rename there.
    LABELS = {
        "winning_bid_percent_to_club": "Club cut",
        "winning_bid_percent_to_club_for_club_members": "Alternate club cut",
        "date_start": "Bidding opens",
        "date_end": "Bidding ends",
        "email_users_when_invoices_ready": "Invoice notifications",
        "user_cut": "User cut",
        "club": "Club",
    }

    user_cut = forms.IntegerField(required=False, help_text="This plus the club cut must be 100%")
    # Labelled with the count in __init__, and hidden when nobody is waiting. AuctionUpdate.form_valid acts
    # on it only once "only approved sellers" is off: turning that off never lets anyone in by itself.
    let_waiting_sellers_sell = forms.BooleanField(required=False)
    # The count the admin saw; a different count at save time lets nobody in.
    waiting_sellers_seen = forms.IntegerField(required=False, widget=HiddenInput())

    #: One-off actions, not settings: no history, no palette setting, no help-guide rule.
    ACTIONS = ("let_waiting_sellers_sell", "waiting_sellers_seen")

    @cached_property
    def changed_data(self):
        return [name for name in super().changed_data if name not in self.ACTIONS]

    club_member_cut = forms.IntegerField(
        required=False,
        help_text="This plus the alternate club cut must be 100%",
        label="Alternate user cut",
    )
    club = forms.ModelChoiceField(
        queryset=Club.objects.none(),
        required=False,
        empty_label="None",
        help_text="Associate this auction with a club.",
    )

    class Meta:
        model = Auction
        fields = [
            "summernote_description",
            "lot_entry_fee",
            "registration_fee",
            "unsold_lot_fee",
            "winning_bid_percent_to_club",
            "date_start",
            "date_end",
            "lot_submission_start_date",
            "lot_submission_end_date",
            "promote_this_auction",
            "max_lots_per_user",
            "allow_additional_lots_as_donation",
            "email_users_when_invoices_ready",
            "post_auction_survey",
            "add_membership_fee_to_invoices_for_expired_members",
            "send_club_welcome_letter",
            "pre_register_lot_discount_percent",
            "only_approved_sellers",
            "only_approved_bidders",
            "invoice_payment_instructions",
            "invoice_rounding",
            "only_whole_dollar_bids",
            "minimum_bid",
            "alternate_split_mode",
            "winning_bid_percent_to_club_for_club_members",
            "lot_entry_fee_for_club_members",
            "registration_fee_for_club_members",
            "alternative_split_label",
            "club_member_discount",
            "force_donation_threshold",
            "require_phone_number",
            "tax",
            "online_bidding",
            "date_online_bidding_ends",
            "date_online_bidding_starts",
            "allow_deleting_bids",
            "auto_add_images",
            "message_users_when_lots_sell",
            "copy_users_when_copying_this_auction",
            "use_seller_dash_lot_numbering",
            "enable_online_payments",
            "enable_square_payments",
            "club",
            "manage_users_through_club",
            "allow_self_checkin",
        ]
        widgets = {
            "date_start": DateTimePickerInput(),
            "date_end": DateTimePickerInput(),
            "lot_submission_start_date": DateTimePickerInput(),
            "lot_submission_end_date": DateTimePickerInput(),
            "date_online_bidding_ends": DateTimePickerInput(),
            "date_online_bidding_starts": DateTimePickerInput(),
            "summernote_description": SummernoteWidget(),
        }

    def __init__(self, *args, **kwargs):
        self.user = kwargs.pop("user")
        self.cloned_from = kwargs.pop("cloned_from")
        timezone.activate(kwargs.pop("user_timezone"))
        super().__init__(*args, **kwargs)
        # self.fields["summernote_description"].widget.attrs = {"rows": 10}
        for name, label in self.LABELS.items():
            self.fields[name].label = label
        self.fields[
            "email_users_when_invoices_ready"
        ].help_text = "Send an email to users when their invoice is ready or paid"
        self.fields["alternative_split_label"].widget.attrs = {"placeholder": "Club Member"}
        # A percent: 150 would have charged more tax than the lots cost.
        limit_number_field(self.fields["tax"], max_value=100)
        # Hidden by JS without a club; don't block submission.
        self.fields["club_member_discount"].required = False
        # Blank means no fee; clean() coerces to 0 (NOT NULL).
        self.fields["registration_fee"].required = False
        self.fields["registration_fee_for_club_members"].required = False
        self.fields["invoice_payment_instructions"].widget.attrs = {"placeholder": "Send money to paypal.me/yourpaypal"}

        # Clubs where the user has admin, edit or manage_auctions permission.
        if self.user.is_superuser:
            permitted_club_ids = list(Club.objects.values_list("pk", flat=True))
        else:
            permitted_club_ids = list(
                ClubMember.objects.filter(
                    user=self.user,
                    is_deleted=False,
                )
                .filter(Q(permission_admin=True) | Q(permission_edit_club=True) | Q(permission_manage_auctions=True))
                .values_list("club_id", flat=True)
            )
        # Always include the saved club.
        club_id_set = set(permitted_club_ids)
        if self.instance and self.instance.pk and self.instance.club_id:
            club_id_set.add(self.instance.club_id)
        self.fields["club"].queryset = Club.objects.filter(pk__in=club_id_set).order_by("name")
        self.fields["club"].initial = self.instance.club if (self.instance and self.instance.pk) else None
        single_club = get_single_club(create=False)
        self.single_club_mode = bool(getattr(settings, "SINGLE_CLUB_MODE", False) and single_club)
        if self.single_club_mode:
            # One club site-wide: hide the picker, pin the auction, drop the "Off" option.
            self.fields["club"].queryset = Club.objects.filter(pk=single_club.pk)
            self.fields["club"].initial = single_club
            self.fields["club"].widget = forms.HiddenInput()
            self.fields["copy_users_when_copying_this_auction"].widget = forms.HiddenInput()
            self.fields["manage_users_through_club"].choices = [
                choice for choice in Auction.MANAGE_USERS_CHOICES if choice[0]
            ]
            self.fields["manage_users_through_club"].label = "Manage participants through the club"
            if not (self.instance.pk and self.instance.manage_users_through_club):
                self.fields["manage_users_through_club"].initial = SINGLE_CLUB_DEFAULT_MANAGE_MODE

        # Payment accounts: the club's sellers for club auctions, else the creator's.
        club = self.instance.club if (self.instance and self.instance.pk) else None
        effective_creator = self.instance.created_by if (self.instance and self.instance.created_by) else self.user

        if club:
            paypal_seller = club.effective_paypal_seller
            square_seller = club.effective_square_seller
            uses_site_paypal = club.uses_site_paypal
        else:
            paypal_seller = PayPalSeller.objects.filter(user=effective_creator).first()
            square_seller = SquareSeller.objects.filter(user=effective_creator).first()
            uses_site_paypal = bool(
                effective_creator
                and effective_creator.is_superuser
                and settings.PAYPAL_CLIENT_ID
                and settings.PAYPAL_SECRET
            )

        if club:
            # Club auctions use club payment settings.
            self.fields["enable_online_payments"].widget = forms.HiddenInput()
            self.fields["enable_square_payments"].widget = forms.HiddenInput()
        else:
            if paypal_seller:
                self.fields["enable_online_payments"].help_text = format_html(
                    "{}<br>Payments sent to {}", self.fields["enable_online_payments"].help_text, paypal_seller
                )
            elif uses_site_paypal:
                self.fields["enable_online_payments"].help_text += "<br>Payments go to the site's PayPal account"
            else:
                # Hide the field if no PayPal route is configured.
                self.fields["enable_online_payments"].widget = forms.HiddenInput()

            if square_seller:
                self.fields["enable_square_payments"].help_text = format_html(
                    "{}<br>Payments sent to {}", self.fields["enable_square_payments"].help_text, square_seller
                )
            else:
                # Square requires an actual linked seller record (no site fallback).
                self.fields["enable_square_payments"].widget = forms.HiddenInput()

        # Shown and hidden by JS by club; server validation rejects enabling without a club.
        if self.instance.pk and self.instance.manage_users_through_club:
            # Club-managed: members come from the club, not a copy.
            self.fields["copy_users_when_copying_this_auction"].widget = forms.HiddenInput()
            has_activity = (
                Lot.objects.filter(auction=self.instance, is_deleted=False).exists()
                or Invoice.objects.filter(auction=self.instance).exists()
            )
            if has_activity:
                # Locked once lots or invoices exist.
                self.fields["manage_users_through_club"].disabled = True
                self.fields["manage_users_through_club"].help_text = "Cannot be changed once lots or invoices exist."
                self.fields["club"].disabled = True
                self.fields[
                    "club"
                ].help_text = "Cannot be changed while lots or invoices exist in a club-managed auction."
            else:
                # No activity yet — allow toggling off or changing the club
                self.fields[
                    "manage_users_through_club"
                ].help_text = "Changing this will delete all existing participant records for this auction."
        else:
            # Membership fee only applies when club-managed mode is enabled
            self.fields["add_membership_fee_to_invoices_for_expired_members"].widget = forms.HiddenInput()
        # Only a club-managed auction adds people to the club; shown and hidden by JS with that choice.
        self.fields["send_club_welcome_letter"].required = False
        self.fields["send_club_welcome_letter"].help_text = welcome_letter_help(
            self.instance.club if self.instance.club_id else None,
            self.fields["send_club_welcome_letter"],
            "Off",
            prefix="To people this auction adds to the club.",
        )
        # clean_manage_users_through_club rejects enabling on non-empty auctions.
        if self.instance.is_online and not self.single_club_mode:
            # Check-in mode is in-person only, except single-club mode, which defaults to it.
            self.fields["manage_users_through_club"].choices = [
                choice for choice in self.fields["manage_users_through_club"].choices if choice[0] != "checkin"
            ]
            self.fields[
                "lot_submission_end_date"
            ].help_text = "This should be 1-24 hours before the end of your auction"
            self.fields["online_bidding"].widget = forms.HiddenInput()
            self.fields["message_users_when_lots_sell"].widget = forms.HiddenInput()
            self.fields["pre_register_lot_discount_percent"].widget = forms.HiddenInput()
            self.fields["date_online_bidding_starts"].widget = forms.HiddenInput()
            self.fields["date_online_bidding_ends"].widget = forms.HiddenInput()
        else:
            # self.fields["only_approved_bidders"].widget = forms.HiddenInput()
            self.fields["unsold_lot_fee"].help_text += ".  Only applies to lots you end unsold"
            self.fields["online_bidding"].help_text = "Most auctions should leave this off, it confuses people"
            self.fields[
                "date_end"
            ].help_text = "You should probably leave this blank so that you can manually set winners. This field has been indefinitely set to hidden - see https://github.com/iragm/fishauctions/issues/116"
            self.fields["date_end"].widget = forms.HiddenInput()
            self.fields[
                "lot_submission_end_date"
            ].help_text = "This should probably be before bidding starts.  Admins (you) can add more lots at any time, this only restricts users."
            self.fields[
                "email_users_when_invoices_ready"
            ].help_text = "Email users a link to view their invoice.  Only works if you enter the user's email address when adding them to your auction"
        self.fields["date_start"].help_text = "When the auction actually starts"
        self.fields["user_cut"].initial = 100 - self.instance.winning_bid_percent_to_club
        self.fields["club_member_cut"].initial = 100 - self.instance.winning_bid_percent_to_club_for_club_members

        # Currency from the auction creator when editing, else the current user.
        if self.instance and self.instance.pk and self.instance.created_by:
            # Editing an existing auction - use the auction creator's currency
            currency = self.instance.created_by.userdata.currency
        elif self.user and hasattr(self.user, "userdata"):
            # Creating a new auction - use the current user's currency
            currency = self.user.userdata.currency
        else:
            # Fallback to USD
            currency = "USD"
        currency_symbol = get_currency_symbol(currency)

        self.waiting_sellers = self.instance.cannot_sell_count if self.instance.pk else 0
        self.fields["waiting_sellers_seen"].initial = self.waiting_sellers
        if self.waiting_sellers:
            people = "person" if self.waiting_sellers == 1 else "people"
            self.fields[
                "let_waiting_sellers_sell"
            ].label = f"Let the {self.waiting_sellers} {people} who can't sell add lots"
        else:
            self.fields["let_waiting_sellers_sell"].widget = HiddenInput()

        self.helper = auction_form_layout.build_layout(self, currency_symbol)

    @property
    def advanced_fields(self):
        """The fields the layout puts behind the Advanced disclosure."""
        return [name for name in self.fields if name not in auction_form_layout.ESSENTIAL_FIELDS]

    @property
    def advanced_open(self):
        """Whether Advanced renders open (auctions/auction_form_layout.py). Read at render time."""
        advanced = self.advanced_fields
        if any(name in advanced for name in self.errors):
            return True
        if auction_form_layout.advanced_fields_in_use(self.instance, advanced):
            return True
        if self.waiting_sellers:
            # The box that lets them in sits next to "only approved sellers", in Advanced.
            return True
        # Experienced organizers get it open.
        user = self.user or getattr(self.instance, "created_by", None)
        return bool(user and hasattr(user, "userdata") and user.userdata.is_experienced)

    def clean(self):
        cleaned_data = super().clean()
        use_seller_dash_lot_numbering = cleaned_data.get("use_seller_dash_lot_numbering")
        existing_instance = self.instance

        # Blank fees become 0.
        for fee_field in ("registration_fee", "registration_fee_for_club_members"):
            cleaned_data[fee_field] = cleaned_data.get(fee_field) or 0

        # With a club, payments follow club settings.
        single_club = get_single_club(create=False)
        if getattr(settings, "SINGLE_CLUB_MODE", False) and single_club:
            cleaned_data["club"] = single_club
            cleaned_data["copy_users_when_copying_this_auction"] = False
            # Participant management can't be turned off in single club mode.
            if not cleaned_data.get("manage_users_through_club"):
                cleaned_data["manage_users_through_club"] = (
                    self.instance.manage_users_through_club or SINGLE_CLUB_DEFAULT_MANAGE_MODE
                )
        if cleaned_data.get("club"):
            cleaned_data["enable_online_payments"] = False
            cleaned_data["enable_square_payments"] = False
            cleaned_data["club_member_discount"] = cleaned_data.get("club_member_discount") or 0
        else:
            # The club member discount only applies to paid club members
            cleaned_data["club_member_discount"] = 0
        if cleaned_data.get("alternate_split_mode") == "club_member":
            if not cleaned_data.get("club"):
                self.add_error(
                    "alternate_split_mode",
                    "Associate this auction with a club to use the club member discount.",
                )
            else:
                # The label is hidden; the alternate split is always club members here.
                cleaned_data["alternative_split_label"] = "Club member"

        if existing_instance and existing_instance.pk:
            if use_seller_dash_lot_numbering is not existing_instance.use_seller_dash_lot_numbering:
                if existing_instance.admin_checklist_lots_added:
                    self.add_error(
                        "use_seller_dash_lot_numbering", "This option cannot be changed after lots have been added."
                    )
        if cleaned_data.get("promote_this_auction"):
            problem = promotion_problem(existing_instance, cleaned_data.get("summernote_description"))
            if problem:
                self.add_error("promote_this_auction", problem)
        if cleaned_data.get("only_whole_dollar_bids"):
            minimum_bid = cleaned_data.get("minimum_bid")
            if minimum_bid is not None and minimum_bid != minimum_bid.to_integral_value():
                is_toggling_to_whole_dollar = (
                    bool(existing_instance and existing_instance.pk)
                    and not existing_instance.only_whole_dollar_bids
                    and cleaned_data.get("only_whole_dollar_bids")
                )
                if is_toggling_to_whole_dollar:
                    cleaned_data["minimum_bid"] = round_to_whole_dollar(minimum_bid)
                else:
                    self.add_error("minimum_bid", "This auction only allows whole dollar amounts.")
        if cleaned_data.get("add_membership_fee_to_invoices_for_expired_members") and not cleaned_data.get("club"):
            self.add_error(
                "add_membership_fee_to_invoices_for_expired_members",
                "Associate this auction with a club before enabling membership fees.",
            )
        return cleaned_data

    def clean_date_end(self):
        """Less than an hour away gives bidders no warning, and lots only follow a move made before then."""
        date_end = self.cleaned_data.get("date_end")
        if (
            date_end
            and "date_end" in self.changed_data
            and self.instance.is_online
            and date_end < timezone.now() + datetime.timedelta(hours=1)
        ):
            msg = "Bidding has to end at least an hour from now."
            raise forms.ValidationError(msg)
        return date_end

    def full_clean(self):
        """Say why ``manage_users_through_club`` was refused, by the choice that was: the field's one
        ``invalid_choice`` message can't tell Off (not allowed on a single-club site) from check-in (not
        allowed on an online auction)."""
        super().full_clean()
        name = "manage_users_through_club"
        errors = self._errors.get(name) if self._errors else None
        if not errors or all(error.code != "invalid_choice" for error in errors.as_data()):
            return
        rejected = str(self.data.get(self.add_prefix(name)) or "")
        if not rejected and self.single_club_mode:
            message = "This site manages participants through its club, so this can't be Off."
        elif rejected == "checkin" and self.instance.is_online and not self.single_club_mode:
            message = "Check-in mode is only available for in-person auctions."
        else:
            return
        self._errors[name] = self.error_class([message])

    def clean_manage_users_through_club(self):
        target = self.cleaned_data.get("manage_users_through_club") or ""
        instance = self.instance
        currently_enabled = bool(instance and instance.pk and instance.manage_users_through_club)
        target_enabled = bool(target)
        # Check-in mode is in-person only.
        if target == "checkin" and instance and instance.is_online:
            msg = "Check-in mode is only available for in-person auctions."
            raise forms.ValidationError(msg)
        if currently_enabled and not target_enabled:
            # Allow disabling only when there are no lots or invoices
            if instance and instance.pk:
                if Lot.objects.filter(auction=instance, is_deleted=False).exists():
                    msg = "Cannot disable club-managed mode: this auction already has lots."
                    raise forms.ValidationError(msg)
                if Invoice.objects.filter(auction=instance).exists():
                    msg = "Cannot disable club-managed mode: this auction already has invoices."
                    raise forms.ValidationError(msg)
        if target_enabled and not currently_enabled:
            club = self.cleaned_data.get("club") or (instance.club if instance and instance.pk else None)
            if not club:
                msg = "Associate this auction with a club before enabling this option."
                raise forms.ValidationError(msg)
            # Switching this on copies the club's whole roster (names, emails, phones) into the auction.
            from auctions.views.base import check_club_permission

            # permission_admin is a wildcard in check_club_permission.
            if not check_club_permission(self.user, club, "permission_manage_auctions"):
                msg = f"Only {club} admins and auction managers can manage participants through the club."
                raise forms.ValidationError(msg)
            if instance and instance.pk:
                if Lot.objects.filter(auction=instance, is_deleted=False).exists():
                    msg = "This auction already has lots. Club-managed mode can only be enabled on an empty auction."
                    raise forms.ValidationError(msg)
                if Invoice.objects.filter(auction=instance).exists():
                    msg = (
                        "This auction already has invoices. Club-managed mode can only be enabled on an empty auction."
                    )
                    raise forms.ValidationError(msg)
        return target

    @staticmethod
    def _rebuild_auctiontos_from_club(auction, bidding_allowed_override=None):
        """Recreate AuctionTOS rows from club members. ``bidding_allowed_override=False`` disables bidding
        (check-in mode); None uses each member's setting.
        """
        old_rows = AuctionTOS.objects.filter(auction=auction)
        # Who joined stays joined: that's what keeps an unpromoted auction in their lists (auction_listing).
        joined_users = {
            user_id: (confirm, second_confirm)
            for user_id, confirm, second_confirm in old_rows.filter(user__isnull=False)
            .exclude(manually_added=True)
            .values_list("user_id", "confirm_email_sent", "second_confirm_email_sent")
        }
        old_rows.delete()
        default_location = PickupLocation.objects.filter(auction=auction).order_by("-is_default", "pk").first()
        if default_location and auction.club_id:
            club_members = ClubMember.objects.filter(club_id=auction.club_id, is_deleted=False).order_by(
                "createdon", "pk"
            )
            for club_member in club_members:
                if not club_member.bidder_number:
                    club_member.generate_bidder_number(save=True)
                bidding = club_member.bidding_allowed if bidding_allowed_override is None else bidding_allowed_override
                AuctionTOS.objects.create(
                    user=club_member.user,
                    auction=auction,
                    pickup_location=default_location,
                    clubmember=club_member,
                    bidder_number=club_member.bidder_number,
                    bidding_allowed=bidding,
                    selling_allowed=club_member.selling_allowed,
                    is_club_member=(auction.alternate_split_mode == "club_member" and club_member.is_paid_member),
                    name=club_member.name or "",
                    email=club_member.email or "",
                    phone_number=club_member.phone_number or "",
                    address=club_member.address or "",
                    manually_added=club_member.user_id not in joined_users,
                    # A joined row's emails aren't sent twice.
                    confirm_email_sent=joined_users.get(club_member.user_id, (False, False))[0],
                    second_confirm_email_sent=joined_users.get(club_member.user_id, (False, False))[1],
                    # At the first location: someone in an auction with several picks theirs on joining.
                    pickup_location_confirmed=not auction.multi_location,
                )

    def save(self, commit=True):
        from django.db import transaction as db_transaction

        was_only_whole_dollar_bids = bool(
            self.initial.get("only_whole_dollar_bids", self.instance.only_whole_dollar_bids)
        )
        # self.initial holds the original DB values; self.instance already has the POST.
        old_manage_value = self.initial.get("manage_users_through_club") or ""
        was_managed_through_club = bool(old_manage_value)
        was_manage_all = old_manage_value == "all"
        target_manage_value = self.cleaned_data.get("manage_users_through_club") or ""
        target_managed_through_club = bool(target_manage_value)
        target_manage_all = target_manage_value == "all"
        # The old club pk.
        was_club_id = self.initial.get("club")
        target_club = self.cleaned_data.get("club")
        target_club_id = target_club.pk if target_club else None

        enabling_club_management = (
            commit and self.instance.pk and not was_managed_through_club and target_managed_through_club
        )
        disabling_club_management = (
            commit and self.instance.pk and was_managed_through_club and not target_managed_through_club
        )
        club_changed_while_managed = (
            commit
            and self.instance.pk
            and was_managed_through_club
            and target_managed_through_club
            and target_club_id != was_club_id
        )
        # Rebuild when switching to "all".
        switching_to_all = (
            commit
            and self.instance.pk
            and was_managed_through_club
            and target_manage_all
            and not was_manage_all
            and not club_changed_while_managed
        )
        # Switching from "all" → "checkin": clear auto-added TOS records
        switching_to_checkin = (
            commit
            and self.instance.pk
            and was_managed_through_club
            and target_managed_through_club
            and not target_manage_all
            and was_manage_all
            and not club_changed_while_managed
        )

        if enabling_club_management:
            with db_transaction.atomic():
                locked = Auction.objects.select_for_update().get(pk=self.instance.pk)
                if Lot.objects.filter(auction=locked, is_deleted=False).exists():
                    msg = "Cannot enable club-managed mode: lots were added while the form was open."
                    raise forms.ValidationError(msg)
                if Invoice.objects.filter(auction=locked).exists():
                    msg = "Cannot enable club-managed mode: invoices were added while the form was open."
                    raise forms.ValidationError(msg)
                auction = super().save(commit=commit)
                if target_manage_all:
                    self._rebuild_auctiontos_from_club(auction)
                else:
                    # Check-in: all members, bidding off until they check in.
                    self._rebuild_auctiontos_from_club(auction, bidding_allowed_override=False)
        elif disabling_club_management:
            with db_transaction.atomic():
                locked = Auction.objects.select_for_update().get(pk=self.instance.pk)
                if Lot.objects.filter(auction=locked, is_deleted=False).exists():
                    msg = "Cannot disable club-managed mode: lots were added while the form was open."
                    raise forms.ValidationError(msg)
                if Invoice.objects.filter(auction=locked).exists():
                    msg = "Cannot disable club-managed mode: invoices were added while the form was open."
                    raise forms.ValidationError(msg)
                # Clear all AuctionTOS since club-managed mode is being turned off
                AuctionTOS.objects.filter(auction=locked).delete()
                auction = super().save(commit=commit)
        elif club_changed_while_managed:
            with db_transaction.atomic():
                locked = Auction.objects.select_for_update().get(pk=self.instance.pk)
                if Lot.objects.filter(auction=locked, is_deleted=False).exists():
                    msg = "Cannot change the club while lots exist in a club-managed auction."
                    raise forms.ValidationError(msg)
                if Invoice.objects.filter(auction=locked).exists():
                    msg = "Cannot change the club while invoices exist in a club-managed auction."
                    raise forms.ValidationError(msg)
                auction = super().save(commit=commit)
                if target_manage_all:
                    self._rebuild_auctiontos_from_club(auction)
                else:
                    self._rebuild_auctiontos_from_club(auction, bidding_allowed_override=False)
        elif switching_to_all:
            with db_transaction.atomic():
                locked = Auction.objects.select_for_update().get(pk=self.instance.pk)
                auction = super().save(commit=commit)
                self._rebuild_auctiontos_from_club(auction)
        elif switching_to_checkin:
            with db_transaction.atomic():
                locked = Auction.objects.select_for_update().get(pk=self.instance.pk)
                auction = super().save(commit=commit)
                # All members, bidding off.
                self._rebuild_auctiontos_from_club(auction, bidding_allowed_override=False)
        else:
            auction = super().save(commit=commit)
        if commit and not was_only_whole_dollar_bids and auction.only_whole_dollar_bids:
            lots = Lot.objects.exclude(is_deleted=True).filter(auction=auction)
            lots_to_update = []
            for lot in lots:
                lot_changed = False
                for field_name in ("reserve_price", "buy_now_price", "winning_price"):
                    value = getattr(lot, field_name)
                    if value is None:
                        continue
                    # An unmigrated int column reads back as int (0437 repairs it).
                    if not isinstance(value, Decimal):
                        value = Decimal(str(value))
                    if value != value.to_integral_value():
                        setattr(lot, field_name, round_to_whole_dollar(value))
                        lot_changed = True
                if lot_changed:
                    lots_to_update.append(lot)
            if lots_to_update:
                Lot.objects.bulk_update(lots_to_update, ["reserve_price", "buy_now_price", "winning_price"])
        if (
            commit
            and auction.alternate_split_mode == "club_member"
            and (self.initial.get("alternate_split_mode") or "") != "club_member"
        ):
            # Automatic club member mode: sync the flag for current participants.
            for tos in AuctionTOS.objects.filter(auction=auction).select_related("clubmember", "user"):
                tos.update_alternate_split_from_membership()
        return auction


class AuctionCustomFieldsForm(forms.ModelForm):
    #: As ``AuctionEditForm.LABELS``.
    LABELS = {"custom_field_1": "Use custom text field"}

    class Meta:
        model = Auction
        fields = [
            "allow_bulk_adding_lots",
            "reserve_price",
            "buy_now",
            "use_categories",
            "use_scientific_name",
            "use_quantity_field",
            "use_donation_field",
            "use_i_bred_this_fish_field",
            "use_reference_link",
            "use_description",
            "custom_field_1",
            "custom_field_1_name",
            "use_custom_checkbox_field",
            "custom_checkbox_name",
            "use_custom_dropdown_field",
            "custom_dropdown_name",
            "use_custom_random_field",
            "custom_random_name",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.helper = FormHelper()
        self.helper.form_method = "post"
        self.helper.form_id = "auction-custom-fields-form"
        self.helper.form_class = "form"
        self.helper.form_tag = True
        for name, label in self.LABELS.items():
            self.fields[name].label = label
        self.helper.layout = Layout(
            HTML("""<h4>Custom fields</h4>Control what information your users can enter about lots.
                <span class='text-warning'>For advanced users only!</span>
                The default settings are recommended for most auctions<br>
                <small>If you enable more than a couple extra fields here, you should disable bulk adding lots, as too many fields in the bulk adding lots form quickly becomes overwhelming for users</small><br><br>"""),
            Div(
                Div("allow_bulk_adding_lots", css_class="col-md-4"),
                Div("reserve_price", css_class="col-md-4"),
                Div("buy_now", css_class="col-md-4"),
                Div("use_categories", css_class="col-md-4"),
                Div("use_scientific_name", css_class="col-md-4"),
                Div("use_quantity_field", css_class="col-md-4"),
                Div("use_donation_field", css_class="col-md-4"),
                Div("use_i_bred_this_fish_field", css_class="col-md-4"),
                Div("use_reference_link", css_class="col-md-4"),
                Div("use_description", css_class="col-md-4"),
                Div("custom_field_1", css_class="col-md-4"),
                Div("custom_field_1_name", css_class="col-md-4"),
                Div("use_custom_checkbox_field", css_class="col-md-4"),
                Div("custom_checkbox_name", css_class="col-md-4"),
                Div("use_custom_dropdown_field", css_class="col-md-4"),
                Div("custom_dropdown_name", css_class="col-md-4"),
                Div("use_custom_random_field", css_class="col-md-4"),
                Div("custom_random_name", css_class="col-md-4"),
                css_class="row",
            ),
            Submit("submit", "Save", css_class="btn btn-success"),
        )

    def clean(self):
        cleaned_data = super().clean()
        self.custom_dropdown_auto_disabled = False
        if cleaned_data.get("custom_field_1") == "disable":
            cleaned_data["custom_field_1_name"] = ""
        if not cleaned_data.get("use_custom_checkbox_field"):
            cleaned_data["custom_checkbox_name"] = ""
        if cleaned_data.get("use_custom_dropdown_field") == "disable":
            cleaned_data["custom_dropdown_name"] = ""
        if cleaned_data.get("use_custom_dropdown_field") != "disable":
            if not cleaned_data.get("custom_dropdown_name"):
                cleaned_data["use_custom_dropdown_field"] = "disable"
                self.custom_dropdown_auto_disabled = True
            else:
                options_count = AuctionDropdown.objects.filter(auction=self.instance).count()
                if options_count < 2:
                    cleaned_data["use_custom_dropdown_field"] = "disable"
                    self.custom_dropdown_auto_disabled = True
        self.custom_random_auto_disabled = False
        if not cleaned_data.get("use_custom_random_field"):
            cleaned_data["custom_random_name"] = ""
        elif (
            not cleaned_data.get("custom_random_name")
            or AuctionRandomOption.objects.filter(auction=self.instance).count() < 2
        ):
            cleaned_data["use_custom_random_field"] = False
            self.custom_random_auto_disabled = True
        return cleaned_data

    def save(self, commit=True):
        auction = super().save(commit=commit)
        if commit:
            # Switching it on deals every lot already here.
            auction.assign_custom_random()
        return auction


class CreateLotForm(forms.ModelForm):
    """Form for creating or updating of lots"""

    cloned_from = forms.IntegerField(required=False, widget=forms.HiddenInput())
    #: Set by lot_form.html when it fills the species in from the lot name; see
    #: species_matching.record_choice.
    species_offered = forms.IntegerField(required=False, widget=forms.HiddenInput())
    #: Set by refreshSpeciesUI() in lot_form.html when the category picker is on screen. While closed,
    #: its posted value is a leftover and gets derived; once opened, it's the user's answer.
    category_shown = forms.BooleanField(required=False, widget=forms.HiddenInput())
    #: Filled by pasting a picture onto the page (lot_form.html); added to the lot once it is saved.
    pasted_image = forms.ImageField(required=False, label="", widget=forms.FileInput(attrs={"accept": "image/*"}))

    show_payment_pickup_info = forms.BooleanField(required=False, label="Show payment/pickup info")
    AUCTION_CHOICES = [
        (True, "Yes, this lot is part of a club auction"),
        (False, "No, I'm selling this lot independently"),
    ]
    part_of_auction = forms.ChoiceField(
        choices=AUCTION_CHOICES,
        widget=forms.RadioSelect,
        label="Put into an auction?",
        required=False,
    )
    LENGTH_CHOICES = [(10, "Ends in 10 days"), (21, "Ends in 21 days")]
    run_duration = forms.ChoiceField(
        choices=LENGTH_CHOICES,
        widget=forms.RadioSelect,
        label="Posting duration",
        required=False,
    )

    class Meta:
        model = Lot
        fields = (
            "reference_link",
            "relist_if_sold",
            "relist_if_not_sold",
            "lot_name",
            "i_bred_this_fish",
            "summernote_description",
            # "description",
            "quantity",
            "reserve_price",
            "species",
            "species_category",
            "auction",
            "donation",
            "shipping_locations",
            "buy_now_price",
            "show_payment_pickup_info",
            # "promoted",
            "part_of_auction",
            "other_text",
            "local_pickup",
            "payment_paypal",
            "payment_cash",
            "payment_other",
            "payment_other_method",
            "payment_other_address",
            "run_duration",
            "custom_checkbox",
            "custom_field_1",
            "custom_dropdown",
            "image_url",
        )
        exclude = ["user", "image", "image_source"]
        widgets = {
            "summernote_description": SummernoteWidget(),
            "shipping_locations": forms.CheckboxSelectMultiple(),
            "image_url": forms.HiddenInput(),
        }

    def __init__(self, *args, **kwargs):
        self.user = kwargs.pop("user")
        self.cloned_from = kwargs.pop("cloned_from")
        self.auction = kwargs.pop("auction")
        super().__init__(*args, **kwargs)
        self.clone_source = None
        #: For lot_form.html to redo the copy's minimum bid and custom fields when the auction changes.
        self.clone_hints = None
        self.fields["auction"].queryset = self.user.userdata.available_auctions_to_submit_lots
        if self.auction:
            if self.fields["auction"].queryset.filter(pk=self.auction.pk).exists():
                self.fields["auction"].queryset = Auction.objects.exclude(is_deleted=True).filter(pk=self.auction.pk)
        elif not self.is_bound:
            # The dropdown offers only listed auctions (auction_listing); what a POST may name stays the
            # whole set, so a lot from an unpromoted auction's own page still saves.
            from .auction_listing import listed_q

            offered = listed_q(self.user) | Q(promote_this_auction=True)
            if self.instance.auction_id:
                offered |= Q(pk=self.instance.auction_id)
            self.fields["auction"].queryset = self.fields["auction"].queryset.filter(offered)
        if self.instance.pk:
            # Existing lot; run_duration is recalculated on validation.
            self.fields["run_duration"].initial = 21
            if self.instance.date_end:
                if (self.instance.date_end - self.instance.date_posted).days < 15:
                    self.fields["run_duration"].initial = 10
            self.fields["show_payment_pickup_info"].initial = False  # # overridden by JavaScript
            if self.instance.auction:
                self.fields["part_of_auction"].initial = "True"
            else:
                self.fields["part_of_auction"].initial = "False"
        else:
            if self.cloned_from:
                clone_from_lot = Lot.objects.filter(pk=self.cloned_from, is_deleted=False).first()
                # you can only clone your lots
                if user_can_clone_lot(self.user, clone_from_lot):
                    # Its values go in once the auction the copy goes into is known, below.
                    self.clone_source = clone_from_lot
                    self.fields["cloned_from"].initial = int(self.cloned_from)
            # default to making new lots part of a club auction
            self.fields["part_of_auction"].initial = "True"
            self.fields["run_duration"].initial = 10
            try:
                # Reuse the last lot's shipping and payment info.
                lastLot = (
                    Lot.objects.exclude(is_deleted=True)
                    .filter(user=self.user, auction__isnull=True)
                    .latest("date_of_last_user_edit")
                )
                self.fields["show_payment_pickup_info"].initial = False
                self.fields["shipping_locations"].initial = [
                    place[0] for place in lastLot.shipping_locations.values_list()
                ]
                self.fields["local_pickup"].initial = lastLot.local_pickup
                self.fields["other_text"].initial = lastLot.other_text
                self.fields["payment_cash"].initial = lastLot.payment_cash
                self.fields["payment_paypal"].initial = lastLot.payment_paypal
                self.fields["payment_other"].initial = lastLot.payment_other
                self.fields["payment_other_method"].initial = lastLot.payment_other_method
                self.fields["payment_other_address"].initial = lastLot.payment_other_address
            except Lot.DoesNotExist:
                self.fields["show_payment_pickup_info"].initial = True
        if self.instance.auction:
            pass
        else:
            if self.auction:
                self.fields["auction"].initial = self.auction
            else:
                try:
                    # Default to the user's last auction if it still takes lots.
                    lastUserAuction = self.user.userdata.last_auction_used
                    if lastUserAuction and lastUserAuction.lot_submission_end_date > timezone.now():
                        self.fields["auction"].initial = lastUserAuction
                except (AttributeError, TypeError, Auction.DoesNotExist):
                    pass
        selected_auction = self.instance.auction or self.auction
        part_of_auction_selected = str(self.data.get("part_of_auction", "")).lower() in {"true", "1", "on"}
        if self.is_bound and part_of_auction_selected:
            auction_pk = self.data.get("auction")
            selected_auction = self.fields["auction"].queryset.filter(pk=auction_pk).first() if auction_pk else None
        elif self.is_bound:
            selected_auction = None
        if not selected_auction and not self.is_bound:
            initial_auction = self.fields["auction"].initial
            if initial_auction and isinstance(initial_auction, Auction):
                selected_auction = initial_auction
        if self.clone_source:
            for field, value in clone_lot_values(self.clone_source, selected_auction).items():
                self.fields[field].initial = value
            self.clone_hints = clone_lot_hints(self.clone_source)
        self.fields["custom_dropdown"].widget = forms.Select(choices=[("", "---------")])
        self.fields["custom_dropdown"].required = False
        self.fields["custom_dropdown"].help_text = ""
        # Always rendered, shown and hidden by JS with the chosen auction.
        configure_species_field(self.fields, selected_auction, always_render=True, searchable=True, can_create=True)
        narrow_categories(
            self.fields["species_category"],
            selected_auction,
            keep=self.instance.species_category if self.instance.pk else None,
        )
        if selected_auction:
            self.fields["i_bred_this_fish"].label = selected_auction.i_bred_this_label
        if self.instance.pk:
            # The name its species was worked out from, so focusing the name box doesn't redo it.
            self.fields["species"].widget.attrs["data-last-query"] = self.instance.lot_name
        if selected_auction:
            apply_price_input_constraints(
                self.fields, ("reserve_price", "buy_now_price"), selected_auction.only_whole_dollar_bids
            )
            custom_dropdown_options = list(
                AuctionDropdown.objects.filter(auction=selected_auction)
                .order_by("createdon")
                .values_list("value", flat=True)
            )
            validated_dropdown_value = self.instance.custom_dropdown or self.fields["custom_dropdown"].initial or ""
            if validated_dropdown_value and validated_dropdown_value not in custom_dropdown_options:
                # Only prefill dropdown values the destination offers.
                validated_dropdown_value = ""
            if (
                selected_auction.use_custom_dropdown_field != "disable"
                and selected_auction.custom_dropdown_name
                and len(custom_dropdown_options) >= 2
            ):
                self.fields["custom_dropdown"].widget = forms.Select(
                    choices=[("", "---------")] + [(value, value) for value in custom_dropdown_options]
                )
                self.fields["custom_dropdown"].label = selected_auction.custom_dropdown_name
                self.fields["custom_dropdown"].required = selected_auction.use_custom_dropdown_field == "required"
                self.fields["custom_dropdown"].initial = validated_dropdown_value
        self.helper = FormHelper()
        self.helper.form_method = "post"
        self.helper.form_id = "lot-form"
        self.helper.form_class = "form"
        self.helper.form_tag = True
        self.helper.layout = Layout(
            "cloned_from",
            "species_offered",
            "image_url",
            Div("pasted_image", css_class="d-none"),
            Div(
                Div(
                    "part_of_auction",
                    css_class="col-md-5",
                ),
                Div(
                    "auction",
                    css_class="col-md-8",
                ),
                Div(
                    "run_duration",
                    css_class="col-md-4",
                ),
                Div(
                    "relist_if_not_sold",
                    css_class="col-md-4",
                ),
                Div(
                    "relist_if_sold",
                    css_class="col-md-4",
                ),
                Div(
                    "show_payment_pickup_info",
                    css_class="col-md-12",
                ),
                Div(
                    "lot_name",
                    # What the lot name was understood as, filled by refreshSpeciesUI().
                    HTML(
                        "<div id='species-summary' class='form-text text-muted mb-3 d-none'>"
                        "<span id='species-summary-text'></span>"
                        "<button type='button' id='species-edit' class='btn btn-link btn-sm p-0 ms-1 align-baseline'>"
                        "Change</button></div>"
                    ),
                    HTML(
                        "<div id='pasted-image-preview' class='d-none mb-3'>"
                        "<img src='' alt='Pasted image' class='img-thumbnail' style='max-height: 150px;'>"
                        "<div class='text-muted small'>This image is added to the lot when you save</div></div>"
                    ),
                    css_class="col-md-12",
                ),
                Div(
                    "species",
                    css_class="col-md-12",
                ),
                # Next to the scientific name, shown and hidden with it.
                Div(
                    "species_category",
                    css_class="col-md-12",
                ),
                "category_shown",
                Div(
                    "custom_field_1",
                    css_class="col-md-12",
                ),
                Div(
                    "summernote_description",
                    css_class="col-md-12",
                ),
                Div(
                    "reference_link",
                    css_class="col-md-12",
                ),
                Div(
                    "quantity",
                    css_class="col-md-3",
                ),
                Div(
                    "i_bred_this_fish",
                    css_class="col-md-3",
                ),
                Div(
                    "custom_checkbox",
                    css_class="col-md-3",
                ),
                Div(
                    "custom_dropdown",
                    css_class="col-md-3",
                ),
                Div(
                    "reserve_price",
                    css_class="col-md-3",
                ),
                Div(
                    "buy_now_price",
                    css_class="col-md-3",
                ),
                Div(
                    "donation",
                    css_class="col-md-3",
                ),
                css_class="row",
            ),
            HTML("<span id='payment_pickup_info'><h4>Payment/pickup info</h4><br>"),
            Div(
                Div(
                    "local_pickup",
                    css_class="col-md-6",
                ),
                Div(
                    "shipping_locations",
                    css_class="col-md-6",
                ),
                Div(
                    "other_text",
                    css_class="col-md-12",
                ),
                Div(
                    "payment_cash",
                    css_class="col-md-4",
                ),
                Div(
                    "payment_paypal",
                    css_class="col-md-4",
                ),
                Div(
                    "payment_other",
                    css_class="col-md-4",
                ),
                Div(
                    "payment_other_method",
                    css_class="col-md-4",
                ),
                Div(
                    "payment_other_address",
                    css_class="col-md-8",
                ),
                css_class="row",
            ),
            HTML("</span>"),
            Submit("submit", "Save", css_class="create-update-lot btn-success mt-1 mr-1"),
            HTML("</span>"),
        )

    def clean_pasted_image(self):
        return clean_new_image_upload(self.cleaned_data.get("pasted_image"))

    def clean(self):
        cleaned_data = super().clean()
        if self.errors.get("pasted_image"):
            # The field itself is hidden, so its error would be too.
            self.add_error(None, f"The pasted image: {self.errors['pasted_image'][0]}")

        # Client-side validation bypass just leaves the lot unavailable.
        auction = cleaned_data.get("auction")
        part_of_auction = cleaned_data.get("part_of_auction")
        clean_species_for_auction(
            cleaned_data,
            auction if part_of_auction == "True" else None,
            # Only when the picker was closed; see category_shown.
            derive_category=not cleaned_data.get("category_shown"),
            instance=self.instance,
        )
        if part_of_auction == "True":
            if auction is None:
                self.add_error("auction", "Select an auction")
        else:
            # set auction to empty
            cleaned_data["auction"] = None
            auction = None
            # Editing a lot that was already sold outside an auction stays allowed.
            already_standalone = self.instance.pk and self.instance.auction_id is None
            if not self.user.userdata.can_sell_standalone_lots and not already_standalone:
                self.add_error("part_of_auction", "This feature is not enabled for your account")
            if not cleaned_data.get("shipping_locations") and not cleaned_data.get("local_pickup"):
                self.add_error(
                    "show_payment_pickup_info",
                    "Select local pickup and/or a location to ship to",
                )
            if (
                not cleaned_data.get("payment_cash")
                and not cleaned_data.get("payment_paypal")
                and not cleaned_data.get("payment_other")
            ):
                self.add_error("show_payment_pickup_info", "Select at least one payment method")
            if cleaned_data.get("payment_other") and not cleaned_data.get("payment_other_method"):
                self.add_error("payment_other_method", "Enter your payment method")
        if auction:
            custom_dropdown_options = list(
                AuctionDropdown.objects.filter(auction=auction).values_list("value", flat=True)
            )
            selected_dropdown = cleaned_data.get("custom_dropdown", "")
            if (
                auction.use_custom_dropdown_field != "disable"
                and auction.custom_dropdown_name
                and len(custom_dropdown_options) >= 2
            ):
                if auction.use_custom_dropdown_field == "required" and not selected_dropdown:
                    self.add_error("custom_dropdown", f"{auction.custom_dropdown_name} is required")
                if selected_dropdown and selected_dropdown not in custom_dropdown_options:
                    self.add_error("custom_dropdown", "Select a valid option")
            else:
                cleaned_data["custom_dropdown"] = ""
            if auction.only_whole_dollar_bids:
                reserve_price = cleaned_data.get("reserve_price")
                if reserve_price is not None and reserve_price != reserve_price.to_integral_value():
                    self.add_error("reserve_price", "This auction only allows whole dollar amounts.")
                buy_now_price = cleaned_data.get("buy_now_price")
                if buy_now_price is not None and buy_now_price != buy_now_price.to_integral_value():
                    self.add_error("buy_now_price", "This auction only allows whole dollar amounts.")
            auctiontos = AuctionTOS.objects.filter(user=self.user.pk, auction=auction).first()
            if not auctiontos:
                self.add_error("auction", "You need to join this auction before you can add lots")
            else:
                if not auctiontos.selling_allowed:
                    self.add_error(
                        "auction",
                        "You don't have permission to sell lots in this auction",
                    )
                elif auctiontos.needs_pickup_location:
                    self.add_error("auction", "Pick your pickup location on the auction's page before you sell")
            # Any admin's ban, as LotValidation checks; created_by is None once the creator's account is gone.
            if auction.user_banned_by_admins(self.user):
                self.add_error("auction", "You've been banned from selling lots in this auction")
            # Here, so the seller sees it on the field rather than after the lot is saved.
            if auction.buy_now == "required" and not cleaned_data.get("buy_now_price"):
                self.add_error("buy_now_price", "Buy now price is required in this auction")
            if (
                auction.custom_field_1 == "required"
                and auction.custom_field_1_name
                and not cleaned_data.get("custom_field_1")
            ):
                self.add_error("custom_field_1", f"{auction.custom_field_1_name} is required in this auction")
            # Moving a lot into another auction is a new lot there: its limit and its numbering.
            moving_in = bool(self.instance.pk) and self.instance.auction_id != auction.pk
            if moving_in:
                # Lot.save assigns both afresh when they're blank; the old auction's number would clash.
                self.instance.lot_number_int = None
                self.instance.custom_lot_number = None
            if not self.instance.pk or moving_in:
                if auction.max_lots_per_user:
                    if auction.allow_additional_lots_as_donation:
                        numberOfLots = (
                            Lot.objects.exclude(is_deleted=True)
                            .filter(
                                user=self.user,
                                auction=auction,
                                donation=False,
                                banned=False,
                            )
                            .count()
                        )
                    else:
                        numberOfLots = (
                            Lot.objects.exclude(is_deleted=True)
                            .filter(user=self.user, auction=auction, banned=False)
                            .count()
                        )
                    if numberOfLots >= auction.max_lots_per_user:
                        if auction.allow_additional_lots_as_donation:
                            if not cleaned_data.get("donation"):
                                self.add_error(
                                    "donation",
                                    f"You've already added {auction.max_lots_per_user} lots to this auction.  You can add more lots as a donation.",
                                )
                        else:
                            self.add_error(
                                "auction",
                                f"You can't add more lots to this auction (Limit: {auction.max_lots_per_user})",
                            )
            else:
                # Editing a lot to get around the limit.
                is_saved = Lot.objects.filter(pk=self.instance.pk, donation=True).first()
                if is_saved and auction.allow_additional_lots_as_donation and not cleaned_data.get("donation"):
                    lot_count = (
                        Lot.objects.exclude(is_deleted=True)
                        .filter(
                            auction=auction,
                            user=self.user,
                            donation=False,
                            banned=False,
                        )
                        .count()
                    )
                    if auction.max_lots_per_user and lot_count >= auction.max_lots_per_user:
                        self.add_error(
                            "donation",
                            "This needs to be a donation due to the max lots per user allowed in this auction",
                        )
        else:
            cleaned_data["custom_dropdown"] = ""

        return cleaned_data


class CustomSignupForm(SignupForm):
    """To require firstname and lastname when signing up"""

    first_name = forms.CharField(max_length=30, label="First Name")
    last_name = forms.CharField(max_length=30, label="Last Name")
    captcha = ReCaptchaField(widget=ReCaptchaV2Invisible)

    field_order = ["email", "first_name", "last_name", "username", "password1", "password2"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not recaptcha_is_configured():
            self.fields.pop("captcha", None)
            logger.debug("reCAPTCHA is not configured; removing captcha from the signup form.")
        from auctions.sign_in_forms import PASSWORD_HELP, TYPED_EXACTLY, email_box, password_box

        email_box(self.fields["email"])
        self.fields["first_name"].label = "First name"
        self.fields["first_name"].widget.attrs["autocomplete"] = "given-name"
        self.fields["last_name"].label = "Last name"
        self.fields["last_name"].widget.attrs["autocomplete"] = "family-name"
        username = self.fields["username"]
        username.widget.attrs.pop("placeholder", None)
        username.widget.attrs.update({"autocomplete": "username", **TYPED_EXACTLY})
        password_box(self.fields["password1"], "Password", "new-password", PASSWORD_HELP)
        if "password2" in self.fields:
            password_box(self.fields["password2"], "Confirm password", "new-password")

    def signup(self, request, user):
        user.first_name = self.cleaned_data["first_name"]
        user.last_name = self.cleaned_data["last_name"]
        user.save()
        return user


class ContactForm(forms.Form):
    """Contact the site owner without an account.

    The FAQ hid the owner's address from signed-out visitors (anti-scraping, kept), which App Review
    rejects under Guideline 1.5; this is the way through. reCAPTCHA as on signup, off without keys.
    Signed in with an email: one box, name and address read from the account.
    """

    name = forms.CharField(max_length=100, label="Your name")
    email = forms.EmailField(
        max_length=254,
        label="Your email",
        help_text="So we can write back. We won't add you to anything.",
    )
    message = forms.CharField(widget=forms.Textarea(attrs={"rows": 6}), max_length=5000, label="Message")
    #: A honeypot: moved off screen by auction_site.css, so only a bot fills it in. SupportView then
    #: says the message was sent and sends nothing.
    website = forms.CharField(
        required=False,
        label="Leave this empty",
        widget=forms.TextInput(attrs={"tabindex": "-1", "autocomplete": "off"}),
    )
    captcha = ReCaptchaField(widget=ReCaptchaV2Invisible)

    def __init__(self, *args, **kwargs):
        self.user = kwargs.pop("user", None)
        super().__init__(*args, **kwargs)
        if not recaptcha_is_configured():
            self.fields.pop("captcha", None)
            logger.debug("reCAPTCHA is not configured; removing captcha from the contact form.")
        # Dropped, not prefilled: replies go to the account's address.
        if self.sender_is_known:
            self.fields.pop("name", None)
            self.fields.pop("email", None)
        self.helper = FormHelper()
        self.helper.form_method = "post"
        self.helper.add_input(Submit("submit", "Send", css_class="btn-success text-dark"))
        # No explicit Layout: the invisible reCAPTCHA must render.

    @property
    def sender_is_known(self) -> bool:
        """Signed in with an email to reply to."""
        return self.user is not None and self.user.is_authenticated and bool(self.user.email)

    @property
    def sender_name(self) -> str:
        """The account's name when known (can't be spoofed), else the form's."""
        if self.sender_is_known:
            return self.user.get_full_name() or self.user.username
        return self.cleaned_data.get("name", "")

    @property
    def sender_email(self) -> str:
        if self.sender_is_known:
            return self.user.email
        return self.cleaned_data.get("email", "")


class FeatureRequestForm(forms.Form):
    """A bug report or feature request from ``/requests/``: one box, nothing else to fill out."""

    request = forms.CharField(
        widget=forms.Textarea(
            attrs={
                "rows": 6,
                "placeholder": "A bug or an idea. Include as much detail as you can: what you were "
                "doing, where, and what you expected.",
            }
        ),
        max_length=2000,
        label="",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.helper = FormHelper()
        self.helper.form_method = "post"
        self.helper.add_input(Submit("submit", "Send", css_class="btn-success text-dark"))

    @property
    def short_name(self) -> str:
        """The queue's one-line name: the first line, cut at a word within 80 characters."""
        first = self.cleaned_data["request"].strip().splitlines()[0].strip()
        if len(first) <= 80:
            return first
        return first[:80].rsplit(" ", 1)[0] + "…"


class CustomResetPasswordForm(ResetPasswordForm):
    captcha = ReCaptchaField(widget=ReCaptchaV2Invisible)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not recaptcha_is_configured():
            self.fields.pop("captcha", None)
            logger.debug("reCAPTCHA is not configured; removing captcha from the password reset form.")
        from auctions.sign_in_forms import email_box

        email_box(self.fields["email"])


class UserLocation(forms.ModelForm):
    """A UserData form for location, with the user's name on it too."""

    first_name = forms.CharField(max_length=30, label="First name", required=True)
    last_name = forms.CharField(max_length=150, label="Last name", required=True)
    club_affiliation = forms.CharField(max_length=100, label="Club", required=False)
    club_affiliation.help_text = "Optional.  If you belong to a club, enter the name here."

    class Meta:
        model = UserData
        fields = (
            "phone_number",
            "location",
            "location_coordinates",
            "address",
            "club",
            "location_confirmed",
        )

    def __init__(self, *args, **kwargs):
        # The auction gate needs a phone; require it here too, or saving loops back to the gate.
        self.require_phone = kwargs.pop("require_phone", False)
        super().__init__(*args, **kwargs)
        self.fields["address"].widget = forms.Textarea()
        self.fields["address"].widget.attrs = {"rows": 3}
        self.fields["address"].required = True
        # The ship-to region only ever mattered for lots sold outside an auction.
        show_region = settings.ALLOW_USERS_TO_CREATE_LOTS
        if show_region:
            self.fields["location"].help_text = "Optional. Where lots sold outside an auction can ship to you."
        else:
            del self.fields["location"]
        self.fields["phone_number"].help_text = "Optional"
        if self.require_phone:
            self.fields["phone_number"].required = True
            self.fields["phone_number"].help_text = "Needed before you can create an auction"
        self.helper = FormHelper()
        self.helper.form_method = "post"
        self.helper.form_id = "user-form"
        self.helper.form_class = "form"
        self.helper.form_tag = True
        self.fields["club"].widget = HiddenInput()
        if self.instance.club:
            self.fields["club_affiliation"].initial = self.instance.club.name
        # Only once a location is saved: the visit that first sets it has nothing to confirm yet.
        has_location = bool(self.instance.pk and (self.instance.latitude or self.instance.longitude))
        if not has_location:
            del self.fields["location_confirmed"]
        self.helper.layout = Layout(
            "club",
            Div(
                Div(
                    "first_name",
                    css_class="col-md-6",
                ),
                Div(
                    "last_name",
                    css_class="col-md-6",
                ),
                css_class="row",
            ),
            Div(
                Div(
                    "phone_number",
                    css_class="col-md-4" if show_region else "col-md-6",
                ),
                *([Div("location", css_class="col-md-3")] if show_region else []),
                Div(
                    "club_affiliation",
                    css_class="col-md-5" if show_region else "col-md-6",
                ),
                css_class="row",
            ),
            Div(
                Div("address"),
                Div("location_coordinates"),
                *([Div("location_confirmed")] if has_location else []),
            ),
            Submit("submit", "Save", css_class="btn-success"),
        )


class ChangeUsernameForm(forms.ModelForm):
    """Needed to allow users to change their username"""

    class Meta:
        model = User
        fields = ("username",)
        exclude = (
            "last_login",
            "is_superuser",
            "groups",
            "is_staff",
            "is_active",
            "date_joined",
            "email",
            "user_permissions",
        )

    def clean_username(self):
        username = self.cleaned_data.get("username", "")
        validate_username_no_at_symbol(username)
        return username

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.helper = FormHelper()
        self.helper.form_method = "post"
        self.helper.form_id = "user-form"
        self.helper.form_class = "form"
        self.helper.form_tag = True
        self.helper.layout = Layout(
            Div(
                Div(
                    "username",
                    css_class="col-md-6",
                ),
                css_class="row",
            ),
            Submit("submit", "Save", css_class="btn-success"),
        )


class DisabledOptionSelect(forms.Select):
    """A ``<select>`` rendering specific values as disabled (app-only print methods on the web).

    **The selected option is never disabled**: a disabled selected option isn't submitted, which caused
    an invisible required-field error and then silently reset the setting.
    """

    def __init__(self, *args, disabled_values=(), **kwargs):
        self.disabled_values = {str(v) for v in disabled_values}
        super().__init__(*args, **kwargs)

    def create_option(self, name, value, *args, **kwargs):
        option = super().create_option(name, value, *args, **kwargs)
        if str(option["value"]) in self.disabled_values and not option["selected"]:
            option["attrs"]["disabled"] = True
        return option


class UserLabelPrefsForm(forms.ModelForm):
    class Meta:
        model = UserLabelPrefs
        exclude = ("user",)

    def __init__(self, *args, show_print_method=True, is_mobile_app=False, show_print_from_computer=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.helper = FormHelper()
        self.helper.form_method = "post"
        self.helper.form_id = "printing-prefs"
        self.helper.form_class = "form"
        self.helper.form_tag = True
        # Print method is hidden for web users without a device, and dropped so it stays as-is.
        print_method_layout = []
        if show_print_method:
            if not is_mobile_app:
                # App-only methods shown disabled on the web; a stored app value is preserved.
                self.fields["print_method"].widget = DisabledOptionSelect(
                    choices=UserLabelPrefs.PRINT_METHODS,
                    disabled_values=("system", "bluetooth"),
                )
                self.fields["print_method"].help_text = (
                    "System printer and Bluetooth printing only work in the app. "
                    "Only PDF labels are available from the web."
                )
                # A POST without print_method leaves it alone (see clean_print_method).
                self.fields["print_method"].required = False
            print_method_layout = [
                Div(
                    Div("print_method", css_class="col-sm-7"),
                    css_class="row",
                ),
                # In a template so copy changes need no app release.
                HTML('{% include "printing_extras.html" %}'),
            ]
        else:
            del self.fields["print_method"]
        # Only for accounts whose phone has reported a paired printer; dropped otherwise.
        print_from_computer_layout = []
        if show_print_from_computer:
            print_from_computer_layout = [
                Div(
                    Div("print_from_computer", css_class="col-sm-12"),
                    css_class="row",
                ),
                # The "last seen" line, in a template for easy copy changes.
                HTML('{% include "printing_remote_extras.html" %}'),
            ]
        else:
            del self.fields["print_from_computer"]
        self.helper.layout = Layout(
            *print_method_layout,
            *print_from_computer_layout,
            Div(
                Div(
                    "preset",
                    css_class="col-sm-7",
                ),
                Div(
                    "empty_labels",
                    css_class="col-sm-3",
                ),
                Div(
                    "print_border",
                    css_class="col-sm-2",
                ),
                css_class="row",
            ),
            Div(
                HTML(
                    """<div class="alert alert-warning text-dark" role="alert"><i class="bi bi-exclamation-triangle me-1"></i>You most likely do not need to change these settings!  Some combinations may not work, so if you have a problem, just leave a comment <a href="https://github.com/iragm/fishauctions/issues/122" class="alert-link">here</a> and I'll fix it.</div>"""
                ),
                Div(
                    Div(
                        "page_width",
                        css_class="col-md-6",
                    ),
                    Div(
                        "page_height",
                        css_class="col-md-6",
                    ),
                    css_class="row",
                ),
                Div(
                    Div(
                        "page_margin_top",
                        css_class="col-lg-3",
                    ),
                    Div(
                        "page_margin_bottom",
                        css_class="col-lg-3",
                    ),
                    Div(
                        "page_margin_left",
                        css_class="col-lg-3",
                    ),
                    Div(
                        "page_margin_right",
                        css_class="col-lg-3",
                    ),
                    css_class="row",
                ),
                Div(
                    Div(
                        "label_width",
                        css_class="col-lg-3",
                    ),
                    Div(
                        "label_height",
                        css_class="col-lg-3",
                    ),
                    Div(
                        "label_margin_right",
                        css_class="col-lg-3",
                    ),
                    Div(
                        "label_margin_bottom",
                        css_class="col-lg-3",
                    ),
                    css_class="row",
                ),
                Div(
                    Div(
                        "font_size",
                        css_class="col-md-6",
                    ),
                    Div(
                        "unit",
                        css_class="col-md-6",
                    ),
                    css_class="row",
                ),
                id="custom_form",
            ),
            Submit("submit", "Save", css_class="btn-success"),
        )

    def clean_print_method(self):
        """An omitted print method keeps the stored one."""
        method = self.cleaned_data.get("print_method")
        if not method:
            return self.instance.print_method or "pdf"
        return method


class ChangeUserPreferencesForm(forms.ModelForm):
    """What the site shows you: /preferences/. Notifications are a separate form and page; distances are
    stored in miles.
    """

    class Meta:
        model = UserData
        fields = (
            "email_visible",
            "username_visible",
            "share_lot_images",
            "auto_add_images",
            "show_nearby_auctions",
            "distance_unit",
            "preferred_currency",
            "palette_navigate_only",
        )

    def __init__(self, user, *args, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)
        # Shown while the palette does things on the auction and club pages its owner runs
        # (palette_assist.may_write_here, behind ASSISTANT_BOX_WRITES): this is how to stop it. With that
        # off as well as ASSISTANT_NAVIGATE_ONLY on, the palette only opens pages and this does nothing.
        if getattr(settings, "ASSISTANT_NAVIGATE_ONLY", False) and not getattr(settings, "ASSISTANT_BOX_WRITES", False):
            self.fields["palette_navigate_only"].widget = forms.HiddenInput()
        self.helper = FormHelper()
        self.helper.form_method = "post"
        self.helper.form_id = "user-form"
        self.helper.form_class = "form"
        self.helper.form_tag = True
        self.helper.layout = Layout(
            Div(
                Div(
                    "email_visible",
                    css_class="col-md-4",
                ),
                Div(
                    "username_visible",
                    css_class="col-md-4",
                ),
                Div(
                    "share_lot_images",
                    css_class="col-md-6",
                ),
                Div(
                    "auto_add_images",
                    css_class="col-md-6",
                ),
                css_class="row",
            ),
            Div(
                Div(
                    "show_nearby_auctions",
                    css_class="col-md-12",
                ),
                Div(
                    "palette_navigate_only",
                    css_class="col-md-12",
                ),
                css_class="row",
            ),
            Div(
                Div(
                    "distance_unit",
                    css_class="col-md-4",
                ),
                Div(
                    "preferred_currency",
                    css_class="col-md-4",
                ),
                css_class="row",
            ),
            Submit("submit", "Save", css_class="btn-success"),
        )


class ChangeUserNotificationsForm(forms.ModelForm):
    """When the site may contact you: /notifications/. Radii are converted from miles in ``__init__`` and
    back in ``clean``; the unit can't change on this page.
    """

    class Meta:
        model = UserData
        fields = (
            "push_notifications_instead_of_email",
            "push_notifications_when_lots_sell",
            "show_running_total_notification",
            "email_me_when_people_comment_on_my_lots",
            "email_me_about_new_chat_replies",
            "send_reminder_emails_about_joining_auctions",
            "email_me_about_new_features",
            "email_me_about_new_auctions",
            "email_me_about_new_auctions_distance",
            "email_me_about_new_in_person_auctions",
            "email_me_about_new_in_person_auctions_distance",
        )

    #: Radii and fields whose help text names the unit.
    DISTANCE_FIELDS = (
        "email_me_about_new_auctions_distance",
        "email_me_about_new_in_person_auctions_distance",
    )

    def __init__(self, user, *args, is_mobile_app=False, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)
        self.in_km = bool(self.instance and self.instance.distance_unit == "km")
        # Stored in miles; shown in km for km users.
        if self.in_km:
            for field in self.DISTANCE_FIELDS:
                value = getattr(self.instance, field, None)
                if value:
                    self.initial[field] = round(value * MILES_TO_KM)
        unit = "km" if self.in_km else "miles"
        for field in self.DISTANCE_FIELDS:
            self.fields[field].help_text = f"{unit}, from your address"
        self.helper = FormHelper()
        self.helper.form_method = "post"
        self.helper.form_id = "user-form"
        self.helper.form_class = "form"
        self.helper.form_tag = True
        self.subscriptions = (
            ChatSubscription.objects.exclude(lot__user=self.user).filter(user=self.user, unsubscribed=False).count()
        )
        self.fields[
            "email_me_about_new_chat_replies"
        ].help_text = f"Only for lots that don't belong to you.  Unchecking this will turn off notifications for {self.subscriptions} lot(s) you've already commented on."
        # Push needs a live device: always shown, disabled without one (value kept).
        if not (self.instance and self.instance.pk and self.instance.has_push_device):
            self.fields["push_notifications_instead_of_email"].disabled = True
            # App-only; disabled keeps the stored value.
            self.fields["show_running_total_notification"].disabled = True
            # A past device (token cleared) gets different wording than never having the app.
            had_the_app = self.instance and self.instance.pk and MobileDevice.objects.filter(user=user).exists()
            if had_the_app:
                self.fields["push_notifications_instead_of_email"].help_text = (
                    "Your phone isn't receiving notifications right now -- the app was removed, signed "
                    "out, or has notifications turned off -- so we're emailing you instead. Reinstall "
                    "the app and sign in to pick up where you left off."
                )
            else:
                self.fields["push_notifications_instead_of_email"].help_text = (
                    "Install the app and sign in on a device to enable this. Then you'll get "
                    "notifications in the app instead of emails, for everything except invoices and account emails."
                )
        # App users get lot alerts in the app; no browser subscribe prompt (or in the WebView).
        has_app_push = bool(self.instance and self.instance.pk and self.instance.has_app_push)
        self.can_subscribe_to_webpush = not has_app_push and not is_mobile_app
        if has_app_push:
            self.fields["push_notifications_when_lots_sell"].help_text = (
                "For in-person auctions, get a notification when bidding starts on a lot that you've "
                "watched.  These go to the app on your phone -- including lots you watch here on the "
                "website -- so you won't also get a browser notification."
            )
        elif is_mobile_app:
            self.fields["push_notifications_when_lots_sell"].help_text = (
                "For in-person auctions, get a notification when bidding starts on a lot that you've "
                "watched.  Allow notifications for this app to receive them."
            )
        self.helper.layout = Layout(
            Div(
                Div(
                    "push_notifications_instead_of_email",
                    css_class="col-md-12",
                ),
                Div(
                    "push_notifications_when_lots_sell",
                    css_class="col-md-12",
                ),
                Div(
                    "show_running_total_notification",
                    css_class="col-md-12",
                ),
                css_class="row",
            ),
            Div(
                Div(
                    "email_me_when_people_comment_on_my_lots",
                    css_class="col-md-4",
                ),
                Div(
                    "email_me_about_new_chat_replies",
                    css_class="col-md-4",
                ),
                Div(
                    "send_reminder_emails_about_joining_auctions",
                    css_class="col-md-4",
                ),
                css_class="row",
            ),
            Div(
                Div(
                    "email_me_about_new_features",
                    css_class="col-md-4",
                ),
                css_class="row",
            ),
            HTML(
                '<p class="text-muted small mt-3">One message per promoted auction near you. Emails only go'
                " out if you haven't visited the site in the last 6 days.</p>"
            ),
            Div(
                Div(
                    "email_me_about_new_auctions",
                    css_class="col-md-8",
                ),
                Div(
                    "email_me_about_new_auctions_distance",
                    css_class="col-md-4",
                ),
                css_class="row",
            ),
            Div(
                Div(
                    "email_me_about_new_in_person_auctions",
                    css_class="col-md-8",
                ),
                Div(
                    "email_me_about_new_in_person_auctions_distance",
                    css_class="col-md-4",
                ),
                css_class="row",
            ),
            Submit("submit", "Save", css_class="btn-success"),
        )

    #: The two auction_promos opt-ins.
    PROMO_FIELDS = (
        "email_me_about_new_auctions",
        "email_me_about_new_in_person_auctions",
        "email_me_about_new_features",
    )

    def save(self, commit=True):
        # Ticking one of these asks for promotional messages again, which undoes an earlier "stop
        # promotional emails" (or auction_promos would ignore the tick for good).
        if any(name in self.changed_data and self.cleaned_data.get(name) for name in self.PROMO_FIELDS):
            self.instance.has_unsubscribed = False
        return super().save(commit)

    def clean(self):
        cleaned_data = super().clean()
        # Convert back to miles; the unit came from the instance.
        if self.in_km:
            for field in self.DISTANCE_FIELDS:
                if cleaned_data.get(field):
                    cleaned_data[field] = round(cleaned_data[field] / MILES_TO_KM)
        return cleaned_data


class LabelPrintFieldsForm(forms.Form):
    lot_number = forms.BooleanField(
        label="Lot number",
        help_text="Lot number is required",
        disabled=True,
        required=False,
        initial=True,
    )

    def __init__(self, *args, **kwargs):
        self.auction = kwargs.pop("auction", None)
        super().__init__(*args, **kwargs)

        self.available_fields = [
            # Updating: also models.Auction.label_print_fields for defaults; short facts in
            # printing.LABEL_TAG_FIELDS, anything else a band in label_template.html (see printing.py).
            {
                "value": "qr_code",
                "description": "QR Code",
                "tooltip": "Contains a link to view each lot.  Use your phone's camera to scan.",
            },
            {
                "value": "lot_name",
                "description": "Lot name",
                "tooltip": "<span class='text-warning'>Recommended</span>, otherwise people may put the label on the wrong lot",
            },
            {
                "value": "scientific_name",
                "description": "Scientific name",
                "tooltip": "Scientific name is disabled in this auction, this will not do anything"
                if not self.auction.use_scientific_name
                else "Only printed on lots where the seller picked a species",
            },
            {"value": "category", "description": "Category", "tooltip": ""},
            {
                "value": "donation_label",
                "description": "Donation",
                "tooltip": "Mark (D) on any lots that are a donation",
            },
            {
                "value": "min_bid_label",
                "description": "Minimum bid",
                "tooltip": "Min bid is disabled in this auction, this will not do anything"
                if self.auction.reserve_price == "disable"
                else "Will only be displayed if the lot has a minimum bid set. <span class='text-warning'>Recommended</span>",
            },
            {
                "value": "buy_now_label",
                "description": "Buy now price",
                "tooltip": "Buy now is disabled in this auction, this will not do anything"
                if self.auction.buy_now == "disable"
                else "Will only be displayed if the lot has a buy now price set. <span class='text-warning'>Recommended</span>",
            },
            {
                "value": "custom_field_1",
                "description": "Custom text field"
                if not self.auction.custom_field_1_name
                else self.auction.custom_field_1_name,
                "tooltip": "Custom text field is disabled in this auction, this will not do anything"
                if self.auction.custom_field_1 == "disable"
                else "",
            },
            {
                "value": "custom_checkbox_label",
                "description": "Custom checkbox"
                if not self.auction.custom_checkbox_name
                else self.auction.custom_checkbox_name,
                "tooltip": "Custom checkbox is disabled in this auction, this will not do anything"
                if not self.auction.use_custom_checkbox_field
                else "",
            },
            {
                "value": "custom_dropdown_label",
                "description": "Custom dropdown"
                if not self.auction.custom_dropdown_name
                else self.auction.custom_dropdown_name,
                "tooltip": "Custom dropdown is disabled in this auction, this will not do anything"
                if self.auction.use_custom_dropdown_field == "disable" or not self.auction.custom_dropdown_name
                else "",
            },
            {
                "value": "custom_random_label",
                "description": self.auction.custom_random_name or "Custom random field",
                "tooltip": "Custom random field is disabled in this auction, this will not do anything"
                if not self.auction.use_custom_random_field or not self.auction.custom_random_name
                else "",
            },
            {
                "value": "i_bred_this_fish_label",
                "description": "Breeder points",
                "tooltip": "Breeder points field is disabled in this auction, this will not do anything"
                if not self.auction.use_i_bred_this_fish_field
                else "",
            },
            {"value": "quantity_label", "description": "Quantity", "tooltip": ""},
            {
                "value": "auction_date",
                "description": "Auction date",
                "tooltip": f"For record keeping of when lots were acquired, show auction date.  It will appear as {self.auction.date_start.strftime('%b %Y')}",
            },
            {"value": "seller_name", "description": "Seller's name", "tooltip": ""},
            {
                "value": "seller_email",
                "description": "Seller's email",
                "tooltip": "Not recommended, this allows buyers to contact the seller directly.  The club should mediate disputes.",
            },
            {
                "value": "description_label",
                "description": "Description",
                "tooltip": "Not recommended, as descriptions can be very long.",
            },
        ]

        label_print_fields = self.auction.label_print_fields if self.auction else ""
        selected_fields = label_print_fields.split(",")

        # Iterate over available_fields and create form fields
        for field in self.available_fields:
            field_value = field["value"]
            self.fields[field_value] = forms.BooleanField(
                label=field["description"],
                required=False,
                initial=field_value in selected_fields,
                help_text=field.get("tooltip", ""),
            )

        # Set up Crispy Form helper
        self.helper = FormHelper()
        self.helper.form_method = "post"
        self.helper.layout = Layout(
            HTML("<h4>Select fields to print:</h4>"),
            Field("lot_number"),
            Div(*[Field(field["value"]) for field in self.available_fields]),  # Use field['value']
            Submit("save", "Save", css_class="btn btn-success"),  # Save button
        )

    def save(self):
        selected_fields = [field["value"] for field in self.available_fields if self.cleaned_data.get(field["value"])]
        self.auction.label_print_fields = ",".join(selected_fields)
        self.auction.save()


class MarksClubMemberAdminEditedMixin:
    """Saving a club admin member form marks the record ``admin_edited``, so account deletion keeps it as
    the club's. Not used by ClubMemberSelfServiceForm.
    """

    def save(self, commit=True):
        self.instance.admin_edited = True
        return super().save(commit=commit)


class ClubMemberSelfServiceForm(forms.ModelForm):
    """Form for club members to update their own contact info."""

    class Meta:
        model = ClubMember
        fields = ["name", "phone_number", "address"]


#: Where a Facebook event's own address can be.
FACEBOOK_HOSTS = frozenset({"facebook.com", "www.facebook.com", "m.facebook.com", "web.facebook.com"})


class ClubEventForm(forms.ModelForm):
    """Add or edit a club calendar event. Only title and start are required.

    A generated event (auction or pickup) narrows to title and description; typing either sets its
    ``*_is_custom`` flag so sync won't overwrite it, and typing the generated wording clears it.
    """

    class Meta:
        model = ClubEvent
        fields = ["title", "date_start", "date_end", "location", "description", "facebook_event_url", "cancelled"]
        widgets = {
            "date_start": DateTimePickerInput(),
            "date_end": DateTimePickerInput(),
            "location": forms.TextInput(attrs={"placeholder": "123 Main St, Springfield"}),
            "description": forms.Textarea(attrs={"rows": 4}),
        }
        help_texts = {
            "title": "For example: Monthly meeting, or Spring swap meet.",
            "date_end": "Optional. Left blank, the event is assumed to run two hours.",
            "description": "Optional. Shown on your club page, in Google Calendar, and in Discord.",
            "facebook_event_url": "Optional. For example: https://www.facebook.com/events/123456789/",
        }

    picture = forms.ImageField(
        required=False,
        help_text="Optional. A flyer or photo, shown on the event's page and its Discord event.",
    )
    remove_picture = forms.BooleanField(required=False, label="Remove the picture")

    def __init__(self, *args, **kwargs):
        user_timezone = kwargs.pop("user_timezone", None)
        if user_timezone:
            # Rendered in the admin's timezone; parse the same way.
            timezone.activate(user_timezone)
        super().__init__(*args, **kwargs)
        self.fields["date_end"].required = False
        is_edit = bool(self.instance and self.instance.pk)
        self.is_generated = bool(is_edit and self.instance.is_automatic)
        if self.is_generated:
            # Imported here to avoid an import cycle.
            from auctions import club_events

            self.generated_title, self.generated_description = club_events.generated_wording(self.instance)
        else:
            self.generated_title, self.generated_description = "", ""
        self.helper = FormHelper()
        self.helper.form_method = "post"
        if self.is_generated:
            layout_fields = self._narrow_to_the_wording()
        else:
            layout_fields = [
                "title",
                Div(
                    Div("date_start", css_class="col-md-6"),
                    Div("date_end", css_class="col-md-6"),
                    css_class="row",
                ),
                "location",
                "description",
                "picture",
                "facebook_event_url",
            ]
            if is_edit:
                # Cancelling only makes sense for an existing event.
                layout_fields.append("cancelled")
            else:
                del self.fields["cancelled"]
        if is_edit and self.instance.image:
            layout_fields.insert(layout_fields.index("picture") + 1, "remove_picture")
        else:
            del self.fields["remove_picture"]
        self.helper.layout = Layout(*layout_fields)
        self.helper.add_input(Submit("submit", "Save event", css_class="btn-primary"))

    def _narrow_to_the_wording(self):
        """Drop every field the auction owns, and label the two that are left."""
        for name in ("date_start", "date_end", "location", "cancelled"):
            del self.fields[name]
        # Still required: a blank title shows blank in calendars.
        title_field = self.fields["title"]
        title_field.help_text = (
            f"What members see on their calendar. The auction's own title is “{self.generated_title}”."
        )
        desc_field = self.fields["description"]
        desc_field.help_text = (
            f'Information about the speaker and other details about the event. Replaces "{self.generated_description}".'
        )
        return ["title", "description", "picture", "facebook_event_url"]

    def clean_facebook_event_url(self):
        from urllib.parse import urlsplit

        url = (self.cleaned_data.get("facebook_event_url") or "").strip()
        if not url:
            return ""
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        path = parts.path or ""
        # An event's own address only: l.facebook.com and the like send people anywhere.
        on_facebook = (host in FACEBOOK_HOSTS and path.startswith(("/events/", "/share/"))) or (
            host == "fb.me" and path.startswith("/e/")
        )
        if parts.scheme not in ("http", "https") or not on_facebook or parts.username or parts.password or parts.port:
            message = "That isn't a Facebook address."
            raise forms.ValidationError(message)
        return parts._replace(scheme="https").geturl()

    def clean_picture(self):
        from auctions import club_events

        picture = self.cleaned_data.get("picture")
        if picture and picture.size > club_events.MAX_IMAGE_UPLOAD:
            message = "That picture is too big. Try one under 15 MB."
            raise forms.ValidationError(message)
        return picture

    def save_picture(self, event) -> str:
        """Put the uploaded picture on the saved event, or take it off; a problem to show, or blank."""
        from auctions import club_events

        picture = self.cleaned_data.get("picture")
        if picture:
            return club_events.set_image(event, picture.read())
        if self.cleaned_data.get("remove_picture") and event.image:
            return club_events.set_image(event, None)
        return ""

    def clean(self):
        cleaned_data = super().clean()
        start = cleaned_data.get("date_start")
        end = cleaned_data.get("date_end")
        if start and end and end <= start:
            self.add_error("date_end", "The end time has to be after the start time.")
        return cleaned_data

    def save(self, commit=True):
        """Set the ``*_is_custom`` flags for fields the club typed."""
        event = super().save(commit=False)
        if self.is_generated:
            for field, generated in (
                ("title", self.generated_title),
                ("description", self.generated_description),
            ):
                # Generated wording typed back isn't custom.
                setattr(event, f"{field}_is_custom", getattr(event, field) != generated)
        if commit:
            event.save()
        return event


class ClubAnnouncementForm(forms.ModelForm):
    """Send one message to a club's members through the channels it picks.

    Unavailable channels are disabled with a reason; the push box shows how many members it reaches.
    Mailchimp and Brevo are mutually exclusive (see clean).
    """

    class Meta:
        model = ClubAnnouncement
        fields = [
            "text",
            "send_to_discord",
            "send_to_push",
            "send_to_mailchimp",
            "send_to_brevo",
            "show_on_website",
            "scheduled_for",
        ]
        widgets = {
            "text": forms.Textarea(
                attrs={"rows": 3, "placeholder": "Bring a plant to Saturday's meeting — we're doing a swap."}
            ),
            # Native datetime-local: DateTimePickerInput doesn't initialize in modals.
            "scheduled_for": forms.DateTimeInput(attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M"),
        }

    def __init__(self, *args, **kwargs):
        self.club = kwargs.pop("club")
        super().__init__(*args, **kwargs)
        from auctions import announcements as announcements_module

        self.fields["text"].label = "Announcement"
        # Browser cap only; clean_text enforces it.
        self.fields["text"].widget.attrs["maxlength"] = announcements_module.MAX_LENGTH

        self.discord_ready = announcements_module.discord_ready(self.club)
        self.push_reachable, self.member_total = announcements_module.member_counts(self.club)

        discord = self.fields["send_to_discord"]
        discord.label = "Discord"
        if self.discord_ready:
            discord.help_text = "The channel you set with /announcements_here."
        else:
            # Disabled (a silently dropped value), with the fix in the help text.
            discord.disabled = True
            discord.initial = False
            if not self.club.discord_server_id:
                discord.help_text = format_html(
                    "No Discord server is connected. <a href='{}'>Connect one</a> first.",
                    reverse("club_discord_config", kwargs={"slug": self.club.slug}),
                )
            else:
                discord.help_text = "No channel set. Run /announcements_here in the one you want."

        push = self.fields["send_to_push"]
        push.label = "Push notifications"
        push.help_text = (
            f"{self.push_reachable} of your {self.member_total} member{pluralize(self.member_total)} "
            "have the app with notifications on."
        )
        if not self.push_reachable:
            push.disabled = True
            push.initial = False
            push.help_text = "Nobody in your club has the app with notifications on yet."

        website = self.fields["show_on_website"]
        website.label = "Website"
        # Nothing ticked by default: a pre-ticked box is a channel nobody chose.
        website.initial = False
        website.help_text = format_html(
            "Your club page, and the <a href='{}'>snippets</a> for your own site.",
            reverse("club_website_integration", kwargs={"slug": self.club.slug}),
        )

        self.mailchimp_ready = announcements_module.mailchimp_ready(self.club)
        self.brevo_ready = announcements_module.brevo_ready(self.club)
        # With one provider connected, don't offer the other.
        mailchimp_connected = bool(self.club.mailchimp_access_token)
        brevo_connected = bool(self.club.brevo_api_key)
        if mailchimp_connected and not brevo_connected:
            del self.fields["send_to_brevo"]
        elif brevo_connected and not mailchimp_connected:
            del self.fields["send_to_mailchimp"]
        self._configure_email_channel(
            "send_to_mailchimp",
            "Mailchimp",
            ready=self.mailchimp_ready,
            connected=mailchimp_connected,
            config_urlname="club_mailchimp_config",
            list_word="audience",
        )
        self._configure_email_channel(
            "send_to_brevo",
            "Brevo",
            ready=self.brevo_ready,
            connected=brevo_connected,
            config_urlname="club_brevo_config",
            list_word="list",
        )

        scheduled = self.fields["scheduled_for"]
        scheduled.required = False
        scheduled.help_text = ""

        # No subject box: always "<Club> announcement".
        self.helper = FormHelper()
        self.helper.form_method = "post"
        layout_fields = ["text"]
        layout_fields += [
            name
            for name in (
                "send_to_discord",
                "send_to_push",
                "send_to_mailchimp",
                "send_to_brevo",
                "show_on_website",
                "scheduled_for",
            )
            if name in self.fields
        ]
        self.helper.layout = Layout(*layout_fields)
        self.helper.add_input(Submit("submit", "Send announcement", css_class="btn-success text-dark"))

    def _configure_email_channel(self, field_name, provider, *, ready, connected, config_urlname, list_word):
        """Offer one email provider: what it would reach, or disabled with the fix."""
        field = self.fields.get(field_name)
        if field is None:
            # Dropped above: the other provider is connected.
            return
        field.label = provider
        if ready:
            field.help_text = ""
            return
        field.disabled = True
        field.initial = False
        if connected:
            field.help_text = format_html(
                "{} is connected but no {} is chosen. <a href='{}'>Pick one</a> first.",
                provider,
                list_word,
                reverse(config_urlname, kwargs={"slug": self.club.slug}),
            )
        else:
            field.help_text = format_html(
                "<a href='{}'>Connect {}</a> to email your members.",
                reverse(config_urlname, kwargs={"slug": self.club.slug}),
                provider,
            )

    def clean_text(self):
        """Cap length: Discord refuses over 2000 characters and lock screens show two lines."""
        from auctions import announcements as announcements_module

        text = (self.cleaned_data.get("text") or "").strip()
        if len(text) > announcements_module.MAX_LENGTH:
            msg = (
                f"That's {len(text)} characters. Keep an announcement under "
                f"{announcements_module.MAX_LENGTH} — Discord and a phone's lock screen will both "
                "cut it off, in different places."
            )
            raise forms.ValidationError(msg)
        return text

    def clean_scheduled_for(self):
        """Refuse a past time (beyond a minute of clock skew): it would send immediately, a surprise."""
        when = self.cleaned_data.get("scheduled_for")
        if when and when < timezone.now() - datetime.timedelta(minutes=1):
            msg = "That time has already passed. Pick a time in the future, or leave it blank to send now."
            raise forms.ValidationError(msg)
        return when

    def clean(self):
        cleaned_data = super().clean()
        if not any(
            (
                cleaned_data.get("send_to_discord"),
                cleaned_data.get("send_to_push"),
                cleaned_data.get("send_to_mailchimp"),
                cleaned_data.get("send_to_brevo"),
                cleaned_data.get("show_on_website"),
            )
        ):
            # Refuse a send to no channel.
            msg = "Pick at least one place to send this."
            raise forms.ValidationError(msg)
        if cleaned_data.get("send_to_mailchimp") and cleaned_data.get("send_to_brevo"):
            # Members are on both lists; both would double-mail.
            msg = (
                "Pick one email provider, not both — your members are on both lists, so sending "
                "through both puts two copies of this in the same inbox."
            )
            raise forms.ValidationError(msg)
        return cleaned_data


class ClubAddForm(forms.Form):
    """A member adding a club they run; :func:`auctions.club_onboarding.add_my_club` does the rest."""

    name = forms.CharField(max_length=255, label="Club name")
    abbreviation = forms.CharField(max_length=255, required=False)
    homepage = forms.CharField(max_length=255, required=False, label="Website")
    facebook_page = forms.CharField(max_length=255, required=False, label="Facebook page or group")
    location = forms.CharField(max_length=500, required=False, label="Where you meet")
    contact_email = forms.EmailField(max_length=255, required=False, label="Membership email address")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["homepage"].widget.attrs["placeholder"] = "https://www.yourclub.org"
        self.fields["facebook_page"].widget.attrs["placeholder"] = "https://www.facebook.com/groups/yourclub"
        self.fields["location"].widget.attrs["placeholder"] = "An address or city"
        self.helper = FormHelper()
        self.helper.form_method = "post"
        self.helper.add_input(Submit("submit", "Add club", css_class="btn-primary"))


class ClubEditForm(forms.ModelForm):
    """Form for club admins to edit their club settings."""

    class Meta:
        model = Club
        fields = [
            "name",
            "abbreviation",
            "icon",
            "homepage",
            "facebook_page",
            "discord_invite_link",
            "instagram",
            "allow_joining",
            "enable_breeder_award_program",
            "description",
            "location",
            "location_coordinates",
            "mailing_address",
        ]
        help_texts = {
            "name": "Changing this will change the URL for your club's page, as well as any API keys you're using.",
            "allow_joining": "Let members self-join via the public club page.",
            "abbreviation": "Shown where your full name doesn't fit, like your website's header on a phone.",
            "enable_breeder_award_program": "Track when users breed fish and show a leaderboard of top breeders.",
        }
        widgets = {
            "homepage": forms.URLInput(attrs={"placeholder": "https://www.yourclub.org"}),
            "facebook_page": forms.URLInput(attrs={"placeholder": "https://www.facebook.com/groups/yourclub"}),
            "discord_invite_link": forms.URLInput(attrs={"placeholder": "https://discord.gg/yourclub"}),
            "instagram": forms.URLInput(attrs={"placeholder": "https://www.instagram.com/yourclub"}),
            "description": SummernoteWidget(attrs={"summernote": {"width": "100%", "height": "300px"}}),
            "location": forms.TextInput(attrs={"placeholder": "Search for your club's location"}),
            "mailing_address": forms.Textarea(attrs={"rows": 3, "placeholder": "PO Box 123\nCity, State 12345"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["abbreviation"].label = "Short name"
        self.fields["abbreviation"].max_length = 30
        self.fields["abbreviation"].widget.attrs["maxlength"] = 30
        if self.instance.pk and self.instance.site_enabled:
            # club_sites.sync_homepage keeps it at the club's website here unless it points elsewhere.
            self.fields["homepage"].help_text = "Filled in with your website here, and its domain once you add one."
        self.helper = FormHelper()
        self.helper.form_method = "post"
        # Required so the icon ImageField actually uploads.
        self.helper.attrs = {"enctype": "multipart/form-data"}
        self.helper.layout = Layout(
            "name",
            "abbreviation",
            "icon",
            "homepage",
            "facebook_page",
            "discord_invite_link",
            "instagram",
            Div(
                Div("allow_joining", css_class="col-6"),
                Div("enable_breeder_award_program", css_class="col-6"),
                css_class="row",
            ),
            "description",
            Fieldset(
                "Location",
                "location",
                "location_coordinates",
            ),
            "mailing_address",
        )
        self.helper.add_input(Submit("submit", "Save settings", css_class="btn-primary"))

    def clean_mailing_address(self):
        # Clearing it silently stops every membership and donation email, so it can change but not go.
        address = self.cleaned_data.get("mailing_address") or ""
        if self.instance.pk and self.instance.can_send_email and not address.strip():
            msg = "Every email your club sends has to carry this address. You can change it, but not remove it."
            raise forms.ValidationError(msg)
        return address


class LotCategoryForm(forms.ModelForm):
    """The BAP admin's set-category modal; clears ``category_automatically_added`` so the choice sticks."""

    class Meta:
        model = Lot
        fields = ["species_category"]

    def clean(self):
        cleaned_data = super().clean()
        note_category_chosen_by_person(self.instance, cleaned_data)
        return cleaned_data

    def __init__(self, *args, **kwargs):
        post_url = kwargs.pop("post_url", None)
        if not post_url:
            msg = "LotCategoryForm requires a post_url."
            raise ValueError(msg)
        super().__init__(*args, **kwargs)
        self.fields["species_category"].queryset = Category.objects.all().order_by("name")
        narrow_categories(self.fields["species_category"], self.instance.auction, keep=self.instance.species_category)
        self.helper = FormHelper()
        self.helper.form_method = "post"
        self.helper.attrs = {"hx-post": post_url, "hx-target": "#modals-here", "hx-swap": "innerHTML"}
        self.helper.layout = Layout(
            "species_category",
            Div(
                HTML('<button type="submit" class="btn btn-primary">Save</button>'),
                HTML('<button type="button" class="btn btn-secondary" onclick="closeModal()">Cancel</button>'),
                css_class="d-flex gap-2",
            ),
        )


class _ClubEmailMemberChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, obj):
        email = obj.routing_email
        if obj.name and email:
            return f"{obj.name} <{email}>"
        return email or str(obj)


class ClubMembershipSettingsForm(forms.ModelForm):
    """Club membership and payment settings. The PayPal/Square seller is managed separately on the page."""

    class Meta:
        model = Club
        fields = [
            "membership_system",
            "membership_annual_fee",
            "show_member_barcode",
            "record_offsite_square_payments",
            "paypal_webhook_id",
        ]
        help_texts = {
            "membership_system": (
                "No membership fees: members never pay dues and expiration tracking is off. "
                "January 1st: all memberships expire on Jan 1 each year. "
                "Rolling: memberships expire one year from the payment date."
            ),
            "membership_annual_fee": "The amount members pay each year to renew. Required when dues are enabled.",
        }

    def __init__(self, *args, show_paypal_subscriptions=True, **kwargs):
        kwargs.pop("current_user", None)
        # The copyable webhook URL, with a path fallback.
        webhook_url = kwargs.pop("webhook_url", "") or "/clubs/paypal/webhook"
        super().__init__(*args, **kwargs)
        self.helper = FormHelper()
        self.helper.form_method = "post"

        layout_fields = ["membership_system", "membership_annual_fee", "show_member_barcode"]
        if not (self.instance and self.instance.pk) or self.instance.effective_square_seller:
            # Unbound (the palette reads the fields from one) or a club with a Square account.
            layout_fields.append("record_offsite_square_payments")
        else:
            # Nothing to record without a Square account; popping keeps any saved value.
            self.fields.pop("record_offsite_square_payments", None)
        if show_paypal_subscriptions:
            self.fields["paypal_webhook_id"].label = "PayPal webhook ID"
            self.fields["paypal_webhook_id"].required = False
            setup_toggle_html = (
                '<button class="btn btn-primary btn-sm mb-2" type="button" '
                'data-bs-toggle="collapse" data-bs-target="#paypalSubSetup" aria-expanded="false" '
                'aria-controls="paypalSubSetup"><i class="bi bi-paypal"></i> '
                "PayPal membership subscriptions &mdash; setup instructions</button>"
            )
            setup_instructions_html = (
                '<p class="small text-muted mb-2">Let members pay dues with a recurring PayPal subscription '
                "so their membership renews automatically. Set this up once in the PayPal account that "
                "receives your dues:</p>"
                '<ol class="small text-muted mb-2 ps-3">'
                "<li>Create a subscription plan and share its link with members under "
                '<a href="https://www.paypal.com/billing/plans" target="_blank" rel="noopener">'
                "PayPal &rarr; Pay &amp; Get Paid &rarr; Subscriptions</a>. Members subscribe from that "
                "link &mdash; that is what starts the automatic renewals.</li>"
                '<li>In the <a href="https://developer.paypal.com/dashboard/applications/live" '
                'target="_blank" rel="noopener">PayPal Developer Dashboard &rarr; Apps &amp; Credentials'
                "</a>, open the app for that account and add a webhook pointing to the URL below.</li>"
                "<li>Subscribe that webhook to these events: <code>BILLING.SUBSCRIPTION.ACTIVATED</code>, "
                "<code>CANCELLED</code>, <code>SUSPENDED</code>, <code>EXPIRED</code>, "
                "<code>UPDATED</code>, and <code>PAYMENT.SALE.COMPLETED</code> (that last one is how "
                "each recurring renewal payment reaches us).</li>"
                "<li>Copy the <strong>Webhook ID</strong> PayPal shows you and paste it in the box "
                "below so we can verify and process your members&rsquo; subscription payments.</li>"
                "</ol>"
                '<div class="input-group input-group-sm mb-2">'
                f'<input type="text" class="form-control" id="paypalWebhookUrl" readonly value="{webhook_url}" '
                'onclick="this.select()">'
                '<button class="btn btn-primary" type="button" '
                "onclick=\"var i=document.getElementById('paypalWebhookUrl');i.select();"
                'navigator.clipboard&amp;&amp;navigator.clipboard.writeText(i.value);">Copy</button>'
                "</div>"
            )
            layout_fields += [
                HTML(setup_toggle_html),
                Div(
                    HTML(setup_instructions_html),
                    "paypal_webhook_id",
                    css_class="collapse border rounded p-3 mb-3",
                    css_id="paypalSubSetup",
                ),
            ]
        else:
            # Only site-PayPal or own-credential clubs can verify subscriptions; drop it otherwise
            # (keeping any saved value).
            self.fields.pop("paypal_webhook_id", None)

        self.helper.layout = Layout(*layout_fields)
        self.helper.add_input(Submit("submit", "Save membership settings", css_class="btn-primary"))

    def clean(self):
        cleaned_data = super().clean()
        membership_system = cleaned_data.get("membership_system")
        fee = cleaned_data.get("membership_annual_fee")
        if membership_system == "none":
            # No membership fees means zero.
            cleaned_data["membership_annual_fee"] = Decimal(0)
        elif not fee or fee <= 0:
            # A paid system needs a real fee.
            self.add_error(
                "membership_annual_fee",
                'Enter a fee greater than 0, or choose "No membership fees" above.',
            )
        return cleaned_data


class ClubPayPalCredentialsForm(forms.ModelForm):
    """A non-OAuth club's PayPal REST credentials (``allow_non_oauth_paypal`` only). The secret is
    write-only; blank keeps it.
    """

    paypal_secret = forms.CharField(
        required=False,
        widget=forms.PasswordInput(render_value=False),
        label="PayPal secret",
        help_text="Leave blank to keep the saved secret. Stored encrypted.",
    )

    class Meta:
        model = Club
        fields = ["paypal_client_id", "paypal_secret"]
        help_texts = {
            "paypal_client_id": "REST API client ID from your club's own PayPal app.",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Stop browsers offering the admin's login here.
        self.fields["paypal_client_id"].widget.attrs["autocomplete"] = "off"
        self.fields["paypal_secret"].widget.attrs["autocomplete"] = "new-password"
        self.helper = FormHelper()
        # The template renders the <form> tag.
        self.helper.form_tag = False
        self.helper.layout = Layout("paypal_client_id", "paypal_secret")
        self.helper.add_input(Submit("submit", "Save PayPal credentials", css_class="btn-primary"))

    def clean_paypal_secret(self):
        # Blank keeps the stored secret.
        secret = self.cleaned_data.get("paypal_secret")
        if not secret:
            return self.instance.paypal_secret
        return secret


class ClubEmailSettingsForm(forms.ModelForm):
    class Meta:
        model = Club
        fields = [
            "auction_email_member",
            "contact_email_member",
            "contact_email",
            "show_contact_email_publicly",
            "send_welcome_email_to_new_members",
            "send_membership_expiration_reminders_30_days",
            "send_membership_expiration_reminders",
            "send_membership_renewal_confirmation",
            "welcome_opening",
            "welcome_closing",
            "welcome_include_auction",
            "renewal_opening",
            "renewal_closing",
            "renewal_include_auction",
            "expiring_soon_opening",
            "expiring_soon_closing",
            "expiring_soon_include_auction",
            "mailing_address",
        ]

    def __init__(self, *args, **kwargs):
        show_email_routing = kwargs.pop("show_email_routing", True)
        super().__init__(*args, **kwargs)
        club = self.instance
        self.helper = FormHelper()
        self.helper.form_method = "post"
        # The template renders the <form> tag around the fields and the email preview.
        self.helper.form_tag = False
        self.helper.disable_csrf = True
        payments_enabled = bool(club and club.membership_payment_emails_enabled)
        layout_fields = []
        if show_email_routing:
            layout_fields.append(
                Fieldset(
                    "Incoming email routing",
                    "auction_email_member",
                    "contact_email_member",
                )
            )
        else:
            # Without SES routing, show the reply-to address here.
            layout_fields.append(
                Fieldset(
                    "Reply-to address",
                    "contact_email",
                    "show_contact_email_publicly",
                )
            )
        # Crispy renders the toggles; the email text and include checkboxes are in the preview
        # template but still in Meta.fields.
        outgoing_fields = [
            "send_welcome_email_to_new_members",
            "send_membership_expiration_reminders_30_days",
            "send_membership_expiration_reminders",
            "send_membership_renewal_confirmation",
        ]
        layout_fields.append(Fieldset("Outgoing emails", "mailing_address", *outgoing_fields))
        self.helper.layout = Layout(*layout_fields)
        if show_email_routing:
            # With SES routing, members route via contact_email_member instead.
            self.fields.pop("contact_email", None)
            self.fields.pop("show_contact_email_publicly", None)
        else:
            # Drop the dropdown routing fields entirely so they are not posted.
            self.fields.pop("auction_email_member", None)
            self.fields.pop("contact_email_member", None)
            if "contact_email" in self.fields:
                self.fields["contact_email"].label = "Membership email address"
                self.fields[
                    "contact_email"
                ].help_text = "Replies to outgoing membership emails will be sent to this address."
        if club and club.pk and show_email_routing:
            base_qs = (
                club.members.filter(is_deleted=False)
                .filter((Q(email__isnull=False) & ~Q(email="")) | (Q(user__email__isnull=False) & ~Q(user__email="")))
                .order_by("name", "email")
            )
            auction_qs = base_qs.filter(Q(permission_admin=True) | Q(permission_manage_auctions=True))
            contact_qs = base_qs.filter(Q(permission_admin=True) | Q(permission_add_edit=True))
            # Determine the fallback person shown in the help text
            auction_fallback = club._first_email_member_by_priority(Q(permission_manage_auctions=True))
            contact_fallback = club._first_email_member_by_priority(Q(permission_add_edit=True))
        else:
            auction_qs = ClubMember.objects.none()
            contact_qs = ClubMember.objects.none()
            auction_fallback = None
            contact_fallback = None

        def _fallback_label(member):
            if not member:
                return ""
            name = member.name or member.routing_email
            email = member.routing_email
            if name and email and name != email:
                return f" ({name} <{email}>)"
            if email:
                return f" ({email})"
            return ""

        if show_email_routing:
            self.fields["auction_email_member"] = _ClubEmailMemberChoiceField(
                queryset=auction_qs,
                required=False,
                label="Auction replies",
                help_text=(
                    f"Replies sent to {club.auction_sender_email or 'club-slug-auctions@your-domain'} are routed to this member. "
                    f"Leave blank to fall back to the first club admin or auction manager with an email address{_fallback_label(auction_fallback)}."
                ),
            )
            self.fields["contact_email_member"] = _ClubEmailMemberChoiceField(
                queryset=contact_qs,
                required=False,
                label="Contact replies",
                help_text=(
                    f"Replies sent to {club.contact_sender_email or 'club-slug-contact@your-domain'} are routed to this member. "
                    f"Leave blank to fall back to the first club admin or membership manager with an email address{_fallback_label(contact_fallback)}."
                ),
            )
        self.fields["send_welcome_email_to_new_members"].label = "Send welcome letter to new club members"
        self.fields[
            "send_membership_expiration_reminders_30_days"
        ].label = "Send expiration reminder 30 days before membership expires"
        self.fields[
            "send_membership_expiration_reminders"
        ].label = "Send expiration reminder the day before membership expires"
        self.fields["send_membership_renewal_confirmation"].label = "Send membership renewal confirmation"
        reminder_help = (
            "Each reminder has a button to pay, so it needs integrated membership payments. "
            "Only sent to members who have paid at least once."
        )
        self.fields["send_membership_expiration_reminders_30_days"].help_text = reminder_help
        self.fields["send_membership_expiration_reminders"].help_text = reminder_help
        if not payments_enabled:
            self.fields["send_membership_expiration_reminders_30_days"].disabled = True
            self.fields["send_membership_expiration_reminders"].disabled = True
            self.fields[
                "send_membership_expiration_reminders_30_days"
            ].help_text = "No connected payment account, expiration emails will not be sent"
            self.fields[
                "send_membership_expiration_reminders"
            ].help_text = "No connected payment account, expiration emails will not be sent"
            self.fields["expiring_soon_include_auction"].disabled = True

    _EMAIL_TEXT_FIELDS = [
        "welcome_opening",
        "welcome_closing",
        "renewal_opening",
        "renewal_closing",
        "expiring_soon_opening",
        "expiring_soon_closing",
    ]
    # Excludes "<" too, to avoid quadratic scanning (as in donations.py).
    _HTML_TAG_RE = re.compile(r"<[^<>]+>")
    _URL_RE = re.compile(r"https?://", re.IGNORECASE)

    def clean_contact_email(self):
        """``Club.contact_email`` is a ``CharField``, so its form field validates nothing on its own --
        and this is the address members' replies are sent to.
        """
        return clean_email_address(self.cleaned_data.get("contact_email")) or None

    def clean(self):
        cleaned = super().clean()
        for field_name in self._EMAIL_TEXT_FIELDS:
            value = cleaned.get(field_name, "") or ""
            if self._HTML_TAG_RE.search(value):
                self.add_error(field_name, "HTML tags are not allowed in email text.")
            elif self._URL_RE.search(value):
                self.add_error(field_name, "Links (URLs) are not allowed in email text.")
        sends_email = any(
            cleaned.get(name)
            for name in (
                "send_welcome_email_to_new_members",
                "send_membership_expiration_reminders_30_days",
                "send_membership_expiration_reminders",
                "send_membership_renewal_confirmation",
            )
        )
        if sends_email and not (cleaned.get("mailing_address") or "").strip():
            self.add_error("mailing_address", "Add a mailing address to send these emails.")
        return cleaned


class ClubBapSettingsForm(forms.ModelForm):
    """Form for BAP admins to configure Breeder Award Program settings for a club."""

    class Meta:
        model = Club
        fields = [
            "auto_add_points",
            "points_per_lot",
            "points_for_custom_checkbox",
            "points_for_cares_species",
            "min_quantity",
            "days_between_same_name_lots",
            "days_between_same_species_lots",
            "only_active_members_can_participate",
            "only_donation_lots",
            "only_sold_lots",
            "no_min_bids",
            "separate_hap",
            "separate_cap",
            "bap_past_years",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.helper = FormHelper()
        self.helper.form_method = "post"
        self.helper.layout = Layout(
            Fieldset(
                "Point rules",
                "auto_add_points",
                "points_per_lot",
                "points_for_custom_checkbox",
                "points_for_cares_species",
                "min_quantity",
                "days_between_same_name_lots",
                "days_between_same_species_lots",
                "only_active_members_can_participate",
                "only_donation_lots",
                "only_sold_lots",
                "no_min_bids",
                "separate_hap",
                "separate_cap",
                "bap_past_years",
            ),
        )
        # Left off a saved form (older clients, tests) means no bonus, not an error.
        self.fields["points_for_cares_species"].required = False
        self.fields["bap_past_years"].required = False
        self.helper.add_input(Submit("submit", "Save BAP settings", css_class="btn-primary"))

    def clean_points_for_cares_species(self):
        return self.cleaned_data.get("points_for_cares_species") or 0

    def clean_bap_past_years(self):
        value = self.cleaned_data.get("bap_past_years")
        # Left off (older clients, tests) keeps what the club has; a blank box means none.
        if "bap_past_years" not in self.data:
            return self.instance.bap_past_years
        return value or 0


class ClubBapCategoryOverrideForm(forms.ModelForm):
    """Inline form for adding/updating a per-category BAP point override for a club."""

    category = forms.ModelChoiceField(
        queryset=Category.objects.all().order_by("name"),
        widget=autocomplete.ModelSelect2(url="category-autocomplete"),
        label="Category",
    )

    class Meta:
        model = ClubBapCategoryOverride
        fields = ["category", "points"]
        widgets = {
            "points": forms.NumberInput(attrs={"class": "form-control form-control-sm", "style": "width:6rem"}),
        }


class SpeciesAdminForm(forms.ModelForm):
    """Add a species, strain or hybrid from the site.

    The list is imported and will always miss things clubs sell, and lot forms accept only listed names.
    The scientific name is one box, split on the space. A strain is a picked parent. A hybrid is a
    checkbox with a trade name and no scientific name. Rows are ``source="admin"``, never folded by
    ``import_fishbase``.
    """

    scientific_name_input = forms.CharField(
        label="Scientific name",
        max_length=250,
        required=False,
        help_text="Genus and species, e.g. <i>Ancistrus cirrhosus</i>. A genus on its own is fine.",
    )
    other_names = forms.CharField(
        label="Other common names",
        required=False,
        widget=forms.Textarea(attrs={"rows": 2}),
        help_text="One per line, or separated by commas. These are what people actually type into a lot name.",
    )
    lot_name = forms.CharField(widget=forms.HiddenInput(), required=False)
    attach_to_lots = forms.BooleanField(
        required=False,
        initial=True,
        label="Set this species on the lots with that name, and remember the name",
    )

    class Meta:
        model = Species
        fields = [
            "common_name",
            "is_hybrid",
            "variety",
            "parent",
            "category",
            "freshwater",
            "brackish",
            "saltwater",
            "breeder_points",
        ]

    def __init__(self, *args, lot_name="", lot_count=0, added_by=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.lot_count = lot_count
        self.added_by = added_by
        self.fields["common_name"].label = "Common name"
        self.fields["common_name"].help_text = "What the picker shows in brackets, e.g. Bristlenose pleco."
        self.fields["variety"].label = "Strain or hybrid name"
        self.fields["variety"].help_text = (
            "For a strain or cultivar, e.g. Blue Dream — pick the species it is a strain of below. "
            "For a hybrid, the name the trade uses, e.g. Tibee."
        )
        self.fields["is_hybrid"].label = "This is a hybrid"
        self.fields["is_hybrid"].help_text = (
            "A cross with no accepted scientific name — a tibee shrimp, a flowerhorn. Leave the "
            "scientific name blank and name the cross above; it shows as <i>Hybrid 'Tibee'</i>, so a "
            "judge reading the label can see what it is."
        )
        self.fields["parent"].label = "Strain of"
        self.fields["parent"].required = False
        self.fields["parent"].widget = autocomplete.ModelSelect2(
            url="species-autocomplete",
            attrs={"data-placeholder": "Search the species list…", "style": "width: 100%"},
        )
        # Re-assign the queryset to rebind widget.choices, or re-rendering after an error dies in dal.
        # Nominal species only, no hybrids.
        self.fields["parent"].queryset = visible_species(added_by).filter(parent__isnull=True, is_hybrid=False)
        self.fields["parent"].help_text = (
            "Leave blank for an ordinary species. A strain keeps its parent's genus and epithet, so "
            "breeder points and BAP genus rules still see the plain species."
        )
        self.fields["category"].widget = autocomplete.ModelSelect2(
            url="category-autocomplete", attrs={"data-placeholder": "Search categories…", "style": "width: 100%"}
        )
        self.fields["category"].queryset = Category.objects.all().order_by("name")
        self.fields["category"].help_text = "Lots with this species are filed here automatically."
        self.fields["freshwater"].initial = True
        if lot_name:
            self.fields["lot_name"].initial = lot_name
            self.fields["attach_to_lots"].label = (
                f"Also set this species on the {lot_count} lot{'' if lot_count == 1 else 's'} "
                f"called \u201c{lot_name}\u201d, and remember the name for next time"
            )
        else:
            self.fields["attach_to_lots"].widget = HiddenInput()
        add_bootstrap_classes(self)
        self.helper = FormHelper()
        self.helper.form_method = "post"
        self.helper.layout = Layout(
            Div(
                Div("scientific_name_input", css_class="col-md-6"),
                Div("common_name", css_class="col-md-6"),
                Div("parent", css_class="col-md-6"),
                Div("variety", css_class="col-md-6"),
                Div("is_hybrid", css_class="col-md-12"),
                Div("other_names", css_class="col-md-12"),
                Div("category", css_class="col-md-6"),
                Div("breeder_points", css_class="col-md-6"),
                Div("freshwater", css_class="col-md-2"),
                Div("brackish", css_class="col-md-2"),
                Div("saltwater", css_class="col-md-2"),
                Div("attach_to_lots", css_class="col-md-12 mt-2"),
                "lot_name",
                css_class="row",
            ),
            Submit("submit", "Add species", css_class="btn-success mt-2"),
        )

    def clean(self):
        cleaned_data = super().clean()
        typed = (cleaned_data.get("scientific_name_input") or "").strip()
        parent = cleaned_data.get("parent")
        variety = (cleaned_data.get("variety") or "").strip()
        is_hybrid = bool(cleaned_data.get("is_hybrid"))
        if is_hybrid:
            # A hybrid has only a name; anything else is a contradiction.
            if parent:
                self.add_error("parent", "A hybrid is not a strain of one species — that is what makes it a hybrid.")
            if typed:
                self.add_error(
                    "scientific_name_input", "Leave this blank for a hybrid: a cross has no scientific name."
                )
            if not variety:
                self.add_error("variety", "Give the hybrid the name the trade uses for it, e.g. Tibee.")
                return cleaned_data
            cleaned_data["genus"] = ""
            cleaned_data["species"] = ""
        else:
            if variety and not parent:
                self.add_error(
                    "parent",
                    "A strain has to say which species it is a strain of.  "
                    "Tick “this is a hybrid” if it is a cross with no species of its own.",
                )
            if parent and not variety:
                self.add_error("variety", "Give the strain a name, e.g. Blue Dream.")
            # A strain takes its parent's name.
            if parent:
                cleaned_data["genus"] = parent.genus
                cleaned_data["species"] = parent.species
            elif typed:
                cleaned_data["genus"], cleaned_data["species"] = split_scientific_name(typed)
            else:
                self.add_error(
                    "scientific_name_input", "Enter a scientific name, or pick a species to add a strain to."
                )
                return cleaned_data
        clash = species_already_named(
            cleaned_data["genus"], cleaned_data["species"], variety, user=self.added_by, is_hybrid=is_hybrid
        )
        if clash:
            # Point at the existing row.
            if self.added_by and self.added_by.is_superuser:
                message = mark_safe(  # noqa: S308 - the only interpolation is a URL we build and an escaped name
                    f"{escape(clash.label)} is already on the list. "
                    f'<a href="/admin/auctions/species/{clash.pk}/change/">Edit it</a> instead.'
                )
            else:
                message = f"{clash.label} is already on the list — search for it on the lot form instead."
            self.add_error("scientific_name_input", message)
        return cleaned_data

    def save(self, commit=True):
        species = super().save(commit=False)
        species.genus = self.cleaned_data["genus"]
        species.species = self.cleaned_data["species"]
        # A hybrid needs a common name to be typeable.
        if species.is_hybrid and not species.common_name:
            species.common_name = species.variety[:255]
        species.source = "admin"
        # A club selling one beats FishBase's column.
        species.in_trade_override = True
        species.added_by = self.added_by
        # The obvious club, if any (UserData.only_club).
        species.club = self.added_by.userdata.only_club if self.added_by else None
        # Superusers add for everyone; others' rows are private until approved.
        species.approved = bool(self.added_by and self.added_by.is_superuser)
        if commit:
            species.save()
            names = re.split(r"[,\n]+", self.cleaned_data.get("other_names") or "")
            # A hybrid's strain name goes in the name table, which matching reads.
            wanted = [species.common_name] + [name.strip() for name in names]
            if species.is_hybrid and species.variety:
                wanted.append(species.variety)
            seen = set()
            for index, name in enumerate(wanted):
                key = (name or "").strip().lower()
                if not key or key in seen:
                    continue
                seen.add(key)
                SpeciesCommonName.objects.create(
                    species=species,
                    name=name.strip()[:255],
                    language="English",
                    is_preferred=(index == 0),
                    source="admin",
                    # Names share the species' approval.
                    approved=species.approved,
                    added_by=species.added_by,
                    club=species.club,
                )
            Species.recompute_trade_ranks(genus=species.genus)
        return species


class SpeciesCommonNameForm(forms.Form):
    """Add a common name to a species already on the list: the usual fix for an unmatched lot name, instead
    of a duplicate species. Scoped like species, since names are read first.
    """

    species = forms.ModelChoiceField(
        queryset=Species.objects.none(),
        label="Species",
        help_text="Search by scientific name, or by a name it already answers to.",
    )
    names = forms.CharField(
        label="Names people type",
        widget=forms.Textarea(attrs={"rows": 2}),
        help_text="One per line, or separated by commas. Lower case is fine; punctuation is ignored.",
    )
    lot_name = forms.CharField(widget=forms.HiddenInput(), required=False)
    attach_to_lots = forms.BooleanField(
        required=False,
        initial=True,
        label="Set this species on the lots with that name",
    )

    def __init__(self, *args, lot_name="", lot_count=0, added_by=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.added_by = added_by
        self.fields["species"].widget = autocomplete.ModelSelect2(
            url=f"{reverse('species-autocomplete')}?varieties=1",
            attrs={"data-placeholder": "Search the species list…", "style": "width: 100%"},
        )
        # After the widget, to rebind choices (as SpeciesAdminForm). Strains and hybrids included.
        self.fields["species"].queryset = visible_species(added_by)
        if lot_name:
            self.fields["lot_name"].initial = lot_name
            self.fields["names"].initial = lot_name
            self.fields["attach_to_lots"].label = (
                f"Also set this species on the {lot_count} lot{'' if lot_count == 1 else 's'} "
                f"called \u201c{lot_name}\u201d"
            )
        else:
            self.fields["attach_to_lots"].widget = HiddenInput()
        add_bootstrap_classes(self)
        self.helper = FormHelper()
        self.helper.form_method = "post"
        self.helper.layout = Layout(
            Div(
                Div("species", css_class="col-md-12"),
                Div("names", css_class="col-md-12"),
                Div("attach_to_lots", css_class="col-md-12 mt-2"),
                "lot_name",
                css_class="row",
            ),
            Submit("submit", "Add name", css_class="btn-success mt-2"),
        )

    def clean(self):
        cleaned_data = super().clean()
        species = cleaned_data.get("species")
        wanted = []
        seen = set()
        for name in re.split(r"[,\n]+", cleaned_data.get("names") or ""):
            name = name.strip()
            key = name.lower()
            if not name or key in seen:
                continue
            seen.add(key)
            wanted.append(name)
        if not wanted:
            self.add_error("names", "Enter at least one name.")
            return cleaned_data
        if species is None:
            return cleaned_data
        for name in wanted:
            # A name on two species makes lookups ambiguous.
            clash = species_carrying_common_name(name, user=self.added_by, exclude=species)
            if clash:
                self.add_error(
                    "names",
                    f"\u201c{name}\u201d is already the name for {clash.label}. "
                    "Two species with one name means neither of them can be found by it.",
                )
        cleaned_data["names"] = wanted
        return cleaned_data

    def save(self):
        """Create the names, and return the ones that changed: new, or approved by a superuser naming them."""
        species = self.cleaned_data["species"]
        # Superusers approve their own; others need admin approval.
        approved = bool(self.added_by and self.added_by.is_superuser)
        created = []
        for name in self.cleaned_data["names"]:
            row, was_created = SpeciesCommonName.objects.get_or_create(
                species=species,
                name_normalized=normalize_species_name(name),
                defaults={
                    "name": name[:255],
                    "language": "English",
                    "source": "admin",
                    "approved": approved,
                    "added_by": self.added_by,
                    "club": self.added_by.userdata.only_club if self.added_by else None,
                },
            )
            if was_created:
                created.append(row)
            elif approved and not row.approved:
                # Somebody's private name, which a superuser naming it approves.
                row.approved = True
                row.save(update_fields=["approved"])
                created.append(row)
        return created


class ClubBapGenusOverrideForm(forms.ModelForm):
    """Add or update a club's per-genus point override. Free text; :meth:`clean_genus` rejects typos."""

    class Meta:
        model = ClubBapGenusOverride
        fields = ["genus", "points"]
        widgets = {
            "genus": forms.TextInput(
                attrs={"class": "form-control form-control-sm", "placeholder": "Tropheus", "list": "bap-genus-list"}
            ),
            "points": forms.NumberInput(attrs={"class": "form-control form-control-sm", "style": "width:6rem"}),
        }

    def clean_genus(self):
        genus = (self.cleaned_data.get("genus") or "").strip().capitalize()
        if not genus:
            message = "Enter a genus"
            raise forms.ValidationError(message)
        if not Species.objects.filter(genus=genus).exists():
            message = (
                f"No species in the database belong to the genus {genus}.  Check the spelling — a rule "
                "for a genus that doesn't exist would never award anything."
            )
            raise forms.ValidationError(message)
        return genus


class BapAwardForm(forms.ModelForm):
    """Form for club BAP admins to create or edit a BapAward record."""

    club_slug = forms.CharField(widget=forms.HiddenInput(), required=False)

    class Meta:
        model = BapAward
        fields = ["club_member", "date", "points", "hap_points", "cap_points", "notes"]
        widgets = {
            "date": forms.DateInput(attrs={"type": "date"}),
            "notes": forms.Textarea(attrs={"rows": 2}),
        }

    def __init__(
        self, *args, post_url=None, delete_url=None, club=None, show_hap=False, show_cap=False, lot=None, **kwargs
    ):
        super().__init__(*args, **kwargs)
        club_slug = club.slug if club else ""
        self.fields["club_slug"].initial = club_slug
        self.fields["club_member"].widget = autocomplete.ModelSelect2(
            url="club-member-autocomplete",
            forward=["club_slug"],
            attrs={"data-placeholder": "Search for a member…", "data-html": True, "style": "width: 100%"},
        )
        if club:
            self.fields["club_member"].queryset = ClubMember.objects.filter(club=club, is_deleted=False).order_by(
                "name"
            )
        if not self.instance.pk and not self.initial.get("date"):
            self.fields["date"].initial = timezone.localdate()
        self.fields["points"].label = "BAP points"
        self.fields["hap_points"].label = "HAP points"
        self.fields["cap_points"].label = "CAP points"
        if not show_hap:
            del self.fields["hap_points"]
        if not show_cap:
            del self.fields["cap_points"]

        self.helper = FormHelper()
        self.helper.form_method = "post"
        layout_fields = list(self.fields.keys())

        prefix_items = []
        if lot:
            prefix_items.append(
                LiteralHTML(
                    format_html('<p class="text-muted mb-2"><small>Lot: <strong>{}</strong></small></p>', lot.lot_name)
                )
            )
        if prefix_items:
            layout_fields = prefix_items + layout_fields
        if delete_url:
            footer = Div(
                HTML(
                    f'<button hx-post="{delete_url}" hx-target="#modals-here" hx-confirm="Delete this award?" type="button" class="btn btn-danger btn-sm">Delete</button>'
                ),
                HTML(
                    '<button type="button" class="btn btn-secondary btn-sm ms-auto" onmousedown="event.preventDefault()" onclick="closeModal()">Cancel</button>'
                ),
                HTML(
                    f'<button hx-post="{post_url}" hx-target="#modals-here" hx-include="closest form" type="button" class="btn btn-primary btn-sm ms-2">Save</button>'
                ),
                css_class="modal-footer px-0 d-flex",
            )
        elif post_url:
            footer = Div(
                HTML(
                    '<button type="button" class="btn btn-secondary btn-sm" onmousedown="event.preventDefault()" onclick="closeModal()">Cancel</button>'
                ),
                HTML(
                    f'<button hx-post="{post_url}" hx-target="#modals-here" hx-include="closest form" type="button" class="btn btn-primary btn-sm ms-2">Save</button>'
                ),
                css_class="modal-footer px-0",
            )
        else:
            footer = None
        self.helper.layout = Layout(*layout_fields, *([] if footer is None else [footer]))


def welcome_letter_help(club, field, unset_word, prefix=""):
    """Help text for a field that decides whether somebody gets the club's welcome letter, and greys the
    field out when the club sends none. Unset, they get it when they first pay dues
    (``ClubMember.welcome_after_first_payment``), which only happens in a club that takes dues.
    """
    if club and not club.send_welcome_email_to_new_members:
        field.disabled = True
        return f"{prefix} {club.name} doesn't send welcome letters. Turn them on from its Emails page.".strip()
    if club is None or club.charges_dues:
        return f"{prefix} {unset_word}, they get it when they first pay dues.".strip()
    return prefix


class ClubMemberAdminForm(MarksClubMemberAdminEditedMixin, forms.ModelForm):
    """Club admin edit form for a member. With ``auctiontos``, adds auction fields (pickup location,
    is_club_member) and hides club-wide ones (contact status, Discord).
    """

    # Extra fields for auction context (not on ClubMember model)
    pickup_location = forms.ModelChoiceField(queryset=PickupLocation.objects.none(), required=False)
    is_club_member = forms.BooleanField(required=False, label="Alternate fees")

    class Meta:
        model = ClubMember
        fields = [
            "name",
            "memo",
            "email",
            "phone_number",
            "address",
            "contact_status",
            "send_welcome_email",
            "bidder_number",
            "bidding_allowed",
            "selling_allowed",
            "membership_carried_by",
        ]
        widgets = {
            "name": forms.TextInput(attrs={"placeholder": "Name"}),
            "memo": forms.TextInput(attrs={"placeholder": "Admin notes"}),
            "email": forms.EmailInput(attrs={"placeholder": "email@example.com"}),
            "phone_number": forms.TextInput(attrs={"placeholder": "(555) 555-1234"}),
            "address": forms.Textarea(attrs={"placeholder": "123 Main St, City, State", "rows": 3}),
            "bidder_number": forms.TextInput(attrs={"placeholder": "Auto"}),
        }
        # Help texts stripped; is_club_member's is set below.
        help_texts = dict.fromkeys(fields, "")

    def __init__(self, *args, post_url=None, read_only=False, club=None, auctiontos=None, auction=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.helper = FormHelper()
        self.helper.form_method = "post"
        self._club = club
        self._auctiontos = auctiontos

        # auctiontos when editing; auction when creating in check-in mode.
        auction = auctiontos.auction if auctiontos else auction
        show_pickup = bool(auction and auction.multi_location)
        # Manual alternate-fees checkbox only for the custom split.
        show_alt_fees = bool(auction and auction.alternate_split_mode == "custom")
        in_auction_context = bool(auctiontos or auction)

        if show_pickup:
            self.fields["pickup_location"].queryset = auction.location_qs
            self.fields["pickup_location"].initial = auctiontos.pickup_location_id if auctiontos else None
        else:
            self.fields["pickup_location"].widget = forms.HiddenInput()

        if show_alt_fees and auction:
            help_text = "Check to apply alternate fees: "
            fee_parts = []
            if auction.lot_entry_fee_for_club_members:
                fee_parts.append(f"${auction.lot_entry_fee_for_club_members} lot entry fee")
            if auction.winning_bid_percent_to_club_for_club_members:
                fee_parts.append(f"{auction.winning_bid_percent_to_club_for_club_members}% club cut")
            if fee_parts:
                help_text += ", ".join(fee_parts)
            else:
                help_text = "Check to charge no selling fees (are your rules set up correctly?)"
            label = (
                auction.alternative_split_label.capitalize() if auction.alternative_split_label else "Alternate fees"
            )
            self.fields["is_club_member"].help_text = help_text
            self.fields["is_club_member"].label = label
            if auctiontos:
                self.fields["is_club_member"].initial = auctiontos.is_club_member
        else:
            self.fields["is_club_member"].widget = forms.HiddenInput()

        # Required but hidden in auction context: a hidden input keeps it valid.
        if in_auction_context:
            self.fields["contact_status"].widget = forms.HiddenInput()
            self.fields["contact_status"].initial = (
                self.instance.contact_status if self.instance and self.instance.pk else "contact"
            )
        show_welcome_email = not (
            self.instance and self.instance.pk and (self.instance.welcome_email_sent or self.instance.source == "csv")
        )
        if not show_welcome_email or in_auction_context:
            self.fields["send_welcome_email"].widget = forms.HiddenInput()
            self.fields["send_welcome_email"].required = False
            instance_obj = self.instance if self.instance and self.instance.pk else None
            self.fields["send_welcome_email"].initial = instance_obj.send_welcome_email if instance_obj else True
        else:
            self.fields["send_welcome_email"].label = "Send welcome letter"
            self.fields["send_welcome_email"].required = False
            if not (self.instance and self.instance.pk):
                self.fields["send_welcome_email"].initial = True
            letter_club = club or (self.instance.club if self.instance and self.instance.pk else None)
            self.fields["send_welcome_email"].help_text = welcome_letter_help(
                letter_club, self.fields["send_welcome_email"], "Unticked"
            )

        # Editing only, here and from a club-managed auction's user list, where some clubs keep their whole
        # member list. Dropped rather than hidden, so a form without it never clears it.
        member = self.instance if self.instance and self.instance.pk else None
        club_for_member = club or (member.club if member else None)
        show_carried = bool(member and club_for_member.charges_dues)
        if show_carried:
            field = self.fields["membership_carried_by"]
            field.widget = autocomplete.ModelSelect2(
                url="club-member-autocomplete",
                forward=[forward.Const(club_for_member.slug, "club_slug"), forward.Const(member.pk, "carrier_for")],
                attrs={"data-placeholder": "Nobody: pays their own", "data-html": True, "style": "width: 100%"},
            )
            # After the widget: setting the queryset is what hands the widget its choices.
            field.queryset = ClubMember.objects.filter(
                club=club_for_member, is_deleted=False, membership_carried_by__isnull=True
            ).exclude(pk=member.pk)
        else:
            del self.fields["membership_carried_by"]

        # Hide unused permission fields; not required so hidden values validate.
        if in_auction_context and auction:
            if not auction.only_approved_sellers:
                self.fields["selling_allowed"].widget = forms.HiddenInput()
                self.fields["selling_allowed"].required = False
            if not auction.only_approved_bidders:
                self.fields["bidding_allowed"].widget = forms.HiddenInput()
                self.fields["bidding_allowed"].required = False
            # From auctiontos when editing; True for new check-ins.
            if auctiontos:
                self.fields["selling_allowed"].initial = auctiontos.selling_allowed
                self.fields["bidding_allowed"].initial = auctiontos.bidding_allowed
            else:
                instance_obj = self.instance if self.instance and self.instance.pk else None
                self.fields["selling_allowed"].initial = instance_obj.selling_allowed if instance_obj else True
                self.fields["bidding_allowed"].initial = instance_obj.bidding_allowed if instance_obj else True

        # Layout: bidder_number | memo; name; email | phone; address; contact_status (hidden in auction
        # context, but must be in the layout for crispy to render it); bidding | selling;
        # is_club_member; pickup_location.
        if in_auction_context:
            contact_status_fields: list = [Field("contact_status")]
        else:
            contact_status_fields = ["contact_status"]

        bidding_selling_row = Div(
            Div("bidding_allowed", css_class="col-md-6"),
            Div("selling_allowed", css_class="col-md-6"),
            css_class="row",
        )
        alt_fees_field: list = ["is_club_member"] if show_alt_fees else []
        pickup_field: list = ["pickup_location"] if show_pickup else []

        base_fields = [
            Div(
                Div("bidder_number", css_class="col-md-4"),
                Div("memo", css_class="col-md-8"),
                css_class="row",
            ),
            "name",
            Div(
                Div("email", css_class="col-md-6"),
                Div("phone_number", css_class="col-md-6"),
                css_class="row",
            ),
            "address",
            *contact_status_fields,
            *(["membership_carried_by"] if show_carried else []),
            "send_welcome_email",
            bidding_selling_row,
            *alt_fees_field,
            *pickup_field,
        ]

        if read_only:
            for field in self.fields.values():
                field.disabled = True
                if hasattr(field.widget, "attrs"):
                    field.widget.attrs["style"] = "color: inherit; -webkit-text-fill-color: currentColor; opacity: 1;"
            self.helper.layout = Layout(
                *base_fields,
                Div(
                    HTML(
                        '<button type="button" class="btn btn-secondary" onmousedown="event.preventDefault()" onclick="closeModal()">Close</button>'
                    ),
                    css_class="modal-footer",
                ),
            )
        elif post_url:
            self.helper.layout = Layout(
                *base_fields,
                Div(
                    HTML(
                        '<button type="button" class="btn btn-secondary" onmousedown="event.preventDefault()" onclick="closeModal()">Cancel</button>'
                    ),
                    HTML(
                        f'<button hx-post="{post_url}" hx-target="#modals-here" hx-include="closest form" type="button" class="btn btn-primary ms-2">Save</button>'
                    ),
                    css_class="modal-footer",
                ),
            )
        else:
            self.helper.layout = Layout(*base_fields)
            self.helper.add_input(Submit("submit", "Save", css_class="btn-primary"))

    def clean_bidder_number(self):
        bidder_number = (self.cleaned_data.get("bidder_number") or "").strip()
        if not bidder_number:
            return bidder_number
        club = self._club or (self.instance.club if self.instance and self.instance.pk else None)
        if not club:
            return bidder_number
        if member_holding_bidder_number(club, bidder_number, exclude_member=self.instance):
            msg = f"Bidder number '{bidder_number}' is already used by another member in this club."
            raise forms.ValidationError(msg)
        # No check against the club's auctions: saving takes the number from its holder
        # (services.set_member_bidder_number); the live validation names them first.
        return bidder_number

    def clean_membership_carried_by(self):
        carrier = self.cleaned_data.get("membership_carried_by")
        if not carrier:
            return carrier
        carried = self.instance.carried_memberships.filter(is_deleted=False).first()
        if carried:
            msg = f"{self.instance} already carries {carried}'s membership."
            raise forms.ValidationError(msg)
        if self.instance.paypal_subscription_id:
            msg = f"{self.instance} renews automatically through PayPal. Cancel that subscription first."
            raise forms.ValidationError(msg)
        return carrier


class ClubMemberDiscordForm(MarksClubMemberAdminEditedMixin, forms.ModelForm):
    """Form for managing a club member's Discord integration settings."""

    class Meta:
        model = ClubMember
        fields = ["discord_id", "discord_role_auto_managed", "discord_role_override"]
        widgets = {
            "discord_id": forms.TextInput(attrs={"placeholder": "Discord user ID (e.g. 123456789012345678)"}),
        }
        help_texts = dict.fromkeys(fields, "")

    def __init__(self, *args, post_url=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.helper = FormHelper()
        self.helper.form_method = "post"

        instance = self.instance if self.instance and self.instance.pk else None

        # Restrict override queryset to roles the bot can manage
        if instance and instance.club:
            self.fields["discord_role_override"].queryset = instance.club.discord_roles.filter(bot_can_manage=True)
        else:
            from .models import ClubDiscordRole

            self.fields["discord_role_override"].queryset = ClubDiscordRole.objects.none()

        self.fields["discord_role_auto_managed"].required = False

        # Discord ID: read-only with Clear when set, editable when blank.
        from django.utils.html import format_html

        has_discord_id = bool(instance and instance.discord_id)
        if has_discord_id:
            discord_id_row = LiteralHTML(
                format_html(
                    '<div class="mb-3">'
                    '<label class="form-label" for="id_discord_id">Discord ID</label>'
                    '<div class="input-group">'
                    '<input type="text" name="discord_id" id="id_discord_id" maxlength="100"'
                    ' value="{}" readonly class="form-control" autocomplete="off">'
                    '<button class="btn btn-danger" type="button" id="clear-discord-id-btn">'
                    "Clear</button>"
                    "</div></div>",
                    instance.discord_id,
                )
            )
        else:
            discord_id_row = Field("discord_id")

        discord_config_url = (
            reverse("club_discord_config", kwargs={"slug": instance.club.slug}) if instance and instance.club else "#"
        )
        help_text_html = HTML(
            f'<div class="alert alert-warning py-2 small mb-3">'
            f"You most likely do not need to change the settings here &mdash; users can connect their own Discord account using the join button. "
            f'<a href="{discord_config_url}">Click here to configure your club\'s Discord.</a>'
            f"</div>"
        )

        layout_fields = [
            help_text_html,
            discord_id_row,
            "discord_role_auto_managed",
            Field("discord_role_override", wrapper_class="discord-role-override-field"),
        ]

        if post_url:
            self.helper.layout = Layout(
                *layout_fields,
                Div(
                    HTML(
                        '<button type="button" class="btn btn-secondary" onmousedown="event.preventDefault()" onclick="closeModal()">Cancel</button>'
                    ),
                    HTML(
                        f'<button hx-post="{post_url}" hx-target="#modals-here" type="submit" class="btn btn-primary ms-2">Save</button>'
                    ),
                    css_class="modal-footer",
                ),
            )
        else:
            self.helper.layout = Layout(*layout_fields)
            self.helper.add_input(Submit("submit", "Save", css_class="btn-primary"))

    def clean_discord_id(self):
        value = (self.cleaned_data.get("discord_id") or "").strip()
        return value or None

    def clean_discord_role_override(self):
        role = self.cleaned_data.get("discord_role_override")
        if role and not role.bot_can_manage:
            msg = "The bot's role is not above this role in the Discord hierarchy — it cannot be assigned to members."
            raise forms.ValidationError(msg)
        return role


class ClubMemberPermissionsForm(MarksClubMemberAdminEditedMixin, forms.ModelForm):
    """Admin-only form to set permission bool fields on a ClubMember."""

    class Meta:
        model = ClubMember
        fields = [
            "permission_admin",
            "permission_edit_club",
            "permission_money",
            "permission_manage_auctions",
            "permission_manage_bap",
            "permission_manage_donations",
            "permission_send_announcements",
            "permission_edit_website",
            "permission_export",
            "permission_add_edit",
            "permission_view",
        ]

    def __init__(self, *args, post_url=None, **kwargs):
        super().__init__(*args, **kwargs)
        labels = {
            "permission_admin": "Club admin — can do everything, including assigning permissions to other members",
            "permission_edit_club": "Edit club settings — club setup, Discord, and API keys",
            "permission_money": "Manage membership and payments — membership/payment settings and treasurer's report",
            "permission_manage_auctions": "Manage auctions",
            "permission_manage_bap": "Award points — can manually add breeder award points to members' accounts and edit BAP settings",
            "permission_manage_donations": "Manage donations",
            "permission_send_announcements": "Send announcements — post to Discord, members' phones and the club's mailing list",
            "permission_edit_website": "Edit the website — pages, menu, board and forms on the club's own website",
            "permission_export": "CSV import/export — can import and export member data as CSV",
            "permission_add_edit": "Manage membership — add, delete, and edit member records, renew memberships",
            "permission_view": "View members — can see the member list, but not edit",
        }
        for field_name, label in labels.items():
            self.fields[field_name].label = label
        # Explain that the permission needs donation tracking on.
        club = getattr(self.instance, "club", None)
        self.fields["permission_manage_donations"].help_text = (
            "Allow the user to add and email vendors and manage club donations"
            if club and club.enable_donation_tracking
            else "Donation tracking is off right now, enable it in setup"
        )
        self.helper = FormHelper()
        self.helper.form_method = "post"
        self.helper.form_tag = True
        self.helper.layout = Layout(
            *self.Meta.fields,
            Div(
                HTML(
                    '<button type="button" class="btn btn-secondary" onmousedown="event.preventDefault()" onclick="closeModal()">Cancel</button>'
                ),
                HTML(
                    f'<button hx-post="{post_url}" hx-target="#modals-here" hx-include="closest form" type="button" class="btn btn-primary ms-2">Save</button>'
                ),
                css_class="modal-footer",
            ),
        )


class ClubTreasurerReportForm(forms.Form):
    start_date = forms.DateField(
        widget=forms.DateInput(attrs={"type": "date"}),
        required=False,
    )
    end_date = forms.DateField(
        widget=forms.DateInput(attrs={"type": "date"}),
        required=False,
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        add_bootstrap_classes(self)

    def clean(self):
        cleaned_data = super().clean()
        start_date = cleaned_data.get("start_date")
        end_date = cleaned_data.get("end_date")
        if start_date and end_date and start_date > end_date:
            self.add_error("end_date", "End date must be on or after the start date.")
        return cleaned_data


class ClubMoneyForm(forms.ModelForm):
    class Meta:
        model = ClubMoney
        fields = ["date", "amount", "description", "category"]
        widgets = {
            "date": forms.DateInput(attrs={"type": "date"}),
        }

    def __init__(self, *args, category_choices=None, **kwargs):
        super().__init__(*args, **kwargs)
        add_bootstrap_classes(self)
        if category_choices is not None:
            self.fields["category"].choices = category_choices


class ClubMoneyBalanceForm(forms.Form):
    account_balance = forms.DecimalField(
        max_digits=10, decimal_places=2, label="Enter your actual bank account balance"
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        add_bootstrap_classes(self)


class ClubMemberMergeTargetForm(forms.Form):
    target = forms.CharField(
        widget=autocomplete.Select2(
            url="club-member-merge-autocomplete",
            forward=["club_slug", "exclude_member"],
            attrs={
                "data-html": True,
                "data-container-css-class": "",
            },
        )
    )
    club_slug = forms.CharField(widget=HiddenInput())
    exclude_member = forms.IntegerField(widget=HiddenInput(), required=False)

    def __init__(self, club, source, *args, **kwargs):
        self.club = club
        self.source = source
        super().__init__(*args, **kwargs)
        self.fields["target"].label = f"Merge {self.source} with"
        self.fields["club_slug"].initial = club.slug
        self.fields["exclude_member"].initial = source.pk
        add_bootstrap_classes(self)

    def clean_target(self):
        target_pk = self.cleaned_data["target"]
        try:
            target = ClubMember.objects.get(pk=target_pk, club=self.club)
        except (ClubMember.DoesNotExist, ValueError) as exc:
            msg = "Select a member from this club"
            raise forms.ValidationError(msg) from exc
        if target == self.source:
            msg = "You can't merge a member with themselves"
            raise forms.ValidationError(msg)
        return target


class ClubMemberMergeReviewForm(MarksClubMemberAdminEditedMixin, forms.ModelForm):
    class Meta:
        model = ClubMember
        fields = ["name", "email", "phone_number", "address"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        add_bootstrap_classes(self)


class VolunteerJobForm(forms.ModelForm):
    """Admin form to ask for help with a job (Part 7). Bounty blank = volunteer."""

    class Meta:
        model = VolunteerJob
        fields = ["description", "bounty", "people_needed"]
        labels = {
            "description": "Job",
            "bounty": "Bounty",
            "people_needed": "How many people do you need?",
        }
        help_texts = {
            "bounty": "Leave blank for volunteer. Add an invoice adjustment to pay people for signing up for this job",
            "people_needed": "Jobs are first come, first serve",
        }
        widgets = {
            "description": forms.TextInput(attrs={"placeholder": "What do you need help with?"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["people_needed"].initial = 1
        self.fields["bounty"].required = False
        # A negative bounty would charge the volunteer.
        limit_number_field(self.fields["bounty"], min_value=0)
        add_bootstrap_classes(self)

    def clean_people_needed(self):
        value = self.cleaned_data["people_needed"]
        if value < 1:
            msg = "You need at least one person"
            raise forms.ValidationError(msg)
        return value


class SpeakerForm(forms.ModelForm):
    """Add or edit a directory speaker (who needn't have an account). Only `name` is required. No club
    picker: SpeakerCreateView infers it.
    """

    class Meta:
        model = Speaker
        fields = [
            "name",
            "visibility",
            "image",
            "url",
            "bio",
            "programs",
            "topics",
            "email",
            "phone",
            "website",
            "facebook_page",
            "location",
            "location_coordinates",
        ]
        widgets = {
            "name": forms.TextInput(attrs={"placeholder": "Jane Aquarist"}),
            "visibility": forms.RadioSelect(),
            "bio": forms.Textarea(attrs={"rows": 5, "placeholder": "A paragraph about the speaker."}),
            "programs": forms.Textarea(
                attrs={"rows": 4, "placeholder": "One talk per line, or however they list them."}
            ),
            "topics": forms.SelectMultiple(attrs={"size": 10}),
            "website": forms.URLInput(attrs={"placeholder": "https://example.com"}),
            "facebook_page": forms.URLInput(attrs={"placeholder": "https://www.facebook.com/..."}),
            "location": forms.TextInput(attrs={"placeholder": "Providence, RI"}),
        }
        help_texts = {
            "location": "Roughly where they travel from. Used for the map and the distance filter.",
            "programs": "The talks they offer.",
        }

    def __init__(self, *args, self_listing=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.self_listing = self_listing
        # Left out means unchanged (a new speaker's default is public).
        self.fields["visibility"].required = False
        self.fields["topics"].required = False
        self.fields["topics"].queryset = SpeakerTopic.objects.all()
        # A closed vocabulary (auctions/speaker_topics.py).
        self.fields["topics"].help_text = "Pick everything they talk about. Use Other if nothing fits."
        if self_listing:
            # Someone adding or editing themselves is "you", not "they".
            self.fields["name"].help_text = "Your name, as you'd like it on a meeting flyer."
            self.fields["visibility"].label = "Who can see your profile"
            self.fields["bio"].help_text = "A paragraph or two about yourself."
            self.fields["bio"].widget.attrs["placeholder"] = "A paragraph about yourself."
            self.fields["programs"].help_text = "The talks you offer."
            self.fields["programs"].widget.attrs["placeholder"] = "One talk per line, or however you list them."
            self.fields["topics"].help_text = "Pick everything you talk about. Use Other if nothing fits."
            self.fields[
                "location"
            ].help_text = "Roughly where you travel from. Used for the map and the distance filter."
        # Required when adding: no location means no map or distance filter.
        if not (self.instance and self.instance.pk):
            self.fields["location"].required = True
        self.fields["url"].required = False
        # Image-only accept lets the WebView offer the camera.
        self.fields["image"].widget.attrs["accept"] = "image/*"
        self.helper = FormHelper()
        self.helper.form_method = "post"
        # Required or the photo silently doesn't upload.
        self.helper.attrs = {"enctype": "multipart/form-data"}
        self.helper.layout = Layout(
            "name",
            "visibility",
            Fieldset(
                "Photo",
                "image",
                "url",
            ),
            "bio",
            "programs",
            Fieldset(
                "Topics",
                "topics",
            ),
            Fieldset(
                "Contact",
                Div(
                    Div("email", css_class="col-md-6"),
                    Div("phone", css_class="col-md-6"),
                    css_class="row",
                ),
                "website",
                "facebook_page",
            ),
            Fieldset(
                "Location",
                "location",
                "location_coordinates",
            ),
        )
        self.helper.add_input(Submit("submit", "Save speaker", css_class="btn-primary"))
        add_bootstrap_classes(self)

    def clean_name(self):
        name = (self.cleaned_data.get("name") or "").strip()
        if not name:
            msg = "Please enter your name" if self.self_listing else "Please enter the speaker's name"
            raise forms.ValidationError(msg)
        return name

    def clean_visibility(self):
        return self.cleaned_data.get("visibility") or self.instance.visibility or Speaker.VISIBILITY_PUBLIC

    def clean_url(self):
        """Validate that the URL points to an image. Same check LotImage's form runs."""
        url = self.cleaned_data.get("url")
        if not url:
            return url
        return validate_image_url(url, fetch=url != (self.instance.url if self.instance.pk else None))

    def clean_image(self):
        """Reject corrupt uploads as a field error (see CreateImageForm.clean_image)."""
        return clean_new_image_upload(self.cleaned_data.get("image"))


class SpeakerCommentForm(forms.ModelForm):
    """Leave a note about a speaker on their panel."""

    class Meta:
        model = SpeakerComment
        fields = ["body"]
        labels = {"body": ""}
        widgets = {
            "body": forms.Textarea(
                attrs={"rows": 3, "placeholder": "How did the talk go? Anything another club should know?"}
            ),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["body"].required = True
        add_bootstrap_classes(self)

    def clean_body(self):
        body = (self.cleaned_data.get("body") or "").strip()
        if not body:
            msg = "Please write something first"
            raise forms.ValidationError(msg)
        return body


class ClubDonationSettingsForm(forms.ModelForm):
    """Configure donation tracking for a club: whether it's on, and what its assistant is told."""

    class Meta:
        model = Club
        fields = [
            "enable_donation_tracking",
            "donation_followup_days",
            "donation_context",
            "donation_unsubscribe_link",
            "donation_sponsors_embed",
            # The dossier, for vendors whose donation request form is on their own site.
            "donation_legal_name",
            "donation_tax_id",
            "donation_tax_status",
            "donation_contact_name",
            "donation_phone",
            "donation_website",
            "donation_expected_attendance",
        ]
        widgets = {
            "donation_context": forms.Textarea(
                attrs={
                    "rows": 4,
                    "placeholder": "nonprofit id number or other information to use in the context of outgoing emails",
                }
            ),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.helper = FormHelper()
        self.helper.form_method = "post"
        self.helper.form_tag = False
        self.helper.disable_csrf = True
        self.fields["enable_donation_tracking"].label = "Enable donation tracking"
        # Agreeing to the terms (in a modal on the page) is switching this on.
        self.fields["enable_donation_tracking"].help_text = mark_safe(  # noqa: S308 - literal
            "Track which vendors you've asked for donations, and what they said. By using this "
            "feature you confirm that your club has read and accepted the "
            '<a href="#" data-bs-toggle="modal" data-bs-target="#donation-terms-modal">terms and '
            "conditions</a> that go along with it."
        )
        club = self.instance
        # The address lives in club settings now (every email the club sends carries it), so here it
        # is only shown.
        settings_link = reverse("club_edit", kwargs={"slug": club.slug}) if club and club.pk else ""
        if club and club.can_send_email:
            mailing_address_note = format_html(
                '<p class="small">Mailing address, put in your first email to each vendor: {} '
                '<a href="{}">Change it in club settings</a></p>',
                club.mailing_address_one_line,
                settings_link,
            )
        else:
            mailing_address_note = format_html(
                '<p class="small">Your first email to each vendor carries your club\'s mailing address. '
                '<a href="{}">Add it in club settings</a> before turning donation tracking on.</p>',
                settings_link,
            )
        self.helper.layout = Layout(
            "enable_donation_tracking",
            "donation_followup_days",
            "donation_context",
            "donation_unsubscribe_link",
            "donation_sponsors_embed",
            LiteralHTML(mailing_address_note),
            Fieldset(
                "Your details, for their form",
                HTML('<p class="text-muted">The answers a vendor\'s request form asks for, kept once.</p>'),
                "donation_legal_name",
                "donation_tax_id",
                "donation_tax_status",
                "donation_contact_name",
                "donation_phone",
                "donation_website",
                "donation_expected_attendance",
            ),
        )
        add_bootstrap_classes(self)

    def clean(self):
        # The first email to a vendor carries the club's postal address, which is set in club settings.
        cleaned_data = super().clean()
        if cleaned_data.get("enable_donation_tracking") and not self.instance.can_send_email:
            self.add_error(
                "enable_donation_tracking",
                "A donation email has to carry a postal address for the club. Add your mailing address "
                "in club settings first.",
            )
        return cleaned_data


class DonationVendorForm(forms.ModelForm):
    """Add or edit a vendor. Rendered in the modal that opens from the vendor's name."""

    #: The vendor already using the address typed, when ``clean_email`` refused it.
    email_owner = None

    #: Whether a webform vendor must come with the form's address; see :meth:`clean`.
    require_form_url = True

    #: A native date input: DateTimePickerInput doesn't initialize in HTMX modals.
    followup_due = forms.DateField(
        required=False,
        label="Follow up on",
        widget=forms.DateInput(attrs={"type": "date"}),
        help_text="When this vendor should show up as needing a nudge.",
    )

    class Meta:
        model = DonationVendor
        fields = [
            "name",
            "contact_name",
            "contact_method",
            "email",
            "contact_url",
            "status",
            "followup_due",
            "context",
            "website",
            "last_donated_on",
            "show_on_site",
        ]
        widgets = {
            "name": forms.TextInput(attrs={"placeholder": "Business name"}),
            "website": forms.TextInput(attrs={"placeholder": "https://example.com"}),
            "last_donated_on": forms.DateInput(attrs={"type": "date"}),
            "contact_name": forms.TextInput(attrs={"placeholder": "Who you talk to there"}),
            "email": forms.EmailInput(attrs={"placeholder": "email@example.com"}),
            "contact_url": forms.TextInput(attrs={"placeholder": "https://example.com/donation-requests"}),
            "context": forms.Textarea(
                attrs={
                    "rows": 3,
                    "placeholder": "What they sell, past donations, who introduced you — passed to the "
                    "language model when it writes an email",
                }
            ),
        }
        help_texts = {
            "context": "Better context, better results.",
            "email": "",
            "status": "",
        }

    def __init__(self, *args, post_url=None, club=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._club = club
        self.helper = FormHelper()
        self.helper.form_method = "post"
        if post_url:
            self.helper.form_action = post_url
        self.fields["contact_name"].required = False
        self.fields["email"].required = False
        self.fields["contact_url"].required = False
        # Optional so an older caller that doesn't know the field can't be refused by it; a missing
        # value means whatever this vendor already is, and email for a new one.
        self.fields["contact_method"].required = False
        vendor = self.instance if self.instance and self.instance.pk else None
        if vendor and vendor.followup_due:
            # A date input shows the local day of the stored datetime.
            self.initial["followup_due"] = timezone.localtime(vendor.followup_due).date()
        if vendor and vendor.unsubscribed:
            # Unsubscribed vendors can't be made contactable again.
            self.fields["status"].disabled = True
            self.fields[
                "status"
            ].help_text = "This vendor unsubscribed. They cannot be contacted again from any club on this site."
            self.fields["email"].disabled = True
        add_bootstrap_classes(self)
        base_fields = [
            "name",
            "contact_name",
            "contact_method",
            "email",
            "contact_url",
            "status",
            "followup_due",
            "context",
            "website",
            "last_donated_on",
            "show_on_site",
        ]
        if "show_on_site" in self.fields:
            # A yes/no menu rather than a checkbox, so a caller that leaves it out changes nothing.
            self.fields["show_on_site"] = forms.NullBooleanField(
                required=False,
                label="Thank them on the club website",
                help_text="For a year after their last donation.",
                widget=forms.NullBooleanSelect(attrs={"class": "form-select"}),
                initial=self.instance.show_on_site if vendor else True,
            )
        if not (self._club and (self._club.site_enabled or self._club.enable_donation_tracking)):
            # Only a club that thanks its sponsors on a website, ours or its own.
            for name in ("website", "last_donated_on", "show_on_site"):
                del self.fields[name]
                base_fields.remove(name)
        if not vendor:
            # New vendors start their clock today via save().
            del self.fields["followup_due"]
            base_fields.remove("followup_due")
        if post_url:
            # Submitted over HTMX; the response script closes the modal.
            self.helper.layout = Layout(
                *base_fields,
                Div(
                    HTML(
                        '<button type="button" class="btn btn-secondary" '
                        'onmousedown="event.preventDefault()" onclick="closeModal()">Cancel</button>'
                    ),
                    HTML(
                        f'<button hx-post="{post_url}" hx-target="#modals-here" hx-include="closest form" '
                        'type="button" class="btn btn-primary ms-2">Save</button>'
                    ),
                    css_class="modal-footer",
                ),
            )
        else:
            self.helper.layout = Layout(*base_fields)
            self.helper.add_input(Submit("submit", "Save", css_class="btn-primary"))

    def clean_email(self):
        """Shape first, then uniqueness. The column is a ``CharField``, so nothing else checks it, and
        an address typed wrong here is one nobody ever gets a reply from.
        """
        email = clean_email_address(self.cleaned_data.get("email"))
        if not email or not self._club:
            return email
        duplicates = DonationVendor.objects.filter(club=self._club, email=email, is_deleted=False)
        if self.instance and self.instance.pk:
            duplicates = duplicates.exclude(pk=self.instance.pk)
        existing = duplicates.first()
        if existing:
            self.email_owner = existing
            msg = f"{existing.name} already uses this email address."
            raise forms.ValidationError(msg)
        return email

    #: The website's sponsor fields: a caller that doesn't send one leaves it as it was.
    _KEPT_WHEN_ABSENT = {"website": "", "last_donated_on": None, "show_on_site": True}

    def clean_website(self):
        from .club_sites import safe_link

        raw = (self.cleaned_data.get("website") or "").strip()
        if raw and not safe_link(raw):
            msg = "That isn't a web address."
            raise forms.ValidationError(msg)
        return safe_link(raw)

    def clean_contact_method(self):
        """Left out means unchanged, and email for a vendor who doesn't exist yet."""
        method = self.cleaned_data.get("contact_method")
        if method:
            return method
        if self.instance and self.instance.pk:
            return self.instance.contact_method
        return DonationVendor.CONTACT_EMAIL

    def clean(self):
        """A webform vendor needs the address of the form, or the Contact button has nowhere to send anybody.
        ``add_donation_vendor`` lets one in without it (:attr:`require_form_url`): an agent adding a list
        often hasn't found the form yet, and refusing it cost hundreds of failed adds in one week."""
        cleaned_data = super().clean()
        method = cleaned_data.get("contact_method")
        missing = not (cleaned_data.get("contact_url") or "").strip()
        # One saved without it stays editable: a status or a note mustn't wait on somebody finding the form.
        already = self.instance.pk and self.instance.contact_method == method and not self.instance.contact_url
        if self.require_form_url and method == DonationVendor.CONTACT_WEBFORM and missing and not already:
            self.add_error("contact_url", "Which page is their request form on?")
        for name, default in self._KEPT_WHEN_ABSENT.items():
            absent = name not in self.data or (name == "show_on_site" and cleaned_data.get(name) is None)
            if name in self.fields and absent:
                cleaned_data[name] = getattr(self.instance, name) if self.instance.pk else default
        return cleaned_data

    def clean_contact_url(self):
        """A pasted address without a scheme is still the address they meant."""
        url = (self.cleaned_data.get("contact_url") or "").strip()
        if url and "://" not in url:
            url = f"https://{url}"
        if url:
            # It becomes a link: "javascript:alert(1)//://" used to get through as it was.
            try:
                URLValidator(schemes=["http", "https"])(url)
            except forms.ValidationError:
                msg = "Enter the web address of their request form."
                raise forms.ValidationError(msg) from None
        return url

    def clean_followup_due(self):
        """The picked day as the start of that local day."""
        day = self.cleaned_data.get("followup_due")
        if not day:
            return None
        return timezone.make_aware(datetime.datetime.combine(day, datetime.time.min), timezone.get_current_timezone())

    def save(self, commit=True):
        creating = not self.instance.pk
        vendor = super().save(commit=False)
        if self._club and not vendor.club_id:
            vendor.club = self._club
        if creating and not vendor.followup_due:
            vendor.followup_due = timezone.now()
        if commit:
            vendor.save()
        return vendor
