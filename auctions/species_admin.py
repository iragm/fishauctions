"""The species list's upkeep: every superuser decision about it, written once.

The gaps page's buttons (:mod:`auctions.views.species`), ``manage.py backfill_lot_species`` and an
approved proposal from ``/mcp/admin/`` (:mod:`auctions.mcp.admin_species`) all call these, so none of
the three can drift from the others:

* **the dashboard's decisions**: approve a species added on the site, merge two species or say they
  aren't duplicates, forget a remembered lot-name answer, let a retired pairing be matched again;
* **the backfill's two passes**: the automatic one sets a species only where exactly one answers a lot
  name with no language model (:func:`automatic_answer`); the reviewed one groups the names it can't
  settle into questions (:func:`review_groups`) for a person to answer with :func:`apply_species` or
  :func:`remember_not_a_species`;
* **what there is to do** (:func:`gap_rows`, :func:`backlog`, :func:`duplicate_pairs`, :func:`status`),
  read by the page, the command's ``--status`` and the admin endpoint;
* **the "needs a person" queue** (:func:`needs_a_person`): the gap names most likely wrong or undecided,
  most lots first, each with the matcher's two best guesses for the buttons that act on it
  (:func:`assign_name`, and :func:`remember_not_a_species`);
* **reviewed once**: a decision stamps ``Lot.species_reviewed_on`` (:func:`stamp_reviewed`), and the
  lists a person works from leave a stamped lot alone unless a reader flagged its species
  (:func:`unreviewed`). A name a person already called "not a species" stays out of them too
  (:func:`settled_not_species_keys`), so a new lot with that name isn't asked about again, and
  :func:`settle_remembered` stamps it and sets the species a person taught the site;
* **fixing a wrong species** (:func:`lots_on_species`, :func:`move_lots`): lots already carrying one
  species moved to another, or to none.

Backfill writes with ``update()``, never ``save()``: a lot's category comes from its species, and moving
categories can flip a lot between BAP tracks while an existing ``BapAward`` reflects the old one.
``set_category`` opts back in for Uncategorized lots with no award.
"""

import hashlib
import logging
import re
from collections import defaultdict

from django.core.cache import cache
from django.db import connection
from django.db.models import Count, Exists, Max, OuterRef, Q
from django.utils import timezone

from auctions import species_images, species_synonyms
from auctions.models import (
    Auction,
    BapAward,
    Category,
    Lot,
    Species,
    SpeciesCommonName,
    SpeciesFlag,
    SpeciesNameRejection,
    SpeciesNameVote,
    SpeciesSearchCache,
    SpeciesSynonym,
)
from auctions.species_matching import (
    base_words,
    exact_matches,
    normalize,
    rejected_species_ids,
    remember,
    search_matches,
    singularize,
    split_scientific_name,
    suggest_species,
)

logger = logging.getLogger(__name__)

#: Picklist size before "search instead" is the honest answer.
MAX_CHOICES = 12

#: Spellings taught to the matcher per decision; keeps the shared cache from bloating on one-offs.
MAX_REMEMBERED = 20

#: Names one "not a species" decision may cover: a reviewed batch of hardware, food and generic words.
MAX_NOT_A_SPECIES = 1000

#: Gap rows a sitting can get through; the tail is one-off names.
GAP_LIMIT = 100


# --- what there is to do ------------------------------------------------------------------------------


def missing_lots():
    """Lots that should have a species and don't. Only auctions with the field on: elsewhere nobody was
    offered the choice."""
    return Lot.objects.filter(species__isnull=True, is_deleted=False, banned=False, auction__use_scientific_name=True)


def unreviewed(lots):
    """*lots* nobody has decided yet, plus any a reader flagged: a flag on the species the lot carries,
    still open, brings a reviewed lot back."""
    open_flag = SpeciesFlag.objects.filter(lot=OuterRef("pk"), species_id=OuterRef("species_id"), confirmed_on=None)
    return lots.filter(Q(species_reviewed_on__isnull=True) | Exists(open_flag))


def stamp_reviewed(lots):
    """Record that a person decided these lots (a queryset, or primary keys). How many were stamped."""
    if not hasattr(lots, "update"):
        lots = Lot.objects.filter(pk__in=list(lots))
    return lots.update(species_reviewed_on=timezone.now())


def settled_not_species_keys(keys=None):
    """Normalised names a person has said are not a species. *keys* narrows the look-up to those names."""
    rows = SpeciesSearchCache.objects.filter(species__isnull=True, scientific_name="", source="user")
    if keys is None:
        return set(rows.values_list("search_text", flat=True))
    keys = list(keys)
    found = set()
    for start in range(0, len(keys), 2000):
        found.update(rows.filter(search_text__in=keys[start : start + 2000]).values_list("search_text", flat=True))
    return found


