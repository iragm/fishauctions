"""The buying dashboard: which lots it lists, the status badge, its keywords, and the one note above it."""

import csv
import datetime
import io
import re
from collections import Counter
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import AnonymousUser, User
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from auctions.consumers import BuyingConsumer
from auctions.filters import buying_status
from auctions.models import Auction, AuctionTOS, Bid, Invoice, Lot, PickupLocation, Watch
from auctions.tests import StandardTestCase


def _csv_rows(response):
    return list(csv.reader(io.StringIO(response.content.decode("utf-8"))))


class BuyingDashboardTests(StandardTestCase):
    """``self.userB`` (tosB) won lot, lotB and lotC in the ended online auction."""

    def setUp(self):
        super().setUp()
        self.client.force_login(self.userB)
        self.url = reverse("buying") + f"?auction={self.online_auction.slug}"

    def _lot(self, name, auction=None, **kwargs):
        auction = auction or self.online_auction
        seller = self.online_tos if auction == self.online_auction else self.admin_in_person_tos
        return Lot.objects.create(lot_name=name, auction=auction, auctiontos_seller=seller, quantity=1, **kwargs)

    def _badge(self, lot):
        html = self.client.get(self.url, {"query": lot.lot_name}).content.decode()
        return html.split("<tbody")[1].split("</td>")[0]

    def test_old_pages_redirect_to_the_filtered_dashboard(self):
        for name, keyword in (("watched", "watched"), ("won_lots", "won"), ("my_bids", "bids")):
            with self.subTest(page=name):
                response = self.client.get(reverse(name) + "?src=email")
                self.assertRedirects(
                    response, reverse("buying") + f"?src=email&query={keyword}", fetch_redirect_response=False
                )

    def test_anonymous_is_sent_to_log_in(self):
        self.client.logout()
        response = self.client.get(reverse("buying"))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("account_login"), response.url)

    def test_lists_watched_bid_and_won_lots_in_this_auction_only(self):
        watched = self._lot("Watched duckweed", active=True)
        Watch.objects.create(user=self.userB, lot_number=watched)
        bid_on = self._lot("Bid on guppy", active=True)
        Bid.objects.create(user=self.userB, lot_number=bid_on, amount=5)
        self._lot("Nothing to do with me", active=True)
        elsewhere = self._lot("Other auction lot", auction=self.in_person_auction)
        Watch.objects.create(user=self.userB, lot_number=elsewhere)
        response = self.client.get(self.url)
        for name in ("Watched duckweed", "Bid on guppy", "A test lot", "B test lot"):
            self.assertContains(response, name)
        self.assertNotContains(response, "Nothing to do with me")
        self.assertNotContains(response, "Other auction lot")
        self.assertContains(response, f"{watched.lot_link}?src=buying")

    def test_all_auctions_lists_every_auction_and_names_each(self):
        watched = self._lot("Watched duckweed", active=True)
        Watch.objects.create(user=self.userB, lot_number=watched)
        elsewhere = self._lot("Other auction lot", auction=self.in_person_auction)
        Watch.objects.create(user=self.userB, lot_number=elsewhere)
        standalone = Lot.objects.create(lot_name="No auction at all", user=self.user, quantity=1)
        Watch.objects.create(user=self.userB, lot_number=standalone)
        self._lot("Nothing to do with me", active=True)
        response = self.client.get(reverse("buying"), {"auction": "all"})
        self.assertIsNone(response.context["auction"])
        for name in ("Watched duckweed", "Other auction lot", "No auction at all", "A test lot"):
            self.assertContains(response, name)
        self.assertNotContains(response, "Nothing to do with me")
        self.assertIn("auction", [column.name for column in response.context["table"].columns])
        self.assertContains(response, str(self.in_person_auction))
        self.assertContains(response, 'id="id_query"')
        self.assertContains(response, f"{reverse('my_won_lot_csv')}?auction=all")
        rows = _csv_rows(self.client.get(reverse("my_won_lot_csv"), {"auction": "all", "query": "watched"}))
        self.assertEqual(
            sorted(row[2] for row in rows[1:]), ["No auction at all", "Other auction lot", "Watched duckweed"]
        )

    def test_one_auction_has_no_auction_column(self):
        columns = [column.name for column in self.client.get(self.url).context["table"].columns]
        self.assertEqual(columns, ["status", "lot_number", "lot_name", "price", "bid"])

    def test_all_auctions_is_the_last_option_in_the_dropdown(self):
        html = self.client.get(self.url).content.decode()
        menu = html.split('class="dropdown-menu dropdown-menu-scroll"')[1].split("</ul>")[0]
        self.assertIn(f'href="?auction={self.online_auction.slug}"', menu)
        self.assertTrue(menu.strip().endswith('data-query-sync-url="?auction=all">All auctions</a></li>'), menu)
        all_menu = self.client.get(reverse("buying"), {"auction": "all"}).content.decode()
        self.assertIn('class="dropdown-item active" href="?auction=all"', all_menu)
        self.assertNotIn(reverse("my_auction_invoice", kwargs={"slug": self.online_auction.slug}), all_menu)

    def test_keywords_combine_with_text(self):
        watched = self._lot("Watched duckweed", active=True)
        Watch.objects.create(user=self.userB, lot_number=watched)
        Watch.objects.create(user=self.userB, lot_number=self.lot)
        won = self.client.get(self.url, {"query": "won"}, HTTP_HX_REQUEST="true")
        self.assertContains(won, "A test lot")
        self.assertNotContains(won, "Watched duckweed")
        watched_duckweed = self.client.get(self.url, {"query": "duckweed watched"}, HTTP_HX_REQUEST="true")
        self.assertContains(watched_duckweed, "Watched duckweed")
        self.assertNotContains(watched_duckweed, "A test lot")
        won_or_watched = self.client.get(self.url, {"query": "won watched"}, HTTP_HX_REQUEST="true")
        self.assertContains(won_or_watched, "Watched duckweed")
        self.assertContains(won_or_watched, "B test lot")

    def test_one_badge_for_where_you_stand(self):
        lost = self._lot("Someone else got it", winning_price=10, auctiontos_winner=self.tosC, active=False)
        Watch.objects.create(user=self.userB, lot_number=lost)
        watched = self._lot("Just watching", active=True)
        Watch.objects.create(user=self.userB, lot_number=watched)
        self.assertIn(">Won<", self._badge(self.lot))
        self.assertIn(">Lost<", self._badge(lost))
        self.assertIn(">Watched<", self._badge(watched))

    def test_outbid_while_bidding_is_open(self):
        now = timezone.now()
        self.online_auction.date_end = now + datetime.timedelta(days=1)
        self.online_auction.save()
        lot = self._lot("Open lot", active=True)
        Bid.objects.create(user=self.userB, lot_number=lot, amount=5)
        self.assertIn(">Bid<", self._badge(lot))
        Bid.objects.create(user=self.user_with_no_lots, lot_number=lot, amount=50)
        self.assertIn(">Outbid<", self._badge(lot))

    def test_defaults_to_the_last_auction_joined(self):
        watched = self._lot("In person watched", auction=self.in_person_auction)
        Watch.objects.create(user=self.userB, lot_number=watched)
        AuctionTOS.objects.create(
            user=self.userB, auction=self.in_person_auction, pickup_location=self.in_person_location
        )
        # Looked at last, but joined earlier.
        self.userB.userdata.last_auction_used = self.online_auction
        self.userB.userdata.save()
        response = self.client.get(reverse("buying"))
        self.assertEqual(response.context["auction"], self.in_person_auction)
        self.assertContains(response, "In person watched")
        self.assertNotContains(response, "A test lot")

    def test_last_auction_used_when_nothing_is_joined(self):
        AuctionTOS.objects.filter(user=self.userB).update(user=None)
        self.userB.userdata.last_auction_used = self.in_person_auction
        self.userB.userdata.save()
        self.assertEqual(self.client.get(reverse("buying")).context["auction"], self.in_person_auction)

    def test_auction_dropdown_lists_joined_auctions(self):
        AuctionTOS.objects.create(
            user=self.userB, auction=self.in_person_auction, pickup_location=self.in_person_location
        )
        response = self.client.get(self.url)
        self.assertEqual(response.context["recent_auctions"], [self.in_person_auction, self.online_auction])
        self.assertContains(response, f'data-query-sync-url="?auction={self.in_person_auction.slug}"')
        self.assertContains(response, f'data-query-sync-url="?auction={self.online_auction.slug}"')

    def test_outbid_filter(self):
        self.online_auction.date_end = timezone.now() + datetime.timedelta(days=1)
        self.online_auction.save()
        winning = self._lot("Winning this one", active=True)
        Bid.objects.create(user=self.userB, lot_number=winning, amount=50)
        losing = self._lot("Losing this one", active=True)
        Bid.objects.create(user=self.userB, lot_number=losing, amount=5)
        Bid.objects.create(user=self.user_with_no_lots, lot_number=losing, amount=50)
        response = self.client.get(self.url, {"query": "one outbid"}, HTTP_HX_REQUEST="true")
        self.assertContains(response, "Losing this one")
        self.assertNotContains(response, "Winning this one")
        self.assertNotContains(response, "A test lot")

    def test_outbid_on_all_auctions_loads_only_open_lots(self):
        self.online_auction.date_end = timezone.now() + datetime.timedelta(days=1)
        self.online_auction.save()
        losing = self._lot("Losing this one", active=True, date_end=timezone.now() + datetime.timedelta(days=1))
        Bid.objects.create(user=self.userB, lot_number=losing, amount=5)
        Bid.objects.create(user=self.user_with_no_lots, lot_number=losing, amount=50)
        closed = self._lot("Closed one", active=False)
        Lot.objects.filter(pk=closed.pk).update(date_end=timezone.now() - datetime.timedelta(days=1))
        Bid.objects.create(user=self.userB, lot_number=closed, amount=5)
        Bid.objects.create(user=self.user_with_no_lots, lot_number=closed, amount=50)
        with patch("auctions.filters.buying_status", wraps=buying_status) as status:
            response = self.client.get(reverse("buying"), {"auction": "all", "query": "outbid"}, HTTP_HX_REQUEST="true")
        self.assertContains(response, "Losing this one")
        self.assertNotContains(response, "Closed one")
        self.assertNotContains(response, "A test lot")
        # Only the open lot was looked at in Python for the search (the table's rows are badged after).
        searched = [call.args[0].pk for call in status.call_args_list]
        self.assertNotIn(closed.pk, searched)
        self.assertNotIn(self.lot.pk, searched)

    def test_all_is_case_insensitive(self):
        response = self.client.get(reverse("buying"), {"auction": "ALL"})
        self.assertTrue(response.context["all_auctions"])
        self.assertContains(response, 'id="id_query"')

    def test_an_auction_that_isnt_found_shows_nothing(self):
        # The last auction joined has lots of userB's, and must not be shown in its place.
        response = self.client.get(reverse("buying"), {"auction": "no-such-auction"})
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context["auction"])
        self.assertTrue(response.context["auction_not_found"])
        self.assertContains(response, "wasn't found")
        self.assertNotContains(response, "A test lot")
        self.assertNotContains(response, 'id="id_query"')
        rows = _csv_rows(self.client.get(reverse("my_won_lot_csv"), {"auction": "no-such-auction"}))
        self.assertEqual(len(rows), 1)

    def test_bid_filters_only_where_there_is_online_bidding(self):
        filters = [key for label, key in self.client.get(self.url).context["possible_filters"]]
        self.assertIn("outbid", filters)
        self.in_person_auction.online_bidding = "disable"
        self.in_person_auction.save()
        response = self.client.get(reverse("buying") + f"?auction={self.in_person_auction.slug}")
        filters = [key for label, key in response.context["possible_filters"]]
        self.assertNotIn("bids", filters)
        self.assertNotIn("outbid", filters)

    def test_csv_is_the_table(self):
        watched = self._lot("Watched duckweed", active=True)
        Watch.objects.create(user=self.userB, lot_number=watched)
        self._lot("Deleted win", winning_price=5, auctiontos_winner=self.tosB, is_deleted=True)
        rows = _csv_rows(self.client.get(reverse("my_won_lot_csv"), {"auction": self.online_auction.slug}))
        self.assertEqual(rows[0][0], "Status")
        self.assertEqual(
            sorted((row[0], row[2]) for row in rows[1:]),
            [("Watched", "Watched duckweed"), ("Won", "A test lot"), ("Won", "B test lot"), ("Won", "C test lot")],
        )
        rows = _csv_rows(
            self.client.get(reverse("my_won_lot_csv"), {"auction": self.online_auction.slug, "query": "b won"})
        )
        self.assertEqual([row[2] for row in rows[1:]], ["B test lot"])

    def test_no_auction_points_at_the_auction_list(self):
        self.client.force_login(self.user_who_does_not_join)
        response = self.client.get(reverse("buying"))
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context["auction"])
        self.assertContains(response, f'href="{reverse("auctions")}"')
        self.assertNotContains(response, 'id="id_query"')
        self.assertNotContains(response, reverse("my_won_lot_csv"))
        rows = _csv_rows(self.client.get(reverse("my_won_lot_csv")))
        self.assertEqual(len(rows), 1)

    def test_status_filters_with_no_auction_are_empty_not_an_error(self):
        self.client.force_login(self.user_who_does_not_join)
        for keyword in ("watched", "bids", "won", "lost", "outbid", "guppy watched"):
            with self.subTest(keyword=keyword):
                response = self.client.get(reverse("buying"), {"query": keyword})
                self.assertEqual(response.status_code, 200)
                self.assertFalse(response.context["table"].rows)
                self.assertEqual(len(_csv_rows(self.client.get(reverse("my_won_lot_csv"), {"query": keyword}))), 1)

    def test_unpaid_invoice_after_an_online_auction_ends(self):
        invoice = Invoice.objects.get(auctiontos_user=self.tosB)
        self.assertLess(invoice.rounded_net_after_payments, 0)
        self.assertEqual(self.client.get(self.url).context["note"], "unpaid")
        invoice.status = "PAID"
        invoice.save()
        self.assertIsNone(self.client.get(self.url).context["note"])

    def test_pretty_much_over(self):
        self.client.force_login(self.user_with_no_lots)
        response = self.client.get(reverse("buying") + f"?auction={self.in_person_auction.slug}")
        self.assertEqual(response.context["note"], "ended")
        self.assertContains(response, "has ended")


