"""Every change to a lot's feedback goes through here, so each one lands in the auction's history.

``Lot.feedback_*`` is what the winner said about the seller (``leave_as="winner"``);
``Lot.winner_feedback_*`` is what the seller said about the winner (``leave_as="seller"``).
Callers say which surface the change came from (``SOURCES``). A -1 needs a comment, on every surface.
Lots outside an auction have no history to write to; the rating is still saved.
"""

from __future__ import annotations

from . import history

FEEDBACK_TEXT_MAX_LENGTH = 500

#: Where a change came from, and how the history entry words it.
SOURCES = {
    "lot_page": "lot page pop-up",
    "feedback_page": "feedback page",
    "assistant": "assistant",
    "mobile_app": "mobile app",
    "admin_removal": "admin user removal",
    "django_admin": "Django admin",
}
#: Used when a caller names no known source.
DEFAULT_SOURCE = "feedback_page"

NEGATIVE_NEEDS_COMMENT = "Please add a comment explaining a -1 rating."

_SIDES = {
    "winner": ("feedback_rating", "feedback_text", "buyer feedback about the seller"),
    "seller": ("winner_feedback_rating", "winner_feedback_text", "seller feedback about the buyer"),
}


class FeedbackRefused(Exception):
    """The change was not made; ``str()`` says why."""


def clean_source(source) -> str:
    """A known source key, else the default."""
    source = str(source or "").strip()
    return source if source in SOURCES else DEFAULT_SOURCE


def record_change(lot, old: dict, new: dict, user, source) -> bool:
    """Write the history entry for ``old`` -> ``new`` (``{field: value}`` over the four feedback fields).

    Returns whether anything differed. Nothing is written when nothing did, or when the lot is in no auction.
    """
    changed = {f: {"from": old.get(f), "to": new.get(f)} for f in new if old.get(f) != new.get(f)}
    if not changed:
        return False
    if not lot.auction_id:
        return True
    parts = []
    for rating_field, text_field, label in _SIDES.values():
        if rating_field in changed:
            parts.append(f"{label}: rating {changed[rating_field]['from']} to {changed[rating_field]['to']}")
        if text_field in changed:
            parts.append(f"{label}: comment changed")
    who = getattr(user, "username", "") or "unknown user"
    action = (
        f"Feedback on lot {lot.lot_number_display} ({lot.lot_name}) by {who}, {'; '.join(parts)} [{SOURCES[source]}]"
    )
    lot.auction.create_history(
        applies_to="LOTS",
        action=action[:800],
        user=user if getattr(user, "pk", None) else None,
        changed_fields={
            k: {"from": history.jsonable(v["from"]), "to": history.jsonable(v["to"])} for k, v in changed.items()
        },
    )
    return True


def set_feedback(lot, leave_as, *, user, source, rating=None, text=None) -> bool:
    """Set a lot's feedback rating and/or comment and record it. Returns whether anything changed.

    ``rating`` is -1, 0 or 1 (``None`` leaves it); an empty ``text`` leaves the comment alone.
    Raises :class:`FeedbackRefused` for a -1 without a comment, saving nothing.
    """
    source = clean_source(source)
    rating_field, text_field, _label = _SIDES[leave_as]
    old = {rating_field: getattr(lot, rating_field), text_field: getattr(lot, text_field)}
    new = dict(old)
    if rating is not None:
        new[rating_field] = int(rating)
    if text:
        new[text_field] = text[:FEEDBACK_TEXT_MAX_LENGTH]
    if rating == -1 and not (new[text_field] or "").strip():
        raise FeedbackRefused(NEGATIVE_NEEDS_COMMENT)
    if old == new:
        return False
    setattr(lot, rating_field, new[rating_field])
    setattr(lot, text_field, new[text_field])
    lot.save(update_fields=[rating_field, text_field])
    record_change(lot, old, new, user, source)
    return True
