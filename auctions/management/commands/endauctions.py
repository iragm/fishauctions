import logging

from celery.exceptions import SoftTimeLimitExceeded
from django.contrib.sites.models import Site
from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Q
from post_office import mail

from auctions.models import Auction, Lot

logger = logging.getLogger(__name__)


def declare_winners_on_lots(lots):
    """Set the winner and winning price on all lots.

    Each lot is isolated, but never from the soft time limit: an Exception subclass, so swallowing it
    ran the loop on to the hard kill, which skips the task's ``finally`` and leaves the lock held, and
    no lot on the site ends until it expires. Re-raised, the run stops and the next tick resumes.
    """
    for lot in lots:
        if lot.ended:
            # Lots in in-person auctions don't reach here: active ones always have ended=False, and
            # whatever sells them sets active=False. See issue #116.
            # Selling the lot and invoicing it are one transaction, on a fresh locked row: the list
            # was read at the start of a run that can take minutes, and a lot deactivated before its
            # invoice failed was never picked up again, leaving a sale nobody was charged for. A
            # failure now leaves the lot active for the next run. Everything after is "extra" and
            # guarded, so it cannot stop the lot being sold.
            try:
                with transaction.atomic():
                    lot = Lot.objects.select_for_update().filter(pk=lot.pk, active=True).first()
                    if lot is None or not lot.ended:
                        continue
                    lot.active = False
                    if not lot.sold:
                        lot.send_lot_end_message()
                    lot.save()
                    lot.create_update_invoices()
            except SoftTimeLimitExceeded:
                raise
            except Exception as e:
                logger.warning('Unable to set winner on "%s":', lot)
                logger.exception(e)
                continue

            try:
                lot.send_non_auction_lot_emails()
            except SoftTimeLimitExceeded:
                raise
            except Exception:
                logger.exception("send_non_auction_lot_emails failed for lot %s", lot.pk)

            relist = False
            sendNoRelistWarning = False
            try:
                relist, sendNoRelistWarning = lot.process_relist_logic()
            except SoftTimeLimitExceeded:
                raise
            except Exception:
                logger.exception("process_relist_logic failed for lot %s", lot.pk)

            if sendNoRelistWarning:
                try:
                    current_site = Site.objects.get_current()
                    mail.send(
                        lot.user.email,
                        template="lot_ended_relist",
                        # A nudge to list something again is a commercial message, so it carries the
                        # opt-out the shared footer draws from this token.
                        context={
                            "domain": current_site.domain,
                            "lot": lot,
                            "unsubscribe": lot.user.userdata.unsubscribe_link,
                        },
                    )
                except SoftTimeLimitExceeded:
                    raise
                except Exception:
                    logger.exception("Failed to send relist warning email for lot %s", lot.pk)

            if relist:
                try:
                    lot.relist_lot()
                except SoftTimeLimitExceeded:
                    raise
                except Exception:
                    logger.exception("relist_lot failed for lot %s", lot.pk)

            try:
                lot.auto_award_bap_points()
            except SoftTimeLimitExceeded:
                raise
            except Exception:
                logger.exception("auto_award_bap_points failed for lot %s", lot.pk)
        else:
            # Again, lots in an in-person auction are not included here.
            try:
                lot.send_ending_very_soon_message()
            except SoftTimeLimitExceeded:
                raise
            except Exception as e:
                logger.warning('Unable to send ending-soon message for "%s":', lot)
                logger.exception(e)


def _club_awards_unsold_lots(club):
    """True when this club auto-awards BAP points to eligible unsold lots.

    That requires the breeder award program on, automatic awarding on, and the "only sold lots"
    restriction off. When all three hold, unsold lots should get points at wind-down the same way
    sold lots get them at sale time. auto_award_bap_points() enforces full eligibility itself and
    is idempotent, so this is only a cheap pre-filter to avoid touching lots that can never award."""
    return bool(club and club.enable_breeder_award_program and club.auto_add_points and not club.only_sold_lots)


def deactivate_pretty_much_over_lots():
    """Wind down auctions that are pretty_much_over: award BAP for unsold lots, then deactivate.

    24h after an auction is fully wound down its still-active lots are stray, and clutter the default
    /lots/ browse view (which shows active=True), so they are flipped inactive. Safe both ways:
    ``Lot.sold`` depends only on winner and winning price, never on ``active``, so these can still be
    marked sold later, and "view lots for an auction" uses ``?status=all``.

    Eligible *unsold* lots get their BAP points first, for clubs that award them. This is the moment
    in-person lots -- which never flow through declare_winners_on_lots -- finally get points;
    auto_award_bap_points() is idempotent, so already-awarded lots are untouched.
    """
    active_auction_ids = (
        Lot.objects.filter(active=True, is_deleted=False, banned=False, deactivated=False, auction__isnull=False)
        .values_list("auction_id", flat=True)
        .distinct()
    )
    over_auction_ids = [
        auction.pk for auction in Auction.objects.filter(pk__in=active_auction_ids) if auction.pretty_much_over
    ]
    if not over_auction_ids:
        return
    lots = Lot.objects.filter(
        auction_id__in=over_auction_ids,
        active=True,
        is_deleted=False,
        banned=False,
        deactivated=False,
    ).select_related("auction", "auction__club")
    for lot in lots:
        club = lot.auction.club if lot.auction else None
        if not lot.sold and _club_awards_unsold_lots(club) and not lot.bap_points_awarded and not lot.manually_approved:
            try:
                lot.auto_award_bap_points()
            except Exception:
                logger.exception("auto_award_bap_points failed for unsold lot %s", lot.pk)
    # Bulk-deactivate in one query; these lots are already wound down, so no per-lot save side effects.
    Lot.objects.filter(
        auction_id__in=over_auction_ids,
        active=True,
        is_deleted=False,
        banned=False,
        deactivated=False,
    ).update(active=False)


class Command(BaseCommand):
    help = "Sets the winner, and winning price on all ended lots.  Send lot ending soon and lot ended messages to websocket connected users.  Sets active to false on lots"

    def handle(self, *args, **options):
        # select_related: every lot's ``ended`` reads its auction, once a minute, for every open lot on the site.
        # An unsold lot in an in-person auction never ends here and has no ending-soon message, so leave
        # them out: a big in-person auction added thousands of rows to every tick.
        lots = (
            Lot.objects.filter(active=True, is_deleted=False, banned=False, deactivated=False)
            .filter(
                Q(auction__isnull=True)
                | Q(auction__is_online=True)
                | Q(winner__isnull=False)
                | Q(auctiontos_winner__isnull=False)
            )
            .select_related("auction")
        )
        declare_winners_on_lots(lots)
        deactivate_pretty_much_over_lots()
        # Lot.save ends a lot as it's removed; this catches the rest (bulk updates, and lots removed before that).
        Lot.objects.filter(banned=True, active=True).update(active=False, removed_while_open=True)
