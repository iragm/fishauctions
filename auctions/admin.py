"""The Django admin: staff-only, and the few jobs that only live here.

Mostly registrations. The species bulk actions (approve, merge, not a duplicate) have no other
home, and ``export_to_csv`` serves every changelist. Not a permission boundary anything relies on.
"""

import datetime

from django.contrib import admin, messages
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from django.contrib.auth.models import User
from django.db.models import Count
from django.http import HttpResponse
from django.urls import reverse
from django.utils.html import format_html, format_html_join

from .admin_paginator import EstimatedCountPaginator
from .admin_performance import FlatInline, use_lookup_widgets
from .lot_feedback import record_change
from .models import (
    FAQ,
    AgentCheck,
    AppleDeviceRegistration,
    AssistantSkillRequest,
    Auction,
    AuctionCampaign,
    AuctionHistory,
    AuctionTOS,
    BapAward,
    Bid,
    BlockedEmailAddress,
    BlockedEmailDomain,
    BlockedUserAgent,
    Category,
    ChunkedJobState,
    Club,
    ClubAnnouncement,
    ClubAPIKey,
    ClubDiscordRole,
    ClubEmail,
    ClubEvent,
    ClubHistory,
    ClubMember,
    CommandPalettePage,
    CommandPaletteSearch,
    ContactMessage,
    FeatureEmail,
    FeatureEmailPause,
    GeneralInterest,
    Invoice,
    InvoicePayment,
    LLMUsage,
    Location,
    Lot,
    LotHistory,
    MobileDevice,
    MobileOfflineOp,
    ObservedPrinter,
    PageView,
    PickupLocation,
    PushNotificationSent,
    RemotePrintJob,
    SearchHistory,
    Speaker,
    SpeakerComment,
    SpeakerTag,
    SpeakerTopic,
    Species,
    SpeciesCommonName,
    SpeciesNameRejection,
    SpeciesNameVote,
    SpeciesSearchCache,
    ThermalPrinterProfile,
    UserAPIKey,
    UserBan,
    UserData,
    UserInterestCategory,
    UserLabelPrefs,
    VoiceCommandLog,
    VoiceGrammar,
    Watch,
    guess_category,
)
from .services import attachment_filename
from .services import csv_writer as safe_csv_writer


def export_to_csv(modeladmin, request, queryset):
    opts = modeladmin.model._meta
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment;filename="{attachment_filename(opts.verbose_name)}.csv"'
    writer = safe_csv_writer(response)
    fields = [field for field in opts.get_fields() if not field.many_to_many and not field.one_to_many]
    # Write a first row with header information
    writer.writerow([field.verbose_name for field in fields])
    # Write data rows
    for obj in queryset:
        data_row = []
        for field in fields:
            value = getattr(obj, field.name)
            if isinstance(value, datetime.datetime):
                value = value.strftime("%d/%m/%Y")
            data_row.append(value)
        writer.writerow(data_row)

    return response


export_to_csv.short_description = "Export to CSV"


class FaqAdmin(admin.ModelAdmin):
    model = FAQ
    list_display = ("category_text", "question", "agent_only")
    list_filter = ("agent_only",)
    search_fields = (
        "category_text",
        "question",
        "answer",
    )


class SearchHistoryAdmin(admin.ModelAdmin):
    model = SearchHistory
    list_display = ("user", "search")
    list_select_related = ("user",)
    search_fields = ()


class CommandPalettePageAdmin(admin.ModelAdmin):
    model = CommandPalettePage
    list_display = ("search_term", "synonyms", "target", "url", "title", "hits", "is_active")
    list_editable = ("synonyms", "is_active")
    list_filter = ("is_active", "target")
    search_fields = ("search_term", "synonyms", "title", "url", "target")


class CommandPaletteSearchAdmin(admin.ModelAdmin):
    model = CommandPaletteSearch
    list_display = ("user", "search", "result", "result_type", "createdon")
    list_select_related = ("user",)
    list_filter = ("result", "result_type")
    search_fields = ("search",)
    readonly_fields = ("createdon", "updatedon")


class LLMUsageAdmin(admin.ModelAdmin):
    model = LLMUsage
    list_display = ("createdon", "user", "model", "query", "response_kind", "action", "total_tokens", "success")
    list_select_related = ("user",)
    list_filter = ("success", "response_kind", "action", "model")
    search_fields = ("query", "action")
    readonly_fields = ("createdon",)


class InvoicePaymentInline(admin.TabularInline):
    model = InvoicePayment
    extra = 0

    def get_readonly_fields(self, request, obj=None):
        # Payments are read-only here.
        return tuple(
            f.name
            for f in self.model._meta.get_fields()
            if not (f.many_to_many or f.one_to_many) and f.name != "invoice"
        )

    def has_add_permission(self, request, obj=None):
        # Payments come from payment handlers, not the admin.
        return False


class AuctionTOSInline(FlatInline, admin.TabularInline):
    model = AuctionTOS
    #: Rows render `AuctionTOS.display_name` (auction, UserData) and the `possible_duplicate` FK.
    inline_select_related = (
        "user__userdata",
        "auction",
        "pickup_location",
        "possible_duplicate__auction",
        "possible_duplicate__user__userdata",
    )
    list_display = ()
    readonly_fields = (
        "pickup_location",
        "user",
        "auction",
        "possible_duplicate",
    )
    list_filter = ()
    search_fields = ()
    extra = 0


class PickupLocationAdmin(admin.ModelAdmin):
    model = PickupLocation
    inlines = [
        AuctionTOSInline,
    ]


class InterestInline(admin.TabularInline):
    model = UserInterestCategory
    list_display = (
        "category",
        "user",
        "as_percent",
    )
    list_filter = ()
    search_fields = ()
    extra = 0


class UserdataInline(admin.StackedInline):
    model = UserData
    fk_name = "user"
    can_delete = False
    verbose_name_plural = "User data"
    exclude = (
        "unsubscribe_link",
        "merge_into_user",
        "rank_unique_species",
        "number_unique_species",
        "rank_total_lots",
        "number_total_lots",
        "rank_total_spent",
        "number_total_spent",
        "rank_total_bids",
        "number_total_bids",
        "number_total_sold",
        "rank_total_sold",
        "total_volume",
        "rank_volume",
        "seller_percentile",
        "buyer_percentile",
        "volume_percentile",
    )
    readonly_fields = (
        "last_activity",
        "dismissed_cookies_tos",
        "last_auction_used",
        "last_ip_address",
    )


