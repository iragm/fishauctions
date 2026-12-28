"""The search and filter boxes above every table.

One ``django_filters`` class per table, paired with :mod:`auctions.tables`. These are admin filters
and search more than the public API: :class:`LotAdminFilter` searches seller names, which is why
the club API has its own narrower list.
"""

import datetime
import re
import shlex

import django_filters
from crispy_forms.helper import FormHelper
from django.conf import settings
from django.contrib import messages
from django.db.models import (
    Case,
    Count,
    Exists,
    F,
    IntegerField,
    OuterRef,
    Q,
    Subquery,
    Sum,
    Value,
    When,
)
from django.db.models.functions import Coalesce
from django.forms.widgets import HiddenInput, NumberInput, Select, TextInput
from django.utils import timezone

from auctions.helper_functions import cookie_coordinates

from .auction_listing import listed_rows
from .models import (
    Auction,
    AuctionHistory,
    AuctionTOS,
    BapAward,
    Category,
    Club,
    ClubHistory,
    ClubMember,
    Document,
    DonationVendor,
    GeneralInterest,
    Invoice,
    Location,
    Lot,
    LotHistory,
    LotPosition,
    PageView,
    Speaker,
    SpeakerTopic,
    UserInterestCategory,
    Watch,
    distance_to,
)
from .queryset_annotations import add_tos_info
from .species_matching import lots_of_species_q

#: LotFilter's search box: at most this many characters and this many " or " alternatives.
TEXT_FILTER_MAX_LENGTH = 200
TEXT_FILTER_MAX_FRAGMENTS = 5


class AuctionFilter(django_filters.FilterSet):
    """Filter for the main auctions list"""

    query = django_filters.CharFilter(
        method="auction_search",
        label="",
        widget=TextInput(
            attrs={
                "placeholder": "Type to filter",
                "hx-get": "",
                "hx-target": "div.table-container",
                "hx-trigger": "keyup changed delay:300ms",
                "hx-swap": "outerHTML",
                "hx-indicator": ".progress",
            }
        ),
    )

    #: ?club= takes the auction's club by id, slug, short name or name.
    club = django_filters.CharFilter(method="auction_club", widget=HiddenInput())

    class Meta:
        model = Auction
        fields = []  # nothing here so no buttons show up

    def auction_club(self, queryset, name, value):
        value = value.strip()
        q = Q(club__slug=value) | Q(club__abbreviation__iexact=value) | Q(club__name__iexact=value)
        if value.isdecimal():
            q |= Q(club_id=int(value))
        return queryset.filter(q)

    def auction_search(self, queryset, name, value):
        if value == "joined":
            return queryset.exclude(joined=False).exclude(joined=0)
        # isdecimal, not isnumeric: "½" and "²" are numeric and int() raised on them.
        if value.isdecimal():
            return queryset.filter(distance__lte=int(value))
        else:
            return queryset.filter(
                Q(title__icontains=value)
                | Q(club__name__icontains=value)
                | Q(club__abbreviation__iexact=value)
                | Q(created_by__userdata__club__name__icontains=value)
                | Q(created_by__userdata__club__abbreviation=value)
            )


# Nickname groups, so "Bob Smith" also finds "Robert Smith".
RHYMING_NAMES = [
    ["andy", "andrew", "drew"],
    ["alex", "alexander", "lex", "lexi"],
    ["al", "albert", "bert"],
    ["bart", "bartholomew", "bartie"],
    ["ben", "benjamin", "benny"],
    ["bill", "william", "billy", "will"],
    ["bob", "robert", "bobby", "rob"],
    ["brad", "bradley"],
    ["brandon", "bran"],
    ["brent", "brenton"],
    ["brian", "bryan"],
    ["cal", "calvin"],
    ["carl", "carlton"],
    ["chad", "chadwick"],
    ["charles", "charlie", "chuck"],
    ["chris", "christopher", "chrissy", "christy"],
    ["dick", "richard", "ricky"],
    ["dan", "daniel", "danny"],
    ["dave", "david", "davy"],
    ["dean", "deano"],
    ["don", "donald", "donnie"],
    ["doug", "douglas", "dougie"],
    ["ed", "eddie", "edward", "edwin"],
    ["eli", "elijah"],
    ["eric", "erick"],
    ["frank", "franklin", "frankie"],
    ["fred", "frederick", "freddy"],
    ["gary", "gareth"],
    ["george", "georgie", "geo"],
    ["greg", "gregory", "gregg"],
    ["hank", "henry"],
    ["jack", "jackson", "jackie", "john"],
    ["james", "jamie", "jim", "jimmy"],
    ["jason", "jay", "jase"],
    ["jeff", "jeffrey", "jeffry"],
    ["jerry", "gerald"],
    ["jesse", "jess", "jessie"],
    ["jim", "james", "jimmy"],
    ["joe", "joseph", "joey"],
    ["john", "jonathan", "jon", "johnny", "jack"],
    ["josh", "joshua", "joshie"],
    ["justin", "justine", "jussi"],
    ["keith", "keithan"],
    ["ken", "kenneth", "kenny"],
    ["kevin", "kev"],
    ["larry", "lawrence", "lars"],
    ["lee", "leeland"],
    ["len", "leonard", "lenny"],
    ["leo", "leonard", "leon"],
    ["logan", "logie"],
    ["lou", "louis", "louie"],
    ["mark", "marcus", "markie"],
    ["matt", "matthew", "matty"],
    ["max", "maximilian"],
    ["mike", "michael", "mikey"],
    ["nate", "nathan", "nathaniel", "natey"],
    ["nick", "nicholas", "nicky"],
    ["pat", "patrick", "paddy"],
    ["paul", "paulie"],
    ["pete", "peter", "petey"],
    ["phil", "philip", "phillip", "philly"],
    ["ray", "raymond", "raymie"],
    ["rich", "richard", "richie", "rick"],
    ["rob", "robert", "robbie"],
    ["ron", "ronald", "ronnie"],
    ["russ", "russell"],
    ["ryan", "ry"],
    ["sam", "samuel", "sammie"],
    ["scott", "scottie"],
    ["sean", "shawn", "shaun", "shawny"],
    ["steve", "steven", "stevie"],
    ["ted", "theodore", "teddy"],
    ["tim", "timothy", "timmy"],
    ["tom", "thomas", "tommy"],
    ["tony", "anthony", "tonya", "toni"],
    ["travis", "trav"],
    ["trey", "treyton"],
    ["tyler", "ty tye"],
    ["vern", "vernon"],
    ["vic", "victor"],
    ["vince", "vincent", "vinny"],
    ["walt", "walter", "wally"],
    ["warren", "warrick"],
    ["wayne", "waine"],
    ["wes", "wesley"],
    ["will", "william", "willy"],
    ["zach", "zachary", "zachie"],
    ["abe", "abraham"],
    ["ace", "acer"],
    ["adam", "ad"],
    ["art", "arthur", "artie"],
    ["ash", "ashley", "asher"],
]


def rhyming_name_q(value, name_field="name"):
    """A Q matching nickname variants of the first word of *value* on *name_field*. A second word narrows
    by last-name prefix.
    """
    parts = value.lower().split()
    first_name = parts[0] if parts else ""
    last_name = (" " + parts[1]) if len(parts) >= 2 else ""
    q = Q()
    for name_set in RHYMING_NAMES:
        if first_name in name_set:
            for candidate in name_set:
                q |= Q(**{f"{name_field}__istartswith": candidate + last_name})
    return q


_SOUNDEX_CODES = {
    **dict.fromkeys("bfpv", "1"),
    **dict.fromkeys("cgjkqsxz", "2"),
    **dict.fromkeys("dt", "3"),
    "l": "4",
    **dict.fromkeys("mn", "5"),
    "r": "6",
}
#: Words shorter than this aren't sound-matched: three letters' soundex matches half the directory.
SOUND_ALIKE_MIN_LENGTH = 4


def soundex(word):
    """American Soundex of one word ("Smyth" and "Smith" are both S530), or ``""`` for no letters."""
    letters = [letter for letter in (word or "").lower() if "a" <= letter <= "z"]
    if not letters:
        return ""
    code = letters[0].upper()
    previous = _SOUNDEX_CODES.get(letters[0], "")
    for letter in letters[1:]:
        digit = _SOUNDEX_CODES.get(letter, "")
        if digit and digit != previous:
            code += digit
            if len(code) == 4:
                break
        # h and w don't separate two letters with the same code; vowels do.
        if letter not in "hw":
            previous = digit
    return code.ljust(4, "0")


def sound_alike_pks(queryset, text, name_field="name"):
    """Primary keys of rows in *queryset* whose name sounds like *text*: every word of it (of at least
    :data:`SOUND_ALIKE_MIN_LENGTH` letters) sounds like some word of the name. Read in Python, names only,
    so it is for lists the size of the speaker directory, not the lot table.
    """
    wanted = {soundex(word) for word in re.findall(r"[a-z]+", text.lower()) if len(word) >= SOUND_ALIKE_MIN_LENGTH}
    wanted.discard("")
    if not wanted:
        return []
    pks = []
    for pk, name in queryset.values_list("pk", name_field):
        sounds = {soundex(word) for word in re.findall(r"[a-z]+", (name or "").lower())}
        if wanted <= sounds:
            pks.append(pk)
    return pks


