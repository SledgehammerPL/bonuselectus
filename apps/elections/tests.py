"""Testy silnika Schulzego i cache wyników per okręg."""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from elections.admin import CandidacyBlockForm
from elections.models import (
    Ballot,
    CandidacyBlock,
    ElectionResultCache,
    ElectoralDistrict,
    Office,
    VoterProfile,
)
from elections.services.blocks import apply_block_transition, snapshot_block
from elections.services.compute_runner import compute_until_settled, drain_matrix
from elections.services.matrix_state import apply_ranking, matrix_from_rankings
from elections.services.results import (
    enqueue_matrix_delta,
    get_cached_result,
    invalidate_district_results,
    voters_who_voted_count,
)
from elections.services.schulze import (
    build_pairwise_matrix,
    compute_schulze,
    schulze_ranking,
    strongest_paths,
)
from geo.models import TerritorialLevel, TerritorialUnit


class SchulzeEngineTests(SimpleTestCase):
    def test_wikipedia_matrix_winner_e(self):
        ids = [1, 2, 3, 4, 5]
        wiki_d = {
            1: {1: 0, 2: 20, 3: 26, 4: 30, 5: 22},
            2: {1: 25, 2: 0, 3: 16, 4: 33, 5: 18},
            3: {1: 19, 2: 29, 3: 0, 4: 17, 5: 24},
            4: {1: 15, 2: 12, 3: 28, 4: 0, 5: 21},
            5: {1: 23, 2: 27, 3: 21, 4: 24, 5: 0},
        }
        p = strongest_paths(ids, wiki_d)
        first = {c: 0 for c in ids}
        ranking, winners, elected = schulze_ranking(ids, p, first, seats_count=1)
        self.assertEqual(elected, [5])
        self.assertEqual([r.candidate_id for r in ranking], [5, 1, 3, 2, 4])
        self.assertTrue(ranking[0].is_elected)
        self.assertFalse(ranking[1].is_elected)

    def test_multi_seat_elects_top_n(self):
        rankings = [[1, 2, 3, 4]] * 5 + [[2, 1, 3, 4]] * 2
        result = compute_schulze([1, 2, 3, 4], rankings, seats_count=2)
        self.assertEqual(len(result.elected), 2)
        self.assertTrue(all(r.is_elected for r in result.ranking if r.candidate_id in result.elected))
        self.assertEqual(result.seats_count, 2)

    def test_condorcet_winner_from_ballots(self):
        rankings = [[1, 2, 3]] * 3 + [[1, 3, 2]] * 2 + [[2, 1, 3]] * 1
        result = compute_schulze([1, 2, 3], rankings, seats_count=1)
        self.assertEqual(result.elected, [1])
        self.assertEqual(result.ballot_count, 6)

    def test_complete_tie(self):
        rankings = [[1, 2], [2, 1]]
        result = compute_schulze([1, 2], rankings, seats_count=1)
        self.assertEqual(len(result.elected), 1)
        # Remis na progu przy 1 mandacie i równych ścieżkach
        self.assertTrue(any(r.is_tied_at_threshold for r in result.ranking))

    def test_partial_ranking_beats_unranked(self):
        # Tylko kandydat 1 uporządkowany → bije 2 i 3; 2 vs 3 remis w tym głosie.
        from elections.services.schulze import build_pairwise_matrix

        d, first, n = build_pairwise_matrix([1, 2, 3], [[1]])
        self.assertEqual(n, 1)
        self.assertEqual(d[1][2], 1)
        self.assertEqual(d[1][3], 1)
        self.assertEqual(d[2][3], 0)
        self.assertEqual(d[3][2], 0)
        self.assertEqual(first[1], 1)

        result = compute_schulze([1, 2, 3], [[1], [1, 2]], seats_count=1)
        self.assertEqual(result.elected, [1])
        self.assertEqual(result.ballot_count, 2)

    def test_ballots_without_named_candidates_still_count(self):
        result = compute_schulze([], [[], []], seats_count=1)
        self.assertEqual(result.ballot_count, 2)
        self.assertEqual(result.elected, [])


