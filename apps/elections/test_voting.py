"""Testy oddawania głosu i zgodności wyniku z rankingiem Schulzego.

Reguły, których pilnują te testy:
- głosuje tylko zalogowany wyborca z obwodem w poddrzewie okręgu, w otwartym urzędzie,
  spełniający limit wieku (gdy data urodzenia jest znana);
- jedna karta na wyborcę i okręg; kolejność rankingu to preferencja od najwyższej;
- pusta karta, śmieci i nieznane osoby są odrzucane; duplikaty się zwijają;
- zmiana głosu zastępuje ranking, głos zawieszony wraca do liczenia, usunięcie kasuje kartę;
- w wyniku osoby z rankingu biją nienazwane na tej karcie, a osoby spoza wszystkich kart
  nie wchodzą do macierzy; głosy zawieszone nie liczą się do Schulzego.
"""

from datetime import date

from django.utils import timezone

from django.test import TestCase
from django.urls import reverse

from elections.models import Ballot, ElectoralDistrict, Office, ResultMatrixDelta
from elections.services import vote_statuses_for_user
from elections.services.results import compute_district_schulze, recompute_district_results
from geo.models import PollingStation, TerritorialLevel, TerritorialUnit
from users.services.accounts import ensure_user


def _level(slug: str) -> TerritorialLevel:
    return TerritorialLevel.objects.get(slug=slug)


def _years_ago(years: int) -> date:
    today = date.today()
    try:
        return today.replace(year=today.year - years)
    except ValueError:
        return today.replace(year=today.year - years, day=28)


def _unit(name: str, slug: str, kind: str, parent=None) -> TerritorialUnit:
    return TerritorialUnit.objects.create(name=name, slug=slug, kind=kind, parent=parent)


def _station(code: str, precinct: TerritorialUnit) -> PollingStation:
    return PollingStation.objects.create(
        code=code,
        name=f"Komisja {code}",
        precinct=precinct,
        address="ul. Testowa 1",
    )


def _person(
    email: str,
    first: str,
    last: str,
    *,
    unit=None,
    birth: date | None = date(1985, 6, 1),
    approved: bool = True,
    second: str = "",
):
    return ensure_user(
        email=email,
        password="x",
        first_name=first,
        second_name=second,
        last_name=last,
        birth_date=birth,
        territorial_unit=unit,
        is_approved=approved,
    )


def _district(office: Office, name: str, slug: str, units, *, seats: int = 1):
    district = ElectoralDistrict.objects.create(
        office=office,
        name=name,
        slug=slug,
        seats_count=seats,
    )
    district.territorial_units.set(units)
    return district