def settle_remembered(lots=None):
    """Give lots with no species the answer a person already taught the site for their name, so a new lot
    with a decided name never reaches a review: a remembered species is set, and a remembered "not a
    species" is stamped reviewed. ``(set, stamped)`` lot counts. Writes, so never from a read.
    """
    lots = unreviewed(missing_lots().exclude(lot_name="")) if lots is None else lots
    by_key = defaultdict(list)
    for name in lots.order_by().values_list("lot_name", flat=True).distinct():
        key = normalize(name)
        if key:
            by_key[key].append(name)
    answers = {}
    for start in range(0, len(by_key), 2000):
        chunk = list(by_key)[start : start + 2000]
        for row in SpeciesSearchCache.objects.filter(search_text__in=chunk, source="user").select_related("species"):
            if row.species_id is None and not row.scientific_name:
                answers[row.search_text] = None
            elif row.species_id and row.species.approved:
                answers[row.search_text] = row.species
    applied = stamped = 0
    for key, species in answers.items():
        names = by_key[key]
        if species is None:
            stamped += stamp_reviewed(lots.filter(lot_name__in=names))
        else:
            count, _refiled = apply_species(lots, species, names)
            applied += count
    return applied, stamped


def eligible_lots(auction_slug=None):
    """The lots the backfill may touch: :func:`missing_lots` with a name, nobody decided yet (see
    :func:`unreviewed`), optionally in one auction. ``LookupError`` for a slug that names no auction."""
    lots = unreviewed(missing_lots().exclude(lot_name=""))
    if auction_slug:
        if not Auction.objects.filter(slug=auction_slug).exists():
            msg = f"No auction with slug {auction_slug!r}."
            raise LookupError(msg)
        lots = lots.filter(auction__slug=auction_slug)
    return lots


def lots_with_species():
    return Lot.objects.filter(species__isnull=False, is_deleted=False, auction__use_scientific_name=True)


#: What the matcher last said about a lot name, as :func:`gap_rows` and :func:`backlog` name it.
VERDICTS = {
    "never_looked_up": "never looked up",
    "matches_a_species": "matches a species",
    "missing_from_the_list": "missing from the list",
    "not_a_species_by_the_model": "not a species, decided by the language model",
    "not_a_species_by_a_person": "not a species, chosen by a person",
}


def verdict_of(cache_row):
    """``(key, verdict, detail)`` for a lot name's remembered answer, or for none."""
    if cache_row is None:
        return "never_looked_up", "never looked up", ""
    if cache_row.species_id:
        # Resolves now; these lots predate it or the seller declined.
        return "matches_a_species", "matches a species", cache_row.species.label
    if cache_row.is_a_gap:
        # Identified but not on the list: a row for the curated CSV, and the cache row heals on import.
        return "missing_from_the_list", "missing from the list", cache_row.scientific_name
    if cache_row.source == "llm":
        return "not_a_species_by_the_model", "not a species", "decided by the language model"
    return "not_a_species_by_a_person", "not a species", "chosen by a person"


def _remembered_answers(keys):
    """``{search_text: SpeciesSearchCache}`` for these normalised names, in chunks MariaDB takes."""
    keys = list(keys)
    found = {}
    for start in range(0, len(keys), 2000):
        for cache_row in SpeciesSearchCache.objects.filter(search_text__in=keys[start : start + 2000]).select_related(
            "species"
        ):
            found[cache_row.search_text] = cache_row
    return found


def gap_rows(limit=GAP_LIMIT, verdict=None):
    """Lot names with no species, one row per normalised name, with the matcher's last verdict on it.

    It doesn't guess which are hardware; each field is evidence (breeder claims, the verdict) and the
    reader judges. Only names of stopwords and numbers are dropped. Breeder claims first. *verdict*, a
    :data:`VERDICTS` key, keeps only those rows, and then every name is read rather than the commonest.
    """
    every = verdict == "all"  # what needs_a_person reads: everything undecided, settled names too
    if every:
        verdict = None
    lots = missing_lots().exclude(lot_name="")
    rows = (
        (lots if verdict else unreviewed(lots))
        .values("lot_name")
        .annotate(
            # Lot's primary key is lot_number, not id.
            lots=Count("pk"),
            bred=Count("pk", filter=Q(i_bred_this_fish=True)),
            newest=Max("date_posted"),
        )
        .order_by("-lots", "-newest")
    )
    if verdict is None and limit:
        rows = rows[: limit * 3]
    # Merged in Python: the normalisation is Python.
    merged = {}
    for row in rows:
        if not base_words(row["lot_name"]):
            continue
        key = normalize(row["lot_name"])
        if not key:
            continue
        entry = merged.setdefault(
            key, {"lot_name": row["lot_name"], "lots": 0, "bred": 0, "newest": row["newest"], "key": key}
        )
        entry["lots"] += row["lots"]
        entry["bred"] += row["bred"]
        entry["newest"] = max(entry["newest"], row["newest"]) if row["newest"] else entry["newest"]

    verdicts = _remembered_answers(merged)
    if verdict is None and not every:
        # Decided by a person already: a new lot with that name has nothing left to ask.
        for key in settled_not_species_keys(merged):
            del merged[key]
    for key, entry in merged.items():
        cache_row = verdicts.get(key)
        entry["answer"] = cache_row.pk if cache_row else None
        entry["verdict_key"], entry["verdict"], entry["verdict_detail"] = verdict_of(cache_row)
    entries = [entry for entry in merged.values() if verdict is None or entry["verdict_key"] == verdict]
    return sorted(entries, key=lambda entry: (-entry["bred"], -entry["lots"]))[:limit]