#: ``location:"Name with spaces"`` or ``location:Name`` in the users list search; stacks with the keywords.
LOCATION_FILTER = re.compile(r'(?:^|\s)location:(?:"([^"]*)"|([^"\s]\S*))', re.IGNORECASE)


class AuctionTOSFilter(django_filters.FilterSet):
    """For admin views that add users to an auction, and lot creation and winner screens."""

    query = django_filters.CharFilter(
        method="auctiontos_search",
        label="",
        widget=TextInput(
            attrs={
                "placeholder": "Filter by bidder number, name, email...",
                "hx-get": "",
                "hx-target": "div.table-container",
                "hx-trigger": "keyup changed delay:300ms",
                "hx-swap": "outerHTML",
                # 'hx-indicator':".progress",
            }
        ),
    )

    class Meta:
        model = AuctionTOS
        fields = []  # nothing here so no buttons show up

    def __init__(self, *args, **kwargs):
        result = super().__init__(*args, **kwargs)
        self.helper = FormHelper()
        return result

    def generic(self, qs, value, match_names_only=False):
        """Filter *qs* by *value*. ``match_names_only=True`` matches names only, exactly or by nickname.
        Reused as ``AuctionTOSFilter.generic(qs, value)``.
        """

        # By pickup location, first so no keyword below is taken out of a location's name. Not when matching
        # names only: there the text is a person's name.
        if not match_names_only:
            for match in list(LOCATION_FILTER.finditer(value)):
                name = match.group(1) if match.group(1) is not None else match.group(2)
                qs = qs.filter(pickup_location__name__iexact=name)
            value = LOCATION_FILTER.sub(" ", value)

        # sketchy users. Whole words only: a bare ^sus took "susan" for "sus" + "an".
        pattern = re.compile(r"(?:^|\s)sus(?=\s|$)")
        if pattern.search(value):
            value = pattern.sub("", value)
            qs = add_tos_info(qs)
            qs = qs.order_by("trust")

        # search by invoice status
        invoice_patterns = {
            "open": {"auctiontos__status": "DRAFT"},
            "ready": {"auctiontos__status": "UNPAID"},
            "paid": {"auctiontos__status": "PAID"},
            "exists": {"auctiontos__isnull": False},
            "owes club": {"auctiontos__calculated_total__lt": 0},
            "club owes": {"auctiontos__calculated_total__gt": 0},
            # An invoice that isn't paid yet, whatever its status.
            "outstanding": {},
            # A seller with a sold lot whose label hasn't been printed.
            "unprinted": {},
            "seen": {"auctiontos__opened": True},
            "unseen": {"auctiontos__opened": False},
            "can bid": {"bidding_allowed": True},
            "no bid": {"bidding_allowed": False},
            "no sell": {"selling_allowed": False},
            "email bad": {"email_address_status": "BAD"},
            "email good": {"email_address_status": "VALID"},
            "no email": {"email__isnull": True},
            "duplicate": {"possible_duplicate__isnull": False},
            "not checked in": {"checked_in__isnull": True},
            "checked in": {"checked_in__isnull": False},
            # Members who get the club's alternate (paid-member) split.
            "club member": {"is_club_member": True},
            "unpaid": {"is_club_member": False},
        }

        if not match_names_only:
            # Apply filters based on patterns
            for keyword, filter_data in invoice_patterns.items():
                keyword_pattern = re.escape(keyword)
                # Whole words only, so "openshaw" is a name and not "open" + "shaw".
                pattern = re.compile(rf"(?:^|\s){keyword_pattern}(?=\s|$)")
                if pattern.search(value):
                    value = pattern.sub("", value)
                    if keyword == "can bid":
                        qs = qs.filter(
                            Q(bidding_allowed=True)
                            & (Q(auction__manage_users_through_club="") | Q(auction__manage_users_through_club="all"))
                            | Q(bidding_allowed=True, checked_in__isnull=False)
                        )
                    elif keyword == "no bid":
                        qs = qs.filter(
                            Q(bidding_allowed=False)
                            | Q(auction__manage_users_through_club="checkin", checked_in__isnull=True)
                        )
                    elif keyword == "outstanding":
                        qs = qs.filter(auctiontos__isnull=False).exclude(auctiontos__status="PAID")
                    elif keyword == "unprinted":
                        qs = qs.filter(
                            Exists(
                                Lot.objects.filter(
                                    auctiontos_seller=OuterRef("pk"),
                                    is_deleted=False,
                                    banned=False,
                                    auctiontos_winner__isnull=False,
                                    label_printed=False,
                                )
                            )
                        )
                    else:
                        qs = qs.filter(**filter_data)

        # search by rhyming names
        qList = rhyming_name_q(value)

        value = value.strip()

        if match_names_only:
            qs = qs.filter(Q(name=value) | Q(qList))
            return qs

        normal_filter = Q(
            Q(name__icontains=value)
            | Q(email=value)
            | Q(bidder_number=value)
            | Q(user__username=value)
            | Q(auctiontos__payments__receipt_number__iexact=value)
        )
        qs = qs.filter(Q(normal_filter | Q(qList)))
        return qs

    def auctiontos_search(self, queryset, name, value):
        return self.generic(queryset, value).distinct()


class LotAdminFilter(django_filters.FilterSet):
    """For the lot admin view."""

    query = django_filters.CharFilter(
        method="lot_search",
        label="",
        widget=TextInput(
            attrs={
                "placeholder": "Type to filter...",
                "hx-get": "",
                "hx-target": "div.table-container",
                "hx-trigger": "keyup changed delay:300ms",
                "hx-swap": "outerHTML",
                # 'hx-indicator':".progress",
            }
        ),
    )

    class Meta:
        model = Lot
        fields = []  # nothing here so no buttons show up

    #: The Filters dropdown's keywords (AuctionLots.possible_filters), whole words anywhere in the query.
    STATUS_KEYWORDS = {
        # What the unsold lot fee is charged on; see add_price_info.
        "ended unsold": Q(winning_price__isnull=True, active=False)
        & (Q(ended_unsold=True) | Q(auction__is_online=True)),
        "active unsold": Q(winning_price__isnull=True, auctiontos_winner__isnull=True, active=True),
    }

    def generic(self, queryset, value):
        # Class, not self: exports and bulk actions call this unbound with a view or None as self.
        for keyword, q in LotAdminFilter.STATUS_KEYWORDS.items():
            pattern = re.compile(rf"(?:^|\s){re.escape(keyword)}(?=\s|$)", re.IGNORECASE)
            if pattern.search(value):
                value = pattern.sub(" ", value)
                queryset = queryset.filter(q, banned=False)
        value = value.strip()
        if not value:
            return queryset
        # isdecimal, not isnumeric: "½" is numeric and the integer lookups raised on it.
        if value.isdecimal():
            queryset = queryset.filter(
                Q(auctiontos_seller__bidder_number=value)
                | Q(auctiontos_winner__bidder_number=value)
                | Q(lot_name__icontains=value)
                | Q(lot_number=value)
                | Q(custom_lot_number=value)
                | Q(lot_number_int=value)
                | Q(custom_field_1=value)
                | Q(custom_dropdown=value)
                | Q(custom_random=value)
            )
        else:
            if value.lower() == Lot.CARES_SEARCH_WORD:
                # The same lots whether or not this auction's checkbox is called CARES, and wherever it's called from.
                return queryset.filter(Lot.cares_text_q(value))
            try:
                auction = self.queryset.first().auction
            except (ValueError, AttributeError):
                auction = None
            if (
                auction
                and auction.use_custom_checkbox_field
                and auction.custom_checkbox_name
                and value.lower() == auction.custom_checkbox_name.lower()
            ):
                return queryset.filter(custom_checkbox=True)

            def get_colon_filter(key, val):
                if key == "lot":
                    if val.isdecimal():
                        return Q(lot_number_int=val) | Q(custom_lot_number=val)
                    return Q(custom_lot_number=val)
                elif key == "seller":
                    return Q(auctiontos_seller__bidder_number=val)
                elif key == "winner":
                    return Q(auctiontos_winner__bidder_number=val)
                return Q()

            # A one-off for an old bug; probably safe to remove.
            if value == "broken":
                return queryset.filter(auctiontos_winner__isnull=True, winner__isnull=False)

            if value == "bap":
                return queryset.filter(bap_award__isnull=False)

            if value == "unsold":
                return queryset.filter(auctiontos_winner__isnull=True)
            if value == "removed":
                return queryset.filter(banned=True)
            if value == "hasbids":
                return queryset.filter(bid__isnull=False).distinct()
            if value == "nobids":
                return queryset.filter(bid__isnull=True).distinct()
            if value == "qrviewed":
                return queryset.filter(
                    winner__isnull=False,
                    pageview__lot_number=F("pk"),
                    pageview__user=F("winner"),
                    pageview__source__icontains="qr",
                ).distinct()
            if value == "qrnotviewed":
                return (
                    queryset.filter(winner__isnull=False)
                    .exclude(
                        pageview__lot_number=F("pk"),
                        pageview__user=F("winner"),
                        pageview__source__icontains="qr",
                    )
                    .distinct()
                )
            if ":" in value:
                key, val = (s.strip() for s in value.split(":", 1))
                q_obj = get_colon_filter(key, val)
                if q_obj:
                    return queryset.filter(q_obj)

            queryset = queryset.filter(
                Q(auctiontos_seller__name__icontains=value)
                | Q(auctiontos_seller__bidder_number=value)
                | Q(auctiontos_winner__bidder_number=value)
                | Q(auctiontos_seller__user__username=value)
                | Q(lot_name__icontains=value)
                | Q(species__scientific_name__icontains=value)
                | Q(species__common_name__icontains=value)
                | Q(custom_lot_number=value)
                | Q(custom_field_1__icontains=value)
                | Q(custom_dropdown__icontains=value)
                | Q(custom_random__iexact=value)
                | Q(auction__title__icontains=value)
                | lots_of_species_q(value, getattr(getattr(self, "request", None), "user", None))
            )
        return queryset

    def lot_search(self, queryset, name, value):
        return self.generic(queryset, value)