class BuyingDashboardBiddingTests(StandardTestCase):
    """Max bid beside the price, quick bid, and the live refresh, on an online auction still open."""

    def setUp(self):
        super().setUp()
        self.online_auction.date_end = timezone.now() + datetime.timedelta(days=1)
        self.online_auction.save()
        self.client.force_login(self.userB)
        self.url = reverse("buying") + f"?auction={self.online_auction.slug}"
        self.open_lot = Lot.objects.create(
            lot_name="Open <guppy>",
            auction=self.online_auction,
            auctiontos_seller=self.online_tos,
            quantity=1,
            reserve_price=5,
            active=True,
            date_end=timezone.now() + datetime.timedelta(days=1),
        )
        # Lots under 20 minutes old can't be bid on yet.
        Lot.objects.filter(pk=self.open_lot.pk).update(date_posted=timezone.now() - datetime.timedelta(hours=1))
        self.open_lot.refresh_from_db()

    def _row(self, lot, **params):
        html = self.client.get(reverse("buying"), {"auction": self.online_auction.slug, **params}).content.decode()
        return next(row.split("</tr>")[0] for row in html.split("<tr")[1:] if lot.lot_link in row)

    def test_max_bid_beside_the_current_bid(self):
        Bid.objects.create(user=self.userB, lot_number=self.open_lot, amount=20)
        Bid.objects.create(user=self.user_with_no_lots, lot_number=self.open_lot, amount=10)
        row = self._row(self.open_lot)
        self.assertIn("$11", row)
        self.assertIn("your max $20", row)

    def test_no_max_bid_when_only_watching(self):
        Watch.objects.create(user=self.userB, lot_number=self.open_lot)
        self.assertNotIn("your max", self._row(self.open_lot))

    def test_sealed_bid_shows_your_max_but_not_the_price(self):
        self.online_auction.sealed_bid = True
        self.online_auction.save()
        Bid.objects.create(user=self.userB, lot_number=self.open_lot, amount=7)
        Bid.objects.create(user=self.user_with_no_lots, lot_number=self.open_lot, amount=30)
        row = self._row(self.open_lot)
        self.assertIn("your max $7", row)
        self.assertNotIn("$30", row)

    def test_quick_bid_starts_one_step_over_the_price(self):
        Bid.objects.create(user=self.userB, lot_number=self.open_lot, amount=8)
        Bid.objects.create(user=self.user_with_no_lots, lot_number=self.open_lot, amount=40)
        row = self._row(self.open_lot)
        self.assertIn("quick-bid", row)
        self.assertIn(f'data-bid-url="{reverse("lot_bid", kwargs={"pk": self.open_lot.pk})}"', row)
        self.assertIn(f'data-amount="{self.open_lot.suggested_bid(Decimal(8))}"', row)
        self.assertIn('data-lot-name="Open &lt;guppy&gt;"', row)
        self.assertIn(">Bid</button>", row)

    def test_no_quick_bid_once_a_lot_is_done(self):
        Watch.objects.create(user=self.userB, lot_number=self.open_lot)
        self.assertIn("quick-bid", self._row(self.open_lot))
        self.open_lot.date_end = timezone.now() - datetime.timedelta(minutes=1)
        self.open_lot.save()
        self.assertNotIn("quick-bid", self._row(self.open_lot))
        self.assertNotIn("quick-bid", self._row(self.lot))

    def test_buy_now_only_offers_the_buy_now_price(self):
        self.online_auction.online_bidding = "buy_now_only"
        self.online_auction.save()
        self.open_lot.buy_now_price = 25
        self.open_lot.save()
        Watch.objects.create(user=self.userB, lot_number=self.open_lot)
        row = self._row(self.open_lot)
        self.assertIn('data-amount="25', row)
        self.assertIn('data-buy-now="1"', row)
        self.assertIn(">Buy now</button>", row)

    def test_one_confirm_dialog_shared_with_the_lot_page(self):
        Watch.objects.create(user=self.userB, lot_number=self.open_lot)
        buying = self.client.get(self.url).content.decode()
        lot_page = self.client.get(self.open_lot.lot_link).content.decode()
        for html in (buying, lot_page):
            self.assertEqual(html.count('id="confirmBid"'), 1)
            self.assertEqual(html.count("id='finalize-bid'"), 1)
        self.assertIn('id="confirmBidAmount"', buying)
        self.assertNotIn('id="confirmBidAmount"', lot_page)
        self.assertIn("/ws/buying/", buying)

    def test_lot_page_bid_box_uses_the_same_suggestion(self):
        Bid.objects.create(user=self.user_with_no_lots, lot_number=self.open_lot, amount=40)
        response = self.client.get(self.open_lot.lot_link)
        self.assertEqual(response.context["amount"], self.open_lot.suggested_bid(None))
        self.assertEqual(response.context["amount"], 6)  # $5 minimum, whole dollars

    def test_refresh_marker_pins_the_auction_on_screen(self):
        Watch.objects.create(user=self.userB, lot_number=self.open_lot)
        self.userB.userdata.last_auction_used = self.online_auction
        self.userB.userdata.save()
        response = self.client.get(reverse("buying"))
        self.assertContains(response, f'data-url="/buying/?auction={self.online_auction.slug}"')
        self.assertContains(response, f"/ws/buying/?auction={self.online_auction.pk}")

    def test_queries_do_not_grow_with_rows(self):
        def count():
            with CaptureQueriesContext(connection) as queries:
                self.client.get(self.url)
            return [re.sub(r"\d+", "N", query["sql"])[:300] for query in queries]

        Bid.objects.create(user=self.userB, lot_number=self.open_lot, amount=8)
        Bid.objects.create(user=self.user_with_no_lots, lot_number=self.open_lot, amount=9)
        count()  # the first request also warms per-session caches
        one = count()
        for n in range(5):
            lot = Lot.objects.create(
                lot_name=f"More {n}",
                auction=self.online_auction,
                auctiontos_seller=self.online_tos,
                quantity=1,
                active=True,
                date_end=self.open_lot.date_end,
            )
            Lot.objects.filter(pk=lot.pk).update(date_posted=self.open_lot.date_posted)
            Bid.objects.create(user=self.userB, lot_number=lot, amount=8)
            Bid.objects.create(user=self.user_with_no_lots, lot_number=lot, amount=9)
        more = count()
        extra = Counter(more) - Counter(one)
        self.assertEqual(len(more), len(one), "\n".join(f"{n}x {sql}" for sql, n in extra.items()))

    def test_refresh_marker_repeats_the_request_on_screen(self):
        Watch.objects.create(user=self.userB, lot_number=self.open_lot)
        response = self.client.get(
            reverse("buying"), {"auction": self.online_auction.slug, "query": "guppy"}, HTTP_HX_REQUEST="true"
        )
        self.assertContains(
            response, f'id="buying-refresh" data-url="/buying/?auction={self.online_auction.slug}&amp;query=guppy"'
        )


