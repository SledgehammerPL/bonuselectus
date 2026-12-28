import json
import time
from datetime import date
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import jwt
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from elections.models import Ballot, ElectoralDistrict, Office, VoterProfile
from elections.services import get_eligible_districts
from elections.services.eligibility import user_may_run_in_district
from elections.services.results import compute_district_schulze
from geo.models import PollingStation, TerritorialLevel, TerritorialUnit
from users.services.station_change import (
    change_user_polling_station,
    voting_unit_for_station,
)

User = get_user_model()


def _level(slug: str) -> TerritorialLevel:
    return TerritorialLevel.objects.get(slug=slug)


def _make_hierarchy(prefix: str):
    """Tworzy kraj → woj → gmina → obwód i zwraca słownik."""
    country = TerritorialUnit.objects.create(
        name="Polska", slug=f"{prefix}-polska", kind=TerritorialUnit.Kind.COUNTRY
    )
    woj = TerritorialUnit.objects.create(
        name="Śląskie", slug=f"{prefix}-slask", kind=TerritorialUnit.Kind.VOIVODESHIP, parent=country
    )
    gmina = TerritorialUnit.objects.create(
        name="Katowice", slug=f"{prefix}-ktw", kind=TerritorialUnit.Kind.MUNICIPALITY, parent=woj
    )
    precinct = TerritorialUnit.objects.create(
        name="Obwód 1", slug=f"{prefix}-obwod1", kind=TerritorialUnit.Kind.PRECINCT, parent=gmina
    )
    return {"country": country, "woj": woj, "gmina": gmina, "precinct": precinct}


def _make_station(code: str, precinct: TerritorialUnit) -> PollingStation:
    return PollingStation.objects.create(
        code=code,
        name=f"Komisja {code}",
        precinct=precinct,
        address=f"ul. Testowa 1 ({code})",
    )


def _make_user(label: str, station: PollingStation, birth_year: int = 1985) -> User:
    from datetime import date
    from users.services.accounts import ensure_user

    digit_tail = abs(hash(label)) % 100_000_000
    email = f"{label}.{digit_tail}@bonuselectus.test"
    return ensure_user(
        email=email,
        password="x",
        first_name=label.capitalize()[:30],
        last_name="Testowy",
        birth_date=date(birth_year, 6, 1),
        territorial_unit=station.precinct,
    )

class StationChangeTests(TestCase):
    def setUp(self):
        h1 = _make_hierarchy("sc1")
        country = h1["country"]
        woj2 = TerritorialUnit.objects.create(
            name="Mazowieckie", slug="sc-maz", kind=TerritorialUnit.Kind.VOIVODESHIP, parent=country
        )
        gmina2 = TerritorialUnit.objects.create(
            name="Warszawa", slug="sc-waw-m", kind=TerritorialUnit.Kind.MUNICIPALITY, parent=woj2
        )
        precinct2 = TerritorialUnit.objects.create(
            name="Obwód 1 Waw", slug="sc-waw-obwod", kind=TerritorialUnit.Kind.PRECINCT, parent=gmina2
        )

        self.st1 = _make_station("SC-S1", h1["precinct"])
        self.st2 = _make_station("SC-S2", precinct2)

        office_national = Office.objects.create(name="Prezydent", slug="sc-prez")
        office_local = Office.objects.create(name="Prezydent miasta", slug="sc-prez-m")

        self.d_national = ElectoralDistrict.objects.create(
            office=office_national, name="Kraj", slug="sc-d-prez", seats_count=1
        )
        self.d_national.territorial_units.set([h1["country"]])

        self.d_local = ElectoralDistrict.objects.create(
            office=office_local, name="Katowice", slug="sc-d-ktw", seats_count=1
        )
        self.d_local.territorial_units.set([h1["gmina"]])

        self.user = _make_user("sc_changer", self.st1)

        for district in (self.d_national, self.d_local):
            Ballot.objects.create(user=self.user, district=district, ranked_user_ids=[self.user.pk])

    def test_change_voids_out_of_scope_and_keeps_national(self):
        result = change_user_polling_station(self.user, self.st2)
        self.assertEqual({d.slug for d in result.voided_districts}, {"sc-d-ktw"})
        self.assertEqual(result.active_ballots, 1)
        self.assertEqual(result.voided_ballots, 1)

        national = Ballot.objects.get(user=self.user, district=self.d_national)
        local = Ballot.objects.get(user=self.user, district=self.d_local)
        self.assertFalse(national.is_voided)
        self.assertTrue(local.is_voided)

        eligible = set(get_eligible_districts(self.user).values_list("slug", flat=True))
        self.assertIn("sc-d-prez", eligible)
        self.assertNotIn("sc-d-ktw", eligible)

        schulze = compute_district_schulze(self.d_local)
        self.assertEqual(schulze.ballot_count, 0)

    def test_return_restores_voided_ballots(self):
        change_user_polling_station(self.user, self.st2)
        result = change_user_polling_station(self.user, self.st1)
        self.assertEqual({d.slug for d in result.restored_districts}, {"sc-d-ktw"})
        local = Ballot.objects.get(user=self.user, district=self.d_local)
        self.assertFalse(local.is_voided)
        self.assertEqual(local.void_reason, "")