class MatrixStateTests(SimpleTestCase):
    def test_incremental_matches_full_matrix(self):
        streams = [
            [[1], [1, 2], [2, 3], [3, 1, 2]],
            [[1, 2, 3], [3, 2, 1], [2]],
            [[5], [5, 1], [1, 5, 9], [9]],
        ]
        for rankings in streams:
            state = matrix_from_rankings(rankings)
            ids = sorted({cid for ranking in rankings for cid in ranking})
            full, first, count = build_pairwise_matrix(ids, rankings)
            self.assertEqual(state["ballot_count"], count)
            for cid in ids:
                self.assertEqual(state["first_prefs"][cid], first[cid])
                for other in ids:
                    self.assertEqual(state["pairwise"][cid][other], full[cid][other])

    def test_remove_and_change_match_rebuild(self):
        kept = [[1, 2], [3], [2, 3, 1]]
        state = matrix_from_rankings([[1, 3], *kept])
        apply_ranking(state, [1, 3], -1)
        rebuilt = matrix_from_rankings(kept)
        self.assertEqual(state["ballot_count"], rebuilt["ballot_count"])
        self.assertEqual(sorted(state["candidates"]), sorted(rebuilt["candidates"]))
        self.assertEqual(state["pairwise"], rebuilt["pairwise"])
        self.assertEqual(state["first_prefs"], rebuilt["first_prefs"])

        apply_ranking(state, [2, 3, 1], -1)
        apply_ranking(state, [1], +1)
        rebuilt = matrix_from_rankings([[1, 2], [3], [1]])
        self.assertEqual(state["pairwise"], rebuilt["pairwise"])
        self.assertEqual(state["first_prefs"], rebuilt["first_prefs"])
        self.assertEqual(state["times_ranked"], rebuilt["times_ranked"])

    def test_empty_ranking_counts_and_can_be_removed(self):
        state = matrix_from_rankings([[1, 2], []])
        self.assertEqual(state["ballot_count"], 2)
        self.assertEqual(state["pairwise"][1][2], 1)
        apply_ranking(state, [], -1)
        self.assertEqual(state["ballot_count"], 1)
        self.assertEqual(state["pairwise"][1][2], 1)