class UserLabelPrefsInline(admin.StackedInline):
    model = UserLabelPrefs
    can_delete = False
    verbose_name_plural = "User Label Preferences"


class MobileDeviceInline(admin.TabularInline):
    """A user's registered mobile devices, read-only; the app creates them."""

    model = MobileDevice
    extra = 0
    fields = ("platform", "app_version", "device_name", "device_uuid", "created_at", "last_seen")
    readonly_fields = ("platform", "app_version", "device_name", "device_uuid", "created_at", "last_seen")
    verbose_name = "Mobile device"
    verbose_name_plural = "Mobile devices"
    show_change_link = True

    def has_add_permission(self, request, obj=None):
        return False


class HasMobileAppFilter(admin.SimpleListFilter):
    """Users with at least one registered mobile device."""

    title = "mobile app installed"
    parameter_name = "has_mobile_app"

    def lookups(self, request, model_admin):
        return [
            ("yes", "Yes"),
            ("no", "No"),
        ]

    def queryset(self, request, queryset):
        if self.value() == "yes":
            return queryset.filter(mobile_devices__isnull=False).distinct()
        if self.value() == "no":
            return queryset.filter(mobile_devices__isnull=True)
        return queryset


# Extend Django's base user model
class UserAdmin(BaseUserAdmin):
    list_display = [
        "username",
        "first_name",
        "last_name",
        "email",
        "last_activity",
        "date_joined",
    ]
    list_filter = (HasMobileAppFilter, "is_staff", "is_superuser", "is_active", "groups")
    inlines = [
        UserdataInline,
        UserLabelPrefsInline,
        MobileDeviceInline,
        # AuctionTOSInline and InterestInline are too noisy.
    ]
    search_fields = (
        "first_name",
        "last_name",
        # "userdata__club__abbreviation",
        "email",
        "username",
    )

    readonly_fields = [
        "last_activity",
        "date_joined",
        "last_login",
    ]

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related("userdata__club", "userdata__last_auction_used", "userdata__location")
            .prefetch_related("userlabelprefs")
        )

    def last_activity(self, obj):
        return obj.userdata.last_activity

    # Doesn't seem to work; use admin/auth/user/?o=-4.
    last_activity.admin_order_field = "userdata__last_activity"
    last_activity.short_description = "Last activity"


@admin.register(AgentCheck)
class AgentCheckAdmin(admin.ModelAdmin):
    """What the hourly agent check found (auctions/agent_checks.py). Mute a known one here."""

    list_display = ("key", "routine", "what", "first_seen", "last_seen", "cleared_at", "muted_until")
    list_filter = ("routine", "check_name")
    search_fields = ("key",)
    readonly_fields = ("key", "check_name", "routine", "what", "counts", "first_seen", "last_seen", "cleared_at")


@admin.register(FeatureEmailPause)
class FeatureEmailPauseAdmin(admin.ModelAdmin):
    """Delete the row to let feature emails resume (auctions/feature_emails.py)."""

    list_display = ("created_on", "reason")


@admin.register(FeatureEmail)
class FeatureEmailAdmin(admin.ModelAdmin):
    list_display = ("sent_on", "kind", "user", "about")
    list_filter = ("kind",)
    raw_id_fields = ("user",)


@admin.register(ClubEmail)
class ClubEmailAdmin(admin.ModelAdmin):
    """Once per club (auctions/club_emails.py). To send one again, delete this row and its recipients' ``FeatureEmail`` rows of the same kind."""

    list_display = ("sent_on", "kind", "club")
    list_filter = ("kind",)
    raw_id_fields = ("club",)


@admin.register(MobileDevice)
class MobileDeviceAdmin(admin.ModelAdmin):
    list_display = (
        "user",
        "platform",
        "app_version",
        "device_name",
        "push_enabled",
        "has_token",
        "print_ready",
        "printer_name",
        "last_heartbeat",
        "last_seen",
    )
    list_select_related = ("user",)
    list_filter = ("platform", "app_version", "push_enabled", "print_ready", "ever_print_ready")
    search_fields = (
        "user__username",
        "user__email",
        "user__first_name",
        "user__last_name",
        "device_uuid",
        "device_name",
    )
    readonly_fields = ("created_at", "last_seen", "fcm_token_updated_at", "last_heartbeat")
    raw_id_fields = ("user",)
    date_hierarchy = "last_seen"

    @admin.display(boolean=True, description="Has push token")
    def has_token(self, obj):
        return bool(obj.fcm_token)


@admin.register(RemotePrintJob)
class RemotePrintJobAdmin(admin.ModelAdmin):
    """Labels sent from a computer to a phone's Bluetooth printer. Read-only, for finding out why labels
    didn't print. ``message`` is the app's own words.
    """

    list_display = ("uuid", "user", "device", "status", "printed_count", "total_count", "created_at")
    list_select_related = ("user", "device")
    list_filter = ("status",)
    search_fields = ("uuid", "user__username", "user__email", "message")
    readonly_fields = (
        "uuid",
        "user",
        "device",
        "lots",
        "status",
        "printed_count",
        "total_count",
        "message",
        "created_at",
        "updated_at",
    )
    raw_id_fields = ("user", "device")
    date_hierarchy = "created_at"

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(MobileOfflineOp)
class MobileOfflineOpAdmin(admin.ModelAdmin):
    """Idempotency ledger for offline-sync ops. Read-only."""

    list_display = ("op_id", "op_type", "auction", "user", "result_pk", "created_at")
    list_select_related = ("auction", "user")
    raw_id_fields = ("auction", "user")
    list_filter = ("op_type",)
    search_fields = ("op_id", "auction__title", "user__username")
    readonly_fields = ("op_id", "op_type", "auction", "user", "result_pk", "result_data", "created_at")
    raw_id_fields = ("auction", "user")
    date_hierarchy = "created_at"


@admin.register(AppleDeviceRegistration)
class AppleDeviceRegistrationAdmin(admin.ModelAdmin):
    """One iPhone or Watch holding a member's Apple Wallet pass. Managed by the PassKit web service; here
    for debugging pushes.
    """

    list_display = ("member", "club", "device_library_identifier", "createdon")
    list_select_related = ("member",)
    search_fields = ("member__name", "member__email", "member__club__name", "device_library_identifier")
    readonly_fields = ("createdon",)
    raw_id_fields = ("member",)
    date_hierarchy = "createdon"

    @admin.display(description="Club")
    def club(self, obj):
        return obj.member.club