class EligibilityByHierarchyTests(TestCase):
    """Eligibility zależy od poddrzewa precinct → gmina → kraj."""

    def setUp(self):
        self.country = TerritorialUnit.objects.create(
            name="Polska", slug="eh-pol", kind=TerritorialUnit.Kind.COUNTRY
        )
        woj = TerritorialUnit.objects.create(
            name="Śląskie", slug="eh-slask", kind=TerritorialUnit.Kind.VOIVODESHIP, parent=self.country
        )
        self.gmina = TerritorialUnit.objects.create(
            name="Katowice", slug="eh-ktw", kind=TerritorialUnit.Kind.MUNICIPALITY, parent=woj
        )
        self.precinct = TerritorialUnit.objects.create(
            name="Obwód 1", slug="eh-obw1", kind=TerritorialUnit.Kind.PRECINCT, parent=self.gmina
        )
        woj2 = TerritorialUnit.objects.create(
            name="Mazowieckie", slug="eh-maz", kind=TerritorialUnit.Kind.VOIVODESHIP, parent=self.country
        )
        gmina2 = TerritorialUnit.objects.create(
            name="Warszawa", slug="eh-waw", kind=TerritorialUnit.Kind.MUNICIPALITY, parent=woj2
        )
        precinct2 = TerritorialUnit.objects.create(
            name="Obwód 1 Waw", slug="eh-obw2", kind=TerritorialUnit.Kind.PRECINCT, parent=gmina2
        )

        self.station_ktw = _make_station("EH-KTW", self.precinct)
        self.station_waw = _make_station("EH-WAW", precinct2)

        office = Office.objects.create(
            name="Rada gminy",
            slug="eh-rada",
            candidacy_level=_level("municipality"),
        )
        office_nat = Office.objects.create(
            name="Prezydent",
            slug="eh-prez",
            candidacy_level=_level("country"),
        )

        self.district_local = ElectoralDistrict.objects.create(
            office=office, name="Rada gminy Katowice", slug="eh-d-rada", seats_count=3
        )
        self.district_local.territorial_units.set([self.gmina])

        self.district_nat = ElectoralDistrict.objects.create(
            office=office_nat, name="Kraj", slug="eh-d-prez", seats_count=1
        )
        self.district_nat.territorial_units.set([self.country])

    def test_ktw_user_eligible_for_local_and_national(self):
        user = _make_user("eh_ktw", self.station_ktw)
        eligible = set(get_eligible_districts(user).values_list("slug", flat=True))
        self.assertIn("eh-d-rada", eligible)
        self.assertIn("eh-d-prez", eligible)

    def test_waw_user_not_eligible_for_ktw_local(self):
        user = _make_user("eh_waw", self.station_waw)
        eligible = set(get_eligible_districts(user).values_list("slug", flat=True))
        self.assertNotIn("eh-d-rada", eligible)
        self.assertIn("eh-d-prez", eligible)

    def test_no_station_cannot_vote(self):
        from users.services.accounts import ensure_user

        user = ensure_user(
            email="bez.obwodu@bonuselectus.test",
            password="x",
            first_name="Bez",
            last_name="Obwodu",
        )
        eligible = get_eligible_districts(user)
        self.assertFalse(eligible.exists())

    def test_candidacy_country_allows_other_municipality(self):
        """Poziom kraj → kandydat spoza gminy okręgu może startować."""
        user = _make_user("eh_cand_waw", self.station_waw)
        precinct = user.voter_profile.territorial_unit
        self.assertTrue(user_may_run_in_district(precinct, self.district_nat))

    def test_candidacy_municipality_blocks_other_city(self):
        user = _make_user("eh_cand_block", self.station_waw)
        precinct = user.voter_profile.territorial_unit
        self.assertFalse(user_may_run_in_district(precinct, self.district_local))