#: Names that read as a particular fish or plant whatever the list holds: a collector number (L128, LDA25,
#: C046), "sp." with a locality, or a named cultivar.
ORGANISM_PATTERN = re.compile(
    r"\b(?:l|lda|c)[ -]?\d{1,3}\b|\bsp\.|\bvar\.|\bcv\.|[\"'\u2018\u201c][^\"']{3,}[\"'\u2019\u201d]",
    re.IGNORECASE,
)

#: What a row of the "needs a person" queue can say about itself, in the order a reader weighs them.
REASONS = {
    "flagged": "readers flagged the species",
    "conflicting": "lots disagree about the answer",
    "unlisted": "a real species missing from the list",
    "organism": "looks like an organism",
    "bred": "bred by the seller",
    "undecided": "never looked up",
}


def guesses(lot_name, count=2):
    """The matcher's best species for a lot name, ignoring what the cache remembers: ``count`` at most.
    The list's exact answer, else the search; a pairing lots retired is left out."""
    found = exact_matches(lot_name) or search_matches(lot_name)
    vetoed = rejected_species_ids(normalize(lot_name))
    return [species for species in found if species.pk not in vetoed][:count]


#: How long a name's guesses are kept for paging through the queue. Adding, approving or removing species,
#: names, old names or retired pairings starts afresh; an edit in place waits this long.
GUESS_CACHE_SECONDS = 60 * 60


def _guess_cache_prefix():
    """A key prefix that changes whenever anything :func:`guesses` reads changes: species, their names,
    old names and retired pairings. Per database, since test workers share one cache."""
    parts = [connection.settings_dict["NAME"]]
    for model in (Species, SpeciesCommonName, SpeciesSynonym, SpeciesNameRejection):
        numbers = model.objects.order_by().aggregate(count=Count("pk"), last=Max("pk"))
        parts.append(f"{numbers['count']}.{numbers['last']}")
    for model in (Species, SpeciesCommonName):
        parts.append(model.objects.filter(approved=True).count())
    return (
        "species-guesses:" + hashlib.sha1(":".join(map(str, parts)).encode(), usedforsecurity=False).hexdigest() + ":"
    )


def _guessed_pks(rows, prefix):
    """``{key: [species pk, ...]}`` for *rows*, from the cache where it has them. Written back in chunks,
    so a read the caller gives up on still leaves the next one less to do."""
    found = {}
    for start in range(0, len(rows), 200):
        chunk = rows[start : start + 200]
        keys = {
            row["key"]: prefix + hashlib.sha1(row["key"].encode(), usedforsecurity=False).hexdigest() for row in chunk
        }
        cached = cache.get_many(list(keys.values()))
        fresh = {}
        for row in chunk:
            pks = cached.get(keys[row["key"]])
            if pks is None:
                pks = [species.pk for species in guesses(row["lot_name"])]
                fresh[keys[row["key"]]] = pks
            found[row["key"]] = pks
        if fresh:
            cache.set_many(fresh, GUESS_CACHE_SECONDS)
    return found


def needs_a_person(limit=GAP_LIMIT, offset=0):
    """The gap names only a person can settle, most lots first: names the site never looked up, ones
    identified but missing from the list, ones lots disagree about, and names remembered as "not a species"
    that look like an organism (the matcher names species for them, a seller bred them, or they carry a
    collector number or cultivar name). Everything a person already settled sensibly, and what the site
    can answer by itself, is left out. Each row has :data:`REASONS` keys and up to two ``guesses``.

    Rows *offset* to *offset* + *limit* of that queue. Guesses are worked out only where a row's place in
    the queue depends on them, and cached, so reading deep into the queue stays quick.
    """
    # Every undecided name, most lots first, and the first rows that qualify: cutting the list to a few
    # times *limit* before filtering left a queue of settled rows with real ones further down.
    base = sorted(gap_rows(limit=None, verdict="all"), key=lambda row: (-row["lots"], -row["bred"], row["lot_name"]))
    keys = [row["key"] for row in base]
    disputed = set()
    for start in range(0, len(keys), 2000):
        disputed.update(
            SpeciesNameVote.objects.filter(
                search_text__in=keys[start : start + 2000], agrees=False, species__isnull=False
            )
            .order_by()
            .values_list("search_text", flat=True)
        )
    decided_kinds = ("not_a_species_by_a_person", "not_a_species_by_the_model")
    prefix = _guess_cache_prefix()
    wanted = offset + limit
    queue = []
    for start in range(0, len(base), 200):
        if len(queue) >= wanted:
            break
        chunk = []
        for row in base[start : start + 200]:
            kind = row["verdict_key"]
            if kind == "matches_a_species":
                continue  # the next backfill sets it
            row["reasons"] = []
            if row["key"] in disputed:
                row["reasons"].append("conflicting")
            if kind == "missing_from_the_list":
                row["reasons"].append("unlisted")
            if kind == "never_looked_up":
                row["reasons"].append("undecided")
            row["decided"] = kind in decided_kinds
            row["pattern"] = bool(ORGANISM_PATTERN.search(row["lot_name"]))
            chunk.append(row)
        # Only a settled name with nothing else to say for it needs the matcher to decide its place.
        unsure = [row for row in chunk if row["decided"] and not (row["reasons"] or row["bred"] or row["pattern"])]
        pks = _guessed_pks(unsure, prefix)
        unsure = {id(row) for row in unsure}
        for row in chunk:
            if len(queue) >= wanted:
                break
            if id(row) in unsure and not pks[row["key"]]:
                continue  # settled, and nothing says it was settled wrongly
            queue.append(row)
    page = queue[offset:wanted]
    for row in page:
        # Worked out afresh, so a page never shows a species that has since gone or been unapproved.
        row["guesses"] = guesses(row["lot_name"])
        if row.pop("decided") and (row["guesses"] or row["pattern"]):
            row["reasons"].append("organism")
        if row["bred"] and row["verdict_key"] in decided_kinds:
            row["reasons"].append("bred")
        row.pop("pattern")
    return page