class VotingRulesTests(TestCase):
    """Kto może oddać głos i jak karta jest zapisywana."""

    def setUp(self):
        country = _unit("Polska", "vt-pol", TerritorialUnit.Kind.COUNTRY)
        woj = _unit(
            "Śląskie", "vt-slask", TerritorialUnit.Kind.VOIVODESHIP, country
        )
        gmina = _unit("Katowice", "vt-ktw", TerritorialUnit.Kind.MUNICIPALITY, woj)
        precinct = _unit(
            "Obwód 1", "vt-obw", TerritorialUnit.Kind.PRECINCT, gmina
        )
        woj2 = _unit(
            "Mazowieckie", "vt-maz", TerritorialUnit.Kind.VOIVODESHIP, country
        )
        gmina2 = _unit(
            "Warszawa", "vt-waw", TerritorialUnit.Kind.MUNICIPALITY, woj2
        )
        precinct2 = _unit(
            "Obwód Waw", "vt-obw-waw", TerritorialUnit.Kind.PRECINCT, gmina2
        )

        local = Office.objects.create(
            name="Rada miasta",
            slug="vt-rada",
            min_age=18,
            candidacy_level=_level("municipality"),
        )
        national = Office.objects.create(
            name="Prezydent",
            slug="vt-prez",
            min_age=18,
            candidacy_level=_level("country"),
        )
        closed = Office.objects.create(
            name="Zamknięte",
            slug="vt-closed",
            is_open=False,
            candidacy_level=_level("country"),
        )
        self.local = _district(local, "Katowice", "vt-d-ktw", [gmina])
        self.national = _district(national, "Kraj", "vt-d-kraj", [country])
        self.closed = _district(closed, "Kraj zamknięty", "vt-d-closed", [country])

        self.voter = _person(
            "voter@vt.test", "Marek", "Wyborca", unit=precinct, approved=True
        )
        self.other_city = _person(
            "waw@vt.test", "Jan", "Warszawski", unit=precinct2
        )
        self.minor = _person(
            "minor@vt.test", "Ola", "Mloda", unit=precinct, birth=_years_ago(17)
        )
        self.just_adult = _person(
            "adult@vt.test",
            "Ewa",
            "Pelnoletnia",
            unit=precinct,
            birth=_years_ago(18),
        )
        self.no_birth = _person(
            "nobirth@vt.test", "Adam", "Bezdaty", unit=precinct, birth=None
        )
        self.no_precinct = _person(
            "nounit@vt.test", "Bez", "Obwodu", unit=gmina
        )
        self.unapproved = _person(
            "unap@vt.test", "Iwo", "Vtniezat", unit=precinct, approved=False
        )
        self.anna = _person(
            "anna@vt.test", "Anna", "Vtowska", unit=precinct, birth=date(1901, 2, 3)
        )
        self.bartek = _person(
            "bartek@vt.test", "Bartek", "Vtonwak", unit=precinct, birth=date(1901, 4, 5)
        )
        self.outsider = _person(
            "obcy@vt.test", "Grzegorz", "Vtkamin", unit=precinct2
        )
        self.child_candidate = _person(
            "dziecko@vt.test",
            "Ewa",
            "Vtmalin",
            unit=precinct,
            birth=_years_ago(10),
        )

    def _post(self, user, district, ranking, *, follow=False):
        self.client.force_login(user)
        payload = {"ranked_user_ids": [str(uid) for uid in ranking]}
        return self.client.post(
            reverse("vote_district", args=[district.slug]),
            payload,
            follow=follow,
        )

    def _ballot(self, user, district):
        return Ballot.objects.get(user=user, district=district)

    def test_anonymous_is_sent_to_login(self):
        url = reverse("vote_district", args=[self.local.slug])
        response = self.client.post(url, {"ranked_user_ids": [str(self.anna.pk)]})
        self.assertRedirects(response, f"{reverse('login')}?next={url}")
        self.assertFalse(Ballot.objects.exists())

    def test_ineligible_district_city_age_and_closed_office_are_forbidden(self):
        for user, district in (
            (self.other_city, self.local),
            (self.minor, self.local),
            (self.no_precinct, self.local),
            (self.voter, self.closed),
        ):
            with self.subTest(user=user.email, district=district.slug):
                response = self._post(user, district, [self.anna.pk])
                self.assertEqual(response.status_code, 403)
                self.assertIn("Brak uprawnień", response.content.decode())
        self.assertFalse(Ballot.objects.exists())

    def test_adult_without_birth_date_and_exact_min_age_can_vote(self):
        for user in (self.no_birth, self.just_adult, self.unapproved):
            response = self._post(user, self.local, [self.anna.pk])
            self.assertRedirects(response, reverse("dashboard"))
        self.assertEqual(Ballot.objects.filter(district=self.local).count(), 3)

    def test_other_city_can_vote_nationally_but_not_locally(self):
        denied = self._post(self.other_city, self.local, [self.anna.pk])
        self.assertEqual(denied.status_code, 403)
        allowed = self._post(self.other_city, self.national, [self.anna.pk])
        self.assertRedirects(allowed, reverse("dashboard"))
        self.assertTrue(
            Ballot.objects.filter(user=self.other_city, district=self.national).exists()
        )
        self.assertFalse(
            Ballot.objects.filter(user=self.other_city, district=self.local).exists()
        )

    def test_empty_unknown_and_garbage_rankings_are_rejected(self):
        self.client.force_login(self.voter)
        url = reverse("vote_district", args=[self.local.slug])

        empty = self.client.post(url, {}, follow=True)
        self.assertRedirects(empty, url)
        self.assertContains(empty, "Dodaj co najmniej jednego kandydata")

        garbage = self.client.post(url, {"ranked_user_ids": ["nie-liczba"]}, follow=True)
        self.assertRedirects(garbage, url)
        self.assertContains(garbage, "Nieprawidłowy ranking")

        missing = self.client.post(url, {"ranked_user_ids": ["999999999"]}, follow=True)
        self.assertRedirects(missing, url)
        self.assertContains(missing, "nieznanego użytkownika")
        self.assertFalse(Ballot.objects.filter(user=self.voter).exists())

    def test_vote_stores_order_collapses_duplicates_and_is_unique(self):
        ranking = [self.anna.pk, self.bartek.pk, self.anna.pk, self.bartek.pk]
        response = self._post(self.voter, self.local, ranking, follow=True)
        self.assertContains(response, "Głos zapisany")
        self.assertContains(response, "Głos oddany (możesz zmienić)")
        self.assertContains(response, "Głosy aktywne:")
        self.assertContains(response, "<strong>1</strong>", html=True)

        ballot = self._ballot(self.voter, self.local)
        self.assertEqual(ballot.ranked_user_ids, [self.anna.pk, self.bartek.pk])
        self.assertFalse(ballot.is_voided)
        self.assertEqual(
            Ballot.objects.filter(user=self.voter, district=self.local).count(),
            1,
        )
        delta = ResultMatrixDelta.objects.get(district=self.local)
        self.assertIsNone(delta.old_ranking)
        self.assertEqual(delta.new_ranking, [self.anna.pk, self.bartek.pk])

        statuses = {row.district.pk: row for row in vote_statuses_for_user(self.voter)}
        self.assertTrue(statuses[self.local.pk].has_voted)
        self.assertFalse(statuses[self.national.pk].has_voted)

    def test_repeat_of_the_same_ranking_does_not_queue_another_change(self):
        self._post(self.voter, self.local, [self.anna.pk, self.bartek.pk])
        self._post(self.voter, self.local, [self.anna.pk, self.bartek.pk])
        self.assertEqual(ResultMatrixDelta.objects.filter(district=self.local).count(), 1)
        self.assertEqual(Ballot.objects.filter(user=self.voter).count(), 1)

    def test_change_replaces_ranking_and_keeps_a_single_ballot(self):
        self._post(self.voter, self.local, [self.anna.pk, self.bartek.pk])
        page = self.client.get(reverse("vote_district", args=[self.local.slug]))
        self.assertContains(page, "Zapisz zmianę głosu")
        body = page.content.decode()
        anna_at = body.index(f'value="{self.anna.pk}"')
        bartek_at = body.index(f'value="{self.bartek.pk}"')
        self.assertLess(anna_at, bartek_at)

        self._post(self.voter, self.local, [self.bartek.pk])
        ballot = self._ballot(self.voter, self.local)
        self.assertEqual(ballot.ranked_user_ids, [self.bartek.pk])
        self.assertEqual(Ballot.objects.filter(user=self.voter).count(), 1)
        deltas = list(ResultMatrixDelta.objects.filter(district=self.local).order_by("id"))
        self.assertEqual(len(deltas), 2)
        self.assertEqual(deltas[1].old_ranking, [self.anna.pk, self.bartek.pk])
        self.assertEqual(deltas[1].new_ranking, [self.bartek.pk])

        page = self.client.get(reverse("vote_district", args=[self.local.slug]))
        self.assertNotContains(page, f'value="{self.anna.pk}"')

    def test_rejected_update_leaves_the_previous_ballot(self):
        self._post(self.voter, self.local, [self.anna.pk, self.bartek.pk])
        url = reverse("vote_district", args=[self.local.slug])
        self.client.post(url, {"ranked_user_ids": ["999999999"]})
        ballot = self._ballot(self.voter, self.local)
        self.assertEqual(ballot.ranked_user_ids, [self.anna.pk, self.bartek.pk])

    def test_revote_restores_suspended_ballot(self):
        Ballot.objects.create(
            user=self.voter,
            district=self.local,
            ranked_user_ids=[self.anna.pk],
            is_voided=True,
            void_reason=Ballot.VoidReason.CHANGE_OF_POLLING_STATION,
            voided_at=timezone.now(),
        )
        self.client.force_login(self.voter)
        page = self.client.get(reverse("vote_district", args=[self.local.slug]))
        self.assertContains(page, "Oddaj głos")
        self.assertNotContains(page, f'value="{self.anna.pk}"')

        self._post(self.voter, self.local, [self.bartek.pk, self.anna.pk])
        ballot = self._ballot(self.voter, self.local)
        self.assertFalse(ballot.is_voided)
        self.assertEqual(ballot.void_reason, "")
        self.assertIsNone(ballot.voided_at)
        self.assertEqual(ballot.ranked_user_ids, [self.bartek.pk, self.anna.pk])
        delta = ResultMatrixDelta.objects.get(district=self.local)
        self.assertIsNone(delta.old_ranking)
        self.assertEqual(delta.new_ranking, [self.bartek.pk, self.anna.pk])

    def test_clear_deletes_ballot_and_dashboard_shows_no_vote(self):
        self._post(self.voter, self.local, [self.anna.pk, self.bartek.pk])
        self.client.force_login(self.voter)
        response = self.client.post(
            reverse("clear_ballot", args=[self.local.slug]),
            follow=True,
        )
        self.assertContains(response, "Usunięto głos")
        self.assertContains(response, "Nie oddano głosu")
        self.assertFalse(Ballot.objects.filter(user=self.voter).exists())
        delta = ResultMatrixDelta.objects.filter(district=self.local).order_by("id").last()
        self.assertEqual(delta.old_ranking, [self.anna.pk, self.bartek.pk])
        self.assertIsNone(delta.new_ranking)

        again = self.client.post(reverse("clear_ballot", args=[self.local.slug]))
        self.assertRedirects(again, reverse("dashboard"))

    def test_clear_requires_post_and_eligibility(self):
        self._post(self.voter, self.local, [self.anna.pk])
        url = reverse("clear_ballot", args=[self.local.slug])
        self.assertEqual(self.client.get(url).status_code, 405)

        self.client.force_login(self.other_city)
        denied = self.client.post(reverse("clear_ballot", args=[self.local.slug]))
        self.assertEqual(denied.status_code, 403)
        self.assertTrue(Ballot.objects.filter(user=self.voter, district=self.local).exists())

    def test_search_returns_approved_candidates_from_the_district(self):
        self.client.force_login(self.voter)
        url = reverse("vote_candidate_search", args=[self.local.slug])

        idle = self.client.get(url, {"last_name": "Vt"})
        self.assertEqual(idle.json(), {"active": False, "results": []})

        found = self.client.get(url, {"last_name": "Vtow"})
        self.assertEqual([row["id"] for row in found.json()["results"]], [self.anna.pk])

        by_birth = self.client.get(url, {"birth_date": "1901-02-03"})
        self.assertEqual([row["id"] for row in by_birth.json()["results"]], [self.anna.pk])

        excluded = self.client.get(url, {"last_name": "Vtow", "exclude": str(self.anna.pk)})
        self.assertEqual(excluded.json()["results"], [])

        broad = self.client.get(url, {"last_name": "Vton"})
        self.assertEqual([row["id"] for row in broad.json()["results"]], [self.bartek.pk])

        short = self.client.get(url, {"last_name": "a"})
        self.assertEqual(short.json(), {"active": False, "results": []})

        named = self.client.get(url, {"last_name": "Vtma"})
        self.assertEqual(named.json()["results"], [])
        outsider = self.client.get(url, {"last_name": "Vtka"})
        self.assertEqual(outsider.json()["results"], [])
        pending = self.client.get(url, {"last_name": "Vtni"})
        self.assertEqual(pending.json()["results"], [])

        self.client.force_login(self.other_city)
        forbidden = self.client.get(url, {"last_name": "Kow"})
        self.assertEqual(forbidden.status_code, 403)

        national = reverse("vote_candidate_search", args=[self.national.slug])
        country = self.client.get(national, {"last_name": "Vtka"})
        self.assertEqual(
            [row["id"] for row in country.json()["results"]],
            [self.outsider.pk],
        )

    def test_self_nomination_follows_approval_and_candidacy(self):
        url = reverse("vote_district", args=[self.local.slug])
        self.client.force_login(self.voter)
        self.assertContains(self.client.get(url), "Dodaj mnie")

        self.client.force_login(self.unapproved)
        self.assertNotContains(self.client.get(url), "Dodaj mnie")

    def test_council_slice_voter_votes_only_in_their_okreg(self):
        office = Office.objects.create(name="Radny gminy", slug="vt-radny", min_age=18)
        parent = self.voter.voter_profile.territorial_unit
        slice_a = _unit(
            "Okręg 1", "vt-okreg-1", TerritorialUnit.Kind.PRECINCT, parent
        )
        slice_b = _unit(
            "Okręg 2", "vt-okreg-2", TerritorialUnit.Kind.PRECINCT, parent
        )
        district_a = _district(office, "okręg 1", "vt-d-okreg-1", [slice_a])
        district_b = _district(office, "okręg 2", "vt-d-okreg-2", [slice_b])
        profile = self.voter.voter_profile
        profile.territorial_unit = slice_a
        profile.save(update_fields=["territorial_unit"])

        allowed = self._post(self.voter, district_a, [self.anna.pk])
        self.assertRedirects(allowed, reverse("dashboard"))
        denied = self._post(self.voter, district_b, [self.anna.pk])
        self.assertEqual(denied.status_code, 403)
        self.assertTrue(Ballot.objects.filter(user=self.voter, district=district_a).exists())
        self.assertFalse(Ballot.objects.filter(user=self.voter, district=district_b).exists())


