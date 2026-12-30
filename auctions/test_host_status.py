"""The warning before the hosting company restarts the server: which announcements earn an email, and only once."""

from unittest import mock

import httpx
from django.core.cache import cache
from django.test import TestCase, override_settings
from post_office.models import STATUS, Email

from auctions import host_status
from auctions.test_support import isolated_cache


def incident(identifier="abc", name="Emergency Maintenance of VPS orders", status="identified", **more):
    return {
        "id": identifier,
        "name": name,
        "status": status,
        "shortlink": "https://stspg.io/x",
        "incident_updates": [{"body": "Each VPS will be restarted."}],
        "components": [],
        **more,
    }


def page(incidents=(), maintenances=()):
    def fetch(base, feed):
        return list(incidents if feed.startswith("incidents") else maintenances)

    return mock.patch.object(host_status, "_fetch", side_effect=fetch)


@isolated_cache("host-status")
@override_settings(
    ADMINS=[("Owner", "owner@example.com")], HOST_STATUS_URL="https://status.example.com", HOST_STATUS_MATCH="VPS"
)
class WatchTests(TestCase):
    def setUp(self):
        cache.clear()

    def mails(self):
        return Email.objects.filter(to="owner@example.com")

    def test_one_email_for_an_announcement(self):
        with page([incident()]):
            self.assertEqual(host_status.watch(), 1)
            self.assertEqual(host_status.watch(), 0)
        email = self.mails().get()
        self.assertEqual(email.subject, "Server host: Emergency Maintenance of VPS orders")
        self.assertIn("Each VPS will be restarted.", email.message)
        self.assertIn("https://stspg.io/x", email.message)

    def test_other_servers_are_not_ours(self):
        with page([incident(name="Emergency Server web1424 Maintenance", incident_updates=[])]):
            self.assertEqual(host_status.watch(), 0)

    def test_a_component_can_be_the_match(self):
        row = incident(name="Emergency maintenance", incident_updates=[], components=[{"name": "Hostinger VPS API"}])
        with page([row]):
            self.assertEqual(host_status.watch(), 1)

    def test_nothing_after_the_fact(self):
        done = [incident(f"i{n}", status=status) for n, status in enumerate(("resolved", "monitoring", "verifying"))]
        with page(done, [incident("m1", status="completed")]):
            self.assertEqual(host_status.watch(), 0)

    def test_a_moved_window_is_told_again(self):
        row = incident("m1", status="scheduled", scheduled_for="2027-01-04T16:00:00Z")
        with page(maintenances=[row]):
            self.assertEqual(host_status.watch(), 1)
        with page(maintenances=[{**row, "scheduled_for": "2027-01-02T16:00:00Z"}]):
            self.assertEqual(host_status.watch(), 1)
            self.assertEqual(host_status.watch(), 0)

    def test_a_window_over_several_days_says_so(self):
        row = incident(
            "m1", status="scheduled", scheduled_for="2027-01-04T16:00:00Z", scheduled_until="2027-01-07T18:00:00Z"
        )
        with page(maintenances=[row]):
            host_status.watch()
        self.assertIn("to Thu 2027-01-07", self.mails().get().message)

    def test_one_broken_row_does_not_hide_the_next(self):
        rows = [
            incident("a", status=["scheduled"]),
            incident("b", scheduled_for="0001-01-01T00:00:00Z", incident_updates=5),
            incident("c"),
        ]
        with page(rows):
            self.assertEqual(host_status.watch(), 2)

    @override_settings(HOST_STATUS_MATCH="\x08VPS\x08")
    def test_a_pattern_mangled_by_env_quoting_is_refused(self):
        with page([incident()]), self.assertLogs(host_status.logger, "ERROR"):
            self.assertEqual(host_status.watch(), 0)

    def test_the_email_is_queued_so_a_failed_send_is_retried(self):
        with page([incident()]):
            host_status.watch()
        self.assertEqual(self.mails().get().status, STATUS.queued)

    def test_planned_window_is_in_the_email(self):
        row = incident(
            "m1",
            name="Scheduled VPS maintenance",
            status="scheduled",
            scheduled_for="2027-01-04T16:00:00.000Z",
            scheduled_until="2027-01-04T18:00:00.000Z",
        )
        with page(maintenances=[row]):
            self.assertEqual(host_status.watch(), 1)
        self.assertIn("Planned for Mon 2027-01-04", self.mails().get().message)

    @override_settings(HOST_STATUS_URL="")
    def test_off_until_configured(self):
        with page([incident()]) as fetch:
            self.assertEqual(host_status.watch(), 0)
        fetch.assert_not_called()

    @override_settings(HOST_STATUS_URL="http://status.example.com")
    def test_plain_http_is_refused(self):
        with page([incident()]) as fetch, self.assertLogs(host_status.logger, "ERROR"):
            self.assertEqual(host_status.watch(), 0)
        fetch.assert_not_called()

    @override_settings(HOST_STATUS_MATCH="(")
    def test_a_bad_pattern_watches_nothing(self):
        with page([incident()]), self.assertLogs(host_status.logger, "ERROR"):
            self.assertEqual(host_status.watch(), 0)

    @override_settings(HOST_STATUS_MATCH=".")
    def test_a_greedy_pattern_is_capped_and_the_rest_wait(self):
        rows = [incident(f"i{n}") for n in range(host_status.MAX_EMAILS_PER_RUN + 2)]
        with page(rows):
            self.assertEqual(host_status.watch(), host_status.MAX_EMAILS_PER_RUN)
            self.assertEqual(host_status.watch(), 2)

    def test_their_words_cannot_split_a_header(self):
        with page([incident(name="VPS\r\nBcc: someone@example.com")]):
            host_status.watch()
        self.assertNotIn("\n", self.mails().get().subject)

    def test_odd_shapes_are_skipped(self):
        rows = [
            {"id": None, "name": "VPS"},
            {"id": "x", "name": "VPS", "status": "identified", "incident_updates": "no"},
        ]
        with page(rows):
            self.assertEqual(host_status.watch(), 1)

    def test_a_failed_send_is_tried_again(self):
        with page([incident()]):
            with mock.patch("post_office.mail.send", side_effect=RuntimeError), self.assertRaises(RuntimeError):
                host_status.watch()
            self.assertEqual(host_status.watch(), 1)


class FetchTests(TestCase):
    def answer(self, **kwargs):
        transport = httpx.MockTransport(lambda request: httpx.Response(**kwargs))
        real = httpx.Client
        return mock.patch.object(host_status.httpx, "Client", lambda **kw: real(transport=transport, **kw))

    def test_reads_either_feed(self):
        with self.answer(status_code=200, json={"scheduled_maintenances": [{"id": "a"}, "junk"]}):
            self.assertEqual(host_status._fetch("https://s.example.com/", "x.json"), [{"id": "a"}])

    def test_a_page_that_is_down_is_empty(self):
        for answer in ({"status_code": 503}, {"status_code": 200, "text": "<html>"}, {"status_code": 200, "json": []}):
            with self.answer(**answer):
                self.assertEqual(host_status._fetch("https://s.example.com", "x.json"), [])

    def test_a_huge_answer_is_dropped(self):
        with self.answer(status_code=200, content=b" " * (host_status.MAX_BYTES + 1)):
            self.assertEqual(host_status._fetch("https://s.example.com", "x.json"), [])
