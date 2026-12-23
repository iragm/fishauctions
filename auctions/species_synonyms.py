"""Scientific names a species used to have: recording them, and reading them back.

Three writers share :func:`record`: the FishBase import (:func:`import_fishbase_synonyms`, plus a species
whose genus or epithet FishBase changed in place), the curated CSV's ``formerly`` column, and
:meth:`Species.merge_duplicate`. A name is kept for matching forever
(:func:`auctions.species_matching.exact_matches` reads it); ``SpeciesSynonym.renamed_on`` only decides how
long it is displayed as "formerly" (``FORMERLY_SHOWN_YEARS``).

:func:`renamed_duplicates` is the read behind the admin's "renamed" section: species rows that are still
on the list under a name science has since made a synonym of another row.
"""

from __future__ import annotations

from django.db import transaction
from django.db.models import Count, Exists, OuterRef, Q
from django.utils import timezone

from .models import Species, SpeciesSearchCache, SpeciesSynonym, normalize_species_name

#: FishBase's ``Status`` for a name that is a synonym of a valid species. "misapplied name" and
#: "ambiguous synonym" are deliberately not here: they don't say which species a name now belongs to.
FISHBASE_SYNONYM_STATUS = "synonym"

#: FishBase ``TaxonLevel`` values taken. Genus-level and subspecies synonyms are not species names.
FISHBASE_TAXON_LEVELS = ("Species",)


def record(species, name, source, *, renamed_on=None):
    """Attach *name* as an old name of *species*. Returns the row, and whether it is new.

    Never the species' own name, and never twice (an existing row keeps its date). A name that is also a
    live species row elsewhere is a rename the site has just learned of, so *renamed_on* is not needed
    from the caller there: pass ``renamed_on=timezone.localdate()`` when the rename itself is news.
    """
    key = normalize_species_name(name)
    if not key or key == normalize_species_name(species.scientific_name):
        return None, False
    row = SpeciesSynonym.objects.filter(species=species, name_normalized=key).first()
    if row:
        return row, False
    return SpeciesSynonym.objects.create(species=species, name=name[:255], source=source, renamed_on=renamed_on), True


def follow_rename(species, old_name, source):
    """After *species* was renamed in place from *old_name*: keep the old name, move its strains to the new
    genus and epithet (keeping theirs too), and forget remembered answers that put the new name anywhere
    else, so lots typed with it are looked up again. Returns how many strains moved."""
    record(species, old_name, source, renamed_on=timezone.localdate())
    SpeciesSynonym.objects.filter(
        species=species, name_normalized=normalize_species_name(species.scientific_name)
    ).delete()
    moved = 0
    for strain in species.varieties.all():
        if (strain.genus, strain.species) == (species.genus, species.species):
            continue
        strain.genus, strain.species = species.genus, species.species
        strain.save()
        moved += 1  # its parent's old name is what it shows and matches by
    SpeciesSearchCache.objects.exclude(species=species).filter(
        search_text=normalize_species_name(species.scientific_name)
    ).delete()
    return moved


def newer_names(name):
    """The scientific names of the nominal species *name* is an old name of."""
    return list(
        SpeciesSynonym.objects.filter(
            name_normalized=normalize_species_name(name),
            species__variety="",
            species__is_hybrid=False,
            kept_apart=False,
        )
        .order_by("species_id")
        .values_list("species__scientific_name", flat=True)
        .distinct()
    )


def current_name(name):
    """The scientific name a nominal species carries now for *name*: *name* itself while a species is
    called that, else the one species it is an old name of, else *name*. How the curated CSV keeps finding
    its rows after FishBase renames a fish."""
    if Species.objects.filter(scientific_name__iexact=name, variety="").exists():
        return name
    newer = newer_names(name)
    return newer[0] if len(newer) == 1 else name


def synonym_rows(table_rows):
    """``[(speccode, "Genus species"), ...]`` for the usable rows of FishBase's synonyms table, as dicts."""
    out = []
    seen = set()
    for row in table_rows:
        if (row.get("Status") or "").strip().lower() != FISHBASE_SYNONYM_STATUS:
            continue
        if row.get("TaxonLevel") not in FISHBASE_TAXON_LEVELS or row.get("Misspelling"):
            continue
        code = row.get("SpecCode")
        genus = (row.get("SynGenus") or "").replace("\x00", "").strip()
        epithet = (row.get("SynSpecies") or "").replace("\x00", "").strip()
        if not code or not genus or not epithet:
            continue
        key = (int(code), normalize_species_name(f"{genus} {epithet}"))
        if key in seen:
            continue
        seen.add(key)
        out.append((int(code), f"{genus} {epithet}"))
    return out


