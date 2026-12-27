"""Which auctions show up in a user's lists and pickers.

In a club-managed auction every club member has a participant row, so "has a row" can't decide what
a member is shown: an unpromoted meeting or test auction would reach the whole roster. There, a row
counts once the auction is promoted, or the person joined (their own Join on the site or in the app),
was checked in, or has an invoice; lots or bids entered for them alone don't count. Auctions not
managed through the club are unchanged. Resolving an auction the user names (its page, a link, a
slug, an exact title) still goes by any row, so members keep every permission.
"""

from django.db.models import Exists, OuterRef, Q

from .models import AuctionTOS, ClubMember, Invoice


def roster_only_q():
    """AuctionTOS rows in a club-managed auction that the person never joined, wasn't checked in to and
    has no invoice in."""
    return (
        Q(auction__club__isnull=False, manually_added=True, is_admin=False, checked_in__isnull=True)
        & ~Q(auction__manage_users_through_club="")
        & ~Exists(Invoice.objects.filter(auctiontos_user=OuterRef("pk")))
    )


def is_roster_only(tos):
    """``roster_only_q`` for one row in hand."""
    return bool(
        tos.manually_added is True
        and not tos.is_admin
        and not tos.checked_in
        and tos.auction.is_club_managed
        and not Invoice.objects.filter(auctiontos_user=tos).exists()
    )


def officer_club_ids(user):
    return (
        ClubMember.objects.filter(user=user, is_deleted=False)
        .filter(Q(permission_admin=True) | Q(permission_manage_auctions=True))
        .values("club_id")
    )


def listed_rows(user):
    """The user's participant rows that put the auction in their lists: promoted, joined, or in an
    auction they created or whose club they're an officer of."""
    return AuctionTOS.objects.filter(user=user).filter(
        Q(auction__promote_this_auction=True)
        | Q(auction__created_by=user)
        | Q(auction__club_id__in=officer_club_ids(user))
        | ~roster_only_q()
    )


def listed_q(user):
    """Auctions that belong in the user's lists without being promoted: created, run by a club they're an
    officer of, or a row that counts."""
    if not user.is_authenticated:
        return Q(pk__in=[])
    return (
        Q(pk__in=listed_rows(user).values("auction_id"))
        | Q(created_by=user)
        | (Q(club_id__in=officer_club_ids(user)) & ~Q(manage_users_through_club=""))
    )