class AuctionHistoryFilter(django_filters.FilterSet):
    """Filter auction history by user, action, or date"""

    query = django_filters.CharFilter(
        method="auction_history_search",
        label="",
        widget=TextInput(
            attrs={
                "placeholder": "Type to filter...",
                "hx-get": "",
                "hx-target": "div.table-container",
                "hx-trigger": "keyup changed delay:300ms",
                "hx-swap": "outerHTML",
                # 'hx-indicator':".progress",
            }
        ),
    )

    class Meta:
        model = AuctionHistory
        fields = []  # nothing here so no buttons show up

    def generic(self, queryset, value):
        return queryset.filter(
            Q(user__first_name__icontains=value)
            | Q(user__last_name__icontains=value)
            | Q(action__icontains=value)
            | Q(applies_to__icontains=value)
        )

    def auction_history_search(self, queryset, name, value):
        return self.generic(queryset, value)


class InvoiceFilter(django_filters.FilterSet):
    """The user's own invoices: one box searching auction and club names, plus status words as displayed."""

    #: what someone would type -> status stored on the invoice
    STATUS_TOKENS = {
        "open": "DRAFT",
        "draft": "DRAFT",
        "ready": "UNPAID",
        "unpaid": "UNPAID",
        "paid": "PAID",
    }

    query = django_filters.CharFilter(
        method="invoice_search",
        label="",
        widget=TextInput(
            attrs={
                "placeholder": "Type to filter...",
                "hx-get": "",
                "hx-target": "div.table-container",
                "hx-trigger": "keyup changed delay:300ms",
                "hx-swap": "outerHTML",
                "hx-indicator": ".progress",
            }
        ),
    )

    class Meta:
        model = Invoice
        fields = []  # nothing here so no buttons show up

    def invoice_search(self, queryset, name, value):
        value = value.strip()
        if not value:
            return queryset
        search = Q(auction__title__icontains=value) | Q(auction__club__name__icontains=value)
        status = self.STATUS_TOKENS.get(value.lower())
        if status:
            search |= Q(status=status)
        return queryset.filter(search)


