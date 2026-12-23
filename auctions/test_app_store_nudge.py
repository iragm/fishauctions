"""The app-store nudge on a lot opened from a label's QR code (issue 957)."""

import uuid
from datetime import timedelta

from django.test import override_settings
from django.utils import timezone

from auctions.models import MobileDevice
from auctions.tests import StandardTestCase

IPHONE = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148"
ANDROID = "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 Chrome/120.0 Mobile Safari/537.36"
DESKTOP = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0 Safari/537.36"
APP = ANDROID + " FishAuctionsApp/1.0 (Flutter; Android)"
APPLE_URL = "https://apps.apple.com/app/id1"
PLAY_URL = "https://play.google.com/store/apps/details?id=com.fishauctions.app"


@override_settings(APP_STORE_URL=APPLE_URL, PLAY_STORE_URL=PLAY_URL)
class AppStoreNudgeTests(StandardTestCase):
    def get(self, user_agent, query="?src=qr"):
        return self.client.get(self.lot.lot_link + query, HTTP_USER_AGENT=user_agent)

    def test_iphone_scan_gets_the_app_store(self):
        response = self.get(IPHONE)
        self.assertContains(response, 'id="appStoreNudge"')
        self.assertContains(response, f'href="{APPLE_URL}"')
        self.assertNotContains(response, PLAY_URL)

    def test_android_scan_gets_google_play(self):
        response = self.get(ANDROID)
        self.assertContains(response, f'href="{PLAY_URL}"')
        self.assertContains(response, "Get it on Google Play")

    def test_not_without_src_qr(self):
        self.assertNotContains(self.get(IPHONE, query=""), 'id="appStoreNudge"')
        self.assertNotContains(self.get(IPHONE, query="?src=lot_list"), 'id="appStoreNudge"')

    def test_not_in_the_app_or_on_a_computer(self):
        self.assertNotContains(self.get(APP), 'id="appStoreNudge"')
        self.assertNotContains(self.get(DESKTOP), 'id="appStoreNudge"')

    @override_settings(APP_STORE_URL="", PLAY_STORE_URL="")
    def test_off_until_the_store_link_is_set(self):
        self.assertNotContains(self.get(IPHONE), 'id="appStoreNudge"')
        self.assertNotContains(self.get(ANDROID), 'id="appStoreNudge"')

    @override_settings(APP_STORE_URL=APPLE_URL, PLAY_STORE_URL="")
    def test_each_phone_waits_for_its_own_store(self):
        self.assertContains(self.get(IPHONE), 'id="appStoreNudge"')
        self.assertNotContains(self.get(ANDROID), 'id="appStoreNudge"')

    def test_signed_in_too(self):
        self.client.force_login(self.user)
        self.assertContains(self.get(ANDROID), 'id="appStoreNudge"')

    def test_not_for_someone_with_the_app_on_that_phone(self):
        MobileDevice.objects.create(user=self.user, device_uuid=uuid.uuid4(), platform=MobileDevice.PLATFORM_ANDROID)
        self.client.force_login(self.user)
        self.assertNotContains(self.get(ANDROID), 'id="appStoreNudge"')
        self.assertContains(self.get(IPHONE), 'id="appStoreNudge"')

    def test_not_over_the_won_lot_feedback_dialog(self):
        self.lot.winner = self.user
        self.lot.date_end = timezone.now() - timedelta(days=3)
        self.lot.feedback_rating = 0
        self.lot.save()
        self.client.force_login(self.user)
        response = self.get(ANDROID)
        self.assertContains(response, "You won this lot!")
        self.assertNotContains(response, 'id="appStoreNudge"')
