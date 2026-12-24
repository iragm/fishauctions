"""Old scientific names: the FishBase import, matching by them, the "formerly" window and the duplicate read."""

import datetime
import tempfile
from io import StringIO
from pathlib import Path
from unittest import mock

from django.utils import timezone

from auctions import aquarium_species, species_synonyms
from auctions.management.commands.import_fishbase import Command
from auctions.models import FORMERLY_SHOWN_YEARS, Species, SpeciesCommonName, SpeciesSearchCache, SpeciesSynonym
from auctions.species_matching import _shortlist, exact_matches, keywords, normalize, search_matches, suggest_species
from auctions.test_mcp_admin import AdminEndpointCase
from auctions.test_species import make_species
from auctions.tests import StandardTestCase

#: Rows shaped like FishBase's synonyms.parquet (columns SpecCode, SynGenus, SynSpecies, Status, TaxonLevel,
#: Misspelling), trimmed to what the importer reads.
FIXTURE = [
    {
        "SpecCode": 1,
        "SynGenus": "Pelvicachromis",
        "SynSpecies": "taeniatus",
        "Status": "synonym",
        "TaxonLevel": "Species",
        "Misspelling": 0,
    },
    # Not taken: a misapplied name, a misspelling, an accepted name, a subspecies, a code we don't hold.
    {
        "SpecCode": 1,
        "SynGenus": "Pelvi",
        "SynSpecies": "applied",
        "Status": "misapplied name",
        "TaxonLevel": "Species",
        "Misspelling": 0,
    },
    {
        "SpecCode": 1,
        "SynGenus": "Pelvicachromis",
        "SynSpecies": "taenatus",
        "Status": "synonym",
        "TaxonLevel": "Species",
        "Misspelling": 1,
    },
    {
        "SpecCode": 1,
        "SynGenus": "Pelvicachromis",
        "SynSpecies": "pulcher",
        "Status": "accepted name",
        "TaxonLevel": "Species",
        "Misspelling": 0,
    },
    {
        "SpecCode": 1,
        "SynGenus": "Pelvicachromis",
        "SynSpecies": "sub",
        "Status": "synonym",
        "TaxonLevel": "Subspecies",
        "Misspelling": 0,
    },
    {
        "SpecCode": 99,
        "SynGenus": "Nowhere",
        "SynSpecies": "fish",
        "Status": "synonym",
        "TaxonLevel": "Species",
        "Misspelling": 0,
    },
    {
        "SpecCode": 2,
        "SynGenus": "Gymnocorymbus",
        "SynSpecies": "ternetzi",
        "Status": "synonym",
        "TaxonLevel": "Species",
        "Misspelling": 0,
    },
]