class LotFilter(django_filters.FilterSet):
    """The lot list and recommendations: one queryset annotated with distance and sorted."""

    def __init__(self, *args, **kwargs):
        self.canShowAuction = True
        self._locatable_auctions = None  # lazily filled by qs, app requests only
        self.latitude = kwargs.pop("latitude", None)
        self.longitude = kwargs.pop("longitude", None)
        self.listType = kwargs.pop("listType", None)  # a special filter for recommended lot views
        self.keywords = kwargs.pop("keywords", [])

        # Get request and user
        if "request" in kwargs:
            self.request = kwargs["request"]
            self.user = self.request.user
            # get location from cookie
            latitude, longitude = cookie_coordinates(self.request)
            if latitude is not None:
                self.latitude, self.longitude = latitude, longitude
        else:
            self.user = kwargs.pop("user")

        # Try to get location from userdata if not set
        if not self.latitude and not self.longitude and self.user.is_authenticated:
            self.latitude = self.user.userdata.latitude
            self.longitude = self.user.userdata.longitude

        # Distance annotation needs latitude and longitude.
        self.showLocal = bool(self.latitude and self.longitude)
        self.showOwnLots = True  # # unused?
        self.maxRange = 70  # only applies if self.showLocal = True
        self.showDeactivated = False  # show lots that users have deliberately deactivated
        if self.user.is_superuser:
            self.showBanned = True
        else:
            # this is really only set to true if you are viewing your own lots
            self.showBanned = False
        # "yes" or "no" for signed-in users; "no" shows only unseen lots.
        self.showViewed = "all"
        if kwargs.pop("onlyUnviewed", False):
            self.showViewed = "no"
        # "all", "open", "unsold" or "ended". Auction views default to all.
        self.status = "open"
        self.showShipping = True
        self.shippingLocation = 52  # # USA
        if self.user.is_authenticated:
            # lots for local pickup
            if self.user.userdata.local_distance:
                self.maxRange = self.user.userdata.local_distance
            # lots that can be shipped to the user's location
            if self.user.userdata.location:
                self.shippingLocation = self.user.userdata.location
        self.ignore = kwargs.pop("ignore", False)
        self.regardingAuction = kwargs.pop(
            "regardingAuction", None
        )  # force only displaying lots from a particular auction
        # Only lots for this user (not necessarily the request user).
        self.regardingUser = kwargs.pop("regardingUser", None)
        self.order = kwargs.pop("order", "-lot_number")  # default ordering is just the most recent on top
        forceAuction = kwargs.pop("auction", None)
        if forceAuction and self.listType == "auction":
            try:
                self.regardingAuction = Auction.objects.get(slug=forceAuction, is_deleted=False)
            except Auction.DoesNotExist:
                pass
        forceAuction = self.request.GET.get("auction") if hasattr(self, "request") else None
        if forceAuction:
            if forceAuction != "no_auction":
                try:
                    self.regardingAuction = Auction.objects.get(slug=forceAuction, is_deleted=False)
                except Auction.DoesNotExist:
                    pass
            else:
                self.regardingAuction = None
        if self.regardingAuction:
            regardingAuctionSlug = self.regardingAuction.slug
            self.showLocal = False
            self.showShipping = False
            # self.status = "all"
        else:
            regardingAuctionSlug = None
        if self.listType:
            if self.listType == "shipping":
                self.showLocal = False
                self.showShipping = True
                self.canShowAuction = False
            if self.listType == "local":
                self.showLocal = True
                self.showShipping = False
                self.canShowAuction = False
            if self.listType == "auction":
                self.showLocal = False
                self.showShipping = False
        # an extra filter
        specialAuctions = Q(slug=regardingAuctionSlug)
        self.possibleAuctions = Auction.objects.exclude(is_deleted=True).order_by("title")
        if self.user.is_authenticated:
            self.possibleAuctions = self.possibleAuctions.filter(
                Q(pk__in=listed_rows(self.user).values("auction_id")) | specialAuctions
            ).distinct()
        else:
            self.possibleAuctions = self.possibleAuctions.filter(specialAuctions)
        auction_choices = [(o.slug, o.title) for o in self.possibleAuctions]
        super().__init__(*args, **kwargs)  # this must go above filters
        if settings.ALLOW_USERS_TO_CREATE_LOTS:
            self.filters["auction"].extra["choices"] = [
                {"no_auction": "noAuction", "No auction": "title"}
            ] + auction_choices
            self.filters["ships"].extra["choices"] = self.ships_choices()
        else:
            # Distance and shipping only ever applied to lots sold outside an auction. The lots
            # themselves still show in the seller's and buyer's own lists.
            self.filters["auction"].extra["choices"] = auction_choices
            del self.filters["distance"]
            del self.filters["ships"]
        self.helper = FormHelper()
        self.helper.form_method = "post"
        self.helper.form_class = "form"
        self.helper.form_id = "search-form"
        self.helper.form_tag = True
        for name, field in self.filters.items():
            widget = field.field.widget
            widget.attrs["class"] = "col-12 form-control"

    STATUS = (
        ("all", "Open/ended"),
        ("unsold", "Open (hide bought now)"),
        ("closed", "Ended"),
    )
    VIEWED = (
        ("yes", "Only viewed"),
        ("no", "Only unviewed"),
    )
    ORDER = (
        ("popularity", "Most popular"),
        ("unloved", "Least popular"),
        ("recommended", "Recommended"),
        ("oldest", "Oldest"),
    )

    def ships_choices(self):
        choices = [(o.pk, o.name) for o in Location.objects.all().order_by("name")]
        return [{"local_only": "local", "Local pickup": "title"}] + choices

    def generate_attrs(placeholder="", tooltip=""):
        return {
            "class": " col-12",
            "placeholder": placeholder,
            "data-bs-toggle": "tooltip",
            "data-placement": "bottom",
            "title": tooltip,
        }

    q = django_filters.CharFilter(
        label="",
        method="text_filter",
        widget=TextInput(attrs=generate_attrs("Search here", "")),
        help_text="Looks in title, description, seller or lot number",
    )
    auction = django_filters.ChoiceFilter(
        label="",
        empty_label="Any auction",
        method="filter_by_auction",
        widget=Select(attrs=generate_attrs(None, "")),
        help_text="Auctions you've joined appear here",
    )
    category = django_filters.ModelChoiceFilter(
        label="",
        queryset=Category.objects.all().order_by("name"),
        method="filter_by_category",
        empty_label="Any category",
        widget=Select(attrs=generate_attrs(None, "Picking something here overrides your ignored categories")),
    )
    status = django_filters.ChoiceFilter(
        label="",
        choices=STATUS,
        method="filter_by_status",
        empty_label="Open",
        widget=Select(
            attrs=generate_attrs(
                None,
                "Has no effect if you're viewing a single user's lots or an auction that's ended",
            )
        ),
    )
    distance = django_filters.NumberFilter(
        label="",
        method="filter_by_distance",
        widget=NumberInput(attrs=generate_attrs("Distance (miles)", "")),
        help_text="Doesn't apply to lots in an auction",
    )
    ships = django_filters.ChoiceFilter(
        label="",
        method="filter_by_shipping_location",
        empty_label="Ships to",
        widget=Select(attrs=generate_attrs(None, "")),
        help_text="Doesn't apply to lots in an auction",
    )
    user = django_filters.CharFilter(
        label="",
        method="filter_by_user",
        widget=TextInput(attrs={"style": "display:none"}),
    )
    viewed = django_filters.ChoiceFilter(
        label="",
        choices=VIEWED,
        method="filter_by_viewed",
        empty_label="All",
    )
    order = django_filters.ChoiceFilter(
        label="",
        choices=ORDER,
        method="filter_by_order",
        empty_label="Newest",
        help_text="Sort by least popular to find deals",
    )

    class Meta:
        model = Lot
        fields = {}  # nothing here so no buttons show up

    @property
    def qs(self):
        primary_queryset = super().qs
        primary_queryset = primary_queryset.filter(is_deleted=False)
        # Prefetched for the page, not per row. Not pageview/lothistory: too big; the templates use
        # the chat annotations. prefetch_related, not select_related, so rows share one Auction
        # instance and its cached properties.
        primary_queryset = primary_queryset.prefetch_related(
            "auction",
            "auction__created_by__userdata",  # Lot.currency_symbol
            "species_category",
            "species__parent",  # Lot.cares
            "user__userdata",
            "winner__userdata",  # Lot.winner_as_str
            "auctiontos_seller__auction",  # AuctionTOS.display_name -> auction.is_online
            "auctiontos_seller__user__userdata",
            "auctiontos_winner__auction",
            "auctiontos_winner__user__userdata",
            "shipping_locations",  # `request.user.userdata.location in lot.shipping_locations.all`
            "lotimage_set",  # Lot.thumbnail, via Lot.images
            "bid_set__user",  # Lot.bids, and high_bid / high_bidder_display through it
        )

        if self.user.is_authenticated:
            if self.showViewed == "yes":
                primary_queryset = primary_queryset.filter(pageview__user=self.user)
            if self.showViewed == "no":
                primary_queryset = primary_queryset.exclude(pageview__user=self.user)
        if self.regardingUser:
            # show all lots if you are dealing with a single user
            self.status = "all"
        # STATUS offers "closed"; "ended" was never a choice, so picking "Ended" showed open lots.
        if self.status in ("closed", "ended"):
            primary_queryset = primary_queryset.filter(active=False)
        if self.status == "open":
            primary_queryset = primary_queryset.filter(active=True)
        if self.status == "unsold":
            primary_queryset = primary_queryset.filter(active=True, winning_price__isnull=True)
        if not self.showBanned:
            primary_queryset = primary_queryset.filter(banned=False)
        if not self.showDeactivated:
            primary_queryset = primary_queryset.filter(deactivated=False)
        if self.user.is_authenticated:
            # watched lots
            primary_queryset = primary_queryset.annotate(
                is_watched_by_req_user=Exists(Watch.objects.filter(lot_number=OuterRef("lot_number"), user=self.user))
            )
        if self.user.is_authenticated:
            # messages for owner of lot
            primary_queryset = primary_queryset.annotate(
                owner_chats=Count(
                    "lothistory",
                    filter=Q(
                        lothistory__seen=False,
                        lothistory__changed_price=False,
                        lothistory__removed=False,
                    ),
                    distinct=True,
                )
            )
        # messages for other user
        primary_queryset = primary_queryset.annotate(
            all_chats=Count(
                "lothistory",
                filter=Q(lothistory__changed_price=False, lothistory__removed=False),
                distinct=True,
            )
        )
        # App-only "Locate with AR": an EXISTS annotation, gated on the app UA and on there being a
        # locatable auction, so the web pays nothing.
        request = getattr(self, "request", None)
        if getattr(request, "is_mobile_app", False):
            from auctions.mobile.services.ar import locatable_auction_pks

            # qs is rebuilt on every access; cache per instance.
            if self._locatable_auctions is None:
                self._locatable_auctions = locatable_auction_pks()
            locatable_auctions = self._locatable_auctions
            if locatable_auctions:
                primary_queryset = primary_queryset.annotate(
                    ar_locate_available=Exists(
                        LotPosition.objects.filter(lot=OuterRef("pk"), auction__in=locatable_auctions)
                    )
                )
        if self.regardingUser:
            # Per-row view counts as a subquery; Count("pageview") would multiply other annotations.
            primary_queryset = primary_queryset.annotate(
                annotated_page_views=Coalesce(
                    Subquery(
                        PageView.objects.filter(lot_number=OuterRef("pk"))
                        .order_by()
                        .values("lot_number")
                        .annotate(total=Count("pk"))
                        .values("total")[:1],
                        output_field=IntegerField(),
                    ),
                    Value(0),
                )
            )
        if self.order in ("popularity", "-popularity") and not self.popularity_is_bounded:
            # Counting every lot's views since the site began took MariaDB an hour per request.
            self.order = "-lot_number"
        if self.order == "popularity" or self.order == "-popularity":
            # One subquery per count: joining pageview and lothistory into a single aggregate
            # multiplied the rows (views x chats x bids per lot), and PageView is kept forever.
            def count_of(model, lot_field, **filters):
                return Coalesce(
                    Subquery(
                        model.objects.filter(**{lot_field: OuterRef("pk")}, **filters)
                        .order_by()
                        .values(lot_field)
                        .annotate(total=Count("pk"))
                        .values("total")[:1],
                        output_field=IntegerField(),
                    ),
                    Value(0),
                )

            primary_queryset = primary_queryset.annotate(
                popularity=2 * count_of(PageView, "lot_number")
                + count_of(LotHistory, "lot", changed_price=False)
                # this is better than bids
                + 2.5 * count_of(LotHistory, "lot", changed_price=True)
            )
        if self.order == "-recommended":
            primary_queryset = primary_queryset.annotate(recommended=Sum(0, output_field=IntegerField()))
            if self.keywords:
                for word in self.keywords:
                    primary_queryset = primary_queryset.annotate(
                        recommended=Case(
                            When(
                                lot_name__icontains=word, then=F("recommended") + 50
                            ),  # this is how much to increase the weight when a word matches
                            default=F("recommended"),
                        )
                    )
            if self.user.is_authenticated:
                interest = Subquery(
                    UserInterestCategory.objects.filter(category=OuterRef("species_category"), user=self.user).values(
                        "interest"
                    )
                )
                primary_queryset = primary_queryset.annotate(
                    recommended=(((F("promotion_weight") + 1) / 10) * interest / 5) + F("recommended")
                )
            else:
                # Signed out: newest first rather than most viewed, which only feeds popularity.
                if not self.keywords:
                    self.order = "-lot_number"
        show_very_new_lots = False
        if self.user.is_superuser:
            show_very_new_lots = True
        if self.regardingAuction:
            if not self.regardingAuction.is_online:
                show_very_new_lots = True
        if not show_very_new_lots:
            if self.user.is_authenticated:
                # DO show very new lots from this user
                primary_queryset = primary_queryset.exclude(
                    ~Q(user=self.user),
                    date_posted__gte=timezone.now() - datetime.timedelta(minutes=20),
                )
            else:
                primary_queryset = primary_queryset.exclude(
                    date_posted__gte=timezone.now() - datetime.timedelta(minutes=20)
                )

        # Local lots in range, lots that ship to you, and auction lots (one auction, or joined + promoted).

        auction_qs = Q(pk__isnull=True)
        local_qs = Q(pk__isnull=True)
        if self.showLocal:
            # then calculate the distance to each lot
            primary_queryset = primary_queryset.annotate(
                distance=distance_to(
                    self.latitude,
                    self.longitude,
                    lat_field_name="`auctions_lot`.`latitude`",
                    lng_field_name="`auctions_lot`.`longitude`",
                )
            )
            # finally, filter by max range
            if self.maxRange:  # and not self.regardingAuction:
                # if you specify both range and auction, range does nothing
                local_qs = Q(distance__lte=self.maxRange, auction__isnull=True, local_pickup=True)
        if self.ignore and self.user.is_authenticated:
            allowedCategories = Category.objects.exclude(userignorecategory__user=self.user)
            primary_queryset = primary_queryset.filter(species_category__in=allowedCategories)
        if not self.showOwnLots and self.user.is_authenticated:
            primary_queryset = primary_queryset.exclude(user=self.user.pk)  # don't show your own lots
        if self.showShipping and self.shippingLocation:
            shipping_qs = Q(shipping_locations=self.shippingLocation, auction__isnull=True)
        else:
            shipping_qs = Q(pk__isnull=True)
        if self.canShowAuction:
            if self.regardingAuction:
                auction_qs = Q(auction=self.regardingAuction)
            else:
                if self.user.is_authenticated:
                    # Auctions you've joined, plus lots with no auction. See issue #66.
                    auction_qs = Q(auction__pk__in=self.possibleAuctions) | Q(auction__isnull=True)
                else:
                    # anonymous users can see lots from all promoted auctions
                    auction_qs = Q(auction__promote_this_auction=True) | Q(auction__isnull=True)
        # putting them all together:
        primary_queryset = primary_queryset.filter(Q(local_qs) | Q(shipping_qs) | Q(auction_qs))
        return primary_queryset.order_by(self.order)

    @property
    def popularity_is_bounded(self):
        """Whether sorting by popularity is cheap: one auction, one person's lots, or lots still open.

        The sort counts each lot's page views in a subquery, and ``PageView`` is kept forever, so over
        every lot ever posted it is a full pass of the biggest table, twice (the page and its count).
        A scanner asking for ``?status=all&order=popularity`` held the database for hours on
        2026-10-11. Anything wider than these sorts newest first instead.
        """
        return bool(self.regardingAuction or self.regardingUser or self.status in ("open", "unsold"))

    def filter_by_order(self, queryset, name, value):
        if value == "oldest":
            self.order = "lot_number"
        if value == "newest":
            self.order = "-lot_number"
        if value == "recommended":
            self.order = "-recommended"
        if value == "popularity":
            self.order = "-popularity"
        if value == "unloved":
            self.order = "popularity"
        return queryset

    def filter_by_distance(self, queryset, name, value):
        self.maxRange = value
        return queryset

    def filter_by_user(self, queryset, name, value):
        if self.user.username == value:
            self.showBanned = True
            self.showDeactivated = True
            self.regardingUser = True
            self.status = "all"
            self.form.initial["status"] = "all"
        return queryset.filter(user__username=value)

    def filter_by_category(self, queryset, name, value):
        self.ignore = False
        return queryset.filter(species_category=value)

    def filter_by_auction(self, queryset, name, value):
        if value == "no_auction":
            return queryset.filter(auction__isnull=True)
        try:
            self.regardingAuction = Auction.objects.get(slug=value, is_deleted=False)
            # self.form.initial['auction'] = self.regardingAuction.slug
            if self.regardingAuction.closed:
                self.status = "all"
                self.form.initial["status"] = "all"
            return queryset.filter(auction__slug=value)
        except Exception:
            return queryset

    def filter_by_status(self, queryset, name, value):
        self.status = value
        return queryset

    def filter_by_viewed(self, queryset, name, value):
        if not self.user.is_authenticated:
            messages.error(self.request, "Sign in to use this filter")
        else:
            self.showViewed = value
        return queryset

    def text_filter(self, queryset, name, value):
        # Each fragment is ten LIKEs over the whole lot table, so an endless query is an endless scan.
        value = value[:TEXT_FILTER_MAX_LENGTH]
        # isdecimal, not isnumeric: "½" is numeric and int() raised on it.
        if value.isdecimal():
            return queryset.filter(
                Q(lot_number=int(value))
                | Q(lot_name__icontains=value)
                | Q(lot_number_int=value)
                | Q(custom_lot_number=value)
                | Q(custom_field_1=value)
                | Q(auctiontos_seller__bidder_number=value)
            )
        else:
            split = re.split(r"\bor\b", value)[:TEXT_FILTER_MAX_FRAGMENTS]
            qList = Q()  # empty
            for fragment in split:
                fragment = fragment.strip()
                if fragment.lower() == Lot.CARES_SEARCH_WORD:
                    qList |= Lot.cares_text_q(fragment)
                qList |= (
                    Q(summernote_description__icontains=fragment)
                    | Q(lot_name__icontains=fragment)
                    # The seller's chosen species; icontains on scientific_name covers a genus.
                    | Q(species__scientific_name__icontains=fragment)
                    | Q(species__common_name__icontains=fragment)
                    | Q(species__variety__icontains=fragment)
                    | Q(user__username=fragment)
                    | Q(custom_lot_number=fragment)
                    | Q(custom_field_1__icontains=fragment)
                    # Whole value: "Table 1" shouldn't find tables 10-19. Left out of the all-digit
                    # branch above, where a number means a lot number.
                    | Q(custom_random__iexact=fragment)
                    | Q(auctiontos_seller__bidder_number=fragment)
                    | lots_of_species_q(fragment, self.user)
                )
            return queryset.filter(qList)

    def filter_by_shipping_location(self, queryset, name, value):
        if value:
            self.shippingLocation = value
            self.showShipping = True
        auction_param = self.request.GET.get("auction")
        if auction_param and auction_param != "no_auction":
            # An auction filter overrides this.
            self.showShipping = False
            return queryset
        if value == "local_only":
            self.showShipping = False
            return queryset.filter(Q(local_pickup=True) | Q(auction__isnull=False))
        return queryset