def names_like(lot_name):
    """Every spelling of *lot_name* carried by a lot with no species, decided or not: those with the same
    normalised name."""
    normalized = normalize(lot_name)
    if not normalized:
        return []
    lots = missing_lots().exclude(lot_name="")
    words = sorted(base_words(lot_name), key=len, reverse=True)[:3]
    narrowing = Q(lot_name__iexact=lot_name)
    for word in words:
        for form in {word, singularize(word)}:
            narrowing |= Q(lot_name__icontains=form)
    names = lots.filter(narrowing).order_by().values_list("lot_name", flat=True).distinct()
    return sorted({name for name in names if normalize(name) == normalized} | {lot_name})


def assign_name(lot_name, species, user=None):
    """Put *species* on every lot with no species called *lot_name* (any spelling of it) and teach the name.
    Lots an earlier "not a species" decision stamped are included: this explicit answer overrides it, and
    stamps them again. ``(lots, taught)``: *taught* is False when ``remember()`` refused (the list answers
    the name already, or the species isn't approved)."""
    names = names_like(lot_name)
    lots, _refiled = apply_species(missing_lots(), species, names, stamp=True)
    taught = False
    for name in names[:MAX_REMEMBERED]:
        taught = bool(remember(name, species, source="user", user=user)) or taught
    return lots, taught


def backlog():
    """Lots with no species and their distinct names, by what the matcher last said about the name.

    ``not_a_species_by_a_person`` is the settled part: those lots are hardware, food or mixed bags and
    stay without a species on purpose. Everything else is still to do. ``no_species_words`` are names of
    counts and adjectives only ("3 bags"), which nothing could match.
    """
    tallies = {key: {"lots": 0, "names": 0} for key in (*VERDICTS, "no_species_words")}
    by_key = defaultdict(int)
    for row in missing_lots().exclude(lot_name="").values("lot_name").annotate(lots=Count("pk")).order_by():
        key = normalize(row["lot_name"]) if base_words(row["lot_name"]) else ""
        if not key:
            tallies["no_species_words"]["lots"] += row["lots"]
            tallies["no_species_words"]["names"] += 1
            continue
        by_key[key] += row["lots"]
    answers = _remembered_answers(by_key)
    for key, lots in by_key.items():
        kind = verdict_of(answers.get(key))[0]
        tallies[kind]["lots"] += lots
        tallies[kind]["names"] += 1
    return tallies


def attach_votes(rows):
    """Put the evidence on each row with a ``search_text`` and a ``species``: ``kept`` and ``taken_off``
    (lots, from :class:`SpeciesNameVote`), ``people`` (who took it off) and ``instead`` (what those lots
    got, commonest first). Two queries, however many rows.
    """
    texts = {row.search_text for row in rows}
    if not texts:
        return
    votes = SpeciesNameVote.objects.filter(search_text__in=texts, species__isnull=False).order_by()
    tallies = {
        (entry["search_text"], entry["species"]): entry
        for entry in votes.values("search_text", "species").annotate(
            kept=Count("pk", filter=Q(agrees=True)),
            taken_off=Count("pk", filter=Q(agrees=False)),
            people=Count("user", filter=Q(agrees=False), distinct=True),
        )
    }
    picks = list(votes.filter(agrees=False).values("search_text", "species", "chosen").annotate(lots=Count("pk")))
    labels = {
        species.pk: species.label for species in Species.objects.filter(pk__in={pick["chosen"] for pick in picks})
    }
    instead = defaultdict(list)
    for pick in sorted(picks, key=lambda pick: -pick["lots"]):
        label = labels.get(pick["chosen"], "no species")
        instead[(pick["search_text"], pick["species"])].append((label, pick["lots"]))
    for row in rows:
        tally = tallies.get((row.search_text, row.species_id), {})
        row.kept = tally.get("kept", 0)
        row.taken_off = tally.get("taken_off", 0)
        row.people = tally.get("people", 0)
        row.instead = instead.get((row.search_text, row.species_id), [])


def pending_species():
    """Species added on the site, visible only to their author and club until approved. Newest first."""
    return (
        Species.objects.filter(approved=False)
        .select_related("added_by", "category", "parent", "club")
        .annotate(lots=Count("lot"))
        .order_by("-id")
    )