class ResultsCacheTests(TestCase):
    def setUp(self):
        self.unit = TerritorialUnit.objects.create(
            name="Polska",
            slug="test-polska",
            kind=TerritorialUnit.Kind.COUNTRY,
        )
        self.office = Office.objects.create(name="Test Office", slug="test-office")
        self.district = ElectoralDistrict.objects.create(
            office=self.office,
            name="Okręg testowy",
            slug="test-district",
            seats_count=1,
        )
        self.district.territorial_units.set([self.unit])

        User = get_user_model()

        self.c1 = User.objects.create_user(
            "voter_c1", password="x", first_name="Alpha", last_name="Jeden"
        )
        self.c2 = User.objects.create_user(
            "voter_c2", password="x", first_name="Beta", last_name="Dwa"
        )
        self.user = User.objects.create_user("balloter", password="x")

    def test_cache_reused_until_vote(self):
        payload1 = get_cached_result(self.district, recompute_if_stale=True)
        cache = ElectionResultCache.objects.get(district=self.district)
        self.assertFalse(cache.is_stale)
        self.assertTrue(cache.includes_all_votes)
        fp = cache.fingerprint

        payload2 = get_cached_result(self.district)
        cache.refresh_from_db()
        self.assertEqual(cache.fingerprint, fp)
        self.assertEqual(payload1["schulze"]["ballot_count"], payload2["schulze"]["ballot_count"])

        Ballot.objects.create(
            user=self.user,
            district=self.district,
            ranked_user_ids=[self.c1.pk, self.c2.pk],
        )
        invalidate_district_results(self.district)
        cache.refresh_from_db()
        self.assertTrue(cache.is_stale)
        self.assertEqual(cache.status, ElectionResultCache.Status.COMPUTING)
        self.assertGreater(cache.generation, cache.computed_generation)

        stale_payload = get_cached_result(self.district)
        self.assertEqual(stale_payload["schulze"]["ballot_count"], 0)

        payload3 = get_cached_result(self.district, recompute_if_stale=True)
        cache.refresh_from_db()
        self.assertTrue(cache.includes_all_votes)
        self.assertEqual(payload3["schulze"]["ballot_count"], 1)
        self.assertEqual(payload3["elected"][0]["user_id"], self.c1.pk)
        self.assertEqual(payload3["district"]["seats_count"], 1)

    def test_vote_during_paths_does_not_abort_them(self):
        get_cached_result(self.district, recompute_if_stale=True)
        User = get_user_model()
        other = User.objects.create_user("balloter_2", password="x")
        Ballot.objects.create(
            user=self.user,
            district=self.district,
            ranked_user_ids=[self.c1.pk, self.c2.pk],
        )
        enqueue_matrix_delta(self.district.pk, None, [self.c1.pk, self.c2.pk])
        calls = {"n": 0}

        def wrapped(ids, pairwise, should_abort=None, on_progress=None):
            calls["n"] += 1
            if calls["n"] == 1:
                Ballot.objects.create(
                    user=other,
                    district=self.district,
                    ranked_user_ids=[self.c2.pk],
                )
                enqueue_matrix_delta(self.district.pk, None, [self.c2.pk])
                drain_matrix(self.district.pk)
            return strongest_paths(
                ids, pairwise, should_abort=should_abort, on_progress=on_progress
            )

        with patch("elections.services.schulze.strongest_paths", side_effect=wrapped):
            compute_until_settled(self.district.pk)

        cache = ElectionResultCache.objects.get(district=self.district)
        self.assertEqual(calls["n"], 2)
        self.assertTrue(cache.includes_all_votes)
        self.assertEqual(cache.ballot_count, 2)
        self.assertEqual(cache.generation, cache.computed_generation)
        self.assertTrue(cache.live_state)
        self.assertTrue(cache.snapshot_state)

    def test_results_page_shows_compute_state(self):
        level = TerritorialLevel.objects.get(slug="country")
        country = TerritorialUnit.objects.create(
            name="Kraj testowy",
            slug="results-ui-kraj",
            kind=TerritorialUnit.Kind.COUNTRY,
        )
        office = Office.objects.create(
            name="Prezydent test",
            slug="results-ui-prezydent",
            results_visibility_level=level,
        )
        district = ElectoralDistrict.objects.create(
            office=office,
            name="Kraj",
            slug="results-ui-kraj-d",
            seats_count=1,
        )
        district.territorial_units.set([country])
        row = {
            "user_id": self.c1.pk,
            "name": "Alpha Jeden",
            "place": 1,
            "first_preferences": 1,
            "schulze_wins": 0,
            "is_elected": True,
            "is_tied_at_threshold": False,
            "status": "Wybrany",
            "birth_date": None,
            "municipality": None,
        }
        ElectionResultCache.objects.create(
            district=district,
            payload={
                "ranking": [row],
                "elected": [row],
                "remaining": [],
                "turnout": {"ballots": 1, "eligible_voters": 2, "percent": 50.0},
                "schulze": {"pairwise": {}, "candidate_ids": [], "ballot_count": 1},
                "user_labels": {},
                "district": {"seats_count": 1},
            },
            ballot_count=1,
            is_stale=True,
            status=ElectionResultCache.Status.COMPUTING,
            generation=2,
            computed_generation=1,
            computed_at=timezone.now(),
        )
        url = f"/results/?country={country.pk}&district={district.slug}"
        computing = self.client.get(url)
        self.assertContains(computing, "Ten wynik jest aktualnie obliczany.")
        self.assertContains(computing, "obliczanie")
        self.assertContains(computing, "Poniżej widać ostatni zakończony wynik.")
        self.assertContains(computing, "Alpha Jeden")

        ElectionResultCache.objects.filter(district=district).update(
            is_stale=False,
            status=ElectionResultCache.Status.READY,
            generation=2,
            computed_generation=2,
        )
        ready = self.client.get(url)
        self.assertContains(ready, "Te wyniki uwzględniają wszystkie głosy.")
        self.assertNotContains(ready, "Ten wynik jest aktualnie obliczany.")

    def test_results_page_canonicalizes_query(self):
        level = TerritorialLevel.objects.get(slug="country")
        country = TerritorialUnit.objects.create(
            name="Kraj kanoniczny",
            slug="results-canonical-kraj",
            kind=TerritorialUnit.Kind.COUNTRY,
        )
        office = Office.objects.create(
            name="Prezydent kanoniczny",
            slug="results-canonical-prezydent",
            results_visibility_level=level,
        )
        district = ElectoralDistrict.objects.create(
            office=office,
            name="Kraj",
            slug="prezydent-rp-kraj",
            seats_count=1,
        )
        district.territorial_units.set([country])
        canonical = f"/results/?country={country.pk}&district={district.slug}"
        href = (
            f"https://bonuselectus.org/results/?country={country.pk}"
            f"&amp;district={district.slug}"
        )

        page = self.client.get(canonical)
        self.assertContains(page, f'<link rel="canonical" href="{href}">')

        swapped = self.client.get(
            f"/results/?district={district.slug}&country={country.pk}"
        )
        self.assertRedirects(swapped, canonical, status_code=301)

        missing_district = self.client.get(f"/results/?country={country.pk}")
        self.assertRedirects(missing_district, canonical, status_code=301)

        empty_params = self.client.get(
            f"/results/?country={country.pk}&voivodeship=&district={district.slug}"
        )
        self.assertRedirects(empty_params, canonical, status_code=301)

        download = self.client.get(f"{canonical}&download=pairwise")
        self.assertEqual(download.status_code, 200)
        self.assertEqual(download["Content-Type"], "text/csv; charset=utf-8")
        self.assertEqual(download["X-Robots-Tag"], "noindex, nofollow")
        self.assertEqual(
            download["Link"],
            f'<https://bonuselectus.org{canonical}>; rel="canonical"',
        )

        messy_download = self.client.get(
            f"/results/?download=pairwise&district={district.slug}&country={country.pk}"
        )
        self.assertRedirects(
            messy_download, f"{canonical}&download=pairwise", status_code=301
        )