class UserLotFilter(LotFilter):
    """For the selling dashboard"""

    @property
    def qs(self):
        primary_queryset = super().qs
        return primary_queryset.filter(Q(user=self.request.user) | Q(auctiontos_seller__user=self.request.user))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.regardingUser = self.request.user
        self.showDeactivated = True
        self.showBanned = True


def buying_status(lot, user):
    """Where ``user`` stands on a lot from the buying dashboard's queryset (which annotates ``bidding``):
    won, lost, outbid, bid or watched.
    """
    if lot.won_by(user):
        return "won"
    if lot.winning_price is not None:
        return "lost"
    if lot.bidding:
        bids = lot.bids
        if not lot.ended and not lot.sealed_bid and bids and bids[0].user_id != user.pk:
            return "outbid"
        return "bid"
    return "watched"


class BuyingLotFilter(django_filters.FilterSet):
    """The buying dashboard's search box. :data:`KEYWORDS` pick statuses, any of them, and what's left
    searches names and lot numbers, so "guppy won" works. The view annotates ``watching`` and ``bidding``.
    """

    query = django_filters.CharFilter(
        method="lot_search",
        label="",
        widget=TextInput(
            attrs={
                "placeholder": "Type to filter...",
                "hx-get": "",
                "hx-target": "div.table-container",
                "hx-trigger": "keyup changed delay:300ms",
                "hx-swap": "outerHTML",
            }
        ),
    )

    class Meta:
        model = Lot
        fields = []

    KEYWORDS = ("watched", "won", "lost", "bids", "outbid")

    def keyword_q(self, keyword):
        won = Lot.won_by_q(self.request.user)
        if keyword == "watched":
            return Q(watching=True)
        if keyword == "bids":
            return Q(bidding=True)
        if keyword == "won":
            return won
        return Q(winning_price__isnull=False) & ~won

    def outbid_q(self, queryset):
        """The lots of ``queryset`` where someone else is the high bidder. Who is winning is worked out from
        the bids in Python (Lot.bids), so only lots still open to bids that ``user`` bid on are loaded.
        """
        user = self.request.user
        open_lots = (
            queryset.filter(bidding=True, winning_price__isnull=True, banned=False)
            .exclude(Lot.won_by_q(user))
            .exclude(auction__sealed_bid=True)
            # In-person lots stay open until sold; online ones until date_end.
            .filter(Q(auction__is_online=False) | Q(date_end__gt=timezone.now()))
        )
        return Q(pk__in=[lot.pk for lot in open_lots if buying_status(lot, user) == "outbid"])

    def lot_search(self, queryset, name, value):
        keywords = []
        for keyword in self.KEYWORDS:
            pattern = re.compile(rf"(?:^|\s){keyword}(?=\s|$)", re.IGNORECASE)
            if pattern.search(value):
                value = pattern.sub(" ", value)
                keywords.append(keyword)
        value = value.strip()
        if value:
            q = (
                Q(lot_name__icontains=value)
                | Q(species__scientific_name__icontains=value)
                | Q(species__common_name__icontains=value)
                | Q(custom_lot_number=value)
                | lots_of_species_q(value, self.request.user)
            )
            if value.isdecimal():
                q |= Q(lot_number_int=value)
            queryset = queryset.filter(q)
        # Statuses are the Filters checkboxes, so ticking two shows both.
        statuses = Q()
        for keyword in keywords:
            if keyword == "outbid":
                statuses |= self.outbid_q(queryset)
            else:
                statuses |= self.keyword_q(keyword)
        return queryset.filter(statuses)


def get_recommended_lots(
    user=None,
    listType=None,  # "auction", "local", or "shipping"
    auction=None,  # slug for auction, overrides listType to "auction"
    latitude=0,
    longitude=0,
    qty=10,
    keywords=None,
    exclude_pk=None,  # lot pk to leave out (e.g. the lot the user is currently viewing)
):
    """The recommendation system: a queryset of lots ready for a template."""
    keywords = keywords or []
    if auction:
        listType = "auction"
    qs = LotFilter(
        user=user,
        ignore=True,
        onlyUnviewed=True,
        listType=listType,
        auction=auction,
        latitude=latitude,
        longitude=longitude,
        order="-recommended",
        keywords=keywords,
    ).qs
    if exclude_pk:
        qs = qs.exclude(pk=exclude_pk)
    return qs[:qty]


def membership_paid_q(today):
    """Members whose dues are current, as SQL for ``ClubMember.is_paid_member``: an explicit expiration
    wins, else it is derived from ``membership_last_paid`` (imported and invoice-renewed members often
    have only that).
    """
    january_cutoff = datetime.date(today.year, 1, 1)
    rolling_cutoff = today - datetime.timedelta(days=365)
    derived = Q(membership_expiration_date__isnull=True) & (
        Q(club__membership_system="january_first", membership_last_paid__gte=january_cutoff)
        | ~Q(club__membership_system="january_first") & Q(membership_last_paid__gte=rolling_cutoff)
    )
    return Q(membership_expiration_date__gte=today) | derived