def import_fishbase_synonyms(rows, source="fishbase", today=None, accepted=None):
    """Store the ``(speccode, name)`` pairs from :func:`synonym_rows` against the species they name.

    A name some other nominal species row currently carries is a rename the site just found out about, so
    it gets ``renamed_on=today`` and the live row stays put for an admin to merge (see
    :func:`renamed_duplicates`). Re-runs touch nothing already stored. Returns ``(added, renamed)``.

    *accepted* is ``{normalized name: speccode}`` of every valid species in the same snapshot. FishBase
    lists a homonym (the same binomial by another author, e.g. Lamprologus ocellatus) as a synonym of one
    species while it is still the valid name of another; such a name is not an old name, so it is skipped
    here, and a FishBase old name stored by an earlier run that the snapshot now names a valid species by is
    removed.
    """
    today = today or timezone.localdate()
    accepted = accepted or {}
    if accepted:
        rows = [(code, name) for code, name in rows if accepted.get(normalize_species_name(name), code) == code]
        stored = SpeciesSynonym.objects.filter(source="fishbase", species__source=source).values_list(
            "pk", "name_normalized", "species_id", "species__speccode"
        )
        stale = [(pk, name, species) for pk, name, species, code in stored if accepted.get(name, code) != code]
        if stale:
            with transaction.atomic():
                # Answers reached through the homonym go too (a strain matches by its parent's old names), so
                # those lot names are looked up again.
                for _pk, name, species in stale:
                    SpeciesSearchCache.objects.filter(
                        Q(species_id=species) | Q(species__parent_id=species), search_text__contains=name
                    ).delete()
                SpeciesSynonym.objects.filter(pk__in=[pk for pk, _name, _species in stale]).delete()
    by_code = {species.speccode: species for species in Species.objects.filter(source=source, speccode__isnull=False)}
    live = {}
    for pk, name in Species.objects.filter(variety="", is_hybrid=False).values_list("pk", "scientific_name"):
        live.setdefault(normalize_species_name(name), set()).add(pk)
    added = renamed = 0
    for code, name in rows:
        species = by_code.get(code)
        if species is None:
            continue
        others = live.get(normalize_species_name(name), set()) - {species.pk}
        _, created = record(species, name, "fishbase", renamed_on=today if others else None)
        if created:
            added += 1
            renamed += bool(others)
    return added, renamed


def renamed_duplicates():
    """Live nominal species whose own scientific name is an old name of a different species, as a queryset
    annotated with ``lots``; pair each with :func:`current_species`. Candidates for ``merge_species``.
    Not a pair an admin kept apart (``kept_apart``, set by :func:`keep_apart`).
    """
    old_name = SpeciesSynonym.objects.filter(
        name=OuterRef("scientific_name"), species__variety="", kept_apart=False
    ).exclude(species=OuterRef("pk"))
    return (
        Species.objects.filter(variety="", is_hybrid=False)
        .exclude(scientific_name="")
        .filter(Exists(old_name))
        .annotate(lots=Count("lot"))
        .order_by("scientific_name", "pk")
    )


def keep_apart(species):
    """An admin's "a different fish" on a row of the renamed section: *species* carries a name that is an
    old name of another species. That old name stops answering with the other species (and remembered
    answers reached through it are forgotten), and the pair leaves :func:`renamed_duplicates`; "formerly"
    is untouched. Merging the two later clears it. Returns the other species."""
    if species.variety or species.is_hybrid or not species.scientific_name:
        return []
    rows = list(
        SpeciesSynonym.objects.filter(name=species.scientific_name, species__variety="", kept_apart=False)
        .exclude(species=species)
        .select_related("species")
    )
    with transaction.atomic():
        for row in rows:
            SpeciesSearchCache.objects.filter(
                Q(species_id=row.species_id) | Q(species__parent_id=row.species_id),
                search_text__contains=row.name_normalized,
            ).delete()
        SpeciesSynonym.objects.filter(pk__in=[row.pk for row in rows]).update(kept_apart=True)
    return [row.species for row in rows]


def current_species(species):
    """The ``(species, synonym)`` pairs saying what *species*' name is now called, newest rename first."""
    rows = (
        SpeciesSynonym.objects.filter(name=species.scientific_name, species__variety="", kept_apart=False)
        .exclude(species=species)
        .select_related("species")
        .order_by("-renamed_on", "pk")
    )
    return [(row.species, row) for row in rows]