class ResultsDistrictPickerTests(TestCase):
    def setUp(self):
        country_level = TerritorialLevel.objects.get(slug="country")
        voi_level = TerritorialLevel.objects.get(slug="voivodeship")
        self.country = TerritorialUnit.objects.create(
            name="Polska picker",
            slug="results-picker-polska",
            kind=TerritorialUnit.Kind.COUNTRY,
        )
        self.voivodeship = TerritorialUnit.objects.create(
            name="Śląskie picker",
            slug="results-picker-slask",
            kind=TerritorialUnit.Kind.VOIVODESHIP,
            parent=self.country,
        )
        president = Office.objects.create(
            name="Prezydent picker",
            slug="results-picker-prezydent",
            results_visibility_level=country_level,
        )
        sejm = Office.objects.create(
            name="Sejm picker",
            slug="results-picker-sejm",
            results_visibility_level=voi_level,
        )
        self.country_district = ElectoralDistrict.objects.create(
            office=president,
            name="Kraj",
            slug="results-picker-prezydent-kraj",
            seats_count=1,
        )
        self.country_district.territorial_units.set([self.country])
        self.sejm_a = ElectoralDistrict.objects.create(
            office=sejm,
            name="Okręg A",
            slug="results-picker-sejm-a",
            seats_count=3,
        )
        self.sejm_b = ElectoralDistrict.objects.create(
            office=sejm,
            name="Okręg B",
            slug="results-picker-sejm-b",
            seats_count=4,
        )
        self.sejm_a.territorial_units.set([self.voivodeship])
        self.sejm_b.territorial_units.set([self.voivodeship])

    def test_multiple_districts_show_tiles_instead_of_sidebar(self):
        url = (
            f"/results/?country={self.country.pk}"
            f"&voivodeship={self.voivodeship.pk}"
        )
        page = self.client.get(url)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Wybierz wybory")
        self.assertContains(page, 'class="results-tile"')
        self.assertContains(page, "Okręg A")
        self.assertContains(page, "Okręg B")
        self.assertNotContains(page, "results-district-nav")
        self.assertNotContains(page, "Wybierz okręg, aby zobaczyć wynik Schulzego.")

        chosen = self.client.get(f"{url}&district={self.sejm_a.slug}")
        self.assertEqual(chosen.status_code, 200)
        self.assertContains(chosen, "results-district-nav")
        self.assertContains(chosen, "Okręg A")
        self.assertNotContains(chosen, 'class="results-tile"')