def duplicate_pairs(limit=100):
    """Species flagged as possible duplicates, one entry per pair (both halves carry the flag), stably
    ordered by pk, each half with its lot count."""
    flagged = list(
        Species.objects.filter(possible_duplicate__isnull=False)
        .select_related("possible_duplicate__added_by", "category", "added_by", "club")
        .annotate(lots=Count("lot"))
        .order_by("pk")[:limit]
    )
    # One query for the other halves' lot counts.
    other_lots = dict(
        Lot.objects.filter(species__in=[species.possible_duplicate_id for species in flagged])
        .values_list("species")
        .annotate(count=Count("pk"))
    )
    pairs = []
    seen = set()
    for species in flagged:
        other = species.possible_duplicate
        pair = tuple(sorted((species.pk, other.pk)))
        if pair in seen:
            continue
        seen.add(pair)
        pairs.append(
            {
                "species": species,
                "other": other,
                "other_lots": other_lots.get(other.pk, 0),
                "same_scientific_name": bool(
                    species.scientific_name
                    and species.scientific_name.lower() == other.scientific_name.lower()
                    and species.variety.lower() == other.variety.lower()
                ),
            }
        )
    return pairs


def status(lots=None):
    """What the list covers and how much of the backfill is left, as numbers. *lots* defaults to every
    lot :func:`eligible_lots` would touch."""
    lots = eligible_lots() if lots is None else lots
    curated = Species.objects.filter(source="aquarium")
    done = lots_with_species().count()
    missing = lots.count()
    return {
        "species_by_source": {
            row["source"]: row["n"] for row in Species.objects.values("source").annotate(n=Count("pk")).order_by()
        },
        # Grouped by category rather than the CSV's "kind" column, to match the site's list.
        "curated_by_category": [
            (row["category__name"] or "no category", row["n"])
            for row in curated.values("category__name").annotate(n=Count("pk")).order_by("-n")
        ],
        "strains": Species.objects.filter(parent__isnull=False).count(),
        "crosses": Species.objects.filter(is_hybrid=True).count(),
        "lots_with_species": done,
        "lots_without_species": missing,
        "distinct_names_without_species": lots.values("lot_name").distinct().count(),
        "percent_done": done * 100 // (done + missing) if done + missing else 0,
    }


# --- the dashboard's decisions -------------------------------------------------------------------------


def approve(species, lot_names=20):
    """Share a species added on the site with everybody. False when it already was.

    Its names become everybody's at the same time, and the lot names it was set on are learned, which
    ``remember()`` refused while it was unapproved.
    """
    if species.approved:
        return False
    species.approved = True
    species.save()
    species.common_names.filter(approved=False).update(approved=True)
    # This row was invisible to the last genus-tier pass.
    Species.recompute_trade_ranks(genus=species.genus)
    for lot_name in (
        Lot.objects.filter(species=species)
        .exclude(lot_name="")
        .order_by()
        .values_list("lot_name", flat=True)
        .distinct()
    )[:lot_names]:
        remember(lot_name, species, source="user", user=species.added_by)
    return True


def forget(row):
    """Delete one remembered answer so the name is worked out again; the undo for ``remember()``.
    Returns the name it was for. Forgetting a "not a species" answer also takes back the stamp it caused: the
    lots with that name and no species are asked about again."""
    name = row.search_text
    was_not_a_species = row.species_id is None and not row.scientific_name
    row.delete()
    if was_not_a_species:
        Lot.objects.filter(
            pk__in=list(missing_lots().filter(lot_name__in=names_like(name)).values_list("pk", flat=True)),
            species_reviewed_on__isnull=False,
        ).update(species_reviewed_on=None)
    return name


def allow_again(rejection):
    """Let a retired pairing be matched again, usually because the rejections were about the lot names,
    not the species. The lots that took it off are overruled, so their votes go: left in place, the
    next lot to take it off would retire it again at once. Returns ``(name, species)``."""
    name, species = rejection.search_text, rejection.species
    SpeciesNameVote.objects.filter(search_text=name, species=species, agrees=False).delete()
    rejection.delete()
    return name, species


def forget_common_name(species, name, user=None):
    """Take one exact common or alternate name off one species, so a generic lot name ("tetra") that some
    species carries stops matching it exactly (and ``remember_not_a_species`` can then take it).

    Removes the species' designated ``common_name`` if it is that name, and every ``SpeciesCommonName`` row
    of that species spelled that way (compared normalised, as lookups are). The scientific name is never
    touched. The name cache rows that would keep answering *name* with this species are deleted too.
    Returns ``(removed names, cache rows cleared)``; ``([], 0)`` when the species carried no such name.
    Each removal is written to the log as a species history line.
    """
    normalized = normalize(name)
    if not normalized:
        return [], 0
    removed = []
    if species.common_name and species.common_name_normalized == normalized:
        removed.append(species.common_name)
        species.common_name = ""
        species.save()
    for row in list(species.common_names.filter(name_normalized=normalized)):
        removed.append(row.name)
        row.delete()
    if not removed:
        return [], 0
    cleared = SpeciesSearchCache.objects.filter(search_text=normalized, species=species).delete()[0]
    logger.info(
        "Species history: species %s (%s) lost the common name %r, by %s; %s name cache row(s) cleared",
        species.pk,
        species.scientific_name,
        normalized,
        getattr(user, "pk", None),
        cleared,
    )
    return removed, cleared


