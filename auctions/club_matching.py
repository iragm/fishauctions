"""Which club does this belong to? Name normalisation, initialisms, and the auction backlog.

**Auctions filed under no club.** ``Auction.club`` is only set at creation when the creator has both
a declared ``UserData.club`` and a permission in it, so around four auctions in five belong to
nothing and every ``club_health`` number ignores them. :func:`suggest_clubs` proposes a club per
auction, ranked by what each signal is worth, for a person to approve on
``/admin-unlinked-auctions/``. Nothing here writes; that is
:func:`auctions.services.link_auction_to_club`.

**Clubs found by looking outward.** A directory listing and a club already here are usually the same
club spelled two ways, so anything adding clubs asks this first.

Names are compared three ways: folded case and punctuation, with the words in nearly every club name
dropped, plus each side's initialism. The generic words come out of the comparison, never the stored
name.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from difflib import SequenceMatcher

#: Words carrying no identity, dropped before comparison but never from a stored or shown name.
GENERIC_WORDS = frozenset(
    {
        "aquarium",
        "aquariums",
        "aquatic",
        "aquatics",
        "association",
        "club",
        "fish",
        "group",
        "hobbyist",
        "hobbyists",
        "keepers",
        "of",
        "society",
        "the",
        "tropical",
    }
)

#: Below this, two names are different clubs. Set where a one-letter spelling slip still matches and
#: no pair of real club names here collides.
NAME_MATCH_THRESHOLD = 0.82

#: A shorter abbreviation matches too much ordinary text to be evidence.
MIN_ABBREVIATION = 3

#: The shortest normalised club name looked for inside an auction title; shorter is ordinary text.
MIN_NAME_IN_TITLE = 5

#: Legal-form words: "Harbor Aquarium Society, Inc." is the same club as "Harbor Aquarium Society".
LEGAL_SUFFIXES = frozenset({"inc", "incorporated", "llc", "ltd", "limited", "corp", "corporation"})

#: Short forms written out before comparison, so "Soc." is "society" and drops as a generic word.
ABBREVIATED_WORDS = {"soc": "society", "assoc": "association", "assn": "association"}

_PUNCTUATION = re.compile(r"[^a-z0-9\s]+")
_WHITESPACE = re.compile(r"\s+")


def _words(name: str) -> list[str]:
    """Lower-cased words with punctuation folded, short forms written out and trailing legal suffixes gone.

    A one-word name is left alone, since "SOC" or "INC" on its own is an acronym; and only the end of a
    name loses a legal word, since "Limited Space Reef Club" is not "Space Reef Club".
    """
    folded = _PUNCTUATION.sub(" ", (name or "").lower())
    words = [word for word in _WHITESPACE.split(folded) if word]
    if len(words) < 2:
        return words
    while len(words) > 1 and words[-1] in LEGAL_SUFFIXES:
        words.pop()
    return [ABBREVIATED_WORDS.get(word, word) for word in words]


def normalize(name: str) -> str:
    """Fold case and punctuation and drop the generic words; ``""`` if nothing is left."""
    return " ".join(word for word in _words(name) if word not in GENERIC_WORDS)


def initials(name: str) -> str:
    """``"Greater Seattle Aquarium Society"`` -> ``"gsas"``, built from the whole name including generic
    words, because that is how clubs build their own abbreviations. A legal suffix ("Inc.") is left out.
    """
    return "".join(word[0] for word in _words(name))


def derived_abbreviation(name: str) -> str:
    """The abbreviation ``Club.save`` derives for a club with none: ``"MAS"``.

    Not :func:`initials`: ``Club.save`` splits on whitespace alone, so "Mid-Atlantic Aquarium Society"
    gives ``MAS`` while :func:`initials` reads ``maas``. ``Club.save`` calls this, so there is one rule
    and :func:`is_hand_written` can tell derived from chosen.
    """
    return "".join(word[0].upper() for word in (name or "").split() if word)


def _one_slip_apart(word: str, other: str) -> bool:
    """The same word, a plural, or one letter added, dropped, changed or swapped with its neighbour in a
    word of five letters or more: "harbour" is "harbor", but "northeast" is not "northwest".
    """
    if word == other or word.rstrip("s") == other.rstrip("s"):
        return True
    if min(len(word), len(other)) < 5 or abs(len(word) - len(other)) > 1:
        return False
    if len(word) == len(other):
        differ = [i for i, (a, b) in enumerate(zip(word, other)) if a != b]
        swapped = len(differ) == 2 and differ[1] == differ[0] + 1 and word[differ[0]] == other[differ[1]]
        return len(differ) == 1 or (swapped and word[differ[1]] == other[differ[0]])
    shorter, longer = sorted((word, other), key=len)
    return any(longer[:i] + longer[i + 1 :] == shorter for i in range(len(longer)))


def _same_words(left_normal: str, right_normal: str) -> bool:
    """Whether every word on each side is, give or take one slip, a word on the other.

    The same letters spaced differently ("lake shore", "lakeshore") count as the same words. The
    whole-string ratio alone lets one shared word carry a short name: "northeast ohio" against
    "northwest ohio", or "north florida" against "north florida koi", both score over the threshold.
    """
    if left_normal.replace(" ", "") == right_normal.replace(" ", ""):
        return True
    left_words, right_words = left_normal.split(), right_normal.split()

    def covered(words, others):
        return all(any(_one_slip_apart(word, other) for other in others) for word in words)

    return covered(left_words, right_words) and covered(right_words, left_words)


def similarity(left: str, right: str) -> float:
    """How alike two club names are, 0 to 1: the normalised names, and each side's initialism against the
    other written without spaces, best of the three. Without the initialisms "GSAS" scores near zero.
    """
    left_normal, right_normal = normalize(left), normalize(right)
    if not left_normal or not right_normal:
        return 0.0
    if left_normal == right_normal:
        return 1.0
    scores = [
        SequenceMatcher(None, left_normal, right_normal).ratio() if _same_words(left_normal, right_normal) else 0.0
    ]
    for one, other in ((left, right), (right, left)):
        abbreviation = "".join(_words(one))
        if len(abbreviation) >= MIN_ABBREVIATION and abbreviation == initials(other):
            scores.append(1.0)
    return max(scores)


def is_hand_written(club) -> bool:
    """Whether a club's abbreviation was typed by a person rather than derived from its name.

    ``Club.save`` auto-fills it, and an auto-filled abbreviation is the name again in three letters.
    Treating it as evidence makes "Boston" and "Bristol Aquarium Society" one club: both derive ``BAS``,
    which :func:`similarity` scores 1.0. Milwaukee, Minnesota and Missouri are all ``MAS`` too.
    """
    name = getattr(club, "name", "") or ""
    abbreviation = (getattr(club, "abbreviation", "") or "").strip()
    if not abbreviation:
        return False
    # Both derivations, since a row could hold either.
    return abbreviation.lower() not in {derived_abbreviation(name).lower(), initials(name)}


def best_match(name: str, clubs, *, threshold: float = NAME_MATCH_THRESHOLD):
    """The club whose name is closest to ``name``, or ``(None, 0.0)``.

    Ties go to the lower pk, so the same input always returns the same club. The abbreviation is only
    consulted when a person chose it (:func:`is_hand_written`); an acronym passed as ``name`` still
    matches, since :func:`similarity` compares initialisms.
    """
    best, best_score = None, 0.0
    for club in sorted(clubs, key=lambda candidate: candidate.pk):
        score = similarity(name, club.name)
        if is_hand_written(club):
            score = max(score, similarity(name, club.abbreviation))
        if score > best_score:
            best, best_score = club, score
    if best_score < threshold:
        return None, 0.0
    return best, best_score


@dataclass(frozen=True)
class Suggestion:
    """One proposed ``Auction`` -> ``Club`` link, and why anybody should believe it."""

    club: object
    reason: str
    #: ``high`` means the organizer said so or has answered this before; ``low`` means two strings
    #: looked alike. Shown on the page, because the second kind wants reading first.
    confidence: str


def _title_names(title: str, club) -> str:
    """Why ``title`` names ``club`` -- its abbreviation as a whole word ("NEC" is inside "connect"), or
    its normalised name as whole words -- or ``""``.
    """
    abbreviation = (club.abbreviation or "").strip()
    if len(abbreviation) >= MIN_ABBREVIATION and re.search(rf"\b{re.escape(abbreviation)}\b", title, re.IGNORECASE):
        return f"{abbreviation} is in the auction name"
    # "Lehigh Valley Aquarium Society June 18th" is far from the bare name as a whole string.
    name = normalize(club.name)
    if len(name) >= MIN_NAME_IN_TITLE and f" {name} " in f" {normalize(title)} ":
        return f"{club.name} is in the auction name"
    return ""


def _club_name_in_title(auction, clubs):
    """A club whose name or abbreviation is in this auction's title: ``(club, reason, written_out)``.
    ``written_out`` is False for the fuzzy whole-title match, too weak to overrule anything.

    Abbreviations first, then the longest name, so "Boston Guppy" beats "Boston".
    """
    title = auction.title or ""
    abbreviated, spelled = [], []
    for club in sorted(clubs, key=lambda candidate: candidate.pk):
        reason = _title_names(title, club)
        if reason:
            (spelled if reason.startswith(f"{club.name} ") else abbreviated).append((club, reason))
    if abbreviated:
        return (*abbreviated[0], True)
    if spelled:
        return (*max(spelled, key=lambda pair: len(normalize(pair[0].name))), True)
    club, score = best_match(title, clubs)
    if club:
        return club, f"auction name looks like {club.name} ({score:.0%})", False
    return None, "", False


def suggest_clubs(auctions, clubs=None) -> dict[int, Suggestion]:
    """Propose a club for each of ``auctions``, keyed by auction pk. Read-only.

    Four signals, in order of how much they can be trusted:

    1. The same organizer's other auctions are already linked -- somebody approved that once.
    2. The organizer's own ``UserData.club`` -- typed, but possibly years stale.
    3. The organizer belongs to exactly one club.
    4. The auction's name looks like a club's -- marked ``low``, meant to be read before approving.

    A title naming a different club than signals 1-3 overrules them, marked ``low``: the organizer's
    account club can be years stale, and signal 1 repeats whatever an earlier link chose.

    Three bulk queries whatever the size of ``auctions``, since the backlog is in the hundreds.
    """
    from .models import Auction, ClubMember, UserData

    auctions = list(auctions)
    if not auctions:
        return {}
    if clubs is None:
        from .models import Club

        clubs = list(Club.objects.all())
    clubs = list(clubs)
    by_pk = {club.pk: club for club in clubs}
    creator_ids = {auction.created_by_id for auction in auctions if auction.created_by_id}

    # 1. What this organizer's linked auctions were filed under, most common first.
    linked: dict[int, Counter] = {}
    for creator_id, club_id in Auction.objects.filter(
        created_by_id__in=creator_ids, club__isnull=False, is_deleted=False
    ).values_list("created_by_id", "club_id"):
        linked.setdefault(creator_id, Counter())[club_id] += 1

    # 2. The affiliation on their account.
    affiliation = dict(
        UserData.objects.filter(user_id__in=creator_ids, club__isnull=False).values_list("user_id", "club_id")
    )

    # 3. Club memberships, but only useful where there is exactly one.
    memberships: dict[int, set] = {}
    for user_id, club_id in ClubMember.objects.filter(
        user_id__in=creator_ids, is_deleted=False, club__isnull=False
    ).values_list("user_id", "club_id"):
        memberships.setdefault(user_id, set()).add(club_id)

    suggestions: dict[int, Suggestion] = {}
    for auction in auctions:
        creator_id = auction.created_by_id
        club_id = None
        reason, source, confidence = "", "", "high"
        if creator_id and linked.get(creator_id):
            club_id, count = linked[creator_id].most_common(1)[0]
            reason = (
                "this organizer's other auction is filed here"
                if count == 1
                else f"this organizer's other auctions ({count}) are filed here"
            )
            source = "the organizer's other auctions are filed under"
        elif creator_id and affiliation.get(creator_id):
            club_id = affiliation[creator_id]
            reason = "the club on the organizer's account"
            source = "the organizer's account says"
            confidence = "medium"
        elif creator_id and len(memberships.get(creator_id, ())) == 1:
            club_id = next(iter(memberships[creator_id]))
            reason = "the only club the organizer belongs to"
            source = "the organizer's only club is"
            confidence = "medium"
        named, named_reason, written_out = _club_name_in_title(auction, clubs)
        if club_id is None or club_id not in by_pk:
            club, reason = named, named_reason
            confidence = "low"
            if not club:
                continue
        elif written_out and named.pk != club_id and not _title_names(auction.title or "", by_pk[club_id]):
            # The title names another club: a stale account club or one earlier wrong link must not
            # be preselected over it, so the title wins and the row is left for a person to tick.
            club = named
            reason = f"{named_reason}, though {source} {by_pk[club_id].name}"
            confidence = "low"
        else:
            club = by_pk[club_id]
        suggestions[auction.pk] = Suggestion(club=club, reason=reason, confidence=confidence)
    return suggestions