class SchulzeFromCastVotesTests(TestCase):
    """Wynik liczony z kart oddanych przez widok głosowania."""

    def setUp(self):
        country = _unit("Polska", "sv-pol", TerritorialUnit.Kind.COUNTRY)
        woj = _unit("Śląskie", "sv-slask", TerritorialUnit.Kind.VOIVODESHIP, country)
        gmina = _unit("Katowice", "sv-ktw", TerritorialUnit.Kind.MUNICIPALITY, woj)
        precinct = _unit("Obwód 1", "sv-obw", TerritorialUnit.Kind.PRECINCT, gmina)
        office = Office.objects.create(
            name="Prezydent miasta",
            slug="sv-prez",
            min_age=18,
            candidacy_level=_level("municipality"),
        )
        self.district = _district(office, "Katowice", "sv-d", [gmina], seats=1)
        self.voters = [
            _person(f"sv{i}@sv.test", f"Wyborca{i}", "Glosujacy", unit=precinct)
            for i in range(1, 5)
        ]
        self.anna = _person("sv-anna@sv.test", "Anna", "Kowalska", unit=precinct)
        self.bartek = _person("sv-bartek@sv.test", "Bartek", "Nowak", unit=precinct)
        self.celina = _person("sv-celina@sv.test", "Celina", "Wisniewska", unit=precinct)
        self.darek = _person("sv-darek@sv.test", "Darek", "Zielinski", unit=precinct)

    def _cast(self, voter, ranking):
        self.client.force_login(voter)
        response = self.client.post(
            reverse("vote_district", args=[self.district.slug]),
            {"ranked_user_ids": [str(uid) for uid in ranking]},
        )
        self.assertRedirects(response, reverse("dashboard"))

    def test_higher_place_beats_lower_and_takes_the_only_seat(self):
        self._cast(self.voters[0], [self.anna.pk, self.bartek.pk, self.celina.pk])
        result = compute_district_schulze(self.district)
        self.assertEqual(result.ballot_count, 1)
        self.assertEqual(result.elected, [self.anna.pk])
        self.assertEqual(result.first_preferences[str(self.anna.pk)], 1)
        self.assertEqual(result.first_preferences[str(self.bartek.pk)], 0)
        self.assertEqual(result.pairwise[str(self.anna.pk)][str(self.bartek.pk)], 1)
        self.assertEqual(result.pairwise[str(self.bartek.pk)][str(self.anna.pk)], 0)
        self.assertEqual(result.pairwise[str(self.bartek.pk)][str(self.celina.pk)], 1)
        self.assertNotIn(self.darek.pk, result.candidate_ids)

    def test_majority_ranking_elects_condorcet_winner(self):
        self._cast(self.voters[0], [self.anna.pk, self.bartek.pk, self.celina.pk])
        self._cast(self.voters[1], [self.anna.pk, self.celina.pk, self.bartek.pk])
        self._cast(self.voters[2], [self.bartek.pk, self.anna.pk, self.celina.pk])

        result = compute_district_schulze(self.district)
        self.assertEqual(result.ballot_count, 3)
        self.assertEqual(result.elected, [self.anna.pk])
        self.assertEqual(result.first_preferences[str(self.anna.pk)], 2)
        self.assertEqual(result.first_preferences[str(self.bartek.pk)], 1)
        self.assertEqual(
            result.pairwise[str(self.anna.pk)][str(self.bartek.pk)],
            2,
        )
        self.assertEqual(
            result.pairwise[str(self.bartek.pk)][str(self.anna.pk)],
            1,
        )

        cache = recompute_district_results(self.district)
        self.assertTrue(cache.includes_all_votes)
        self.assertEqual(cache.ballot_count, 3)
        self.assertEqual(cache.payload["elected"][0]["user_id"], self.anna.pk)
        self.assertEqual(cache.payload["elected"][0]["name"], "Anna Kowalska")

    def test_partial_ranking_beats_people_left_off_the_card(self):
        # Trzy karty z samą Anną: Anna bije Bartka i Celinę, choć ich nie wymienia.
        # Czwarta karta Bartek > Celina oddaje im po jednej wygranej z Anną.
        for voter in self.voters[:3]:
            self._cast(voter, [self.anna.pk])
        self._cast(self.voters[3], [self.bartek.pk, self.celina.pk])

        result = compute_district_schulze(self.district)
        self.assertEqual(result.ballot_count, 4)
        self.assertEqual(result.elected, [self.anna.pk])
        self.assertEqual(result.pairwise[str(self.anna.pk)][str(self.bartek.pk)], 3)
        self.assertEqual(result.pairwise[str(self.bartek.pk)][str(self.anna.pk)], 1)
        self.assertEqual(result.pairwise[str(self.anna.pk)][str(self.celina.pk)], 3)
        self.assertEqual(result.pairwise[str(self.celina.pk)][str(self.anna.pk)], 1)
        self.assertEqual(result.pairwise[str(self.bartek.pk)][str(self.celina.pk)], 1)
        self.assertEqual(result.pairwise[str(self.celina.pk)][str(self.bartek.pk)], 0)
        self.assertEqual(result.first_preferences[str(self.anna.pk)], 3)
        self.assertNotIn(self.darek.pk, result.candidate_ids)

    def test_changing_a_vote_can_change_the_winner(self):
        self._cast(self.voters[0], [self.anna.pk, self.bartek.pk])
        self._cast(self.voters[1], [self.anna.pk, self.bartek.pk])
        self._cast(self.voters[2], [self.bartek.pk, self.anna.pk])
        self.assertEqual(compute_district_schulze(self.district).elected, [self.anna.pk])

        self._cast(self.voters[1], [self.bartek.pk, self.anna.pk])
        result = compute_district_schulze(self.district)
        self.assertEqual(result.elected, [self.bartek.pk])
        self.assertEqual(result.ballot_count, 3)
        self.assertEqual(
            Ballot.objects.get(user=self.voters[1], district=self.district).ranked_user_ids,
            [self.bartek.pk, self.anna.pk],
        )

    def test_voided_ballot_is_ignored_and_clearing_removes_the_vote(self):
        self._cast(self.voters[0], [self.anna.pk, self.bartek.pk])
        self._cast(self.voters[1], [self.anna.pk, self.bartek.pk])
        Ballot.objects.create(
            user=self.voters[2],
            district=self.district,
            ranked_user_ids=[self.bartek.pk, self.anna.pk],
            is_voided=True,
            void_reason=Ballot.VoidReason.CHANGE_OF_POLLING_STATION,
        )
        result = compute_district_schulze(self.district)
        self.assertEqual(result.ballot_count, 2)
        self.assertEqual(result.elected, [self.anna.pk])

        self.client.force_login(self.voters[0])
        self.client.post(reverse("clear_ballot", args=[self.district.slug]))
        result = compute_district_schulze(self.district)
        self.assertEqual(result.ballot_count, 1)
        self.assertEqual(result.elected, [self.anna.pk])

        self.client.force_login(self.voters[1])
        self.client.post(reverse("clear_ballot", args=[self.district.slug]))
        result = compute_district_schulze(self.district)
        self.assertEqual(result.ballot_count, 0)
        self.assertEqual(result.elected, [])

    def test_two_seats_go_to_the_top_of_the_schulze_order(self):
        self.district.seats_count = 2
        self.district.save(update_fields=["seats_count"])
        ranking = [self.anna.pk, self.bartek.pk, self.celina.pk, self.darek.pk]
        for voter in self.voters[:3]:
            self._cast(voter, ranking)

        result = compute_district_schulze(self.district)
        self.assertEqual(result.elected, [self.anna.pk, self.bartek.pk])
        self.assertEqual(
            [row.candidate_id for row in result.ranking],
            [self.anna.pk, self.bartek.pk, self.celina.pk, self.darek.pk],
        )
        self.assertTrue(result.ranking[0].is_elected)
        self.assertTrue(result.ranking[1].is_elected)
        self.assertFalse(result.ranking[2].is_elected)

    def test_exact_tie_is_marked_and_still_fills_the_seat(self):
        self._cast(self.voters[0], [self.anna.pk, self.bartek.pk])
        self._cast(self.voters[1], [self.bartek.pk, self.anna.pk])
        result = compute_district_schulze(self.district)
        self.assertEqual(len(result.elected), 1)
        self.assertTrue(all(row.is_tied_at_threshold for row in result.ranking))
        lower_id = min(self.anna.pk, self.bartek.pk)
        self.assertEqual(result.elected, [lower_id])