def rename_clash(species, scientific_name):
    """The other species already named *scientific_name* at this species' rank, or ``None``."""
    genus, epithet = split_scientific_name(scientific_name)
    return (
        Species.objects.filter(
            genus__iexact=genus, species__iexact=epithet, variety__iexact=species.variety, is_hybrid=False
        )
        .exclude(pk=species.pk)
        .first()
    )


def rename_problem(species, scientific_name="", common_name="", other_names=()):
    """Why *species* cannot be renamed like that, or ``""``. A new scientific name already on another
    species is a merge, not a rename."""
    if not (scientific_name or common_name or other_names):
        return "Give at least one of scientific_name, common_name or other_names."
    if scientific_name:
        genus, epithet = split_scientific_name(scientific_name)
        if species.is_hybrid or species.variety:
            return "A strain or cross has no scientific name of its own; rename its parent species."
        if not genus or not epithet or len(scientific_name.split()) != 2:
            return "scientific_name must be a genus and a species, like Betta splendens."
        clash = rename_clash(species, scientific_name)
        if clash:
            return f"{clash.label} is already species {clash.pk}; propose merge_species instead of a rename."
        old_name = (
            SpeciesSynonym.objects.filter(name_normalized=normalize(f"{genus} {epithet}"))
            .exclude(species=species)
            .select_related("species")
            .first()
        )
        if old_name:
            return (
                f"{scientific_name} is an old name of {old_name.species.label} (species {old_name.species.pk}); "
                "propose merge_species instead of a rename."
            )
    return ""


def rename(species, scientific_name="", common_name="", other_names=(), user=None):
    """Rename *species*: ``(summary, "")`` or ``("", why not)``.

    The old scientific name stays as a :class:`SpeciesSynonym`, so lot lookups and remembered answers
    still resolve; the old common name stays as an alternate name for the same reason. Strains carry
    their parent's genus and epithet, so they follow. Remembered "no such species" and gap answers for
    the new name are dropped so it is looked up again; answers that point at this species stay.
    """
    problem = rename_problem(species, scientific_name, common_name, other_names)
    if problem:
        return "", problem
    old_scientific, old_common = species.scientific_name, species.common_name
    changes = []
    if scientific_name:
        genus, epithet = split_scientific_name(scientific_name)
        if (genus, epithet) != (species.genus, species.species):
            species.genus, species.species = genus, epithet
            changes.append("scientific name")
    if common_name and common_name != species.common_name:
        species.common_name = common_name[:255]
        changes.append("common name")
    if changes:
        species.save()
    if "scientific name" in changes:
        if old_scientific:
            record_synonym(species, old_scientific)
        SpeciesSynonym.objects.filter(species=species, name_normalized=normalize(species.scientific_name)).delete()
        for strain in species.varieties.all():
            old_strain = strain.scientific_name
            strain.genus, strain.species = species.genus, species.species
            strain.save()
            if old_strain and old_strain != strain.scientific_name:
                record_synonym(strain, old_strain)
        # Answers that put the new name anywhere but here are as stale as the "no such species" ones.
        SpeciesSearchCache.objects.exclude(species=species).filter(
            Q(search_text=normalize(species.scientific_name)) | Q(scientific_name__iexact=species.scientific_name)
        ).delete()
    added = []
    wanted = [old_common] if "common name" in changes and old_common else []
    wanted += [name for name in other_names if name]
    have = set(species.common_names.values_list("name_normalized", flat=True)) | {species.common_name_normalized}
    for name in wanted:
        key = normalize(name)
        if key and key not in have:
            SpeciesCommonName.objects.create(
                species=species, name=name[:255], source="admin", approved=species.approved
            )
            have.add(key)
            added.append(name)
    logger.info(
        "Species history: species %s was %r, now %r; changed %s; %s alternate name(s) added; by %s",
        species.pk,
        old_scientific,
        species.scientific_name,
        ", ".join(changes) or "nothing",
        len(added),
        getattr(user, "pk", None),
    )
    if not changes and not added:
        return f"{species.label} already has those names.", ""
    parts = [f"{species.label} renamed ({', '.join(changes)})" if changes else f"{species.label} updated"]
    if "scientific name" in changes and old_scientific:
        parts.append(f"{old_scientific} still finds it")
    if added:
        parts.append(f"{len(added)} alternate name(s) added")
    return "; ".join(parts) + ".", ""


def record_synonym(species, name):
    from auctions import species_synonyms

    return species_synonyms.record(species, name, "admin", renamed_on=timezone.localdate())


def dismiss_duplicate(species):
    """ "These two are not the same species": clears the flag on both sides, since some species really
    share a designated name. Returns the other half, or ``None``. An unflagged species is a row of the
    renamed section, kept apart instead (:func:`~auctions.species_synonyms.keep_apart`)."""
    other = species.possible_duplicate
    Species.objects.filter(pk=species.pk).update(possible_duplicate=None)
    if other:
        Species.objects.filter(pk=other.pk).update(possible_duplicate=None)
        return other
    # Not flagged: a row of the renamed section, so it is kept apart from what its name now means.
    renamed = species_synonyms.keep_apart(species)
    return renamed[0] if renamed else None