class CouncilOkregChoiceTests(TestCase):
    def setUp(self):
        h = _make_hierarchy("rg")
        self.precinct = h["precinct"]
        self.gmina = h["gmina"]
        self.station = _make_station("021702-1", self.precinct)
        office = Office.objects.create(name="Radny gminy", slug="radny-gminy", min_age=18)
        wojt = Office.objects.create(name="Wójt", slug="rg-wojt", min_age=18)
        self.d1 = ElectoralDistrict.objects.create(
            office=office, name="okręg 1", slug="rg-okreg-1", seats_count=1
        )
        self.d2 = ElectoralDistrict.objects.create(
            office=office, name="okręg 2", slug="rg-okreg-2", seats_count=1
        )
        self.wojt = ElectoralDistrict.objects.create(
            office=wojt, name="wójt", slug="rg-wojt-d", seats_count=1
        )
        self.slice1 = TerritorialUnit.objects.create(
            name="Okręg 1 — wieś Podgaj",
            slug="obwod-021702-1-okreg-1",
            kind=TerritorialUnit.Kind.PRECINCT,
            parent=self.precinct,
        )
        self.slice2 = TerritorialUnit.objects.create(
            name="Okręg 4 — wieś Karczyn",
            slug="obwod-021702-1-okreg-4",
            kind=TerritorialUnit.Kind.PRECINCT,
            parent=self.precinct,
        )
        self.d1.territorial_units.add(self.slice1)
        self.d2.territorial_units.add(self.slice2)
        self.wojt.territorial_units.add(self.gmina)

    def test_slice_voter_gets_one_council_seat(self):
        user = _make_user("podgaj", self.station)
        profile = user.voter_profile
        profile.territorial_unit = self.slice1
        profile.save(update_fields=["territorial_unit"])
        slugs = set(get_eligible_districts(user).values_list("slug", flat=True))
        self.assertEqual(slugs, {"rg-okreg-1", "rg-wojt-d"})

    def test_whole_precinct_does_not_open_every_okreg(self):
        user = _make_user("caly-obwod", self.station)
        slugs = set(get_eligible_districts(user).values_list("slug", flat=True))
        self.assertEqual(slugs, {"rg-wojt-d"})

    def test_station_change_requires_one_okreg(self):
        user = _make_user("wybor", self.station)
        with self.assertRaises(ValueError):
            voting_unit_for_station(self.station, None)
        change_user_polling_station(user, self.station, area_id=self.slice2.pk)
        user.voter_profile.refresh_from_db()
        self.assertEqual(user.voter_profile.territorial_unit_id, self.slice2.pk)
        slugs = set(get_eligible_districts(user).values_list("slug", flat=True))
        self.assertIn("rg-okreg-2", slugs)
        self.assertNotIn("rg-okreg-1", slugs)
        self.assertEqual(user.voter_profile.territorial_unit.polling_station().pk, self.station.pk)


class DemoPasswordLockTests(TestCase):
    def setUp(self):
        from users.services.accounts import ensure_user

        h = _make_hierarchy("dpw")
        station = _make_station("DPW-1", h["precinct"])
        self.demo = ensure_user(
            email="demo@bonuselectus.local",
            password="demo1234",
            first_name="Anna",
            last_name="Wyborcza",
            birth_date=date(1990, 5, 12),
            territorial_unit=station.precinct,
            is_approved=True,
        )
        self.regular = ensure_user(
            email="jan@example.com",
            password="stare-haslo",
            first_name="Jan",
            last_name="Kowalski",
            birth_date=date(1985, 1, 2),
            territorial_unit=station.precinct,
            is_approved=True,
        )

    def _change_password(self, user, old: str, new: str):
        self.client.force_login(user)
        return self.client.post(
            reverse("profile"),
            {
                "action": "password",
                "old_password": old,
                "new_password1": new,
                "new_password2": new,
            },
        )

    def test_demo_password_change_succeeds_but_keeps_old_password(self):
        response = self._change_password(self.demo, "demo1234", "NoweHaslo99!")
        self.assertRedirects(response, reverse("profile"))
        self.demo.refresh_from_db()
        self.assertTrue(self.demo.check_password("demo1234"))
        self.assertFalse(self.demo.check_password("NoweHaslo99!"))

    def test_demo_still_rejects_wrong_current_password(self):
        response = self._change_password(self.demo, "zle-haslo", "NoweHaslo99!")
        self.assertEqual(response.status_code, 200)
        self.demo.refresh_from_db()
        self.assertTrue(self.demo.check_password("demo1234"))

    def test_regular_user_can_change_password(self):
        response = self._change_password(self.regular, "stare-haslo", "NoweHaslo99!")
        self.assertRedirects(response, reverse("profile"))
        self.regular.refresh_from_db()
        self.assertTrue(self.regular.check_password("NoweHaslo99!"))

    def test_demo_password_reset_does_not_change_password(self):
        from users.forms import EmailSetPasswordForm

        form = EmailSetPasswordForm(
            self.demo,
            {"new_password1": "NoweHaslo99!", "new_password2": "NoweHaslo99!"},
        )
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.demo.refresh_from_db()
        self.assertTrue(self.demo.check_password("demo1234"))