@admin.register(ThermalPrinterProfile)
class ThermalPrinterProfileAdmin(admin.ModelAdmin):
    """One Bluetooth thermal printer profile. Command programs are validated on save."""

    list_display = (
        "name",
        "slug",
        "enabled",
        "priority",
        "command_language",
        "print_width_px",
        "dpi",
        "schema_version",
    )
    list_editable = ("enabled", "priority")
    list_filter = ("enabled", "schema_version", "command_language")
    search_fields = ("name", "slug", "notes")
    prepopulated_fields = {"slug": ("name",)}
    fieldsets = (
        (
            None,
            {
                "description": (
                    "The name is user-facing — the app shows it when it has to ask which printer "
                    'this is, so name the printer ("MUNBYN ITPP941"), not the protocol. Bump '
                    "schema_version to 2 only for a row that uses a v2 feature ({total_bytes}, "
                    "{u32le:…}, a tx_raster encoding, or status_flags.values); older app builds "
                    "then correctly ignore it rather than mis-driving the printer."
                ),
                "fields": (
                    "slug",
                    "name",
                    "enabled",
                    "priority",
                    "command_language",
                    "schema_version",
                    "notes",
                ),
            },
        ),
        (
            "Matching",
            {
                "description": (
                    "Case-insensitive regex lists. BLE names are user-editable, so model/manufacturer "
                    "(read from the printer's GATT Device Information Service) are what make a renamed "
                    "printer pair itself — fill them from the Observed printers list."
                ),
                "fields": (
                    "ble_name_patterns",
                    "model_patterns",
                    "manufacturer_patterns",
                    "service_uuid",
                    "write_characteristic_uuid",
                    "notify_characteristic_uuid",
                ),
            },
        ),
        ("Transport pacing", {"fields": ("chunk_size", "chunk_delay_ms", "prefer_write_with_response")}),
        (
            "Raster geometry",
            {"fields": ("print_width_px", "dpi", "invert_raster", "max_label_width_mm", "max_label_height_mm")},
        ),
        (
            "Command programs (JSON)",
            {"fields": ("print_program", "status_program", "status_flags", "label_size_program", "label_size_parse")},
        ),
    )


@admin.register(ObservedPrinter)
class ObservedPrinterAdmin(admin.ModelAdmin):
    """Printers users paired: the work queue for new printer support.

    ``matched_by = manual`` rows matched no profile; copy their model/manufacturer into a profile's
    patterns. ``characterized = yes`` rows carry everything a profile needs: run "Draft a profile from
    this observation".
    """

    list_display = (
        "ble_name",
        "manufacturer",
        "model",
        "firmware",
        # Which profile family a new row belongs in.
        "probed_language",
        "characterized",
        "profile_slug",
        "matched_by",
        "printed_ok",
        "times_seen",
        "user",
        "last_seen",
    )
    list_select_related = ("user",)
    list_filter = ("matched_by", "characterized", "probed_language", "printed_ok", "profile_slug")
    search_fields = ("ble_name", "manufacturer", "model", "firmware", "hardware", "user__username")
    raw_id_fields = ("user",)
    readonly_fields = ("first_seen", "last_seen", "times_seen")
    date_hierarchy = "last_seen"
    fieldsets = (
        (None, {"fields": ("user", "ble_name", "profile_slug", "matched_by", "printed_ok")}),
        (
            "What the printer reported over GATT 0x180A",
            {"fields": ("manufacturer", "model", "firmware", "hardware", "service_uuids")},
        ),
        (
            "What the print engine answered",
            {
                "description": (
                    "The Device Information Service often describes the radio module rather than "
                    "the printer, so the app also asks each command language its standard "
                    "read-only status query. Which query answers is the command language."
                ),
                "fields": ("probed_language", "probe_replies", "gatt"),
            },
        ),
        (
            "Characterization",
            {
                "description": (
                    "Captured by walking the user through four known physical states, so the "
                    "derived map is a derivation rather than a guess. Paste "
                    "derived_status_values straight into a profile's status_flags.values — or "
                    'use the "Draft a profile from this observation" action.'
                ),
                "fields": ("characterized", "status_captures", "derived_status_values", "status_ambiguities"),
            },
        ),
        ("Seen", {"fields": ("times_seen", "first_seen", "last_seen")}),
    )

    @admin.action(description="Draft a profile from this observation")
    def draft_profile(self, request, queryset):
        """Create a disabled profile from each characterized row. Disabled until the printer's owner confirms
        with "Print test label".
        """
        from auctions.printer_drafts import DraftError, draft_profile_from_observation

        for observation in queryset:
            try:
                profile, created = draft_profile_from_observation(observation)
            except DraftError as exc:
                self.message_user(request, f"{observation}: {exc}", level=messages.WARNING)
                continue
            url = reverse("admin:auctions_thermalprinterprofile_change", args=[profile.pk])
            verb = "Drafted" if created else "Updated draft"
            self.message_user(
                request,
                format_html(
                    '{} <a href="{}">{}</a> — disabled. Check print_width_px and dpi against the '
                    "printer's spec sheet, then enable it.",
                    verb,
                    url,
                    profile.slug,
                ),
                level=messages.SUCCESS,
            )

    actions = [draft_profile, export_to_csv]


@admin.register(VoiceGrammar)
class VoiceGrammarAdmin(admin.ModelAdmin):
    """The words the app listens for on set winners. One row, site-wide.

    Tune against the Voice command log's corrections. Saves apply on the next config fetch. Delete the
    row to use the app's defaults; uncheck ``enabled`` to turn the mic off everywhere.
    """

    list_display = ("__str__", "enabled", "backend", "locale", "auto_submit_on_sold", "updatedon")
    readonly_fields = ("updatedon",)
    fieldsets = (
        (
            None,
            {
                "description": (
                    "Only one of these exists — saving a second edits the first. The app merges "
                    "what it gets here over the grammar it ships with, so a blank-ish row is safe."
                ),
                "fields": ("enabled", "backend", "locale", "prefer_on_device", "cloud_model"),
            },
        ),
        (
            "Words",
            {
                "description": (
                    "Anchors say which field a spoken number belongs to. Homophones are the pairs "
                    "a room with a PA system cannot distinguish — voice offers both rather than "
                    "guessing between them."
                ),
                "fields": ("anchors", "number_words", "homophones"),
            },
        ),
        (
            "Scoring",
            {
                "description": (
                    "Raise 'confident' if wrong bidders are being filled in green; lower 'unsure' "
                    "if commands are being dropped that the operator can hear were correct. "
                    "Weights are exponents, so 0 switches a signal off: 'match' is how well the "
                    "value fits this auction's own numbers, and 'asr' is the recognizer's opinion "
                    "of itself, kept low because phones report it badly. "
                    "'Commit after ms' is how long the app waits for the words to settle before it "
                    "fills a field at all — 0 goes back to waiting for the recognizer to finish, "
                    "which costs seconds per lot."
                ),
                "fields": ("weights", "thresholds", "commit_after_ms"),
            },
        ),
        ("Saving", {"fields": ("auto_submit_on_sold", "block_auto_submit_when_unsure")}),
    )

    def has_add_permission(self, request):
        # A singleton: no Add once it exists.
        return not VoiceGrammar.objects.exists()