class SuspendedBallotDashboardTests(TestCase):
    def setUp(self):
        country = _unit("Polska", "sb-pol", TerritorialUnit.Kind.COUNTRY)
        woj = _unit("Śląskie", "sb-slask", TerritorialUnit.Kind.VOIVODESHIP, country)
        gmina = _unit("Katowice", "sb-ktw", TerritorialUnit.Kind.MUNICIPALITY, woj)
        precinct = _unit("Obwód 1", "sb-obw", TerritorialUnit.Kind.PRECINCT, gmina)
        office = Office.objects.create(name="Rada", slug="sb-rada", min_age=18)
        self.district = _district(office, "Katowice", "sb-d", [gmina])
        self.voter = _person("sb@sb.test", "Marek", "Wyborca", unit=precinct)
        self.candidate = _person("sb-c@sb.test", "Anna", "Kowalska", unit=precinct)

    def test_suspended_ballot_is_not_an_active_vote(self):
        Ballot.objects.create(
            user=self.voter,
            district=self.district,
            ranked_user_ids=[self.candidate.pk],
            is_voided=True,
            void_reason=Ballot.VoidReason.CHANGE_OF_POLLING_STATION,
        )
        self.client.force_login(self.voter)
        page = self.client.get(reverse("dashboard"))
        self.assertContains(page, "Nie oddano głosu")
        self.assertContains(page, "Głosy zawieszone")
        self.assertContains(page, "Głosy aktywne:")
        self.assertContains(page, "<strong>0</strong>", html=True)
        self.assertNotContains(page, "Głos oddany (możesz zmienić)")