def merge(keep, duplicate):
    """Fold *duplicate* into *keep*: ``(moved, "")`` or ``({}, why not)``. Irreversible, and which name
    the site keeps is the list maintainer's call."""
    if keep.pk == duplicate.pk:
        return {}, "A species cannot be merged into itself."
    # A strain and its parent aren't duplicates; merging would lose the strain.
    if keep.parent_id == duplicate.pk or duplicate.parent_id == keep.pk:
        return {}, "That is a strain and its parent species, not a duplicate.  Nothing was merged."
    return keep.merge_duplicate(duplicate), ""


def merged_sentence(losing_label, keep, moved):
    return (
        f"Merged {losing_label} into {keep.label}: "
        f"{moved.get('lots', 0)} lot(s), {moved.get('common_names', 0)} common name(s), "
        f"{moved.get('varieties', 0)} strain(s) and {moved.get('remembered_names', 0)} "
        "remembered name(s) moved."
    )


# --- the backfill ---------------------------------------------------------------------------------------


def group_key(lot_name):
    """Words in a lot name that could name a species, singular, in order.

    Groups "6 male guppies", "Guppies (pair)" and "young guppy" under ``guppy``. Checked before and
    after singularizing, since the stop-word list only covers one form.
    """
    words = []
    for word in base_words(lot_name):
        singular = singularize(word)
        if base_words(singular):
            words.append(singular)
    return " ".join(words)


class NameGroup:
    """One review question: every spelling of a name that means the same thing, and its candidates.

    Grouped by :func:`group_key` and by candidate species, since the key strips colours ("blue dream"
    and "green dream shrimp" share a key but name different cultivars).
    """

    def __init__(self, key, candidates, source):
        self.key = key
        self.candidates = candidates
        self.source = source
        self.spellings = []
        self.lots = 0
        self.bred = 0

    def add(self, lot_name, lots, bred):
        self.spellings.append((lot_name, lots))
        self.lots += lots
        self.bred += bred

    @property
    def display(self):
        """The spelling to show, which is the one most lots actually use."""
        return self.spellings[0][0] if self.spellings else self.key

    @property
    def names(self):
        return [name for name, _ in self.spellings]


def name_counts(lots, limit=None, skip=0):
    """``[{lot_name, count, bred}, ...]``, commonest first, so a limit spends on the big names. *skip*
    passes over that many of the commonest first, to reach the tail."""
    rows = list(
        lots.values("lot_name")
        .annotate(count=Count("pk"), bred=Count("pk", filter=Q(i_bred_this_fish=True)))
        .order_by("-count", "lot_name")
    )
    # A name a person called "not a species" is never a question, and nothing can match it.
    settled = settled_not_species_keys({normalize(row["lot_name"]) for row in rows} - {""})
    if settled:
        rows = [row for row in rows if normalize(row["lot_name"]) not in settled]
    rows = rows[skip:]
    return rows[:limit] if limit else rows


def automatic_answer(lot_name, record=True):
    """``(species, source)`` when exactly one species answers *lot_name* with no language model, else
    ``(None, source)``: a shortlist means only a person can decide. ``record=False`` writes nothing."""
    found, source = suggest_species(lot_name, use_llm=False, record=record)
    return (found[0], source) if len(found) == 1 else (None, source)


def apply_species(lots, species, names, *, set_category=False, teach=False, user=None, dry_run=False, stamp=False):
    """Set *species* on every lot in *lots* named any of *names*; returns ``(lots, refiled)``.

    *stamp* records that a person decided these lots (:func:`stamp_reviewed`). The automatic passes leave
    it off: only a person's answer marks a lot as reviewed.

    ``update()``, not ``save()`` (see the module docstring). *teach* writes the decision to the shared
    cache, as the reviewed pass does, for at most :data:`MAX_REMEMBERED` spellings.
    """
    pks = list(lots.filter(lot_name__in=names).values_list("pk", flat=True))
    if not pks:
        return 0, 0
    movable = _refilable(pks, species) if set_category else []
    if dry_run:
        return len(pks), len(movable)
    changes = {"species": species}
    if stamp:
        changes["species_reviewed_on"] = timezone.now()
    Lot.objects.filter(pk__in=pks).update(**changes)
    # update() skips the lot's save signal: a picture borrowed for another species is worse than none.
    species_images.drop_borrowed(pks)
    _refile(movable, species)
    if teach:
        for name in names[:MAX_REMEMBERED]:
            remember(name, species, source="user", user=user)
    return len(pks), len(movable)


def _refilable(pks, species):
    """Of these lots, the Uncategorized ones with no breeder award that *species*' category could take."""
    uncategorized = Category.objects.filter(name="Uncategorized").values_list("pk", flat=True).first()
    if species is None or not species.category_id or species.category_id == uncategorized:
        return []
    return list(
        Lot.objects.filter(pk__in=pks)
        .filter(Q(species_category__isnull=True) | Q(species_category__name="Uncategorized"))
        .exclude(pk__in=BapAward.objects.filter(lot__isnull=False).values("lot_id"))
        .values_list("pk", flat=True)
    )