def dues_club_q(prefix="club__"):
    """``Club.charges_dues`` as SQL, through ``prefix`` from the model being filtered."""
    return Q(**{f"{prefix}membership_annual_fee__gt": 0}) & ~Q(**{f"{prefix}membership_system": "none"})


def membership_status_q(status, today):
    """``ClubMember.membership_status`` as SQL: ``paid``, ``lapsed``, ``never_paid`` or ``no_dues``."""
    no_dates = Q(membership_last_paid__isnull=True, membership_expiration_date__isnull=True)
    if status == "no_dues":
        return ~dues_club_q()
    if status == "paid":
        return dues_club_q() & membership_paid_q(today)
    if status == "lapsed":
        return dues_club_q() & ~membership_paid_q(today) & ~no_dates
    if status == "never_paid":
        return dues_club_q() & no_dates
    msg = f"{status!r} is not a membership status"
    raise ValueError(msg)


def membership_expiring_soon_q(today, days=30):
    """Members whose (possibly derived) expiration falls in the next ``days`` days. Rolling clubs expire a
    year after payment; January-1st clubs on the next January 1st.
    """
    soon = today + datetime.timedelta(days=days)
    explicit = Q(membership_expiration_date__gte=today, membership_expiration_date__lte=soon)
    rolling = ~Q(club__membership_system="january_first") & Q(
        membership_last_paid__gte=today - datetime.timedelta(days=365),
        membership_last_paid__lte=soon - datetime.timedelta(days=365),
    )
    # A derived January-1st expiry is only in the window if a January 1st is.
    january_years = {year for year in (today.year, soon.year) if today <= datetime.date(year, 1, 1) <= soon}
    derived = rolling
    if january_years:
        january = Q()
        for year in january_years:
            january |= Q(membership_last_paid__year=year - 1)
        derived = rolling | (Q(club__membership_system="january_first") & january)
    return explicit | (Q(membership_expiration_date__isnull=True, membership_last_paid__isnull=False) & derived)


class ClubMemberFilter(django_filters.FilterSet):
    """Filter for club members admin view"""

    query = django_filters.CharFilter(
        method="clubmember_search",
        label="",
        widget=TextInput(
            attrs={
                "placeholder": "Filter by name, email, member number, source, paid, expiring, expired, never paid, unpaid, duplicate, deactivated, nonmailchimp, nonbrevo...",
                "hx-get": "",
                "hx-target": "div.table-container",
                "hx-trigger": "keyup changed delay:300ms",
                "hx-swap": "outerHTML",
                "hx-indicator": ".progress",
            }
        ),
    )

    class Meta:
        model = ClubMember
        fields = []

    def __init__(self, data=None, *args, **kwargs):
        # FilterView passes `request.GET or None`; an unbound filterset never runs filter_queryset,
        # leaking deactivated members. Seed an empty query.
        if not data:
            data = {"query": ""}
        super().__init__(data, *args, **kwargs)

    def filter_queryset(self, queryset):
        """Hide deactivated members unless the query says "deactivated"."""
        query_value = (self.data.get("query") or "").lower()
        show_deactivated = "deactivated" in query_value.split()
        filtered = super().filter_queryset(queryset)
        if show_deactivated:
            return filtered.filter(is_deleted=True)
        return filtered.filter(is_deleted=False)

    def clubmember_search(self, queryset, name, value):
        """Text search with tokens: discord, current/paid, expiring, expired/lapsed (paid once, not now),
        never paid, unpaid (either of those), deactivated, duplicate. The rest searches name (with
        nicknames), email, discord username and membership number.
        """
        # The placeholder offers "never paid"; split, "paid" would be searched as a name.
        tokens = value.lower().replace("never paid", "never_paid").split()
        source_filter = None
        status_filter = None
        duplicate_filter = False
        nonmailchimp_filter = False
        nonbrevo_filter = False
        remaining = []
        for token in tokens:
            if token == "discord":
                source_filter = "discord"
            elif token in ("current", "paid"):
                status_filter = "paid"
            elif token in ("expired", "lapsed"):
                status_filter = "lapsed"
            elif token in ("expiring", "soon"):
                status_filter = "expiring"
            elif token in ("never", "never_paid"):
                status_filter = "never_paid"
            elif token == "unpaid":
                status_filter = "unpaid"
            elif token in ("joined", "website", "navbar"):
                source_filter = "joined"
            elif token in ("manual", "manually_added"):
                source_filter = "manually_added"
            elif token == "duplicate":
                duplicate_filter = True
            elif token in ("nonmailchimp", "notsynced", "not_synced"):
                nonmailchimp_filter = True
            elif token == "nonbrevo":
                nonbrevo_filter = True
            elif token == "deactivated":
                pass  # handled in filter_queryset
            else:
                remaining.append(token)

        if source_filter:
            queryset = queryset.filter(source=source_filter)
        if duplicate_filter:
            queryset = queryset.filter(possible_duplicate__isnull=False)
        if nonmailchimp_filter:
            queryset = queryset.filter(mailchimp_last_synced__isnull=True)
        if nonbrevo_filter:
            queryset = queryset.filter(brevo_last_synced__isnull=True)
        if status_filter:
            today = timezone.localdate()
            if status_filter == "unpaid":
                queryset = queryset.filter(
                    membership_status_q("lapsed", today) | membership_status_q("never_paid", today)
                )
            elif status_filter in ("lapsed", "expiring"):
                # The renewal letter lists, which a carried membership never gets.
                status_q = (
                    membership_status_q("lapsed", today)
                    if status_filter == "lapsed"
                    else dues_club_q() & membership_expiring_soon_q(today)
                )
                queryset = queryset.filter(status_q, membership_carried_by__isnull=True)
            else:
                queryset = queryset.filter(membership_status_q(status_filter, today))

        text = " ".join(remaining)
        if text:
            number_q = Q()
            try:
                number_q = Q(membership_number=int(text))
            except (ValueError, TypeError):
                pass
            rhyming_q = rhyming_name_q(text)
            queryset = queryset.filter(
                Q(name__icontains=text)
                | Q(email__icontains=text)
                | Q(user__email__icontains=text)
                | Q(discord_username__icontains=text)
                | number_q
                | rhyming_q
            ).distinct()
        return queryset


class ClubHistoryFilter(django_filters.FilterSet):
    """Filter club history by user, action, or date, and to one member (the member list's History)."""

    query = django_filters.CharFilter(
        method="club_history_search",
        label="",
        widget=TextInput(
            attrs={
                "placeholder": "Type to filter...",
                "hx-get": "",
                "hx-target": "div.table-container",
                "hx-trigger": "keyup changed delay:300ms",
                "hx-swap": "outerHTML",
                # Keeps ?member= while typing.
                "hx-include": "closest form",
            }
        ),
    )
    member = django_filters.NumberFilter(field_name="members", label="", widget=HiddenInput())

    class Meta:
        model = ClubHistory
        fields = []

    def generic(self, queryset, value):
        return queryset.filter(
            Q(user__first_name__icontains=value)
            | Q(user__last_name__icontains=value)
            | Q(action__icontains=value)
            | Q(applies_to__icontains=value)
        )

    def club_history_search(self, queryset, name, value):
        return self.generic(queryset, value)


class BapAwardFilter(django_filters.FilterSet):
    """Filter for the BAP awarded-points table."""

    query = django_filters.CharFilter(
        method="filter_query",
        label="",
        widget=TextInput(
            attrs={
                "placeholder": "Filter by member name, email, lot name, or notes...",
                "hx-get": "",
                "hx-target": "#awards-table-container",
                "hx-trigger": "keyup changed delay:300ms",
                "hx-swap": "innerHTML",
            }
        ),
    )

    class Meta:
        model = BapAward
        fields = []

    def __init__(self, *args, **kwargs):
        self.club = kwargs.pop("club", None)
        super().__init__(*args, **kwargs)
        self.helper = FormHelper()
        self.helper.form_method = "get"
        self.helper.form_id = "awards-filter-form"

    def filter_query(self, queryset, name, value):
        if not value:
            return queryset
        return queryset.filter(
            Q(club_member__name__icontains=value)
            | Q(club_member__email__icontains=value)
            | Q(lot__lot_name__icontains=value)
            | Q(notes__icontains=value)
        )