class VoiceOutcomeFilter(admin.SimpleListFilter):
    """Split the log by outcome. "Nothing matched" is a blank slot, which the ``slot`` filter can't reach."""

    title = "outcome"
    parameter_name = "outcome"

    def lookups(self, request, model_admin):
        return [
            ("unmatched", "Nothing matched"),
            ("corrected", "Filled in, then corrected"),
            ("stood", "Filled in, and it stood"),
        ]

    def queryset(self, request, queryset):
        if self.value() == "unmatched":
            return queryset.filter(slot="")
        if self.value() == "corrected":
            return queryset.exclude(corrected_to="")
        if self.value() == "stood":
            return queryset.exclude(slot="").filter(corrected_to="")
        return queryset


@admin.action(description="Count what was heard")
def count_what_was_heard(modeladmin, request, queryset):
    """Group selected rows by ``heard``, commonest first: on "Nothing matched" rows, the words to add to
    ``anchors``.
    """
    counts = queryset.values("heard").annotate(times=Count("id")).order_by("-times", "heard")[:25]
    if not counts:
        messages.warning(request, "Nothing selected to count.")
        return
    messages.info(
        request,
        format_html(
            "Commonest of the {} selected: {}",
            queryset.count(),
            format_html_join(", ", "{} × “{}”", ((row["times"], row["heard"] or "(silence)") for row in counts)),
        ),
    )


@admin.register(VoiceCommandLog)
class VoiceCommandLogAdmin(admin.ModelAdmin):
    """What voice heard, filled in, and what the operator corrected. Read-only.

    Rows with a correction name words the grammar gets wrong; "Nothing matched" rows name words it has
    never heard ("Count what was heard").
    """

    list_display = ("createdon", "auction", "user", "slot", "heard", "chosen", "confidence", "corrected_to")
    list_select_related = ("auction", "user")
    list_filter = (VoiceOutcomeFilter, "slot", "auction")
    search_fields = ("heard", "chosen", "corrected_to", "user__username", "auction__title")
    raw_id_fields = ("auction", "user")
    readonly_fields = (
        "auction",
        "user",
        "slot",
        "heard",
        "chosen",
        "confidence",
        "corrected_to",
        "createdon",
        "updatedon",
    )
    date_hierarchy = "createdon"
    actions = [count_what_was_heard, export_to_csv]

    def has_add_permission(self, request):
        return False


@admin.register(PushNotificationSent)
class PushNotificationSentAdmin(admin.ModelAdmin):
    list_display = ("user", "category", "auction", "invoice", "device", "sent_at")
    list_select_related = ("user", "auction", "invoice", "device")
    list_filter = ("category",)
    search_fields = ("user__username", "user__email", "auction__title")
    raw_id_fields = ("user", "device", "auction", "invoice")
    readonly_fields = ("sent_at",)
    date_hierarchy = "sent_at"


class GeneralInterestAdmin(admin.ModelAdmin):
    model = GeneralInterest
    list_display = ("name", "aquatic", "noun")
    filter_horizontal = ("categories",)


class UserInline(FlatInline, admin.TabularInline):
    #: `UserData.__str__` is "<username>'s data".
    inline_select_related = ("user",)
    fields = [
        "__str__",
    ]
    readonly_fields = [
        "__str__",
    ]
    verbose_name = "Club member"
    verbose_name_plural = "Club members"
    # UserData has two FKs to Club; this is the affiliation.
    fk_name = "club"
    model = UserData
    extra = 0


class ClubDiscordRoleInline(admin.TabularInline):
    model = ClubDiscordRole
    extra = 0
    fields = (
        "role_name",
        "role_id",
        "is_paid_role",
        "is_unpaid_role",
        "bap_points_for_role",
        "hap_points_for_role",
        "createdon",
    )
    readonly_fields = ("createdon",)


class UserAPIKeyAdmin(admin.ModelAdmin):
    """Keys that let an agent use the MCP endpoint as one person. The secret is hashed and not shown; this
    page can only revoke and show last use.
    """

    model = UserAPIKey
    list_display = (
        "name",
        "user",
        "prefix",
        "allow_writes",
        "for_admin",
        "is_active",
        "created_at",
        "last_used_at",
        "expires_at",
    )
    list_select_related = ("user",)
    list_filter = ("is_active", "allow_writes", "for_admin")
    search_fields = ("name", "prefix", "user__username", "user__email")
    readonly_fields = ("prefix", "key_hash", "created_at", "last_used_at")
    raw_id_fields = ("user",)


class ClubAPIKeyInline(admin.TabularInline):
    model = ClubAPIKey
    extra = 0
    fields = ("name", "prefix", "is_active", "created_at", "last_used_at")
    readonly_fields = ("prefix", "created_at", "last_used_at")
    show_change_link = False


class ClubAdmin(admin.ModelAdmin):
    model = Club
    list_display = ("name", "outreach_stage", "is_nec_club", "contact_email", "date_contacted_for_in_person_auctions")
    search_fields = (
        "name",
        "abbreviation",
        "contact_email",
        "homepage",
    )
    list_filter = (
        # "Approved and listed" is what puts a club on the map.
        "outreach_stage",
        "stall_reason",
        "active",
        "is_nec_club",
        "use_site_paypal_account",
        "allow_non_oauth_paypal",
        ("date_contacted", admin.EmptyFieldListFilter),
        ("date_contacted_for_in_person_auctions", admin.EmptyFieldListFilter),
        ("contact_email", admin.EmptyFieldListFilter),
        ("notes", admin.EmptyFieldListFilter),
        ("latitude", admin.EmptyFieldListFilter),
        "interests",
    )
    readonly_fields = ("connected_paypal_seller", "connected_square_seller")
    # NEC membership (gates the speaker directory) is granted only here.
    list_editable = ("is_nec_club", "outreach_stage")
    inlines = [
        UserInline,
        ClubDiscordRoleInline,
        ClubAPIKeyInline,
    ]
    actions = [export_to_csv]

    @admin.display(description="Connected PayPal seller")
    def connected_paypal_seller(self, obj):
        seller = getattr(obj, "paypal_seller", None)
        if not seller:
            return "—"
        return f"{seller} (user: {seller.user})"

    @admin.display(description="Connected Square seller")
    def connected_square_seller(self, obj):
        seller = getattr(obj, "square_seller", None)
        if not seller:
            return "—"
        return f"{seller} (user: {seller.user})"


