"""Testy silnika Schulzego i cache wyników per okręg."""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from elections.models import (
    Ballot,
    ElectionResultCache,
    ElectoralDistrict,
    Office,
)
from elections.services.compute_runner import compute_until_settled, drain_matrix
from elections.services.matrix_state import apply_ranking, matrix_from_rankings
from elections.services.results import (
    enqueue_matrix_delta,
    get_cached_result,
    invalidate_district_results,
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

