"""Load the species picklist from a pinned FishBase snapshot, plus the curated aquarium list.

    manage.py import_fishbase                 # FishBase plus the curated list
    manage.py import_fishbase --check-version # is there a newer snapshot?
    manage.py import_fishbase --dry-run       # parse and report, write nothing
    manage.py import_fishbase --databases slb # opt in to SeaLifeBase
    manage.py import_fishbase --purge slb     # delete rows from a source nothing points at

Reads ``species.parquet``, ``comnames.parquet``, ``families.parquet`` and ``synonyms.parquet`` (joined on SpecCode and
FamCode; :mod:`auctions.fishbase` says why the version is pinned). Known misspellings are dropped,
and rows are matched on (source, SpecCode) so a re-run updates in place.

Old scientific names: ``synonyms.parquet`` rows with ``Status == "synonym"`` become
:class:`~auctions.models.SpeciesSynonym`, and a species whose genus or epithet FishBase changed in place keeps its
old name the same way (:mod:`auctions.species_synonyms`).

Two idempotent passes follow, and can be run alone (``--only-categories``, ``--only-curated``): the
curated aquarium list (:mod:`auctions.aquarium_species`) and categories
(:mod:`auctions.species_categories`).

One more only matters the first time: legacy hand-typed ``Product`` rows, matched by scientific
name. Lots pointing at a match move onto the real row and the leftover is deleted; otherwise it
keeps genus and epithet so it still searches. ``--keep-legacy`` skips it.
"""

import io
import logging
import re

import httpx
from django.core.cache import cache
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, transaction
from django.db.models import Count
from django.utils import timezone

from auctions import aquarium_species, species_synonyms
from auctions.fishbase import DATABASES, DEFAULT_DATABASES, FISHBASE_VERSION, available_versions, parquet_url
from auctions.models import ChunkedJobState, Lot, Species, SpeciesCommonName, normalize_species_name
from auctions.species_categories import assign_categories

logger = logging.getLogger(__name__)

#: Held while an import runs, so a second (the monthly task, an approved proposal, a terminal) waits.
RUNNING_KEY = "import_fishbase:running"
RUNNING_SECONDS = 2 * 60 * 60
#: The snapshot the last full import loaded, kept as ``ChunkedJobState(name=LOADED_JOB).cursor`` (vYY.MM as
#: YYMM), in the database, since a flushed cache would forget it.
LOADED_JOB = "import_fishbase:loaded"


def _version_number(version):
    """``v26.06`` -> ``2606``; 0 for anything else."""
    match = re.fullmatch(r"v(\d{2})\.(\d{2})", version or "")
    return int(match.group(1) + match.group(2)) if match else 0


def loaded_snapshot():
    """The FishBase snapshot the last full import loaded, like ``v26.06``, or ``None``."""
    state = ChunkedJobState.objects.filter(name=LOADED_JOB).first()
    if not state or not state.cursor:
        return None
    return f"v{state.cursor // 100:02d}.{state.cursor % 100:02d}"


#: What Species.save() rebuilds from the fields an import sets.
DERIVED_FIELDS = {"scientific_name", "common_name_normalized", "trade_rank", "genus", "species", "variety"}

#: Only these become searchable names; FishBase's 300+ languages would bloat English search.
DEFAULT_LANGUAGES = ("English",)

#: Rows per bulk_create batch: fast, without blowing max_allowed_packet.
BATCH_SIZE = 2000


def _strip_nulls(value):
    """*value* as a clean string, without the null bytes MySQL rejects on insert."""
    if value is None:
        return ""
    return str(value).replace("\x00", "").strip()