class LocationAdmin(admin.ModelAdmin):
    model = Location
    search_fields = ("name",)


class PickupLocationInline(admin.TabularInline):
    model = PickupLocation
    list_display = (
        "name",
        "description",
        "pickup_time",
        "second_pickup_time",
    )
    readonly_fields = [
        "auction",
        "contact_person",
    ]
    exclude = (
        "pickup_location_contact_name",
        "pickup_location_contact_phone",
        "pickup_location_contact_email",
        "latitude",
        "longitude",
        "address",
        "location_coordinates",
        "is_default",
        "user",
    )
    list_filter = ()
    search_fields = ()
    extra = 0


class AuctionAdmin(admin.ModelAdmin):
    model = Auction
    # Autocomplete paginates, and unordered pagination repeats or skips rows.
    ordering = ("-pk",)
    list_display = ("title", "created_by")
    list_select_related = ("created_by",)
    # list_filter = ("title",)
    search_fields = (
        "title",
        "created_by__first_name",
        "created_by__last_name",
    )
    readonly_fields = ("created_by",)
    inlines = [
        PickupLocationInline,
        AuctionTOSInline,
    ]

    actions = ["export_user_emails"]

    def export_user_emails(self, request, queryset):
        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = "attachment;filename=auctions.csv"
        writer = safe_csv_writer(response)
        writer.writerow(["Auction", "Name", "Email"])
        for obj in queryset:
            # created_by is SET_NULL: an auction whose creator deleted their account has nobody to list.
            if obj.created_by is None:
                continue
            writer.writerow([obj.title, obj.created_by.first_name, obj.created_by.email])
        return response


class BidInline(FlatInline, admin.TabularInline):
    model = Bid
    #: `Bid.__str__` names bidder and lot; `Lot.__str__` names its auction.
    inline_select_related = ("user", "lot_number__auction")
    list_display = (
        "user",
        "amount",
    )
    list_filter = ()
    search_fields = (
        "user__first_name",
        "user__last_name",
    )
    extra = 0

    def get_readonly_fields(self, request, obj=None):
        # Bids are read-only here.
        return tuple(
            f.name
            for f in self.model._meta.get_fields()
            if not (f.many_to_many or f.one_to_many) and f.name != "lot_number"
        )


class WatchInline(FlatInline, admin.TabularInline):
    model = Watch
    #: `Watch.__str__` names the watcher and the lot -- see `BidInline`.
    inline_select_related = ("user", "lot_number__auction")
    list_display = ("user",)
    list_filter = ()
    search_fields = (
        "user__first_name",
        "user__last_name",
    )
    extra = 0

    def get_readonly_fields(self, request, obj=None):
        # Watches are read-only here.
        return tuple(
            f.name
            for f in self.model._meta.get_fields()
            if not (f.many_to_many or f.one_to_many) and f.name != "lot_number"
        )


class LotAdmin(admin.ModelAdmin):
    model = Lot
    ordering = ("-pk",)  # # ordered for autocomplete pagination (see AuctionAdmin)
    list_display = (
        "lot_name",
        "auction",
        "user",
        "species_category",
    )
    list_select_related = ("auction", "user", "species_category")
    list_filter = ("active", "auction", "banned")
    search_fields = (
        "lot_number",
        "lot_name",
        "species_category__name",
        "user__first_name",
        "user__last_name",
    )
    exclude = (
        "slug",
        "image",
        "i_bred_this_fish",
        "seller_invoice",
        "winner_invoice",
        "image_source",
        "date_posted",
        "last_bump_date",
        "species",
        "auction",
        "refunded",
        "ban_reason",
        "lot_run_duration",
        "relist_countdown",
        "number_of_bumps",
        "watch_warning_email_sent",
        "transportable",
        "promote_this_lot",
        "promotion_budget",
        "promotion_weight",
    )
    readonly_fields = (
        "user",
        "auctiontos_seller",
        "auctiontos_winner",
        "winner",
        "auction",
        "reference_link",
        "added_by",
        "buyer_invoice",
        "seller_invoice",
        "custom_random",
    )
    inlines = [
        BidInline,
        WatchInline,
    ]

    def save_model(self, request, obj, form, change):
        """A feedback edit made here is written to the auction's history like one made anywhere else."""
        fields = ("feedback_rating", "feedback_text", "winner_feedback_rating", "winner_feedback_text")
        before = Lot.objects.filter(pk=obj.pk).values(*fields).first() if change else None
        super().save_model(request, obj, form, change)
        if before:
            record_change(obj, before, {f: getattr(obj, f) for f in fields}, request.user, "django_admin")


class LotAutoCategory(Lot):
    class Meta:
        proxy = True


class LotAutoCategoryAdmin(admin.ModelAdmin):
    model = LotAutoCategory
    fields = ("lot_name", "species_category", "category_automatically_added")
    list_display = (
        "lot_name",
        "species_category",
    )
    list_filter = ("active", "auction", "banned", "category_automatically_added")
    search_fields = (
        "lot_number",
        "lot_name",
        "summernote_description",
        "species_category__name",
        "user__first_name",
        "user__last_name",
    )
    ordering = ("-lot_number",)

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        return qs.filter(category_automatically_added=True)

    actions = ["approve", "retry", "uncategorize"]

    def approve(self, request, queryset):
        """Clear category_automatically_added to remove the warning banner."""
        for lot in queryset:
            lot.category_automatically_added = False
            lot.save()
        self.message_user(request, "Lot categories have been marked as correct")

    def retry(self, request, queryset):
        """When the category isn't right, try again"""
        count = 0
        for lot in queryset:
            category = guess_category(lot.lot_name)
            if category:
                count += 1
                lot.species_category = category
                lot.category_automatically_added = True
                lot.save()
        self.message_user(
            request,
            f"{count} out of {queryset.count()} lots were automatically assigned to a category",
        )

    def uncategorize(self, request, queryset):
        """Change to uncategorized"""
        uncategorized = Category.objects.filter(name="Uncategorized").first()
        for lot in queryset:
            lot.species_category = uncategorized
            lot.category_automatically_added = False
            lot.save()
        self.message_user(request, "Lots have been changed to no category")