class PublicSeoTests(TestCase):
    def test_home_is_public_manifest_with_canonical(self):
        page = self.client.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Manifest")
        self.assertContains(
            page, '<link rel="canonical" href="https://bonuselectus.org/">'
        )

        old_manifest = self.client.get("/manifest/")
        self.assertRedirects(old_manifest, "/", status_code=301)

    def test_login_declares_canonical_and_noindex(self):
        page = self.client.get("/login/?next=/dashboard/")
        self.assertEqual(page.status_code, 200)
        self.assertContains(
            page, '<link rel="canonical" href="https://bonuselectus.org/login/">'
        )
        self.assertContains(page, '<meta name="robots" content="noindex,follow">')
        self.assertEqual(page.content.decode().count('rel="canonical"'), 1)

    def test_robots_and_sitemap(self):
        robots = self.client.get("/robots.txt")
        self.assertEqual(robots.status_code, 200)
        self.assertContains(robots, "Sitemap: https://bonuselectus.org/sitemap.xml")
        self.assertContains(robots, "Disallow: /dashboard/")

        sitemap = self.client.get("/sitemap.xml")
        self.assertEqual(sitemap.status_code, 200)
        self.assertContains(sitemap, "<loc>https://bonuselectus.org/</loc>")

    def test_django_site_uses_public_domain(self):
        from django.contrib.sites.models import Site

        site = Site.objects.get_current()
        self.assertEqual(site.domain, "bonuselectus.org")
        self.assertEqual(site.name, "Bonus Electus")

    @override_settings(
        DEBUG=False,
        ALLOWED_HOSTS=["bonuselectus.org", "www.bonuselectus.org", "testserver"],
    )
    def test_www_and_http_redirect_to_canonical_host(self):
        www = self.client.get(
            "/login/?next=/dashboard/",
            HTTP_HOST="www.bonuselectus.org",
            secure=True,
        )
        self.assertEqual(www.status_code, 301)
        self.assertEqual(
            www["Location"],
            "https://bonuselectus.org/login/?next=/dashboard/",
        )

        http = self.client.get("/", HTTP_HOST="bonuselectus.org")
        self.assertEqual(http.status_code, 301)
        self.assertEqual(http["Location"], "https://bonuselectus.org/")


class VotersWhoVotedTests(TestCase):
    def setUp(self):
        self.office = Office.objects.create(name="Urząd", slug="voters-office")
        self.district = ElectoralDistrict.objects.create(
            office=self.office, name="Okręg", slug="voters-district", seats_count=1
        )
        self.other = ElectoralDistrict.objects.create(
            office=self.office, name="Okręg 2", slug="voters-district-2", seats_count=1
        )
        User = get_user_model()
        self.anna = User.objects.create_user("voted_anna", password="x")
        self.bartek = User.objects.create_user("voted_bartek", password="x")

    def test_counts_people_not_ballots(self):
        self.assertEqual(voters_who_voted_count(), 0)
        Ballot.objects.create(
            user=self.anna, district=self.district, ranked_user_ids=[self.bartek.pk]
        )
        Ballot.objects.create(
            user=self.anna, district=self.other, ranked_user_ids=[self.bartek.pk]
        )
        self.assertEqual(voters_who_voted_count(), 1)

        Ballot.objects.create(
            user=self.bartek,
            district=self.district,
            ranked_user_ids=[self.anna.pk],
            is_voided=True,
        )
        self.assertEqual(voters_who_voted_count(), 2)

        empty = get_user_model().objects.create_user("voted_empty", password="x")
        Ballot.objects.create(user=empty, district=self.district, ranked_user_ids=[])
        self.assertEqual(voters_who_voted_count(), 2)

    def test_menu_shows_count_and_logo(self):
        response = self.client.get("/login/")
        self.assertContains(response, "img/logo.png")
        self.assertContains(response, 'class="nav-turnout-count">0<')
        self.assertContains(response, "głosujących")

        Ballot.objects.create(
            user=self.anna, district=self.district, ranked_user_ids=[self.bartek.pk]
        )
        response = self.client.get("/login/")
        self.assertContains(response, 'class="nav-turnout-count">1<')
        self.assertContains(response, "głosujący")
        self.assertNotContains(response, ">BE<")