def _session_request():
    from django.contrib.sessions.middleware import SessionMiddleware
    from django.test import RequestFactory

    request = RequestFactory().get("/")
    SessionMiddleware(lambda req: None).process_request(request)
    request.session.save()
    return request


_GOOGLE_PROVIDER = {
    "google": {
        "APPS": [{"client_id": "test-client", "secret": "test-secret", "key": ""}],
        "SCOPE": ["profile", "email"],
        "AUTH_PARAMS": {"access_type": "online"},
        "OAUTH_PKCE_ENABLED": True,
        "EMAIL_AUTHENTICATION": True,
    }
}


def _google_callback_settings():
    return {
        "GOOGLE_CLIENT_ID": "test-client",
        "GOOGLE_CLIENT_SECRET": "test-secret",
        "SOCIALACCOUNT_PROVIDERS": _GOOGLE_PROVIDER,
        "EMAIL_BACKEND": "django.core.mail.backends.locmem.EmailBackend",
    }


def _google_id_token(*, email: str, sub: str) -> str:
    now = int(time.time())
    token = jwt.encode(
        {
            "iss": "https://accounts.google.com",
            "aud": "test-client",
            "sub": sub,
            "email": email,
            "email_verified": True,
            "given_name": "Jan",
            "family_name": "Nowak",
            "iat": now,
            "exp": now + 3600,
        },
        "x" * 32,
        algorithm="HS256",
    )
    return token if isinstance(token, str) else token.decode()


class _TokenResponse:
    status_code = 200
    headers = {"content-type": "application/json"}

    def __init__(self, id_token: str):
        raw = json.dumps(
            {"access_token": "atok", "id_token": id_token, "expires_in": 3600}
        ).encode()
        self.content = raw
        self.text = raw.decode()

    def json(self):
        return json.loads(self.text)


def _token_response(id_token: str):
    def request(self, method, url, **kwargs):
        return _TokenResponse(id_token)

    return request


class PendingActivationTests(TestCase):
    email = "oczekuje@example.com"
    password = "TajneHaslo-99"

    def setUp(self):
        from users.services.registration import register_user

        self.user = register_user(email=self.email, password=self.password)

    def _resend_url(self, email: str | None = None) -> str:
        from users.services.registration import resend_verification_url

        return resend_verification_url(email or self.email)

    def test_register_again_redirects_without_error(self):
        response = self.client.post(
            reverse("register"),
            {
                "email": self.email.upper(),
                "password1": "InneHaslo-88",
                "password2": "nie-to-samo",
            },
        )
        self.assertRedirects(response, self._resend_url())
        self.assertEqual(User.objects.filter(email__iexact=self.email).count(), 1)
        self.assertFalse(self.user.check_password("InneHaslo-88"))

    def test_register_active_email_still_shows_error(self):
        self.user.is_active = True
        self.user.save(update_fields=["is_active"])
        response = self.client.post(
            reverse("register"),
            {
                "email": self.email,
                "password1": self.password,
                "password2": self.password,
            },
        )
        self.assertContains(response, "Konto z tym adresem email już istnieje.")

    def test_login_pending_redirects_without_error(self):
        response = self.client.post(
            reverse("login"),
            {"username": self.email, "password": "zle-haslo"},
        )
        self.assertRedirects(response, self._resend_url())
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_login_active_wrong_password_shows_error(self):
        self.user.is_active = True
        self.user.save(update_fields=["is_active"])
        response = self.client.post(
            reverse("login"),
            {"username": self.email, "password": "zle-haslo"},
        )
        self.assertContains(response, "Nieprawidłowy email lub hasło.")

    def test_resend_page_prefills_email(self):
        response = self.client.get(self._resend_url())
        self.assertContains(response, self.email)
        self.assertContains(response, "Wyślij link ponownie")

    @patch("users.views.send_mail")
    def test_resend_sends_activation_link(self, send_mail):
        response = self.client.post(
            reverse("resend_verification"),
            {"email": self.email},
        )
        self.assertRedirects(response, f"{reverse('login')}")
        send_mail.assert_called_once()
        kwargs = send_mail.call_args.kwargs
        self.assertEqual(kwargs["recipient_list"], [self.email])
        self.assertIn("/register/verify/", kwargs["message"])
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)

    def test_resend_unknown_email_stays_on_page(self):
        response = self.client.post(
            reverse("resend_verification"),
            {"email": "brak@example.com"},
        )
        self.assertContains(response, "Nie ma konta z tym adresem email.")

    def test_resend_active_account_goes_to_login(self):
        self.user.is_active = True
        self.user.save(update_fields=["is_active"])
        response = self.client.post(
            reverse("resend_verification"),
            {"email": self.email},
        )
        self.assertRedirects(response, reverse("login"))

    @patch("users.views.send_mail")
    def test_register_new_account_still_sends_link(self, send_mail):
        response = self.client.post(
            reverse("register"),
            {
                "email": "nowy@example.com",
                "password1": self.password,
                "password2": self.password,
            },
        )
        self.assertRedirects(response, reverse("login"))
        user = User.objects.get(email="nowy@example.com")
        self.assertFalse(user.is_active)
        send_mail.assert_called_once()