class BidAdmin(admin.ModelAdmin):
    model = Bid
    menu_label = "Bids"
    menu_icon = "bold"
    menu_order = 400
    add_to_settings_menu = False
    exclude_from_explorer = False
    list_display = (
        "user",
        "lot_number",
        "bid_time",
        "amount",
    )
    list_select_related = ("user", "lot_number")
    list_filter = (
        "user",
        "lot_number",
    )
    search_fields = (
        "lot_number",
        "user",
    )


class SoldLotInline(FlatInline, admin.TabularInline):
    #: `Lot.__str__` reads `lot_number_display`, which reads the auction.
    inline_select_related = ("auction",)
    fields = ["__str__"]
    readonly_fields = ["__str__"]
    verbose_name = "Lot sold"
    verbose_name_plural = "Lots sold"
    fk_name = "seller_invoice"
    model = Lot
    extra = 0


class BoughtLotInline(FlatInline, admin.TabularInline):
    inline_select_related = ("auction",)  # see SoldLotInline
    fields = ["__str__", "winning_price"]
    readonly_fields = ["__str__", "winning_price"]
    verbose_name = "Lot bought"
    verbose_name_plural = "Lots bought"
    fk_name = "buyer_invoice"
    model = Lot
    extra = 0


class InvoiceAdmin(admin.ModelAdmin):
    model = Invoice
    ordering = ("-pk",)  # # ordered for autocomplete pagination
    # What __str__ reads, so the changelist doesn't query per row.
    list_select_related = ("auctiontos_user__auction", "auction", "buyer", "club")
    list_display = (
        "__str__",
        "calculated_total",
        "status",
    )
    list_filter = (
        "auction",
        "status",
    )
    search_fields = ("auctiontos_user__name", "buyer__first_name", "buyer__last_name", "club__name")
    readonly_fields = ()  # overridden by get_readonly_fields
    inlines = [
        SoldLotInline,
        BoughtLotInline,
        InvoicePaymentInline,
    ]

    def get_readonly_fields(self, request, obj=None):
        # make all Invoice model fields readonly in the admin
        return tuple(f.name for f in self.model._meta.get_fields() if not (f.many_to_many or f.one_to_many))


class ChatAdmin(admin.ModelAdmin):
    model = LotHistory
    list_display = (
        "lot",
        "user",
        "message",
        "timestamp",
    )
    list_select_related = ("lot", "user")
    list_filter = (
        "timestamp",
        "changed_price",
    )
    search_fields = (
        "user__first_name",
        "user__last_name",
        "message",
        "lot__lot_number",
    )
    ordering = ("-timestamp",)


class CategoryAdmin(admin.ModelAdmin):
    model = Category
    menu_label = "Categories"
    list_display = ("name", "bap_points")
    # list_filter = ()
    search_fields = ("name",)


class SpeciesCommonNameInline(admin.TabularInline):
    model = SpeciesCommonName
    extra = 0
    # Rebuilt from `name` on save.
    exclude = ("name_normalized",)
    # `source` defaults to "manual", so names added here survive import_fishbase.


class SpeciesCommonNameAdmin(admin.ModelAdmin):
    """Names clubs added to shared species, awaiting approval. Approving a species brings its own names;
    these have no species approval to ride on.
    """

    model = SpeciesCommonName
    menu_label = "Species common names"
    list_display = ("name", "species", "source", "approved", "is_preferred", "added_by", "club")
    list_select_related = ("species", "added_by", "club")
    # "approved" first: the unapproved queue is the work.
    list_filter = ("approved", "source", "club", "is_preferred")
    search_fields = ("name", "species__scientific_name", "species__common_name")
    autocomplete_fields = ("species",)
    exclude = ("name_normalized",)
    actions = ["approve_names"]

    @admin.action(description="Approve for every club")
    def approve_names(self, request, queryset):
        changed = queryset.filter(approved=False).update(approved=True)
        self.message_user(request, f"Approved {changed} names.")


class SpeciesAdmin(admin.ModelAdmin):
    model = Species
    menu_label = "Species"
    list_display = (
        "scientific_name",
        "variety",
        "common_name",
        "genus",
        "family",
        "category",
        "source",
        "approved",
        "added_by",
        "club",
        "breeder_points",
        "possible_duplicate",
    )
    list_select_related = ("category", "added_by", "club", "possible_duplicate")
    # Not family (664 values). possible_duplicate as an emptiness filter (a self-FK). Merging is on
    # the species gaps page, which shows lot counts and sources.
    list_filter = (
        "approved",
        ("possible_duplicate", admin.EmptyFieldListFilter),
        "source",
        # Hybrids have no binomial to search, so filter.
        "is_hybrid",
        "club",
        "category",
        "freshwater",
        "brackish",
        "saltwater",
    )
    actions = ["approve_species"]

    @admin.action(description="Approve for every auction")
    def approve_species(self, request, queryset):
        """Approve species in bulk (the per-row version is ``SpeciesApproveView``)."""
        changed = queryset.filter(approved=False).update(approved=True)
        # Their names too, or nobody finds the species by its word.
        SpeciesCommonName.objects.filter(species__in=queryset, approved=False).update(approved=True)
        for genus in set(queryset.values_list("genus", flat=True)):
            if genus:
                Species.recompute_trade_ranks(genus=genus)
        self.message_user(request, f"Approved {changed} species.")

    search_fields = ("common_name", "scientific_name", "genus", "variety", "family", "category__name")
    inlines = [SpeciesCommonNameInline]
    # Rebuilt from genus + species on save.
    readonly_fields = ("scientific_name",)
    # Tens of thousands of rows.
    autocomplete_fields = ("parent",)


class SpeciesSearchCacheAdmin(admin.ModelAdmin):
    model = SpeciesSearchCache
    menu_label = "Species name cache"
    # Whether an answer is kept is decided by SpeciesNameVote rows (species_matching.record_choice).
    list_display = ("search_text", "species", "source", "created_by", "hits", "createdon")
    list_select_related = ("species", "created_by")
    list_filter = ("source",)
    search_fields = ("search_text", "species__scientific_name")
    # Delete a row to make the site look a name up again.
    autocomplete_fields = ("species",)