class Command(BaseCommand):
    help = "Populate the Species table from a pinned FishBase snapshot"

    def add_arguments(self, parser):
        parser.add_argument(
            "--check-version",
            action="store_true",
            help="List the snapshots on the mirror and say whether the pinned one is current, then exit.",
        )
        # Not --version: Django's base command already owns that flag.
        parser.add_argument(
            "--snapshot",
            default=FISHBASE_VERSION,
            help=f"Snapshot to load (default: the pinned {FISHBASE_VERSION}; latest: the newest on the mirror).",
        )
        parser.add_argument(
            "--languages",
            default=",".join(DEFAULT_LANGUAGES),
            help="Comma-separated FishBase languages to import common names for.",
        )
        parser.add_argument(
            "--databases",
            default=",".join(DEFAULT_DATABASES),
            help=(
                "Which databases to load: fb (FishBase, fish) and/or slb (SeaLifeBase, marine "
                "invertebrates).  Default: fb.  SeaLifeBase is opt-in; see auctions/fishbase.py."
            ),
        )
        parser.add_argument("--dry-run", action="store_true", help="Parse and report, but write nothing.")
        parser.add_argument(
            "--run-id",
            default="",
            help="Who holds the one-import-at-a-time lock (the Celery task id), so a rerun of it can take it back.",
        )
        parser.add_argument(
            "--allow-older",
            action="store_true",
            help="Load a snapshot older than the one loaded last (it puts renamed species' old names back).",
        )
        parser.add_argument(
            "--strict",
            action="store_true",
            help="Fail instead of warning when a table can't be downloaded (for unattended runs).",
        )
        parser.add_argument("--limit", type=int, default=0, help="Only import this many species (for testing).")
        parser.add_argument(
            "--skip-curated",
            action="store_true",
            help="Don't load the curated aquarium list (plants, invertebrates, live foods, cultivars).",
        )
        parser.add_argument(
            "--only-curated",
            action="store_true",
            help="Load only the curated aquarium list, then stop.  No download.",
        )
        parser.add_argument(
            "--only-categories",
            action="store_true",
            help="Only re-map families and orders onto the site's categories, then stop.  No download.",
        )
        parser.add_argument(
            "--keep-legacy",
            action="store_true",
            help="Don't fold hand-added rows left over from the old Product table into the imported ones.",
        )
        parser.add_argument(
            "--only-legacy",
            action="store_true",
            help=(
                "Only report on (and, without --dry-run, fold in) hand-added species left over from "
                "the old Product table.  No download.  Run it with --dry-run first."
            ),
        )
        parser.add_argument(
            "--purge",
            default="",
            help=(
                "Delete every species from this source (fb/slb, or a source name) that no lot points at.  "
                "Use after turning SeaLifeBase off to get the 100k rows back out of the picker."
            ),
        )

    def handle(self, *args, **options):
        if options["check_version"]:
            self._check_version()
            return
        self.strict = options["strict"]
        # One import at a time: two would each add the same new SpecCodes. A task redelivered after its worker
        # was killed (a deploy) finds its own lock still held, and takes it back.
        run_id = options["run_id"]
        mark = f"{timezone.now().isoformat()} {run_id}".strip()
        if not cache.add(RUNNING_KEY, mark, RUNNING_SECONDS):
            held = cache.get(RUNNING_KEY) or ""
            if not (run_id and held.endswith(f" {run_id}")):
                message = f"An import has been running since {held.split(' ')[0]}; try again when it ends."
                raise CommandError(message)
            cache.set(RUNNING_KEY, mark, RUNNING_SECONDS)
        try:
            self._handle(**options)
        finally:
            # Only our own: a run that outlived its lock must not free one somebody else holds now.
            if cache.get(RUNNING_KEY) == mark:
                cache.delete(RUNNING_KEY)

    def _handle(self, **options):
        if options["purge"]:
            self._purge(options["purge"], dry_run=options["dry_run"])
            return
        if options["only_categories"]:
            self._assign_categories(dry_run=options["dry_run"])
            self._recompute_trade_ranks(dry_run=options["dry_run"])
            return
        if options["only_curated"]:
            self._load_curated(dry_run=options["dry_run"])
            self._assign_categories(dry_run=options["dry_run"])
            self._recompute_trade_ranks(dry_run=options["dry_run"])
            return
        if options["only_legacy"]:
            self._merge_legacy(dry_run=options["dry_run"])
            return

        try:
            import pyarrow.parquet as parquet
        except ImportError:
            message = (
                "pyarrow is needed to read the FishBase parquet files.  It is in requirements.in; "
                "run `pip install pyarrow` if this environment predates that."
            )
            if self.strict:
                raise CommandError(message) from None
            self.stderr.write(self.style.ERROR(message))
            return

        version = self._snapshot(options["snapshot"])
        loaded = loaded_snapshot()
        if loaded and _version_number(version) < _version_number(loaded) and not options["allow_older"]:
            message = f"{loaded} is loaded; {version} is older and would undo its renames. Pass --allow-older."
            raise CommandError(message)
        languages = {name.strip() for name in options["languages"].split(",") if name.strip()}
        databases = [name.strip() for name in options["databases"].split(",") if name.strip() in DATABASES]
        if not databases:
            self.stderr.write(self.style.ERROR(f"--databases must name at least one of: {', '.join(DATABASES)}"))
            return

        total_created = total_updated = 0
        for database in databases:
            self.stdout.write(
                f"Loading {DATABASES[database]} {version} (languages: {', '.join(sorted(languages)) or 'all'})"
            )
            families = self._families(parquet, version, database)
            species_table = self._read(parquet, "species", version, database)
            species_rows = self._species_rows(species_table, DATABASES[database], families, limit=options["limit"])
            self.stdout.write(f"  {len(species_rows)} species")

            comnames_table = self._read(parquet, "comnames", version, database)
            common_rows = self._common_name_rows(comnames_table, languages, set(species_rows))
            self.stdout.write(f"  {sum(len(names) for names in common_rows.values())} common names")

            synonyms = self._synonyms(parquet, version, database) if database == "fb" else []
            self.stdout.write(f"  {len(synonyms)} old scientific names")

            if options["dry_run"]:
                self.stdout.write(self.style.WARNING("Dry run — nothing written."))
                self._report_sample(species_rows, common_rows)
                continue

            created, updated = self._save(species_rows, common_rows, DATABASES[database])
            if synonyms:
                accepted = {
                    normalize_species_name(f"{row['genus']} {row['species']}"): code
                    for code, row in self._species_rows(species_table, DATABASES[database]).items()
                }
                added, renamed = species_synonyms.import_fishbase_synonyms(synonyms, accepted=accepted)
                self.stdout.write(f"  {added} old names added, {renamed} of them names a species row still carries")
            total_created += created
            total_updated += updated
        if options["dry_run"]:
            return
        self.stdout.write(self.style.SUCCESS(f"Done: {total_created} species added, {total_updated} updated."))
        if not options["skip_curated"]:
            self._load_curated(dry_run=False)
        if not options["keep_legacy"]:
            self._merge_legacy(dry_run=False)
        self._assign_categories(dry_run=False)
        self._recompute_trade_ranks(dry_run=False)
        if _version_number(version):
            ChunkedJobState.objects.update_or_create(
                name=LOADED_JOB, defaults={"cursor": _version_number(version), "finished": timezone.now()}
            )
        # Lumped or renamed species still listed under their old name: a person merges those, so say so where
        # site_health reads it.
        stale = species_synonyms.renamed_duplicates().count()
        if stale:
            logger.warning("%s species are still listed under an old name; species_dashboard renamed", stale)

    def _snapshot(self, asked):
        """The snapshot to load: *asked*, or for ``latest`` the newest on the mirror. If the listing can't be
        read, the newer of the one loaded last and the pin, so a mirror hiccup never stops the run."""
        if asked != "latest":
            return asked
        try:
            versions = available_versions()
        except Exception:  # a mirror that is down or answers oddly: fall back, below
            versions = []
        if versions:
            return versions[-1]
        fallback = max(filter(None, (loaded_snapshot(), FISHBASE_VERSION)), key=_version_number)
        self.stderr.write(self.style.WARNING(f"  couldn't list the mirror's snapshots; loading {fallback}"))
        return fallback

    def _load_curated(self, *, dry_run):
        """The plants, invertebrates, live foods and cultivars FishBase doesn't carry."""
        self.stdout.write(f"Loading the curated aquarium list ({aquarium_species.DATA_FILE.name})")
        result = aquarium_species.load(dry_run=dry_run)
        self.stdout.write(
            f"  {result.created} added, {result.updated} updated, {result.adopted} taught names only, "
            f"{result.common_names} common names added, {result.renamed} rows read under a species' newer name"
        )
        for skipped in result.skipped:
            self.stdout.write(self.style.WARNING(f"  skipped {skipped}"))
        if dry_run:
            self.stdout.write(self.style.WARNING("Dry run — nothing written."))

    def _recompute_trade_ranks(self, *, dry_run):
        """Rebuild the "does anybody keep this?" ranking the suggestions are ordered by."""
        self.stdout.write("Ranking species by whether the hobby keeps them")
        if dry_run:
            self.stdout.write(self.style.WARNING("Dry run — nothing written."))
            return
        changed = Species.recompute_trade_ranks()
        counts = {
            rank: Species.objects.filter(trade_rank=rank).count()
            for rank in (Species.TRADE_RANK_SPECIES, Species.TRADE_RANK_GENUS, Species.TRADE_RANK_NONE)
        }
        self.stdout.write(
            f"  {changed} updated — {counts[Species.TRADE_RANK_SPECIES]} in the hobby, "
            f"{counts[Species.TRADE_RANK_GENUS]} in a genus that is, "
            f"{counts[Species.TRADE_RANK_NONE]} neither"
        )

    def _assign_categories(self, *, dry_run):
        """Map family and order onto this site's Category rows."""
        self.stdout.write("Assigning categories from family and order")
        if dry_run:
            self.stdout.write(self.style.WARNING("Dry run — nothing written."))
            return
        changed, resolver = assign_categories()
        self.stdout.write(f"  {changed} species categorised")
        # The whole mapping, not just failures: an unexpected match is the interesting bug.
        for hint, category in resolver.report():
            self.stdout.write(f"    {hint:<26} -> {category.name if category else '—'}")
        counts = {
            row["category__name"] or "—": row["n"]
            for row in Species.objects.values("category__name").annotate(n=Count("pk")).order_by("-n")
        }
        self.stdout.write("  species per category: " + ", ".join(f"{name} {n}" for name, n in counts.items()))
        if resolver.unmatched_hints:
            self.stdout.write(
                self.style.WARNING(
                    "  no category on this site matches: "
                    + ", ".join(resolver.unmatched_hints)
                    + " (add one, or add its name to CATEGORY_CANDIDATES in species_categories.py)"
                )
            )

    def _merge_legacy(self, *, dry_run=False):
        """Fold old hand-typed ``Product`` rows (``source="manual"``, no SpecCode) into the imported list.

        Matched on scientific name only; anything else is left alone with genus and epithet split out so it
        turns up in a search.
        """
        legacy = list(Species.objects.filter(source="manual", speccode__isnull=True))
        if not legacy:
            return
        self.stdout.write(f"Folding in {len(legacy)} hand-added species")
        merged = repaired = 0
        for species in legacy:
            name = (species.scientific_name or "").strip()
            replacement = (
                Species.objects.filter(scientific_name__iexact=name, variety="")
                .exclude(pk=species.pk)
                .exclude(source="manual")
                .order_by("source")
                .first()
                if name
                else None
            )
            if replacement:
                lot_count = Lot.objects.filter(species=species).count()
                self.stdout.write(f"  merge {name or species.pk!r} -> {replacement.label} ({lot_count} lots)")
                if not dry_run:
                    Lot.objects.filter(species=species).update(species=replacement)
                    species.delete()
                merged += 1
                continue
            # Split so it's searchable: species_matching indexes on the genus column.
            if name and not species.genus:
                parts = re.split(r"\s+", name)
                species.genus = parts[0][:100]
                species.species = " ".join(parts[1:])[:150]
                if not dry_run:
                    species.save()
                repaired += 1
        self.stdout.write(f"  {merged} merged into imported species, {repaired} kept and split into genus + epithet")
        if dry_run:
            self.stdout.write(self.style.WARNING("Dry run — nothing written."))

    def _purge(self, source, *, dry_run):
        """Delete every unused species from one source; lots keep whatever they point at."""
        source = DATABASES.get(source, source)
        queryset = Species.objects.filter(source=source)
        total = queryset.count()
        if not total:
            self.stdout.write(f"No species with source={source}.")
            return
        in_use = set(Lot.objects.filter(species__source=source).values_list("species_id", flat=True).distinct())
        # A parent with children counts as in use, since a variety cascades with it.
        in_use |= set(Species.objects.filter(parent__source=source).values_list("parent_id", flat=True).distinct())
        removable_pks = list(queryset.exclude(pk__in=in_use).values_list("pk", flat=True))
        self.stdout.write(
            f"{source}: {total} species, {total - len(removable_pks)} in use, {len(removable_pks)} to delete"
        )
        if dry_run:
            self.stdout.write(self.style.WARNING("Dry run — nothing written."))
            return
        # In batches: one delete() over 100k species pulls every related row into memory.
        for index in range(0, len(removable_pks), BATCH_SIZE):
            batch = removable_pks[index : index + BATCH_SIZE]
            SpeciesCommonName.objects.filter(species_id__in=batch).delete()
            Species.objects.filter(pk__in=batch).delete()
        self.stdout.write(self.style.SUCCESS(f"Deleted {len(removable_pks)} species and their common names."))

    def _check_version(self):
        # FishBase and SeaLifeBase share a version, so checking one tells whether the pin is stale.
        versions = available_versions()
        newest = versions[-1] if versions else "?"
        self.stdout.write(f"Snapshots on the mirror: {', '.join(versions)}")
        self.stdout.write(f"Pinned in auctions/fishbase.py: {FISHBASE_VERSION}")
        if newest != FISHBASE_VERSION:
            self.stdout.write(
                self.style.WARNING(
                    f"{newest} is newer.  The monthly task loads it (--snapshot latest); bump FISHBASE_VERSION "
                    "to make it the default for manual runs and tests."
                )
            )
        else:
            self.stdout.write(self.style.SUCCESS("Up to date."))

    def _read(self, parquet, table, version, database):
        """Download one parquet file into memory and return it as a pyarrow Table."""
        url = parquet_url(table, version, database)
        self.stdout.write(f"  fetching {url}")
        with httpx.Client(timeout=300, follow_redirects=True) as client:
            response = client.get(url)
            response.raise_for_status()
        return parquet.read_table(io.BytesIO(response.content))

    def _column(self, table, name):
        """A column as a Python list, or a list of Nones when the snapshot doesn't carry it: an error under
        ``--strict``, where nobody would notice a renamed column blanking every row."""
        if name not in table.column_names:
            if getattr(self, "strict", False):
                message = f"This snapshot has no {name} column; the import would blank it on every row."
                raise CommandError(message)
            return [None] * table.num_rows
        return table.column(name).to_pylist()

    def _families(self, parquet, version, database):
        """``{famcode: (family, order)}``; a snapshot without it leaves family and order blank."""
        try:
            table = self._read(parquet, "families", version, database)
        except httpx.HTTPError:
            if self.strict:
                raise
            self.stdout.write(self.style.WARNING("  no families table in this snapshot; family/order left blank"))
            return {}
        codes = self._column(table, "FamCode")
        families = self._column(table, "Family")
        orders = self._column(table, "Order")
        rows = {}
        for index, code in enumerate(codes):
            if code is None:
                continue
            rows[int(code)] = (_strip_nulls(families[index])[:100], _strip_nulls(orders[index])[:100])
        self.stdout.write(f"  {len(rows)} families")
        return rows

    def _synonyms(self, parquet, version, database):
        """``[(speccode, "Genus species")]`` of old names; a snapshot without the table has none."""
        try:
            table = self._read(parquet, "synonyms", version, database)
        except httpx.HTTPError:
            if self.strict:
                raise
            self.stdout.write(self.style.WARNING("  no synonyms table in this snapshot; old names not recorded"))
            return []
        columns = ("SpecCode", "SynGenus", "SynSpecies", "Status", "TaxonLevel", "Misspelling")
        data = {name: self._column(table, name) for name in columns}
        rows = [dict(zip(columns, values, strict=True)) for values in zip(*data.values(), strict=True)]
        return species_synonyms.synonym_rows(rows)

    def _species_rows(self, table, source, families=None, limit=0):
        """``{speccode: {...field values...}}`` for every usable species row."""
        families = families or {}
        codes = self._column(table, "SpecCode")
        genera = self._column(table, "Genus")
        species = self._column(table, "Species")
        fbnames = self._column(table, "FBname")
        fresh = self._column(table, "Fresh")
        brack = self._column(table, "Brack")
        salt = self._column(table, "Saltwater")
        famcodes = self._column(table, "FamCode")
        aquarium = self._column(table, "Aquarium")
        rows = {}
        for index, code in enumerate(codes):
            genus = _strip_nulls(genera[index])
            epithet = _strip_nulls(species[index])
            if code is None or not genus:
                continue
            famcode = famcodes[index]
            family, order = families.get(int(famcode), ("", "")) if famcode is not None else ("", "")
            rows[int(code)] = {
                "genus": genus[:100],
                "species": epithet[:150],
                "common_name": _strip_nulls(fbnames[index])[:255],
                "freshwater": bool(fresh[index]),  # FishBase stores these as -1/0
                "brackish": bool(brack[index]),
                "saltwater": bool(salt[index]),
                "family": family,
                "order": order,
                # Free text, interpreted by Species.AQUARIUM_TRADE_VALUES rather than made a
                # boolean here.
                "aquarium_use": _strip_nulls(aquarium[index])[:30],
                "source": source,
            }
            if limit and len(rows) >= limit:
                break
        return rows

    def _common_name_rows(self, table, languages, known_codes):
        """``{speccode: [(name, language, is_preferred), ...]}``, misspellings dropped."""
        names = self._column(table, "ComName")
        langs = self._column(table, "Language")
        codes = self._column(table, "SpecCode")
        preferred = self._column(table, "PreferredName")
        misspellings = self._column(table, "Misspelling")
        rows = {}
        seen = set()
        for index, code in enumerate(codes):
            if code is None or int(code) not in known_codes:
                continue
            if misspellings[index]:
                continue
            language = _strip_nulls(langs[index])
            if languages and language not in languages:
                continue
            name = _strip_nulls(names[index])
            if not name:
                continue
            key = (int(code), name.lower())  # dedupe: FishBase repeats names across sources
            if key in seen:
                continue
            seen.add(key)
            rows.setdefault(int(code), []).append((name[:255], language[:50], bool(preferred[index])))
        return rows

    def _report_sample(self, species_rows, common_rows):
        for code in list(species_rows)[:5]:
            row = species_rows[code]
            names = ", ".join(name for name, _, _ in common_rows.get(code, [])[:4])
            self.stdout.write(f"  {row['genus']} {row['species']} — {names or 'no common names'}")

    @staticmethod
    def _existing(source):
        """``{speccode: species}`` for the rows this source already has."""
        return {species.speccode: species for species in Species.objects.filter(source=source, speccode__isnull=False)}

    @transaction.atomic
    def _save(self, species_rows, common_rows, source):
        """Upsert species by (source, SpecCode), then replace their common names wholesale.

        Keyed on the source as well as the code because FishBase and SeaLifeBase both number from 1, so
        matching on SpecCode alone would make the second import overwrite tens of thousands of rows.

        Replacing the names keeps a re-import from accumulating names the source has removed, and the whole
        set for one species is a handful of rows.
        """
        existing = self._existing(source)
        created = updated = 0
        to_create = []
        for code, fields in species_rows.items():
            species = existing.get(code)
            if species is None:
                to_create.append(Species(speccode=code, scientific_name="", **fields))
                created += 1
                continue
            changed = set()
            old_name = species.scientific_name
            for field, value in fields.items():
                if getattr(species, field) != value:
                    setattr(species, field, value)
                    changed.add(field)
            if changed:
                # Not bulk_update: save() rebuilds scientific_name from genus and species. Only the columns
                # FishBase owns, so an admin's edit or merge made while this runs is neither undone nor
                # brought back: a row merged away meanwhile is skipped.
                try:
                    with transaction.atomic():  # a savepoint, so the miss doesn't spoil the whole import
                        species.save(update_fields=changed | DERIVED_FIELDS)
                except DatabaseError:
                    continue
                updated += 1
                if old_name and old_name != species.scientific_name and not species.variety:
                    # FishBase renamed it in place: keep the old name for matching, show it for a while, and
                    # take the strains along, or the curated list would add them again under the new name.
                    species_synonyms.follow_rename(species, old_name, "fishbase")
        for index in range(0, len(to_create), BATCH_SIZE):
            batch = to_create[index : index + BATCH_SIZE]
            for species in batch:
                # bulk_create skips save(), so build the denormalised columns here.
                species.scientific_name = " ".join(part for part in (species.genus, species.species) if part)
                species.common_name_normalized = normalize_species_name(species.common_name)
            Species.objects.bulk_create(batch, batch_size=BATCH_SIZE)

        by_code = {
            species.speccode: species for species in Species.objects.filter(source=source, speccode__in=species_rows)
        }
        # Replace this snapshot's names and only this snapshot's names. The ``source=source`` is why
        # SpeciesCommonName has a source column: without it, no hobby name could be added to a
        # FishBase species and survive a re-import -- FishBase files Labidochromis caeruleus under
        # "Blue streak hap", so "yellow lab" has to be ours.
        SpeciesCommonName.objects.filter(
            source=source, species__source=source, species__speccode__in=list(common_rows)
        ).delete()
        common_objects = []
        for code, names in common_rows.items():
            species = by_code.get(code)
            if not species:
                continue
            for name, language, is_preferred in names:
                common_objects.append(
                    SpeciesCommonName(
                        species=species,
                        name=name,
                        # bulk_create skips save(), and this column is what every lookup matches on.
                        name_normalized=normalize_species_name(name),
                        language=language,
                        is_preferred=is_preferred,
                        source=source,
                    )
                )
        SpeciesCommonName.objects.bulk_create(common_objects, batch_size=BATCH_SIZE)
        return created, updated