class GoogleAuthTests(TestCase):
    def test_buttons_hidden_without_credentials(self):
        with self.settings(GOOGLE_CLIENT_ID="", GOOGLE_CLIENT_SECRET=""):
            login = self.client.get(reverse("login"))
            register = self.client.get(reverse("register"))
        self.assertNotContains(login, "Zaloguj się przez Google")
        self.assertNotContains(register, "Zarejestruj się przez Google")

    def test_buttons_shown_when_configured(self):
        with self.settings(
            GOOGLE_CLIENT_ID="test-client",
            GOOGLE_CLIENT_SECRET="test-secret",
            SOCIALACCOUNT_PROVIDERS=_GOOGLE_PROVIDER,
        ):
            login = self.client.get(reverse("login"))
            register = self.client.get(reverse("register"))
        self.assertContains(login, "Zaloguj się przez Google")
        self.assertContains(login, "/accounts/google/login/")
        self.assertContains(register, "Zarejestruj się przez Google")
        self.assertContains(register, "/accounts/google/login/")

    def test_google_signup_creates_voter_profile(self):
        from allauth.account.models import EmailAddress
        from allauth.socialaccount.models import SocialAccount, SocialLogin

        from users.adapters import SocialAccountAdapter

        user = User(email="Nowy@Example.com", first_name="Ala", last_name="Kot")
        sociallogin = SocialLogin(
            user=user,
            account=SocialAccount(provider="google", uid="g-new"),
            email_addresses=[
                EmailAddress(email="Nowy@Example.com", verified=True, primary=True)
            ],
        )
        adapter = SocialAccountAdapter()
        request = _session_request()
        adapter.populate_user(
            request,
            sociallogin,
            {
                "email": "Nowy@Example.com",
                "first_name": "Ala",
                "last_name": "Kot",
            },
        )
        saved = adapter.save_user(request, sociallogin)
        saved.refresh_from_db()
        self.assertEqual(saved.email, "nowy@example.com")
        self.assertEqual(saved.username, f"u{saved.pk}")
        self.assertTrue(saved.is_active)
        self.assertFalse(saved.has_usable_password())
        self.assertTrue(VoterProfile.objects.filter(user=saved, is_approved=False).exists())
        self.assertTrue(
            EmailAddress.objects.filter(
                user=saved, email="nowy@example.com", verified=True
            ).exists()
        )

    def test_google_login_keeps_password_of_active_user(self):
        from allauth.account.models import EmailAddress
        from allauth.socialaccount.models import SocialAccount, SocialLogin

        from users.adapters import SocialAccountAdapter

        user = User.objects.create_user(
            username="tmp-active",
            email="aktywny@example.com",
            password="haslo-zostaje",
            is_active=True,
        )
        sociallogin = SocialLogin(
            user=user,
            account=SocialAccount(provider="google", uid="g-active"),
            email_addresses=[
                EmailAddress(email="aktywny@example.com", verified=True, primary=True)
            ],
        )
        SocialAccountAdapter().pre_social_login(_session_request(), sociallogin)
        user.refresh_from_db()
        self.assertEqual(user.username, f"u{user.pk}")
        self.assertTrue(user.check_password("haslo-zostaje"))
        self.assertTrue(
            EmailAddress.objects.filter(
                user=user, email="aktywny@example.com", verified=True
            ).exists()
        )
        self.assertTrue(VoterProfile.objects.filter(user=user).exists())

    def test_google_login_activates_unverified_user_without_marking_email(self):
        from allauth.account.models import EmailAddress
        from allauth.socialaccount.models import SocialAccount, SocialLogin

        from users.adapters import SocialAccountAdapter

        user = User.objects.create_user(
            username="tmp-pending",
            email="oczekuje@example.com",
            password="haslo-atakujacego",
            is_active=False,
        )
        sociallogin = SocialLogin(
            user=user,
            account=SocialAccount(provider="google", uid="g-pending"),
            email_addresses=[
                EmailAddress(email="oczekuje@example.com", verified=True, primary=True)
            ],
        )
        SocialAccountAdapter().pre_social_login(_session_request(), sociallogin)
        user.refresh_from_db()
        self.assertTrue(user.is_active)
        self.assertTrue(user.check_password("haslo-atakujacego"))
        self.assertFalse(EmailAddress.objects.filter(user=user).exists())
        self.assertTrue(VoterProfile.objects.filter(user=user).exists())

    def test_google_callback_signs_up(self):
        id_token = _google_id_token(email="Callback@Example.com", sub="g-cb-1")
        with self.settings(**_google_callback_settings()):
            state = self._start_google_login()
            with patch("requests.sessions.Session.request", _token_response(id_token)):
                response = self.client.get(
                    reverse("google_callback"),
                    {"state": state, "code": "auth-code"},
                )
        self.assertEqual(response.status_code, 302)
        user = User.objects.get(email="callback@example.com")
        self.assertEqual(user.username, f"u{user.pk}")
        self.assertEqual(user.first_name, "Jan")
        self.assertTrue(VoterProfile.objects.filter(user=user, is_approved=False).exists())

    def test_google_callback_without_pyjwt_is_500(self):
        from allauth.core.internal.deferred import jwt as lazy_jwt

        id_token = _google_id_token(email="brak-jwt@example.com", sub="g-cb-2")
        self.client.raise_request_exception = False
        with self.settings(**_google_callback_settings()):
            state = self._start_google_login()
            with (
                patch.object(
                    lazy_jwt,
                    "_resolve",
                    side_effect=ModuleNotFoundError("No module named 'jwt'"),
                ),
                patch("requests.sessions.Session.request", _token_response(id_token)),
            ):
                response = self.client.get(
                    reverse("google_callback"),
                    {"state": state, "code": "auth-code"},
                )
        self.assertEqual(response.status_code, 500)
        self.assertFalse(User.objects.filter(email="brak-jwt@example.com").exists())

    def _start_google_login(self) -> str:
        response = self.client.post(reverse("google_login"))
        self.assertEqual(response.status_code, 302, response.content[:500])
        state = parse_qs(urlparse(response["Location"]).query)["state"][0]
        return state


class PasswordResetDomainTests(TestCase):
    def test_reset_email_uses_bonuselectus_domain(self):
        from users.forms import EmailPasswordResetForm
        from users.services.accounts import ensure_user

        h = _make_hierarchy("prd")
        station = _make_station("PRD-1", h["precinct"])
        user = ensure_user(
            email="reset@bonuselectus.test",
            password="TajneHaslo-99",
            first_name="Jan",
            last_name="Reset",
            birth_date=date(1988, 4, 4),
            territorial_unit=station.precinct,
            is_approved=True,
        )
        captured: dict = {}

        def fake_send_mail(
            form,
            subject_template_name,
            email_template_name,
            context,
            from_email,
            to_email,
            html_email_template_name=None,
        ):
            captured.update(context)

        with patch.object(EmailPasswordResetForm, "send_mail", fake_send_mail):
            response = self.client.post(
                reverse("password_reset"),
                {"email": user.email},
            )
        self.assertRedirects(response, reverse("password_reset_done"))
        self.assertEqual(captured.get("domain"), "bonuselectus.org")
        self.assertEqual(captured.get("site_name"), "Bonus Electus")
        self.assertNotIn("example.com", str(captured.get("domain")))
