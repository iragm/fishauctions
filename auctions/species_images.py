"""A picture for a lot that has none: another lot's, of the same species.

When a lot gains a species (or is created with one) and has no image, :func:`add_to_lot` gives it a
:class:`~auctions.models.LotImage` that **shares the file and the Cloudflare image id** of the best
picture another lot of that species has -- the same sharing ``relist_lot`` and ``copy_lot_images`` use,
so no bytes are copied, and ``on_uploaded_image_deleted`` / ``delete_cloudflare_image`` leave the file
alone while any row still uses it. The copy is ``REPRESENTATIVE`` (it is not of this item) and
``auto_added``; when the seller adds a picture of their own, :func:`step_aside` removes it.

The same switches the by-name :attr:`Lot.auto_image` honours apply: the auction's ``auto_add_images``,
the seller's ``auto_add_images``, and the source seller's ``share_lot_images``.
"""

import logging

from django.db.models import Case, IntegerField, Q, Value, When

logger = logging.getLogger(__name__)

#: A photo of the fish itself beats one of its parents, which beats one the seller did not take.
_SOURCE_RANK = Case(
    When(image_source="ACTUAL", then=Value(0)),
    When(image_source="REPRESENTATIVE", then=Value(1)),
    default=Value(2),
    output_field=IntegerField(),
)


def source_image(lot):
    """The picture to borrow for *lot*: the best primary image of another visible lot of its species, or ``None``.

    Real photos first, then representative ones, then the rest; newest lot first within each. One query.
    """
    from auctions.models import LotImage

    # Only pictures their owner could opt out of sharing, and only where the lot is already public (or the
    # lot's own auction team's, as ``find_image`` does): never an unlisted or private auction's.
    visible = Q(lot_number__auction__isnull=True) | Q(
        lot_number__auction__is_deleted=False, lot_number__auction__promote_this_auction=True
    )
    if lot.auction_id:
        visible |= Q(
            lot_number__auction__is_deleted=False,
            lot_number__auction__created_by__pk__in=lot.auction.auction_admins_pks,
        )
    return (
        LotImage.objects.filter(
            visible,
            lot_number__user__userdata__share_lot_images=True,
            lot_number__species_id=lot.species_id,
            lot_number__is_deleted=False,
            lot_number__banned=False,
            lot_number__use_images_from__isnull=True,
            is_primary=True,
            auto_added=False,
        )
        .exclude(lot_number=lot.pk)
        .filter(Q(image__gt="") | Q(url__gt=""))
        .annotate(rank=_SOURCE_RANK)
        .order_by("rank", "-lot_number__date_posted", "-pk")
        .first()
    )


def wanted(lot):
    """Whether *lot* should get a picture now: a species, no pictures of its own, nobody opted out."""
    from auctions.models import LotImage

    if not lot.pk or not lot.species_id or lot.is_deleted or lot.use_images_from_id:
        return False
    if lot.auction_id and not lot.auction.auto_add_images:
        return False
    if lot.user_id and not lot.user.userdata.auto_add_images:
        return False
    return not LotImage.objects.filter(lot_number=lot.pk).exists()


def add_to_lot(lot):
    """Give *lot* a picture borrowed from another lot of its species. Returns the new row, or ``None``."""
    from easy_thumbnails.files import get_thumbnailer

    from auctions.models import LotImage

    if not wanted(lot):
        return None
    original = source_image(lot)
    if original is None:
        return None
    image = LotImage.objects.create(
        lot_number=lot,
        image_source="REPRESENTATIVE",
        is_primary=True,
        auto_added=True,
        url=original.url,
    )
    if original.image:
        image.image = get_thumbnailer(original.image)
        image.cloudflare_image_id = original.cloudflare_image_id
        image.save()
    return image


def add_to_lot_safely(lot_pk, replace=False):
    """:func:`add_to_lot` for a signal: a lot's save is never the place for this to fail."""
    from auctions.models import Lot

    try:
        if replace:
            drop_borrowed(lot_pk)
        lot = Lot.objects.select_related("auction", "user__userdata").filter(pk=lot_pk).first()
        if lot is not None:
            add_to_lot(lot)
    except Exception:
        logger.exception("Could not add a species picture to lot %s", lot_pk)


def drop_borrowed(lot_pks):
    """Delete the pictures the site borrowed for a lot (or a list of lots), row by row so each delete runs the signals that keep
    a file or Cloudflare image another lot still uses."""
    from auctions.models import LotImage

    if isinstance(lot_pks, int):
        lot_pks = [lot_pks]
    lot_pks = list(lot_pks)
    for start in range(0, len(lot_pks), 1000):
        for borrowed in list(LotImage.objects.filter(lot_number__in=lot_pks[start : start + 1000], auto_added=True)):
            borrowed.delete()


def _sharing(image):
    """A filter for the rows that share *image*'s file, Cloudflare image or URL."""
    shared = Q()
    if image.image:
        shared |= Q(image=image.image.name)
    if image.cloudflare_image_id:
        shared |= Q(cloudflare_image_id=image.cloudflare_image_id)
    if image.url:
        shared |= Q(url=image.url)
    return shared


def release_borrowers(image):
    """A seller's picture was deleted: delete the borrowed copies of it, or a takedown (and the owner's own
    delete) would leave it live on every lot that borrowed it. Not while another seller's row still has it."""
    from auctions.models import LotImage

    if image.auto_added:
        return
    shared = _sharing(image)
    if not shared:
        return
    if LotImage.objects.filter(shared, auto_added=False).exists():
        return
    for borrowed in list(LotImage.objects.filter(shared, auto_added=True)):
        borrowed.delete()


def release_borrowers_of_user(user):
    """*user* stopped sharing their pictures: delete the borrowed copies of them."""
    from auctions.models import LotImage

    for own in LotImage.objects.filter(lot_number__user=user, auto_added=False):
        release_one = _sharing(own)
        if release_one:
            for borrowed in list(LotImage.objects.filter(release_one, auto_added=True).exclude(lot_number__user=user)):
                borrowed.delete()


def step_aside(image):
    """The seller added *image*: remove the picture the site borrowed, and make *image* primary in its place."""
    from auctions.models import LotImage

    if image.auto_added:
        return
    own = LotImage.objects.filter(lot_number=image.lot_number_id)
    # Row by row: each delete runs the signals that keep a file or Cloudflare image another lot uses.
    borrowed_rows = list(own.filter(auto_added=True))
    for borrowed in borrowed_rows:
        borrowed.delete()
    # Only where the borrowed picture was the primary one; otherwise primary is left as the seller set it.
    if borrowed_rows and not own.filter(is_primary=True).exists():
        LotImage.objects.filter(pk=image.pk).update(is_primary=True)
        image.is_primary = True
