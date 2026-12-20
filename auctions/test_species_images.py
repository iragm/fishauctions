"""A lot with no picture borrows another lot's of the same species (:mod:`auctions.species_images`)."""

import datetime
import io
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone

from auctions import species_images, tasks
from auctions.models import Lot, LotImage
from auctions.test_species import make_species
from auctions.tests import StandardTestCase, WritableMediaRoot


class SpeciesImageTests(WritableMediaRoot, StandardTestCase):
    def setUp(self):
        super().setUp()
        self.guppy = make_species("Poecilia", "reticulata", "Guppy")
        self.betta = make_species("Betta", "splendens", "Betta")

    def file(self, name="a.jpg"):
        from PIL import Image as PILImage

        buffer = io.BytesIO()
        PILImage.new("RGB", (20, 20), "blue").save(buffer, format="JPEG")
        return SimpleUploadedFile(name, buffer.getvalue(), content_type="image/jpeg")

    def make_lot(self, name="Guppies", species=None, user=None, **kwargs):
        with self.captureOnCommitCallbacks(execute=True):
            return Lot.objects.create(
                lot_name=name, user=user or self.user, quantity=1, species=species, lot_run_duration=10, **kwargs
            )

    def photo(self, species=None, source="ACTUAL", name="a.jpg", cloudflare="cf-a", **kwargs):
        lot = self.make_lot(species=species or self.guppy, **kwargs)
        image = LotImage.objects.create(
            lot_number=lot, image=self.file(name), is_primary=True, image_source=source, cloudflare_image_id=cloudflare
        )
        return lot, image

    def borrowed(self, lot):
        return LotImage.objects.filter(lot_number=lot, auto_added=True).first()

    def test_a_lot_gaining_a_species_borrows_the_picture_and_shares_the_file(self):
        _, original = self.photo()
        lot = self.make_lot(name="Fancy fish")
        self.assertIsNone(self.borrowed(lot))
        lot.species = self.guppy
        with self.captureOnCommitCallbacks(execute=True):
            lot.save()
        image = self.borrowed(lot)
        self.assertEqual(image.image.name, original.image.name)
        self.assertEqual(image.cloudflare_image_id, "cf-a")
        self.assertEqual(image.image_source, "REPRESENTATIVE")
        self.assertTrue(image.is_primary)
        self.assertEqual(LotImage.objects.filter(lot_number=lot).count(), 1)

    def test_a_lot_created_with_a_species_gets_one(self):
        self.photo()
        self.assertIsNotNone(self.borrowed(self.make_lot(species=self.guppy)))

    def test_a_lot_saved_without_a_species_change_costs_no_image_query(self):
        self.photo()
        lot = self.make_lot(name="No species")
        with patch.object(species_images, "add_to_lot_safely") as add, self.captureOnCommitCallbacks(execute=True):
            lot.lot_name = "Still none"
            lot.save()
        add.assert_not_called()
        lot.species = self.guppy
        with patch.object(species_images, "add_to_lot_safely") as add, self.captureOnCommitCallbacks(execute=True):
            lot.save()
            lot.save()
        add.assert_called_once()

    def test_a_real_photo_beats_a_newer_representative_one_and_other_species_are_ignored(self):
        _, real = self.photo(source="ACTUAL", name="real.jpg", cloudflare="cf-real")
        self.photo(source="REPRESENTATIVE", name="rep.jpg", cloudflare="cf-rep")
        self.photo(species=self.betta, name="betta.jpg", cloudflare="cf-betta")
        self.assertEqual(self.borrowed(self.make_lot(species=self.guppy)).cloudflare_image_id, "cf-real")

    def test_newest_lot_wins_among_equals(self):
        _, old = self.photo(name="old.jpg", cloudflare="cf-old")
        Lot.objects.filter(pk=old.lot_number_id).update(date_posted=timezone.now() - datetime.timedelta(days=30))
        self.photo(name="new.jpg", cloudflare="cf-new")
        self.assertEqual(self.borrowed(self.make_lot(species=self.guppy)).cloudflare_image_id, "cf-new")

    def test_pictures_that_may_not_be_shared_are_never_borrowed(self):
        lot, _ = self.photo()
        self.assertIsNotNone(species_images.source_image(self.make_lot(species=self.guppy)))
        for change in ({"is_deleted": True}, {"banned": True}):
            with self.subTest(change=change):
                Lot.objects.filter(pk=lot.pk).update(**change)
                self.assertIsNone(self.borrowed(self.make_lot(species=self.guppy)))
                Lot.objects.filter(pk=lot.pk).update(is_deleted=False, banned=False)
        self.user.userdata.share_lot_images = False
        self.user.userdata.save()
        self.assertIsNone(self.borrowed(self.make_lot(species=self.guppy)))

    def test_a_borrowed_picture_is_not_lent_on(self):
        lot, original = self.photo()
        self.make_lot(species=self.guppy)
        LotImage.objects.filter(pk=original.pk).delete()
        self.assertIsNone(species_images.source_image(self.make_lot(species=self.guppy)))

    def test_lots_with_their_own_picture_or_opted_out_are_left_alone(self):
        self.photo()
        own = self.make_lot(name="Own")
        LotImage.objects.create(lot_number=own, url="https://example.com/x.jpg", is_primary=True)
        own.species = self.guppy
        with self.captureOnCommitCallbacks(execute=True):
            own.save()
        self.assertIsNone(self.borrowed(own))
        self.user.userdata.auto_add_images = False
        self.user.userdata.save()
        self.assertIsNone(self.borrowed(self.make_lot(species=self.guppy)))

    def test_the_sellers_own_picture_replaces_it_and_becomes_primary(self):
        self.photo()
        lot = self.make_lot(species=self.guppy)
        self.assertIsNotNone(self.borrowed(lot))
        mine = LotImage.objects.create(lot_number=lot, url="https://example.com/mine.jpg", image_source="ACTUAL")
        self.assertIsNone(self.borrowed(lot))
        mine.refresh_from_db()
        self.assertTrue(mine.is_primary)
        self.assertEqual(list(LotImage.objects.filter(lot_number=lot)), [mine])

    def test_removing_the_borrowed_row_keeps_the_file_and_cloudflare_image_another_lot_uses(self):
        _, original = self.photo()
        lot = self.make_lot(species=self.guppy)
        borrowed = self.borrowed(lot)
        with (
            patch("auctions.cloudflare_images.enabled", return_value=True),
            patch("auctions.tasks.delete_cloudflare_image.delay") as delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            borrowed.delete()
        # The task is queued either way; it refuses to delete while a row still uses the image.
        with (
            patch("auctions.cloudflare_images.enabled", return_value=True),
            patch("auctions.cloudflare_images.delete") as delete,
        ):
            for call in delay.call_args_list:
                tasks.delete_cloudflare_image(*call.args)
        delete.assert_not_called()
        original.refresh_from_db()
        self.assertTrue(original.image.storage.exists(original.image.name))

    def test_deleting_the_source_picture_takes_the_borrowed_copies_with_it(self):
        _, original = self.photo()
        lot = self.make_lot(species=self.guppy)
        self.assertIsNotNone(self.borrowed(lot))
        with self.captureOnCommitCallbacks(execute=True):
            original.delete()
        self.assertFalse(LotImage.objects.filter(lot_number=lot).exists())

    def test_a_copy_stays_while_another_sellers_row_still_has_the_file(self):
        _, original = self.photo()
        lot = self.make_lot(species=self.guppy)
        LotImage.objects.create(lot_number=self.make_lot(name="Relisted"), image=original.image.name, is_primary=True)
        with self.captureOnCommitCallbacks(execute=True):
            original.delete()
        self.assertIsNotNone(self.borrowed(lot))

    def test_turning_sharing_off_takes_the_borrowed_copies_off(self):
        self.photo()
        lot = self.make_lot(species=self.guppy, user=self.user_with_no_lots)
        self.assertIsNotNone(self.borrowed(lot))
        userdata = type(self.user.userdata).objects.get(pk=self.user.userdata.pk)
        userdata.share_lot_images = False
        with self.captureOnCommitCallbacks(execute=True):
            userdata.save()
        self.assertIsNone(self.borrowed(lot))

    def test_private_auctions_and_lots_with_no_owner_are_not_borrowed_from(self):
        lot, _ = self.photo(auction=self.in_person_auction)
        newcomer = self.make_lot(species=self.guppy)
        self.assertIsNotNone(species_images.source_image(newcomer))
        type(lot.auction).objects.filter(pk=lot.auction_id).update(promote_this_auction=False)
        self.assertIsNone(species_images.source_image(newcomer))
        # ...unless the new lot is in that auction's own team's.
        Lot.objects.filter(pk=newcomer.pk).update(auction=lot.auction)
        newcomer.refresh_from_db()
        self.assertIsNotNone(species_images.source_image(newcomer))
        Lot.objects.filter(pk=lot.pk).update(user=None, auction=None)
        self.assertIsNone(species_images.source_image(newcomer))

    def test_a_lot_changing_species_loses_the_picture_borrowed_for_the_old_one(self):
        self.photo()
        lot = self.make_lot(species=self.guppy)
        self.assertIsNotNone(self.borrowed(lot))
        lot.species = self.betta
        with self.captureOnCommitCallbacks(execute=True):
            lot.save()
        self.assertIsNone(self.borrowed(lot))
        self.photo(species=self.betta, name="betta.jpg", cloudflare="cf-betta")
        lot.species = self.guppy
        with self.captureOnCommitCallbacks(execute=True):
            lot.save()
        lot.species = self.betta
        with self.captureOnCommitCallbacks(execute=True):
            lot.save()
        self.assertEqual(self.borrowed(lot).cloudflare_image_id, "cf-betta")

    def test_a_bulk_species_move_drops_borrowed_pictures(self):
        from auctions import species_admin

        self.photo()
        lot = self.make_lot(species=self.guppy)
        self.assertIsNotNone(self.borrowed(lot))
        species_admin.move_lots(Lot.objects.filter(pk=lot.pk), self.guppy, self.betta)
        self.assertIsNone(self.borrowed(lot))

    def test_the_flag_survives_a_relist(self):
        self.photo()
        lot = self.make_lot(species=self.guppy, winner=self.user_with_no_lots, winning_price=5, active=False)
        copy = lot.relist_lot()
        self.assertTrue(LotImage.objects.get(lot_number=copy).auto_added)