class FakeLayer:
    def __init__(self):
        self.groups = []

    async def group_add(self, group, channel):
        self.groups.append(group)

    async def group_discard(self, group, channel):
        self.groups.remove(group)


class BuyingConsumerTests(StandardTestCase):
    """The socket joins the open lots you follow and says only that one changed."""

    def _consumer(self, user):
        consumer = BuyingConsumer()
        consumer.scope = {"user": user}
        consumer.channel_name = "test.channel"
        consumer.channel_layer = FakeLayer()
        consumer.sent = []
        consumer.accept = lambda: None
        consumer.close = lambda: consumer.sent.append("closed")
        consumer.send = lambda text_data: consumer.sent.append(text_data)
        return consumer

    def _open_lot(self, name, **kwargs):
        return Lot.objects.create(
            lot_name=name,
            auction=self.online_auction,
            auctiontos_seller=self.online_tos,
            quantity=1,
            active=True,
            date_end=timezone.now() + datetime.timedelta(days=1),
            **kwargs,
        )

    def test_joins_open_lots_watched_or_bid_on(self):
        watched = self._open_lot("Watched")
        Watch.objects.create(user=self.userB, lot_number=watched)
        bid_on = self._open_lot("Bid on")
        Bid.objects.create(user=self.userB, lot_number=bid_on, amount=5)
        withdrawn = self._open_lot("Bid withdrawn")
        Bid.objects.create(user=self.userB, lot_number=withdrawn, amount=5, is_deleted=True)
        unwatched = self._open_lot("Unwatched")
        Watch.objects.create(user=self.userB, lot_number=unwatched, is_deleted=True)
        sold = self._open_lot("Sold", winning_price=5)
        Watch.objects.create(user=self.userB, lot_number=sold)
        someone_elses = self._open_lot("Someone else's")
        Watch.objects.create(user=self.user_with_no_lots, lot_number=someone_elses)
        consumer = self._consumer(self.userB)
        consumer.connect()
        self.assertEqual(sorted(consumer.channel_layer.groups), sorted([f"lot_{watched.pk}", f"lot_{bid_on.pk}"]))
        consumer.disconnect(1000)
        self.assertEqual(consumer.channel_layer.groups, [])

    def test_only_the_auction_on_screen(self):
        here = self._open_lot("Here")
        Watch.objects.create(user=self.userB, lot_number=here)
        elsewhere = Lot.objects.create(
            lot_name="Elsewhere", auction=self.in_person_auction, auctiontos_seller=self.admin_in_person_tos, quantity=1
        )
        Watch.objects.create(user=self.userB, lot_number=elsewhere)
        consumer = self._consumer(self.userB)
        consumer.scope["query_string"] = f"auction={self.online_auction.pk}".encode()
        consumer.connect()
        self.assertEqual(consumer.channel_layer.groups, [f"lot_{here.pk}"])
        everything = self._consumer(self.userB)
        everything.connect()
        self.assertEqual(sorted(everything.channel_layer.groups), sorted([f"lot_{here.pk}", f"lot_{elsewhere.pk}"]))

    def test_a_failed_join_still_leaves_what_it_joined(self):
        for name in ("One", "Two"):
            Watch.objects.create(user=self.userB, lot_number=self._open_lot(name))
        consumer = self._consumer(self.userB)
        calls = []

        async def flaky(group, channel):
            calls.append(group)
            if len(calls) == 2:
                message = "redis went away"
                raise ConnectionError(message)
            consumer.channel_layer.groups.append(group)

        consumer.channel_layer.group_add = flaky
        with self.assertLogs("auctions.consumers", level="ERROR"):
            consumer.connect()
        self.assertEqual(consumer.groups_joined, calls[:1])
        consumer.disconnect(1000)
        self.assertEqual(consumer.channel_layer.groups, [])

    def test_anonymous_is_closed(self):
        consumer = self._consumer(AnonymousUser())
        consumer.connect()
        self.assertEqual(consumer.sent, ["closed"])
        self.assertEqual(consumer.channel_layer.groups, [])

    def test_bids_ping_and_chat_does_not(self):
        consumer = self._consumer(self.userB)
        consumer.chat_message({"type": "chat_message", "info": "CHAT", "message": "hi"})
        self.assertEqual(consumer.sent, [])
        consumer.chat_message(
            {"type": "chat_message", "info": "NEW_HIGH_BIDDER", "message": "x", "current_high_bid": 5}
        )
        self.assertEqual(consumer.sent, ['{"type": "lot_changed"}'])