class SpeciesNameVoteAdmin(admin.ModelAdmin):
    """Each lot's say on the species offered for its name: the evidence behind a retirement."""

    model = SpeciesNameVote
    menu_label = "Species name votes"
    list_display = ("search_text", "species", "agrees", "chosen", "lot", "user", "updatedon")
    list_select_related = ("species", "chosen", "lot", "user")
    list_filter = ("agrees",)
    search_fields = ("search_text", "species__scientific_name")
    raw_id_fields = ("lot", "species", "chosen", "user")


class SpeciesNameRejectionAdmin(admin.ModelAdmin):
    """Retired pairings. Deleting a row lets the matcher offer it again."""

    model = SpeciesNameRejection
    menu_label = "Retired species names"
    list_display = ("search_text", "species", "createdon")
    list_select_related = ("species",)
    search_fields = ("search_text", "species__scientific_name")
    autocomplete_fields = ("species",)


class BanAdmin(admin.ModelAdmin):
    model = UserBan
    menu_label = "User to user bans"
    list_display = (
        "user",
        "banned_user",
    )
    list_select_related = ("user", "banned_user")
    list_filter = ()
    search_fields = (
        "user__first_name",
        "user__last_name",
        "banned_user__first_name",
        "banned_user__last_name",
    )


class AuctionTOSAdmin(admin.ModelAdmin):
    model = AuctionTOS
    ordering = ("-pk",)  # # ordered for autocomplete pagination
    list_display = ("name", "auction", "manually_added")
    list_select_related = ("auction",)
    search_fields = (
        "name",
        "user__email",
        "user__username",
        "bidder_number",
    )
    readonly_fields = (
        "user",
        "auction",
        "pickup_location",
    )


class ChunkedJobStateAdmin(admin.ModelAdmin):
    """Read-only progress of chunked background jobs (auctions/tasks.py). Editing could restart a walk over
    the biggest table.
    """

    model = ChunkedJobState
    list_display = ("name", "cursor", "ceiling", "finished", "updated")
    readonly_fields = ("name", "cursor", "ceiling", "finished", "updated")

    def has_add_permission(self, request):
        return False


class PageViewAdmin(admin.ModelAdmin):
    model = PageView
    list_display = ("user", "ip_address", "source", "url", "date_start")
    list_select_related = ("user",)
    readonly_fields = (
        "user",
        "auction",
        "lot_number",
    )
    ordering = ("-date_start",)
    # Avoids two full-table counts per page; see auctions/admin_paginator.py.
    show_full_result_count = False
    paginator = EstimatedCountPaginator


class AuctionCampaignAdmin(admin.ModelAdmin):
    model = AuctionCampaign
    list_display = ("auction", "user", "kind", "source", "result", "timestamp")
    list_filter = ("kind", "result")
    list_select_related = ("auction", "user")


class AuctionHistoryAdmin(admin.ModelAdmin):
    list_display = (
        "auction",
        "user",
        "action",
        "applies_to",
        "timestamp",
    )
    list_filter = (
        "timestamp",
        "applies_to",
    )
    search_fields = (
        "user__first_name",
        "user__last_name",
        "action",
        "auction__title",
    )
    ordering = ("-timestamp",)

    def get_readonly_fields(self, request, obj=None):
        # An audit log: read-only.
        return tuple(f.name for f in self.model._meta.get_fields() if not (f.many_to_many or f.one_to_many))


@admin.register(BapAward)
class BapAwardAdmin(admin.ModelAdmin):
    list_display = ("club_member", "date", "points", "hap_points", "cap_points", "lot", "awarded_by")
    list_select_related = ("club_member", "lot", "awarded_by")
    list_filter = ("date",)
    search_fields = ("club_member__name", "club_member__email", "notes")
    ordering = ("-date",)
    raw_id_fields = ("club_member", "lot", "awarded_by")


admin.site.register(PickupLocation, PickupLocationAdmin)
admin.site.unregister(User)
admin.site.register(User, UserAdmin)
admin.site.register(UserBan, BanAdmin)
admin.site.register(Category, CategoryAdmin)
admin.site.register(Species, SpeciesAdmin)
admin.site.register(SpeciesCommonName, SpeciesCommonNameAdmin)
admin.site.register(SpeciesSearchCache, SpeciesSearchCacheAdmin)
admin.site.register(SpeciesNameRejection, SpeciesNameRejectionAdmin)
admin.site.register(SpeciesNameVote, SpeciesNameVoteAdmin)
admin.site.register(Auction, AuctionAdmin)
admin.site.register(Invoice, InvoiceAdmin)
admin.site.register(LotHistory, ChatAdmin)
admin.site.register(Lot, LotAdmin)
admin.site.register(Location, LocationAdmin)
admin.site.register(Club, ClubAdmin)
admin.site.register(GeneralInterest, GeneralInterestAdmin)
admin.site.register(SearchHistory, SearchHistoryAdmin)
admin.site.register(CommandPalettePage, CommandPalettePageAdmin)
admin.site.register(CommandPaletteSearch, CommandPaletteSearchAdmin)
admin.site.register(LLMUsage, LLMUsageAdmin)
admin.site.register(UserAPIKey, UserAPIKeyAdmin)
admin.site.register(FAQ, FaqAdmin)
admin.site.register(LotAutoCategory, LotAutoCategoryAdmin)
admin.site.register(AuctionTOS, AuctionTOSAdmin)
admin.site.register(PageView, PageViewAdmin)
admin.site.register(ChunkedJobState, ChunkedJobStateAdmin)
admin.site.register(AuctionCampaign, AuctionCampaignAdmin)
admin.site.register(AuctionHistory, AuctionHistoryAdmin)


class ClubMemberAdmin(admin.ModelAdmin):
    model = ClubMember
    list_display = ("__str__", "club", "email", "source", "is_deleted", "createdon")
    list_select_related = ("club",)
    search_fields = ("name", "email", "user__email", "user__username")
    list_filter = ("club", "source", "is_deleted")
    readonly_fields = (
        "user",
        "club",
        "discord_roles",
        "added_by",
        "possible_duplicate",
        "membership_expiration_date",
    )
    actions = [export_to_csv]


class ClubHistoryAdmin(admin.ModelAdmin):
    model = ClubHistory
    list_display = ("club", "user", "action", "applies_to", "timestamp")
    list_select_related = ("club", "user")
    list_filter = ("timestamp", "applies_to", "club")
    search_fields = ("user__first_name", "user__last_name", "action", "club__name")
    ordering = ("-timestamp",)
    raw_id_fields = ("members",)