def _refile(pks, species):
    if pks and species is not None:
        Lot.objects.filter(pk__in=pks).update(
            species_category_id=species.category_id,
            category_automatically_added=True,
            category_checked=True,
        )


def lots_on_species(species, names=None, auction_slug=None):
    """Lots (not deleted) carrying *species*, optionally only those named *names* or in one auction.
    ``LookupError`` for a slug that names no auction."""
    lots = Lot.objects.filter(species=species, is_deleted=False)
    if auction_slug:
        if not Auction.objects.filter(slug=auction_slug).exists():
            msg = f"No auction with slug {auction_slug!r}."
            raise LookupError(msg)
        lots = lots.filter(auction__slug=auction_slug)
    if names:
        lots = lots.filter(lot_name__in=names)
    return lots


def move_lots(lots, from_species, to_species, *, names=(), set_category=False, teach=False, user=None):
    """Put *to_species* (``None``: no species) on *lots*, which carry *from_species*; returns
    ``(lots, refiled, untaught)``.

    The fix for lots matched to the wrong species, where :func:`apply_species` only fills blanks.
    ``update()``, not ``save()``, for the reason in the module docstring. Whatever the site remembered
    the moved lots' names to be *from_species* is forgotten, so the wrong answer isn't served to the next
    lot. *teach* then remembers each of *names* that a lot actually carried as the new answer, at most
    :data:`MAX_REMEMBERED`; *untaught* are those ``remember()`` refused (an unapproved species, a retired
    pairing, a name the list answers exactly).
    """
    moved = list(lots.values_list("pk", "lot_name"))
    pks = [pk for pk, _ in moved]
    movable = []
    if set_category and pks and to_species is not None:
        movable = _refilable(pks, to_species)
        if from_species.category_id and from_species.category_id != to_species.category_id:
            # Filed under the wrong species' category by the site, not by a person.
            movable += list(
                Lot.objects.filter(
                    pk__in=pks, species_category_id=from_species.category_id, category_automatically_added=True
                )
                .exclude(pk__in=BapAward.objects.filter(lot__isnull=False).values("lot_id"))
                .exclude(pk__in=movable)
                .values_list("pk", flat=True)
            )
    if pks:
        Lot.objects.filter(pk__in=pks).update(species=to_species, species_reviewed_on=timezone.now())
        species_images.drop_borrowed(pks)
        if to_species is not None and to_species.category_id:
            _refile(movable, to_species)
    keys = {normalize(lot_name) for _, lot_name in moved} - {""}
    if keys:
        SpeciesSearchCache.objects.filter(search_text__in=list(keys), species=from_species).delete()
    untaught = []
    if teach:
        carried = {normalize(lot_name) for _, lot_name in moved}
        for name in [name for name in names if normalize(name) in carried][:MAX_REMEMBERED]:
            if not remember(name, to_species, source="user", user=user):
                untaught.append(name)
    return len(pks), len(movable), untaught


def remember_not_a_species(names, user=None, most=MAX_REMEMBERED):
    """Remember "not a species" for each spelling, so nothing asks about it again. Returns how many were
    written: a name the list answers exactly is never written (``remember()``). The lots called that, in
    exactly that spelling, are stamped reviewed."""
    written = [name for name in names[:most] if remember(name, None, source="user", user=user)]
    if written:
        stamp_reviewed(missing_lots().filter(lot_name__in=written))
    return len(written)


def review_groups(
    lots, *, include_unmatched=False, min_lots=2, scan=5000, skip=0, limit=None, record=True, progress=None
):
    """The questions the automatic pass leaves, biggest first.

    Runs the matcher over the *scan* commonest names (``0`` for all) and keeps those with several
    candidates, plus those with none when *include_unmatched*, grouped into :class:`NameGroup`. Groups
    on fewer than *min_lots* lots are dropped: a one-off is not yet a pattern. *skip* starts the scan
    that many names down the list. *progress* is called with ``(done, total)`` every thousand names.
    """
    groups = {}
    rows = name_counts(lots, scan or None, skip=skip)
    for scanned, row in enumerate(rows, start=1):
        if progress and scanned % 1000 == 0:
            progress(scanned, len(rows))
        name = row["lot_name"]
        key = group_key(name)
        if not key:
            continue  # nothing but counts and adjectives: "3 bags", "assorted"
        found, source = suggest_species(name, use_llm=False, record=record)
        if len(found) == 1:
            continue  # the automatic pass already owns this one
        if not found and not include_unmatched:
            continue
        fingerprint = (key, tuple(sorted(species.pk for species in found)))
        group = groups.get(fingerprint)
        if group is None:
            group = groups[fingerprint] = NameGroup(key, found, source)
        group.add(name, row["count"], row["bred"])
    ranked = sorted(groups.values(), key=lambda group: (-group.lots, group.key))
    ranked = [group for group in ranked if group.lots >= min_lots]
    return ranked[:limit] if limit else ranked