class ClubBapLotFilter(django_filters.FilterSet):
    """The BAP lot review table (``permission_manage_bap``). "pending"/"approved" keywords set status; the
    rest searches lot name and seller. Default "pending".
    """

    query = django_filters.CharFilter(
        method="filter_query",
        label="",
        widget=TextInput(
            attrs={
                "placeholder": "Filter by lot name or seller...",
                "hx-get": "",
                "hx-target": "#lots-table-container",
                "hx-trigger": "keyup changed delay:300ms",
                "hx-swap": "innerHTML",
            }
        ),
    )

    class Meta:
        model = Lot
        fields = []

    def __init__(self, data=None, *args, **kwargs):
        # Seed "pending" so the filterset is bound and actually filters; a cleared box (``?query=``) too,
        # which the CharFilter would otherwise skip, showing every lot. Exactly "": points_queue's "all"
        # passes " " on purpose.
        if not data:
            data = {"query": "pending"}
        elif "query" in data and data.get("query") == "":
            data = data.copy()
            data["query"] = "pending"
        super().__init__(data, *args, **kwargs)
        self.helper = FormHelper()
        self.helper.form_method = "get"
        self.helper.form_id = "filter-form"

    def filter_query(self, queryset, name, value):
        return self._apply_query(queryset, value)

    def _apply_query(self, queryset, value):
        try:
            tokens = shlex.split(value or "")
        except ValueError:
            tokens = (value or "").split()
        status_keywords = {"pending", "approved", "rejected", "non_bap"}
        status = None
        search_tokens = []
        user_filters = []
        category_filters = []
        auction_filters = []

        for token in tokens:
            lowered = token.lower()
            if lowered in status_keywords:
                status = lowered
                continue
            if ":" in token:
                key, raw_value = token.split(":", 1)
                key = key.lower()
                raw_value = raw_value.strip()
                if key == "user" and raw_value:
                    user_filters.append(raw_value)
                    continue
                if key == "category" and raw_value:
                    category_filters.append(raw_value)
                    continue
                if key == "auction" and raw_value:
                    auction_filters.append(raw_value)
                    continue
            search_tokens.append(token)

        search = " ".join(search_tokens)

        if status == "pending":
            # Breeder box checked, no award, not dismissed.
            queryset = queryset.filter(i_bred_this_fish=True, bap_award__isnull=True, manually_approved=False)
        elif status == "approved":
            queryset = queryset.filter(bap_award__isnull=False)
        elif status == "rejected":
            # Manually dismissed with no BapAward
            queryset = queryset.filter(bap_award__isnull=True, manually_approved=True)
        elif status == "non_bap":
            # Breeder box unchecked: may have been forgotten; can be approved manually.
            queryset = queryset.filter(i_bred_this_fish=False, bap_award__isnull=True, manually_approved=False)
        else:
            # No status keyword: all BAP-eligible lots.
            queryset = queryset.filter(i_bred_this_fish=True)

        for user_filter in user_filters:
            name_parts = user_filter.split()
            user_query = (
                Q(auctiontos_seller__name__icontains=user_filter)
                | Q(auctiontos_seller__email__icontains=user_filter)
                | Q(auctiontos_seller__user__username__icontains=user_filter)
                | Q(user__username__icontains=user_filter)
                | Q(auctiontos_seller__user__first_name__icontains=user_filter)
                | Q(auctiontos_seller__user__last_name__icontains=user_filter)
                | Q(user__first_name__icontains=user_filter)
                | Q(user__last_name__icontains=user_filter)
            )
            if len(name_parts) > 1:
                user_query |= Q(
                    auctiontos_seller__user__first_name__icontains=name_parts[0],
                    auctiontos_seller__user__last_name__icontains=name_parts[-1],
                ) | Q(
                    user__first_name__icontains=name_parts[0],
                    user__last_name__icontains=name_parts[-1],
                )
            queryset = queryset.filter(user_query)

        for category_filter in category_filters:
            # category:foo-bar matches "Foo Bar".
            category_search = category_filter.replace("-", " ")
            queryset = queryset.filter(
                Q(species_category__name__icontains=category_filter)
                | Q(species_category__name__icontains=category_search)
            )

        for auction_filter in auction_filters:
            queryset = queryset.filter(auction__slug__iexact=auction_filter)

        if search:
            queryset = queryset.filter(
                Q(lot_name__icontains=search)
                | Q(auctiontos_seller__name__icontains=search)
                | Q(auctiontos_seller__email__icontains=search)
            )
        return queryset


#: Marks the speaker filter controls, which aren't in one <form>, so an explicit hx-include keeps
#: all values on every request.
SPEAKER_FILTER_CONTROL_CLASS = "speaker-filter-control"

#: "within 50 miles" in the search box; no dropdown for a rare need. Anchored on the number, so
#: "miles" alone stays text.
DISTANCE_PHRASE_RE = re.compile(r"\b(?:within\s+)?(\d{1,4})\s*(?:mi|mile|miles)\b")


def htmx_filter_attrs(control_class, trigger, css_class, **extra):
    """htmx wiring for filter controls not inside one <form>. Module level because it runs inside class
    bodies. ``control_class`` ties the set together through ``hx-include``.
    """
    attrs = {
        "class": f"{css_class} {control_class}",
        "hx-get": "",
        "hx-target": "div.table-container",
        "hx-trigger": trigger,
        "hx-swap": "outerHTML",
        "hx-indicator": ".progress",
        "hx-include": f".{control_class}",
    }
    attrs.update(extra)
    return attrs


def speaker_filter_attrs(trigger, css_class, **extra):
    """:func:`htmx_filter_attrs` for the speaker directory's own control class."""
    return htmx_filter_attrs(SPEAKER_FILTER_CONTROL_CLASS, trigger, css_class, **extra)


class SpeakerFilter(django_filters.FilterSet):
    """The speaker directory filter: one text box with keyword tokens, plus a topic menu.

    The box also takes unlisted tokens (photo, mapped, myclub, needsreview) and a distance phrase.
    Distance needs an origin from the view; without one it does nothing.
    """

    #: query token -> tag value.  These read as plain words in the search box.
    TAG_TOKENS = {
        "remote": "remote",
        "travels": "travels",
        "recommended": "book_again",
        "auctionitems": "brings_items",
    }

    query = django_filters.CharFilter(
        method="speaker_search",
        label="",
        widget=TextInput(
            attrs=speaker_filter_attrs(
                "keyup changed delay:300ms",
                "form-control",
                placeholder="Search speakers",
            )
        ),
    )
    # Never rendered (templates write the controls), but still real query parameters for links.
    topic = django_filters.CharFilter(method="filter_by_topic", label="Topic", widget=HiddenInput())
    distance = django_filters.NumberFilter(method="filter_by_distance", label="Distance", widget=HiddenInput())

    class Meta:
        model = Speaker
        fields = []

    def __init__(self, data=None, *args, **kwargs):
        self.latitude = kwargs.pop("latitude", None)
        self.longitude = kwargs.pop("longitude", None)
        self.nec_club_ids = kwargs.pop("nec_club_ids", ())
        self.user = kwargs.pop("user", None)
        # Tags are NEC clubs' notes to each other; nobody else may filter by them.
        self.show_tags = kwargs.pop("show_tags", True)
        # As ClubMemberFilter: keep it bound, or deleted speakers leak.
        if not data:
            data = {"query": ""}
        super().__init__(data, *args, **kwargs)

    def topic_choices(self):
        """(slug, name) for topics that have speakers."""
        topics = SpeakerTopic.objects.filter(speakers__is_deleted=False).distinct().order_by("name")
        return [("", "Any topic"), *[(topic.slug, topic.name) for topic in topics]]

    @property
    def has_origin(self):
        return self.latitude is not None and self.longitude is not None

    def filter_queryset(self, queryset):
        return super().filter_queryset(queryset).filter(is_deleted=False)

    def filter_by_topic(self, queryset, name, value):
        if not value:
            return queryset
        return queryset.filter(topics__slug=value)

    def _take_distance_phrase(self, value):
        """Pull a radius out of the search text and return the text without it."""
        match = DISTANCE_PHRASE_RE.search(value.lower())
        if not match:
            return value, None
        remaining = (value[: match.start()] + " " + value[match.end() :]).strip()
        return remaining, int(match.group(1))

    def filter_by_distance(self, queryset, name, value):
        """Speakers within `value` miles of the origin; those with no coordinates drop out."""
        if value in (None, "") or not self.has_origin:
            return queryset
        return queryset.filter(latitude__isnull=False, longitude__isnull=False, distance__lte=int(value))

    def speaker_search(self, queryset, name, value):
        """Free text over name/talks/bio/location, plus the keyword tokens and a radius."""
        value, radius = self._take_distance_phrase(value or "")
        if radius is not None:
            queryset = self.filter_by_distance(queryset, "distance", radius)
        tokens = value.lower().split()
        wanted_tags = []
        require_photo = False
        require_mapped = False
        require_my_club = False
        require_untagged = False
        require_review = False
        require_contactable = False
        remaining = []
        for token in tokens:
            if not self.show_tags and (
                token in self.TAG_TOKENS or token in ("untagged", "needsreview", "needs_review")
            ):
                remaining.append(token)
            elif token in self.TAG_TOKENS:
                wanted_tags.append(self.TAG_TOKENS[token])
            elif token in ("photo", "photos"):
                require_photo = True
            elif token in ("mapped", "located"):
                require_mapped = True
            elif token in ("myclub", "my_club"):
                require_my_club = True
            elif token == "untagged":
                require_untagged = True
            elif token in ("needsreview", "needs_review"):
                require_review = True
            elif token == "contactable":
                require_contactable = True
            else:
                remaining.append(token)

        if require_photo:
            queryset = queryset.exclude(image="").exclude(image__isnull=True)
        if require_mapped:
            queryset = queryset.filter(latitude__isnull=False, longitude__isnull=False)
        if require_my_club:
            # A speaker's only club link is the NEC club that added them.
            queryset = queryset.filter(club_id__in=list(self.nec_club_ids))
        if require_untagged:
            queryset = queryset.filter(tags__isnull=True)
        if require_review:
            # The retired-topic worklist (auctions/speaker_topics.py); deliberately not a chip.
            queryset = queryset.filter(topics_need_review=True)
        if require_contactable:
            # The annotation SpeakerListView adds: a site account, or for NEC viewers any contact detail.
            queryset = queryset.filter(contactable=1)
        for tag_value in wanted_tags:
            queryset = queryset.filter(tags__tag=tag_value)
        if wanted_tags:
            queryset = queryset.distinct()

        text = " ".join(remaining)
        if text:
            # A nickname ("Bob" for Robert) or a misspelled name ("Smyth") still finds the speaker.
            queryset = queryset.filter(
                Q(name__icontains=text)
                | Q(bio__icontains=text)
                | Q(programs__icontains=text)
                | Q(location__icontains=text)
                | Q(topics__name__icontains=text)
                | rhyming_name_q(text)
                | Q(pk__in=sound_alike_pks(queryset, text))
            ).distinct()
        return queryset