class BuyingDashboardPushNoteTests(StandardTestCase):
    """An in-person auction still running that pushes lots as they sell."""

    def setUp(self):
        super().setUp()
        start = timezone.now() + datetime.timedelta(days=1)
        self.auction = Auction.objects.create(
            created_by=self.user,
            title="Push auction",
            is_online=False,
            date_start=start,
            message_users_when_lots_sell=True,
        )
        location = PickupLocation.objects.create(name="here", auction=self.auction, pickup_time=start)
        self.buyer = User.objects.create_user(username="push_buyer", password="x", email="push@example.com")
        AuctionTOS.objects.create(user=self.buyer, auction=self.auction, pickup_location=location)
        self.client.force_login(self.buyer)
        self.url = reverse("buying") + f"?auction={self.auction.slug}"

    def test_offers_browser_push(self):
        response = self.client.get(self.url)
        self.assertEqual(response.context["note"], "push_offer")
        self.assertContains(response, "webpush-subscribe-button")

    def test_no_browser_push_offer_in_the_app(self):
        response = self.client.get(self.url, HTTP_USER_AGENT="FishAuctionsApp/1.0 (iOS)")
        self.assertIsNone(response.context["note"])
        self.assertNotContains(response, "webpush-subscribe-button")

    def test_app_push_on(self):
        self.buyer.userdata.push_notifications_when_lots_sell = True
        self.buyer.userdata.save()
        with patch("auctions.views.browse.user_has_app_push", return_value=True):
            response = self.client.get(self.url)
        self.assertEqual(response.context["note"], "push_in_app")
        self.assertContains(response, "notification in the app")

    def test_no_push_note_when_the_auction_does_not_push(self):
        self.auction.message_users_when_lots_sell = False
        self.auction.save()
        self.assertIsNone(self.client.get(self.url).context["note"])