class CandidacyBlockTests(TestCase):
    def setUp(self):
        self.country = TerritorialUnit.objects.create(
            name="Polska",
            slug="block-polska",
            kind=TerritorialUnit.Kind.COUNTRY,
        )
        self.precinct = TerritorialUnit.objects.create(
            name="Obwód 1",
            slug="block-obwod-1",
            kind=TerritorialUnit.Kind.PRECINCT,
            parent=self.country,
        )
        level = TerritorialLevel.objects.get(slug="country")
        self.office_a = Office.objects.create(
            name="Organ A",
            slug="block-office-a",
            candidacy_level=level,
        )
        self.office_b = Office.objects.create(
            name="Organ B",
            slug="block-office-b",
            candidacy_level=level,
        )
        self.d1 = ElectoralDistrict.objects.create(
            office=self.office_a,
            name="Wybory A",
            slug="block-d1",
            seats_count=1,
        )
        self.d2 = ElectoralDistrict.objects.create(
            office=self.office_b,
            name="Wybory B",
            slug="block-d2",
            seats_count=1,
        )
        self.d1.territorial_units.set([self.country])
        self.d2.territorial_units.set([self.country])

        User = get_user_model()
        self.c1 = User.objects.create_user(
            "block_c1", password="x", first_name="Adam", last_name="Jeden"
        )
        self.c2 = User.objects.create_user(
            "block_c2", password="x", first_name="Ewa", last_name="Dwa"
        )
        self.voter = User.objects.create_user("block_voter", password="x")
        for user in (self.c1, self.c2, self.voter):
            VoterProfile.objects.create(
                user=user,
                territorial_unit=self.precinct,
                is_approved=True,
            )
        self.ballot = Ballot.objects.create(
            user=self.voter,
            district=self.d1,
            ranked_user_ids=[self.c1.pk, self.c2.pk],
        )
        Ballot.objects.create(
            user=self.voter,
            district=self.d2,
            ranked_user_ids=[self.c1.pk, self.c2.pk],
        )

    def _winner(self, district):
        payload = get_cached_result(district, recompute_if_stale=True)
        self.assertIsNotNone(payload)
        return payload

    def test_district_block_keeps_ballot_and_rebuilds_matrix(self):
        before = self._winner(self.d1)
        self._winner(self.d2)
        self.assertEqual(before["elected"][0]["user_id"], self.c1.pk)

        block = CandidacyBlock.objects.create(
            user=self.c1,
            kind=CandidacyBlock.Kind.ELECTIONS,
            reason="Nie życzy sobie kandydować",
        )
        block.districts.add(self.d1)
        touched = apply_block_transition(None, snapshot_block(block))
        self.assertEqual(touched, {self.d1.pk})

        self.ballot.refresh_from_db()
        self.assertEqual(self.ballot.ranked_user_ids, [self.c1.pk, self.c2.pk])

        after = self._winner(self.d1)
        self.assertEqual(after["elected"][0]["user_id"], self.c2.pk)
        self.assertNotIn(self.c1.pk, after["schulze"]["candidate_ids"])
        self.assertEqual(after["turnout"]["ballots"], 1)

        other = ElectionResultCache.objects.get(district=self.d2)
        self.assertFalse(other.is_stale)
        self.assertEqual(other.payload["elected"][0]["user_id"], self.c1.pk)

    def test_unblock_rebuilds_matrix_as_if_votes_returned(self):
        block = CandidacyBlock.objects.create(
            user=self.c1,
            kind=CandidacyBlock.Kind.ELECTIONS,
            reason="Nie życzy sobie kandydować",
        )
        block.districts.add(self.d1)
        apply_block_transition(None, snapshot_block(block))
        self._winner(self.d1)

        before = snapshot_block(block)
        block.is_active = False
        block.save(update_fields=["is_active"])
        apply_block_transition(before, snapshot_block(block))

        restored = self._winner(self.d1)
        self.assertEqual(restored["elected"][0]["user_id"], self.c1.pk)
        self.assertIn(self.c1.pk, restored["schulze"]["candidate_ids"])
        self.ballot.refresh_from_db()
        self.assertEqual(self.ballot.ranked_user_ids, [self.c1.pk, self.c2.pk])

    def test_office_block_skips_other_organ(self):
        self._winner(self.d1)
        self._winner(self.d2)
        block = CandidacyBlock.objects.create(
            user=self.c1,
            kind=CandidacyBlock.Kind.OFFICE,
            office=self.office_a,
            reason="Prawomocny wyrok",
        )
        touched = apply_block_transition(None, snapshot_block(block))
        self.assertEqual(touched, {self.d1.pk})

        blocked = self._winner(self.d1)
        self.assertNotIn(self.c1.pk, blocked["schulze"]["candidate_ids"])
        untouched = ElectionResultCache.objects.get(district=self.d2)
        self.assertTrue(untouched.includes_all_votes)
        self.assertEqual(untouched.payload["elected"][0]["user_id"], self.c1.pk)

    def test_all_elections_block(self):
        block = CandidacyBlock.objects.create(
            user=self.c1,
            kind=CandidacyBlock.Kind.ALL,
            reason="Utrata biernego prawa wyborczego",
        )
        touched = apply_block_transition(None, snapshot_block(block))
        self.assertEqual(touched, {self.d1.pk, self.d2.pk})
        for district in (self.d1, self.d2):
            payload = self._winner(district)
            self.assertNotIn(self.c1.pk, payload["schulze"]["candidate_ids"])
            self.assertEqual(payload["elected"][0]["user_id"], self.c2.pk)

    def test_only_blocked_name_still_counts_as_ballot(self):
        Ballot.objects.filter(district=self.d1).update(ranked_user_ids=[self.c1.pk])
        block = CandidacyBlock.objects.create(
            user=self.c1,
            kind=CandidacyBlock.Kind.ELECTIONS,
            reason="Nie życzy sobie kandydować",
        )
        block.districts.add(self.d1)
        apply_block_transition(None, snapshot_block(block))
        payload = self._winner(self.d1)
        self.assertEqual(payload["schulze"]["candidate_ids"], [])
        self.assertEqual(payload["turnout"]["ballots"], 1)
        self.assertEqual(payload["ranking"], [])

    def test_new_vote_while_blocked_does_not_put_them_back(self):
        block = CandidacyBlock.objects.create(
            user=self.c1,
            kind=CandidacyBlock.Kind.ELECTIONS,
            reason="Nie życzy sobie kandydować",
        )
        block.districts.add(self.d1)
        apply_block_transition(None, snapshot_block(block))
        self._winner(self.d1)

        User = get_user_model()
        other = User.objects.create_user("block_voter_2", password="x")
        Ballot.objects.create(
            user=other,
            district=self.d1,
            ranked_user_ids=[self.c1.pk, self.c2.pk],
        )
        enqueue_matrix_delta(self.d1.pk, None, [self.c1.pk, self.c2.pk])
        compute_until_settled(self.d1.pk)
        cache = ElectionResultCache.objects.get(district=self.d1)
        self.assertTrue(cache.includes_all_votes)
        self.assertNotIn(self.c1.pk, cache.payload["schulze"]["candidate_ids"])
        self.assertEqual(cache.ballot_count, 2)
        stored = Ballot.objects.get(user=other, district=self.d1)
        self.assertEqual(stored.ranked_user_ids, [self.c1.pk, self.c2.pk])

    def test_admin_block_and_lift(self):
        User = get_user_model()
        admin_user = User.objects.create_superuser(
            username="block_admin",
            email="block_admin@example.com",
            password="secret",
        )
        self.client.force_login(admin_user)
        from django.urls import reverse

        add_url = reverse("admin:elections_candidacyblock_add")
        response = self.client.post(
            add_url,
            {
                "user": self.c1.pk,
                "kind": CandidacyBlock.Kind.ELECTIONS,
                "office": "",
                "districts": self.d1.pk,
                "reason": "Nie życzy sobie kandydować",
                "is_active": "on",
            },
        )
        self.assertEqual(response.status_code, 302, response.content[:500])
        block = CandidacyBlock.objects.get(user=self.c1)
        self.assertEqual(block.created_by_id, admin_user.pk)
        self.ballot.refresh_from_db()
        self.assertEqual(self.ballot.ranked_user_ids, [self.c1.pk, self.c2.pk])
        cache = ElectionResultCache.objects.get(district=self.d1)
        self.assertTrue(cache.is_stale)

        payload = self._winner(self.d1)
        self.assertEqual(payload["elected"][0]["user_id"], self.c2.pk)

        changelist = reverse("admin:elections_candidacyblock_changelist")
        lifted = self.client.post(
            changelist,
            {
                "action": "lift_selected",
                "_selected_action": [str(block.pk)],
            },
            follow=True,
        )
        self.assertEqual(lifted.status_code, 200)
        block.refresh_from_db()
        self.assertFalse(block.is_active)
        self.assertIsNotNone(block.lifted_at)
        self.assertEqual(block.lifted_by_id, admin_user.pk)
        restored = self._winner(self.d1)
        self.assertEqual(restored["elected"][0]["user_id"], self.c1.pk)

    def test_form_scope_rules(self):
        missing_office = CandidacyBlockForm(
            data={
                "user": self.c1.pk,
                "kind": CandidacyBlock.Kind.OFFICE,
                "office": "",
                "reason": "wyrok",
                "is_active": "on",
            }
        )
        self.assertFalse(missing_office.is_valid())
        self.assertIn("office", missing_office.errors)

        missing_districts = CandidacyBlockForm(
            data={
                "user": self.c1.pk,
                "kind": CandidacyBlock.Kind.ELECTIONS,
                "office": "",
                "reason": "rezygnacja",
                "is_active": "on",
            }
        )
        self.assertFalse(missing_districts.is_valid())
        self.assertIn("districts", missing_districts.errors)

    def test_vote_page_hides_blocked_candidate_but_keeps_existing_rank(self):
        from django.urls import reverse

        block = CandidacyBlock.objects.create(
            user=self.c1,
            kind=CandidacyBlock.Kind.ELECTIONS,
            reason="Nie życzy sobie kandydować",
        )
        block.districts.add(self.d1)
        self.client.force_login(self.voter)

        page = self.client.get(reverse("vote_district", args=[self.d1.slug]))
        self.assertContains(page, "Nie kandyduje w tych wyborach")
        self.assertContains(page, f'value="{self.c1.pk}"')

        search = self.client.get(
            reverse("vote_candidate_search", args=[self.d1.slug]),
            {"last_name": "Jeden"},
        )
        ids = [row["id"] for row in search.json()["results"]]
        self.assertNotIn(self.c1.pk, ids)
        self.assertNotIn(self.c2.pk, ids)

        found = self.client.get(
            reverse("vote_candidate_search", args=[self.d1.slug]),
            {"last_name": "Dwa"},
        )
        found_ids = [row["id"] for row in found.json()["results"]]
        self.assertIn(self.c2.pk, found_ids)

        rejected = self.client.post(
            reverse("vote_district", args=[self.d2.slug]),
            {"ranked_user_ids": [self.c1.pk]},
        )
        self.assertEqual(rejected.status_code, 302)
        # d2 nie jest objęte blokadą okręgu d1 — głos na c1 tam zostaje.
        self.assertTrue(
            Ballot.objects.filter(
                user=self.voter, district=self.d2, ranked_user_ids=[self.c1.pk]
            ).exists()
        )

        office_block = CandidacyBlock.objects.create(
            user=self.c1,
            kind=CandidacyBlock.Kind.OFFICE,
            office=self.office_b,
            reason="Prawomocny wyrok",
        )
        self.assertIsNotNone(office_block.pk)
        fresh = get_user_model().objects.create_user("block_voter_3", password="x")
        VoterProfile.objects.create(
            user=fresh,
            territorial_unit=self.precinct,
            is_approved=True,
        )
        self.client.force_login(fresh)
        denied = self.client.post(
            reverse("vote_district", args=[self.d2.slug]),
            {"ranked_user_ids": [self.c1.pk]},
            follow=True,
        )
        self.assertContains(denied, "nie może kandydować")
        self.assertFalse(Ballot.objects.filter(user=fresh, district=self.d2).exists())