class SynonymImportTests(StandardTestCase):
    def setUp(self):
        super().setUp()
        self.pulcher = make_species("Pelvicachromis", "pulcher", "Kribensis", speccode=1)
        self.tetra = make_species("Gymnocorymbus", "thayeri", "Black skirt tetra", speccode=2)

    def test_only_synonyms_of_a_valid_species_are_taken(self):
        rows = species_synonyms.synonym_rows(FIXTURE)
        self.assertEqual(rows, [(1, "Pelvicachromis taeniatus"), (99, "Nowhere fish"), (2, "Gymnocorymbus ternetzi")])

    def test_import_stores_names_against_the_species_and_skips_unknown_codes(self):
        added, renamed = species_synonyms.import_fishbase_synonyms(species_synonyms.synonym_rows(FIXTURE))
        self.assertEqual((added, renamed), (2, 0))
        self.assertEqual(list(self.pulcher.synonyms.values_list("name", flat=True)), ["Pelvicachromis taeniatus"])
        self.assertIsNone(self.pulcher.synonyms.get().renamed_on)
        # Re-running adds nothing.
        self.assertEqual(species_synonyms.import_fishbase_synonyms(species_synonyms.synonym_rows(FIXTURE)), (0, 0))

    def test_a_name_still_on_the_list_as_its_own_species_is_a_rename_found_today(self):
        old = make_species("Gymnocorymbus", "ternetzi", "Black tetra", source="admin")
        added, renamed = species_synonyms.import_fishbase_synonyms(species_synonyms.synonym_rows(FIXTURE))
        self.assertEqual((added, renamed), (2, 1))
        synonym = SpeciesSynonym.objects.get(species=self.tetra)
        self.assertEqual(synonym.renamed_on, timezone.localdate())
        self.assertTrue(Species.objects.filter(pk=old.pk).exists(), "the old row is left for an admin to merge")

    def test_a_homonym_that_is_still_another_species_valid_name_is_not_an_old_name(self):
        # FishBase lists the same binomial by another author as a synonym of species 2, while species 3 is
        # still validly called that. An earlier run stored it.
        valid = make_species("Gymnocorymbus", "ternetzi", "Black tetra", speccode=3)
        species_synonyms.record(self.tetra, "Gymnocorymbus ternetzi", "fishbase")
        cached = SpeciesSearchCache.objects.create(search_text="gymnocorymbus ternetzi long fin", species=self.tetra)
        # A SeaLifeBase row's old name is never weighed against FishBase's numbers.
        shrimp = make_species("Neocaridina", "davidi", "Cherry shrimp", speccode=2, source="sealifebase")
        species_synonyms.record(shrimp, "Gymnocorymbus ternetzi", "fishbase")
        accepted = {"pelvicachromis pulcher": 1, "gymnocorymbus thayeri": 2, "gymnocorymbus ternetzi": 3}
        rows = species_synonyms.synonym_rows(FIXTURE)
        added, renamed = species_synonyms.import_fishbase_synonyms(rows, accepted=accepted)
        self.assertEqual((added, renamed), (1, 0))
        self.assertFalse(SpeciesSynonym.objects.filter(species=self.tetra, source="fishbase").exists())
        self.assertFalse(SpeciesSearchCache.objects.filter(pk=cached.pk).exists())
        self.assertTrue(shrimp.synonyms.exists())
        self.assertEqual([species for species, _row in species_synonyms.current_species(valid)], [shrimp])
        self.assertNotIn(self.tetra.pk, [species.pk for species in exact_matches("Gymnocorymbus ternetzi")])

    def test_a_species_fishbase_renames_in_place_keeps_its_old_name(self):
        fields = {
            "genus": "Hyphessobrycon",
            "species": "thayeri",
            "common_name": "Black skirt tetra",
            "freshwater": True,
            "brackish": False,
            "saltwater": False,
            "family": "",
            "order": "",
            "aquarium_use": "",
            "source": "fishbase",
        }
        Command(stdout=StringIO())._save({2: fields}, {}, "fishbase")
        synonym = SpeciesSynonym.objects.get(species=self.tetra)
        self.assertEqual(synonym.name, "Gymnocorymbus thayeri")
        self.assertEqual(synonym.renamed_on, timezone.localdate())
        self.assertEqual([species.pk for species in exact_matches("Gymnocorymbus thayeri")], [self.tetra.pk])

    def test_the_curated_formerly_column_maps_an_old_name(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "list.csv"
            path.write_text(
                "scientific_name,variety,common_names,family,order,kind,habitat,formerly\n"
                "Pelvicachromis pulcher,,,,,,,Pelvicachromis kribensis|Pelvi old\n",
                encoding="utf-8",
            )
            result = aquarium_species.load(path)
        self.assertEqual(result.formerly, 2)
        self.assertEqual(self.pulcher.synonyms.filter(source="curated", renamed_on=timezone.localdate()).count(), 2)


class RenameInPlaceTests(StandardTestCase):
    """FishBase renames a fish between snapshots: its strains, the curated CSV and the matcher follow."""

    FIELDS = {
        "genus": "Hoplisoma",
        "species": "sterbai",
        "common_name": "Sterba's cory",
        "freshwater": True,
        "brackish": False,
        "saltwater": False,
        "family": "",
        "order": "",
        "aquarium_use": "",
        "source": "fishbase",
    }

    def setUp(self):
        super().setUp()
        self.sterbai = make_species("Corydoras", "sterbai", "Sterba's cory", speccode=7)
        self.albino = Species.objects.create(
            genus="Corydoras", species="sterbai", variety="Albino", parent=self.sterbai, source="aquarium"
        )
        # The new name was remembered as no species before the list knew it.
        SpeciesSearchCache.objects.create(search_text="hoplisoma sterbai", species=None, source="llm")
        Command(stdout=StringIO())._save({7: dict(self.FIELDS)}, {}, "fishbase")
        self.sterbai.refresh_from_db()

    def test_strains_follow_and_show_their_parents_old_name(self):
        self.albino.refresh_from_db()
        self.assertEqual(self.albino.scientific_name, "Hoplisoma sterbai")
        self.assertEqual(self.albino.formerly_line, "formerly Corydoras sterbai")
        self.assertFalse(self.albino.synonyms.exists(), "a strain is never what an old name is now called")

    def test_a_remembered_no_for_the_new_name_is_forgotten(self):
        self.assertFalse(SpeciesSearchCache.objects.filter(search_text="hoplisoma sterbai").exists())

    def test_the_curated_list_still_finds_its_rows_under_the_old_name(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "list.csv"
            path.write_text(
                "scientific_name,variety,common_names,family,order,kind,habitat\n"
                "Corydoras sterbai,Albino,albino sterbai,,,fish,fresh\n"
                "Corydoras sterbai,,sterbai cory,,,,\n",
                encoding="utf-8",
            )
            result = aquarium_species.load(path)
        self.assertEqual(result.skipped, [])
        self.assertEqual(result.renamed, 2)
        self.assertEqual(Species.objects.exclude(variety="").count(), 1, "no second albino strain")
        self.assertTrue(SpeciesCommonName.objects.filter(species=self.sterbai, name="sterbai cory").exists())

    def test_an_old_name_inside_a_longer_lot_name_still_matches(self):
        self.assertEqual(search_matches("Corydoras sterbai juveniles x6"), [self.sterbai])
        text = "Corydoras sterbai juveniles"
        shortlist = _shortlist(set(keywords(text)), normalize(text))
        self.assertIn(self.sterbai.pk, [species.pk for species in shortlist])

    def test_an_epithet_respelt_in_the_same_genus_still_matches(self):
        panda = make_species("Hoplisoma", "pandum", "Panda cory")
        SpeciesSynonym.objects.create(species=panda, name="Hoplisoma panda", source="fishbase")
        self.assertEqual(search_matches("Hoplisoma panda juveniles"), [panda])

    def test_the_lot_form_lookup_reads_an_old_name_as_listed(self):
        self.assertEqual(suggest_species("Corydoras sterbai juveniles", use_llm=False)[0], [self.sterbai])

    def test_a_strain_an_earlier_import_left_under_the_old_name_is_found_not_added(self):
        Species.objects.filter(pk=self.albino.pk).update(genus="Corydoras", scientific_name="Corydoras sterbai")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "list.csv"
            path.write_text(
                "scientific_name,variety,common_names,family,order,kind,habitat\n"
                "Corydoras sterbai,Albino,albino sterbai,,,fish,fresh\n",
                encoding="utf-8",
            )
            aquarium_species.load(path)
        self.assertEqual(list(Species.objects.exclude(variety="").values_list("pk", flat=True)), [self.albino.pk])

    def test_a_moved_strain_is_found_while_another_row_keeps_the_old_name(self):
        make_species("Corydoras", "sterbai", "Old row", source="admin")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "list.csv"
            path.write_text(
                "scientific_name,variety,common_names,family,order,kind,habitat\n"
                "Corydoras sterbai,Albino,albino sterbai,,,fish,fresh\n",
                encoding="utf-8",
            )
            aquarium_species.load(path)
        self.assertEqual(list(Species.objects.exclude(variety="").values_list("pk", flat=True)), [self.albino.pk])
        self.albino.refresh_from_db()
        self.assertEqual(self.albino.parent, self.sterbai)

    def test_a_species_still_listed_under_the_old_name_answers_first(self):
        old = make_species("Corydoras", "sterbai", "Old row", source="admin")
        self.assertEqual(search_matches("Corydoras sterbai juveniles"), [old])


class UnattendedImportTests(StandardTestCase):
    def test_only_one_import_runs_at_a_time(self):
        from django.core.cache import cache
        from django.core.management import CommandError, call_command

        from auctions.management.commands import import_fishbase

        cache.set(import_fishbase.RUNNING_KEY, "earlier", 60)
        try:
            with self.assertRaises(CommandError):
                call_command("import_fishbase", "--only-curated", stdout=StringIO())
        finally:
            cache.delete(import_fishbase.RUNNING_KEY)

    def test_a_rerun_of_the_same_task_takes_its_lock_back(self):
        from django.core.cache import cache
        from django.core.management import CommandError, call_command

        from auctions.management.commands import import_fishbase

        # A worker killed mid-run left its lock; the redelivered task carries the same id.
        cache.set(import_fishbase.RUNNING_KEY, "2026-12-23T15:36:34 task-1", 60)
        try:
            with mock.patch.object(Command, "_handle") as ran:
                call_command("import_fishbase", "--only-curated", "--run-id", "task-1", stdout=StringIO())
            ran.assert_called_once()
            cache.set(import_fishbase.RUNNING_KEY, "2026-12-23T15:36:34 task-1", 60)
            with self.assertRaises(CommandError):
                call_command("import_fishbase", "--only-curated", "--run-id", "task-2", stdout=StringIO())
        finally:
            cache.delete(import_fishbase.RUNNING_KEY)

    def test_a_run_never_frees_a_lock_someone_else_holds(self):
        from django.core.cache import cache
        from django.core.management import call_command

        from auctions.management.commands import import_fishbase

        def taken_over(**options):
            cache.set(import_fishbase.RUNNING_KEY, "later other-run", 60)

        try:
            with mock.patch.object(Command, "_handle", side_effect=taken_over):
                call_command("import_fishbase", "--only-curated", stdout=StringIO())
            self.assertEqual(cache.get(import_fishbase.RUNNING_KEY), "later other-run")
        finally:
            cache.delete(import_fishbase.RUNNING_KEY)

    def test_strict_fails_when_a_table_will_not_download(self):
        import httpx

        command = Command(stdout=StringIO())
        command.strict = True
        with mock.patch.object(Command, "_read", side_effect=httpx.ConnectError("down")):
            with self.assertRaises(httpx.HTTPError):
                command._families(None, "v1", "fb")

    def test_strict_refuses_a_snapshot_missing_a_column(self):
        from django.core.management import CommandError

        command = Command(stdout=StringIO())
        command.strict = True
        table = mock.Mock(column_names=["SpecCode"], num_rows=1)
        with self.assertRaises(CommandError):
            command._column(table, "Genus")

    def test_an_older_snapshot_than_the_one_loaded_is_refused(self):
        from django.core.management import CommandError, call_command

        from auctions.management.commands import import_fishbase
        from auctions.models import ChunkedJobState

        ChunkedJobState.objects.create(name=import_fishbase.LOADED_JOB, cursor=2701)
        self.assertEqual(import_fishbase.loaded_snapshot(), "v27.01")
        with self.assertRaises(CommandError):
            call_command("import_fishbase", "--snapshot", "v26.06", stdout=StringIO())

    def test_latest_falls_back_when_the_mirror_cannot_be_listed(self):
        from auctions.fishbase import FISHBASE_VERSION
        from auctions.management.commands import import_fishbase

        command = Command(stdout=StringIO(), stderr=StringIO())
        with mock.patch.object(import_fishbase, "available_versions", side_effect=OSError("down")):
            self.assertEqual(command._snapshot("latest"), FISHBASE_VERSION)
        with mock.patch.object(import_fishbase, "available_versions", return_value=[]):
            self.assertEqual(command._snapshot("latest"), FISHBASE_VERSION)
        with mock.patch.object(import_fishbase, "available_versions", return_value=["v26.06", "v27.01"]):
            self.assertEqual(command._snapshot("latest"), "v27.01")

    def test_a_row_merged_away_while_it_runs_is_not_brought_back(self):
        gone = make_species("Gymnocorymbus", "ternetzi", "Black tetra", speccode=3)
        stale = Species.objects.get(pk=gone.pk)
        Species.objects.filter(pk=gone.pk).delete()
        fields = {"genus": "Gymnocorymbus", "species": "ternetzi", "common_name": "Black widow tetra"}
        command = Command(stdout=StringIO())
        # The import read the row before a merge deleted it.
        with mock.patch.object(Command, "_existing", return_value={3: stale}):
            _created, updated = command._save({3: fields}, {}, "fishbase")
        self.assertEqual(updated, 0)
        self.assertFalse(Species.objects.filter(pk=gone.pk).exists())


class MatchingByOldNameTests(StandardTestCase):
    def setUp(self):
        super().setUp()
        self.pulcher = make_species("Pelvicachromis", "pulcher", "Kribensis")
        # Long ago, so it is never shown, but still matched.
        SpeciesSynonym.objects.create(species=self.pulcher, name="Pelvicachromis kribensis", source="fishbase")

    def test_an_old_scientific_name_resolves_to_the_current_species(self):
        self.assertEqual(exact_matches("Pelvicachromis kribensis"), [self.pulcher])
        self.assertEqual(exact_matches("  pelvicachromis  KRIBENSIS "), [self.pulcher])
        self.assertEqual(suggest_species("Pelvicachromis kribensis", use_llm=False)[0], [self.pulcher])

    def test_only_an_exact_old_name_matches(self):
        self.assertEqual(exact_matches("Pelvicachromis kribens"), [])

    def test_an_unapproved_species_is_not_reached_through_its_old_name(self):
        Species.objects.filter(pk=self.pulcher.pk).update(approved=False)
        self.assertEqual(exact_matches("Pelvicachromis kribensis"), [])

    def test_merging_keeps_the_losing_name_matching(self):
        loser = make_species("Pelvicachromis", "subocellatus", "Moliwe")
        self.pulcher.merge_duplicate(loser)
        self.assertEqual(exact_matches("Pelvicachromis subocellatus"), [self.pulcher])


class FormerlyDisplayTests(StandardTestCase):
    def setUp(self):
        super().setUp()
        self.species = make_species("Pelvicachromis", "pulcher", "Kribensis")
        self.today = timezone.localdate()

    def add(self, name, days_ago):
        return SpeciesSynonym.objects.create(
            species=self.species, name=name, renamed_on=self.today - datetime.timedelta(days=days_ago)
        )

    def test_shown_only_within_the_window(self):
        self.add("Recent name", 30)
        self.add("Old name", 365 * FORMERLY_SHOWN_YEARS + 10)
        SpeciesSynonym.objects.create(species=self.species, name="Never renamed here")
        self.assertEqual(self.species.formerly_names, ["Recent name"])
        self.assertEqual(self.species.formerly_line, "formerly Recent name")
        self.assertEqual(self.species.label_with_formerly, "Pelvicachromis pulcher (formerly Recent name)")

    def test_a_strain_shows_its_parents_old_name(self):
        self.add("Recent name", 5)
        strain = Species.objects.create(
            genus="Pelvicachromis", species="pulcher", variety="Albino", parent=self.species
        )
        self.assertEqual(strain.formerly_line, "formerly Recent name")

    def test_the_species_page_shows_it_and_stops_after_the_window(self):
        row = self.add("Recent name", 30)
        response = self.client.get(self.species.get_absolute_url())
        self.assertContains(response, "formerly Recent name")
        row.renamed_on = self.today - datetime.timedelta(days=365 * FORMERLY_SHOWN_YEARS + 10)
        row.save()
        response = self.client.get(self.species.get_absolute_url())
        self.assertNotContains(response, "formerly")

    def test_the_lot_page_shows_it(self):
        self.add("Recent name", 30)
        self.lot.species = self.species
        self.lot.lot_name = "Kribs"
        self.lot.save()
        response = self.client.get(self.lot.lot_link)
        self.assertContains(response, "formerly Recent name")


class RenamedDuplicatesReadTests(AdminEndpointCase):
    def setUp(self):
        super().setUp()
        self.current = make_species("Gymnocorymbus", "thayeri", "Black skirt tetra", speccode=2)
        self.old = make_species("Gymnocorymbus", "ternetzi", "Black tetra", source="admin")
        SpeciesSynonym.objects.create(
            species=self.current, name="Gymnocorymbus ternetzi", source="fishbase", renamed_on=timezone.localdate()
        )

    def test_lists_species_carrying_an_old_name_of_another_without_writing(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as captured:
            result = self.call("species_dashboard", {"section": "renamed"})
        self.assertFalse(result["isError"], result)
        writes = [
            query["sql"]
            for query in captured.captured_queries
            if query["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
            and "oauth2_provider" not in query["sql"]
            and "auctions_mcpcall" not in query["sql"]
        ]
        self.assertEqual(writes, [])
        data = result["structuredContent"]
        self.assertEqual(data["total"], 1)
        row = data["rows"][0]
        self.assertEqual(row["species"]["species_id"], self.old.pk)
        self.assertEqual(row["now_called"]["species_id"], self.current.pk)
        self.assertEqual(row["renamed_on"], timezone.localdate().isoformat())

    def test_kept_apart_leaves_the_list_and_stays_off_it_after_an_import(self):
        from auctions import species_admin

        self.assertEqual(species_admin.dismiss_duplicate(self.old), self.current)
        self.assertFalse(species_synonyms.renamed_duplicates().exists())
        rows = [(2, "Gymnocorymbus ternetzi")]
        self.assertEqual(species_synonyms.import_fishbase_synonyms(rows), (0, 0))
        self.assertFalse(species_synonyms.renamed_duplicates().exists())
        # The old name no longer answers with the current species, and "formerly" is left alone.
        self.assertEqual(exact_matches("Gymnocorymbus ternetzi"), [self.old])
        self.assertIsNotNone(SpeciesSynonym.objects.get(species=self.current).renamed_on)

    def test_only_the_renamed_row_keeps_apart_and_a_later_merge_undoes_it(self):
        from auctions import species_admin

        # The current species' own number touches nothing: it may be in other pairs.
        self.assertIsNone(species_admin.dismiss_duplicate(self.current))
        self.assertTrue(species_synonyms.renamed_duplicates().exists())
        cached = SpeciesSearchCache.objects.create(search_text="gymnocorymbus ternetzi pair", species=self.current)
        species_admin.dismiss_duplicate(self.old)
        self.assertFalse(SpeciesSearchCache.objects.filter(pk=cached.pk).exists())
        self.current.merge_duplicate(self.old)
        self.assertEqual(exact_matches("Gymnocorymbus ternetzi"), [self.current])

    def test_the_summary_counts_them_and_find_species_reaches_an_old_name(self):
        summary = self.call("species_dashboard", {})["structuredContent"]
        self.assertEqual(summary["renamed_duplicates"], 1)
        found = self.call("find_species", {"name": "ternetzi"})["structuredContent"]
        self.assertIn(self.current.pk, [row["species_id"] for row in found["rows"]])