class ClubEventAdmin(admin.ModelAdmin):
    model = ClubEvent
    list_display = ("title", "club", "date_start", "source", "cancelled", "is_deleted")
    list_select_related = ("club",)
    list_filter = ("source", "cancelled", "is_deleted", "date_start")
    search_fields = ("title", "location", "club__name")
    raw_id_fields = ("auction", "created_by")
    ordering = ("-date_start",)


class ClubAnnouncementAdmin(admin.ModelAdmin):
    """What clubs announced. Channel columns and counters record what happened and aren't editable;
    delete a bad announcement instead.
    """

    model = ClubAnnouncement
    list_display = (
        "short_text",
        "club",
        "created_at",
        "scheduled_for",
        "sent_at",
        "discord_sent",
        "push_recipients",
        "email_opens",
        "is_deleted",
    )
    list_select_related = ("club",)
    list_filter = (
        "send_to_discord",
        "send_to_push",
        "send_to_mailchimp",
        "send_to_brevo",
        "show_on_website",
        "is_deleted",
        "created_at",
    )
    search_fields = ("text", "club__name")
    raw_id_fields = ("club", "created_by")
    # sent_at stays editable: it gates everything public, so it's the lever for a row in a strange state.
    readonly_fields = (
        "created_at",
        "uuid",
        "discord_sent",
        "discord_message_id",
        "push_recipients",
        "mailchimp_campaign_id",
        "brevo_campaign_id",
        "email_opens",
        "email_error",
    )
    ordering = ("-created_at",)


admin.site.register(ClubMember, ClubMemberAdmin)
admin.site.register(ClubHistory, ClubHistoryAdmin)
admin.site.register(ClubEvent, ClubEventAdmin)
admin.site.register(ClubAnnouncement, ClubAnnouncementAdmin)


class SpeakerTopicAdmin(admin.ModelAdmin):
    model = SpeakerTopic
    list_display = ("name", "speaker_count")
    search_fields = ("name",)

    @admin.display(description="Speakers")
    def speaker_count(self, obj):
        return obj.speakers.filter(is_deleted=False).count()


class SpeakerTagInline(admin.TabularInline):
    model = SpeakerTag
    extra = 0
    raw_id_fields = ("user",)


class SpeakerCommentInline(admin.TabularInline):
    model = SpeakerComment
    extra = 0
    raw_id_fields = ("user", "club")


class SpeakerAdmin(admin.ModelAdmin):
    model = Speaker
    list_display = (
        "name",
        "location",
        "topics_need_review",
        "topic_review_note",
        "visibility",
        "imported_from_nec",
        "created_by",
        "is_deleted",
        "createdon",
    )
    list_select_related = ("created_by",)
    list_filter = ("topics_need_review", "visibility", "imported_from_nec", "is_deleted", "topics")
    search_fields = ("name", "bio", "programs", "location", "email")
    raw_id_fields = ("created_by", "club")
    filter_horizontal = ("topics",)
    readonly_fields = (
        "slug",
        "source_url",
        "wordpress_post_id",
        "merged_into",
        "possible_duplicate_of",
        "createdon",
        "lastmodified",
    )
    inlines = [SpeakerTagInline, SpeakerCommentInline]
    actions = [export_to_csv, "mark_topics_reviewed"]

    @admin.action(description="Mark topics as reviewed")
    def mark_topics_reviewed(self, request, queryset):
        """Clear the retired-topic flag and its note once re-filed."""
        updated = queryset.update(topics_need_review=False, topic_review_note="")
        self.message_user(request, f"{updated} speakers marked as reviewed.")


class SpeakerCommentAdmin(admin.ModelAdmin):
    model = SpeakerComment
    list_display = ("speaker", "user", "club", "is_deleted", "createdon")
    list_select_related = ("speaker", "user", "club")
    list_filter = ("is_deleted", "createdon")
    search_fields = ("body", "speaker__name", "user__username")
    raw_id_fields = ("speaker", "user", "club")


admin.site.register(SpeakerTopic, SpeakerTopicAdmin)
admin.site.register(Speaker, SpeakerAdmin)
admin.site.register(SpeakerComment, SpeakerCommentAdmin)


@admin.register(AssistantSkillRequest)
class AssistantSkillRequestAdmin(admin.ModelAdmin):
    """Feature requests. The owner decides new ones in the project chat; this is where ``planned`` is set by
    hand, and for bulk edits and search.
    """

    list_display = ("skill", "user", "status", "target", "surface", "createdon")
    list_filter = ("status", "target", "surface")
    search_fields = ("skill", "reason", "params", "user__username")
    readonly_fields = ("createdon", "updatedon")
    list_select_related = ("user",)


@admin.register(BlockedEmailDomain)
class BlockedEmailDomainAdmin(admin.ModelAdmin):
    """Domains the contact form silently ignores from signed-out visitors."""

    list_display = ("domain", "createdon")
    search_fields = ("domain",)


@admin.register(BlockedUserAgent)
class BlockedUserAgentAdmin(admin.ModelAdmin):
    """Exact User-Agent strings answered 403 when nobody is signed in."""

    list_display = ("user_agent", "club_sites_only", "createdon")
    search_fields = ("user_agent",)


@admin.register(BlockedEmailAddress)
class BlockedEmailAddressAdmin(admin.ModelAdmin):
    """Senders the contact form silently ignores, signed in or not."""

    list_display = ("email", "createdon")
    search_fields = ("email",)


@admin.register(ContactMessage)
class ContactMessageAdmin(admin.ModelAdmin):
    """Contact form messages from signed-out visitors, read by the owner's routine on /mcp/admin/."""

    list_display = ("name", "email", "createdon", "handled")
    list_filter = ("handled",)
    search_fields = ("name", "email", "message")
    # Only ``handled`` is the owner's to change: the rest is what a stranger typed.
    readonly_fields = ("name", "email", "message", "createdon")

    def has_view_permission(self, request, obj=None):
        return bool(request.user.is_superuser)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return bool(request.user.is_superuser)

    def has_delete_permission(self, request, obj=None):
        return bool(request.user.is_superuser)


# Imported to register their pages: moderation queue and advertising.
from . import ads_admin, moderation_admin  # noqa: E402, F401

# Last, since it reads the finished registry: unbounded FKs become search boxes
# (auctions/admin_performance.py).
use_lookup_widgets(admin.site)