#: Marks every club finder control for one hx-include.
CLUB_FILTER_CONTROL_CLASS = "club-filter-control"


class ClubFilter(django_filters.FilterSet):
    """The public club finder filter, shaped like :class:`SpeakerFilter`.

    **Only what the club's public page already shows can be filtered on**: interests, events, open to
    new members, website. A filter reads a field one yes/no at a time, so member counts or health data
    here would leak. ``events`` and distance need annotations from ``ClubFinderView``.
    """

    query = django_filters.CharFilter(
        method="club_search",
        label="",
        widget=TextInput(
            attrs=htmx_filter_attrs(
                CLUB_FILTER_CONTROL_CLASS,
                "keyup changed delay:300ms",
                "form-control",
                placeholder="Search clubs",
            )
        ),
    )
    # Never rendered, but real query parameters for links.
    interest = django_filters.CharFilter(method="filter_by_interest", label="Interest", widget=HiddenInput())
    distance = django_filters.NumberFilter(method="filter_by_distance", label="Distance", widget=HiddenInput())

    class Meta:
        model = Club
        fields = []

    def __init__(self, data=None, *args, **kwargs):
        self.latitude = kwargs.pop("latitude", None)
        self.longitude = kwargs.pop("longitude", None)
        # Keep it bound, as SpeakerFilter.
        if not data:
            data = {"query": ""}
        super().__init__(data, *args, **kwargs)

    def interest_choices(self):
        """(value, name) for interests listed clubs have, so the menu reveals nothing about unlisted ones."""
        interests = (
            GeneralInterest.objects.filter(club__active=True, club__outreach_stage=Club.LISTED)
            .distinct()
            .order_by("name")
        )
        return [("", "Any interest"), *[(str(interest.pk), interest.name) for interest in interests]]

    @property
    def has_origin(self):
        return self.latitude is not None and self.longitude is not None

    def filter_by_interest(self, queryset, name, value):
        # A public ?interest=; anything but a number raised ValueError in the lookup, a 500.
        if not value or not value.isdecimal():
            return queryset
        return queryset.filter(interests__pk=int(value))

    def filter_by_distance(self, queryset, name, value):
        """Clubs within `value` miles; those with no coordinates drop out (the map footer counts them)."""
        if value in (None, "") or not self.has_origin:
            return queryset
        return queryset.filter(latitude__isnull=False, longitude__isnull=False, distance__lte=int(value))

    def club_search(self, queryset, name, value):
        """Free text over name, abbreviation, description and interests, plus keywords and a radius."""
        value, radius = self._take_distance_phrase(value or "")
        if radius is not None:
            queryset = self.filter_by_distance(queryset, "distance", radius)
        tokens = value.lower().split()
        require_events = False
        require_joinable = False
        require_website = False
        require_mapped = False
        remaining = []
        for token in tokens:
            if token == "events":
                require_events = True
            elif token in ("joinable", "joining"):
                require_joinable = True
            elif token == "website":
                require_website = True
            elif token in ("mapped", "located"):
                require_mapped = True
            else:
                remaining.append(token)

        if require_events:
            queryset = queryset.filter(has_upcoming_event=True)
        if require_joinable:
            queryset = queryset.filter(allow_joining=True)
        if require_website:
            queryset = queryset.exclude(homepage="").exclude(homepage__isnull=True)
        if require_mapped:
            queryset = queryset.filter(latitude__isnull=False, longitude__isnull=False)

        text = " ".join(remaining)
        if text:
            queryset = queryset.filter(
                Q(name__icontains=text)
                | Q(abbreviation__icontains=text)
                | Q(description__icontains=text)
                | Q(interests__name__icontains=text)
            ).distinct()
        return queryset

    def _take_distance_phrase(self, value):
        """Pull a radius out of the search text and return the text without it."""
        match = DISTANCE_PHRASE_RE.search(value.lower())
        if not match:
            return value, None
        remaining = (value[: match.start()] + " " + value[match.end() :]).strip()
        return remaining, int(match.group(1))


#: Marks every donation filter control for one hx-include.
DONATION_FILTER_CONTROL_CLASS = "donation-filter-control"


def donation_filter_attrs(trigger, css_class, **extra):
    """htmx wiring for the donation filter controls."""
    attrs = {
        "class": f"{css_class} {DONATION_FILTER_CONTROL_CLASS}",
        "hx-get": "",
        "hx-target": "div.table-container",
        "hx-trigger": trigger,
        "hx-swap": "outerHTML",
        "hx-indicator": ".progress",
        "hx-include": f".{DONATION_FILTER_CONTROL_CLASS}",
    }
    attrs.update(extra)
    return attrs


class DonationVendorFilter(django_filters.FilterSet):
    """Text search and a status menu for donation tracking, laid out per style_reference.md. The status
    widget isn't rendered but ``?status=`` still works in links.
    """

    query = django_filters.CharFilter(
        method="vendor_search",
        label="",
        widget=TextInput(
            attrs=donation_filter_attrs(
                "keyup changed delay:300ms",
                "form-control",
                placeholder="Search vendors, contacts, or emails",
            )
        ),
    )
    status = django_filters.ChoiceFilter(
        label="Status",
        choices=DonationVendor.STATUS_FILTER_CHOICES,
        method="filter_by_status",
        widget=HiddenInput(),
    )

    class Meta:
        model = DonationVendor
        fields = []

    def __init__(self, data=None, *args, **kwargs):
        # Keep it bound, as ClubMemberFilter.
        if not data:
            data = {"query": ""}
        super().__init__(data, *args, **kwargs)
        self.helper = FormHelper()
        self.helper.form_method = "get"
        self.helper.form_id = "donation-vendor-filter-form"

    def filter_queryset(self, queryset):
        return super().filter_queryset(queryset).filter(is_deleted=False)

    def filter_by_status(self, queryset, name, value):
        if not value:
            return queryset
        if value == DonationVendor.FOLLOWUP_DUE:
            # Whose turn it is, which is what the list is usually opened to find out. Not a status of
            # its own: a vendor is due whatever they last said.
            return queryset.filter(followup_due__lte=timezone.now())
        return queryset.filter(status=value)

    def vendor_search(self, queryset, name, value):
        value = (value or "").strip()
        if not value:
            return queryset
        # Typing it still works, now that ?status=due is the control.
        if value.lower() in ("due", "overdue", "followup", "follow up"):
            return queryset.filter(followup_due__lte=timezone.now())
        return queryset.filter(Q(name__icontains=value) | Q(contact_name__icontains=value) | Q(email__icontains=value))


LIBRARY_FILTER_CONTROL_CLASS = "library-filter-control"


class DocumentFilter(django_filters.FilterSet):
    """The library list (``/library/``): words in the title, author, file name or year, and who can read it.

    Plain matching, not the library's search: asking the documents a question is ``/library/search/``.
    """

    query = django_filters.CharFilter(
        method="document_search",
        label="",
        widget=TextInput(
            attrs=htmx_filter_attrs(
                LIBRARY_FILTER_CONTROL_CLASS,
                "keyup changed delay:300ms",
                "form-control",
                placeholder="Filter by title, author or year",
            )
        ),
    )
    # Rendered by the header's menus as radios, and real query parameters for links.
    visibility = django_filters.CharFilter(method="filter_by_visibility", widget=HiddenInput())
    club = django_filters.CharFilter(method="filter_by_club", widget=HiddenInput())
    topic = django_filters.CharFilter(method="filter_by_topic", widget=HiddenInput())
    species = django_filters.CharFilter(method="filter_by_species", widget=HiddenInput())
    year = django_filters.CharFilter(method="filter_by_year", widget=HiddenInput())

    class Meta:
        model = Document
        fields = []

    def __init__(self, data=None, *args, **kwargs):
        # Keep it bound, as SpeakerFilter.
        if not data:
            data = {"query": ""}
        super().__init__(data, *args, **kwargs)

    def filter_by_visibility(self, queryset, name, value):
        from .documents.models import Visibility

        return queryset.filter(visibility=value) if value in Visibility.values else queryset

    def filter_by_club(self, queryset, name, value):
        return queryset.filter(club__slug=value) if value else queryset

    def filter_by_topic(self, queryset, name, value):
        from .documents.models import TOPIC_LABELS

        return queryset.filter(topics__contains=[value]) if value in TOPIC_LABELS else queryset

    def filter_by_species(self, queryset, name, value):
        # isdecimal, not isdigit: "²" is a digit and int() raises on it.
        return queryset.filter(species__pk=int(value)) if (value or "").isdecimal() else queryset

    def filter_by_year(self, queryset, name, value):
        return queryset.filter(year=int(value)) if (value or "").isdecimal() else queryset

    def document_search(self, queryset, name, value):
        for word in (value or "").split()[:8]:
            match = Q(title__icontains=word) | Q(author__icontains=word) | Q(original_name__icontains=word)
            if word.isdecimal():
                match |= Q(year=int(word))
            queryset = queryset.filter(match)
        return queryset
