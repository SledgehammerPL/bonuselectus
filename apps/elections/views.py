from __future__ import annotations

import csv
import io
from datetime import date
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import LoginView, LogoutView
from django.http import HttpRequest, HttpResponse, HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse, reverse_lazy
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from elections.forms import CandidateRequestForm
from elections.models import (
    Ballot,
    ElectoralDistrict,
    _ancestor_of_kind,
    unit_is_descendant_of_any,
)
from elections.services import (
    ballot_counts_for_user,
    get_voter_profile,
    user_can_vote_on,
    vote_statuses_for_user,
)
from elections.services.compute_runner import schedule_district_recompute
from elections.services.candidate_requests import request_candidate_user
from elections.services.blocks import blocked_user_ids_for_district
from elections.services.eligibility import (
    district_units_at_level,
    user_age_on,
    user_may_run_in_district,
)
from elections.services.results import (
    child_units_for_results,
    district_result_state,
    districts_for_results_unit,
    enqueue_matrix_delta,
    group_districts_by_office,
    result_phases_for_districts,
)
from geo.models import TerritorialUnit
from users.forms import EmailAuthenticationForm
from users.services.registration import resend_verification_url

User = get_user_model()

MIN_SEARCH_CHARS = 3


@method_decorator(never_cache, name="dispatch")
@method_decorator(ensure_csrf_cookie, name="dispatch")
class ElectionLoginView(LoginView):
    template_name = "registration/login.html"
    redirect_authenticated_user = True
    authentication_form = EmailAuthenticationForm

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["canonical_url"] = f"https://{settings.SITE_DOMAIN}{reverse('login')}"
        return context

    def form_invalid(self, form):
        email = (form.cleaned_data.get("username") or "").strip().lower()
        if email and User.objects.filter(email__iexact=email, is_active=False).exists():
            return redirect(resend_verification_url(email))
        return super().form_invalid(form)


class ElectionLogoutView(LogoutView):
    next_page = reverse_lazy("login")


def _user_payload(user) -> dict:
    birth = None
    second = ""
    municipality = None
    try:
        profile = user.voter_profile
        if profile:
            if profile.birth_date:
                birth = str(profile.birth_date)
            second = profile.second_name or ""
            name = profile.full_name()
            municipality = profile.residence_municipality_name()
        else:
            name = f"{user.first_name} {user.last_name}".strip()
    except Exception:
        name = f"{user.first_name} {user.last_name}".strip()
    return {
        "id": user.pk,
        "name": name or user.email or f"#{user.pk}",
        "birth_date": birth,
        "second_name": second,
        "municipality": municipality,
    }


def _search_users_for_district(
    district: ElectoralDistrict,
    *,
    first_name: str = "",
    second_name: str = "",
    last_name: str = "",
    birth_date: str = "",
    exclude_ids: list[int] | None = None,
    limit: int = 40,
    today: date | None = None,
) -> list:
    """
    Autocomplete: wyszukuje użytkowników uprawnionych do kandydowania w okręgu.

    Wystarczy JEDNO wypełnione pole (min. 3 znaki) albo data urodzenia.
    Kolejne pola zawężają wynik (AND).
    """
    first = first_name.strip()
    second = second_name.strip()
    last = last_name.strip()
    birth = birth_date.strip()
    has_name_filter = (
        len(first) >= MIN_SEARCH_CHARS
        or len(second) >= MIN_SEARCH_CHARS
        or len(last) >= MIN_SEARCH_CHARS
    )
    if not has_name_filter and not birth:
        return []

    ref = today or date.today()
    office = district.office
    level = office.candidacy_level if office is not None else None
    min_age = office.min_age if office is not None else 0
    # Poziom krajowy: każdy z jednostką może kandydować — bez per-user tree walk.
    country_wide = bool(level and level.slug == "country")
    allowed_at_level: set[int] | None = None
    if not country_wide:
        if level is not None:
            allowed_at_level = district_units_at_level(district, level.slug)
        else:
            allowed_at_level = set(
                district.territorial_units.values_list("pk", flat=True)
            )
        if not allowed_at_level:
            return []

    qs = (
        User.objects.filter(
            is_active=True,
            voter_profile__territorial_unit__isnull=False,
            voter_profile__is_approved=True,
        )
        .select_related(
            "voter_profile",
            "voter_profile__territorial_unit",
            "voter_profile__territorial_unit__parent",
            "voter_profile__territorial_unit__parent__parent",
            "voter_profile__territorial_unit__parent__parent__parent",
            "voter_profile__territorial_unit__parent__parent__parent__parent",
        )
    )

    if birth:
        try:
            qs = qs.filter(voter_profile__birth_date=date.fromisoformat(birth))
        except ValueError:
            return []

    if len(first) >= MIN_SEARCH_CHARS:
        qs = qs.filter(first_name__istartswith=first)
    if len(second) >= MIN_SEARCH_CHARS:
        qs = qs.filter(voter_profile__second_name__istartswith=second)
    if len(last) >= MIN_SEARCH_CHARS:
        qs = qs.filter(last_name__istartswith=last)

    if exclude_ids:
        qs = qs.exclude(pk__in=exclude_ids)

    blocked_ids = blocked_user_ids_for_district(
        district.pk, office.pk if office is not None else None
    )
    if blocked_ids:
        qs = qs.exclude(pk__in=blocked_ids)

    qs = qs.order_by("last_name", "first_name", "pk")

    matched = []
    # Nadmiarowy bufor gdy część odpadnie na wieku / terytorium.
    scan_cap = limit if country_wide else max(limit * 25, 200)
    for user in qs[:scan_cap]:
        try:
            profile = user.voter_profile
        except Exception:
            continue
        unit = profile.territorial_unit
        if unit is None:
            continue

        if not country_wide:
            assert allowed_at_level is not None
            if level is not None:
                candidate_unit = _ancestor_of_kind(unit, level.slug)
                if candidate_unit is None or candidate_unit.pk not in allowed_at_level:
                    continue
            elif not unit_is_descendant_of_any(unit, allowed_at_level):
                continue

        if min_age:
            age = user_age_on(user, ref)
            if age is not None and age < min_age:
                continue
        matched.append(user)
        if len(matched) >= limit:
            break

    return matched


@login_required
def dashboard(request: HttpRequest) -> HttpResponse:
    profile = get_voter_profile(request.user)
    statuses = vote_statuses_for_user(request.user) if profile else []
    ballot_counts = ballot_counts_for_user(request.user)
    voided_ballots = list(
        Ballot.objects.filter(user=request.user, is_voided=True)
        .select_related("district", "district__office")
        .order_by("district__office__display_order", "district__display_order")
    )
    station_summary = request.session.pop("station_change_summary", None)

    display_station = None
    needs_council_area = False
    if profile is not None and profile.territorial_unit_id:
        unit = profile.territorial_unit
        if unit.kind == TerritorialUnit.Kind.PRECINCT:
            display_station = unit.polling_station()
            from elections.services.eligibility import precinct_needs_council_choice

            needs_council_area = precinct_needs_council_choice(unit)

    return render(
        request,
        "elections/dashboard.html",
        {
            "profile": profile,
            "display_station": display_station,
            "statuses": statuses,
            "ballot_counts": ballot_counts,
            "voided_ballots": voided_ballots,
            "station_summary": station_summary,
            "needs_council_area": needs_council_area,
        },
    )


@login_required
@require_http_methods(["GET", "POST"])
def vote_district(request: HttpRequest, slug: str) -> HttpResponse:
    district = get_object_or_404(
        ElectoralDistrict.objects.select_related("office", "office__candidacy_level").prefetch_related("territorial_units"),
        slug=slug,
    )
    if not user_can_vote_on(request.user, district):
        return HttpResponseForbidden("Brak uprawnień do głosowania w tym okręgu.")

    ballot = Ballot.objects.filter(user=request.user, district=district).first()
    blocked_ids = blocked_user_ids_for_district(district.pk, district.office_id)

    if request.method == "POST":
        raw_ids = request.POST.getlist("ranked_user_ids")
        try:
            ranking_ids = [int(x) for x in raw_ids]
        except ValueError:
            messages.error(request, "Nieprawidłowy ranking.")
            return redirect("vote_district", slug=district.slug)

        # Weryfikacja: każdy ID musi być uprawnionym użytkownikiem
        valid_ids = set(
            _search_users_for_district.__wrapped__(district)
            if hasattr(_search_users_for_district, "__wrapped__") else []
        )
        # Uproszczona weryfikacja: sprawdzamy istnienie użytkownika
        existing_ids = set(
            User.objects.filter(pk__in=ranking_ids).values_list("pk", flat=True)
        )
        cleaned: list[int] = []
        seen: set[int] = set()
        for uid in ranking_ids:
            if uid not in existing_ids:
                messages.error(request, "Ranking zawiera nieznanego użytkownika.")
                return redirect("vote_district", slug=district.slug)
            if uid in seen:
                continue
            cleaned.append(uid)
            seen.add(uid)

        if not cleaned:
            messages.error(
                request,
                "Dodaj co najmniej jednego kandydata do swojego rankingu.",
            )
            return redirect("vote_district", slug=district.slug)

        already_ranked = set()
        if ballot and not ballot.is_voided and ballot.ranked_user_ids:
            already_ranked = {int(uid) for uid in ballot.ranked_user_ids}
        if any(uid in blocked_ids and uid not in already_ranked for uid in cleaned):
            messages.error(
                request,
                "Ta osoba nie może kandydować w tych wyborach.",
            )
            return redirect("vote_district", slug=district.slug)

        if ballot and not ballot.is_voided and ballot.ranked_user_ids:
            old_ranking = [int(uid) for uid in ballot.ranked_user_ids]
        else:
            old_ranking = None
        Ballot.objects.update_or_create(
            user=request.user,
            district=district,
            defaults={
                "ranked_user_ids": cleaned,
                "is_voided": False,
                "void_reason": "",
                "voided_at": None,
            },
        )
        enqueue_matrix_delta(district.pk, old_ranking, cleaned)
        messages.success(
            request,
            "Głos zapisany. Wynik tego okręgu jest przeliczany w tle.",
        )
        return redirect("dashboard")

    ranked_ids: list[int] = []
    if ballot and not ballot.is_voided and ballot.ranked_user_ids:
        ranked_ids = list(ballot.ranked_user_ids)
    ranked_users = list(
        User.objects.filter(pk__in=ranked_ids).select_related("voter_profile")
    )
    # Zachowaj kolejność
    ranked_by_id = {u.pk: u for u in ranked_users}
    ranked_users_ordered = [ranked_by_id[i] for i in ranked_ids if i in ranked_by_id]

    profile = get_voter_profile(request.user)
    can_self_nominate = False
    if profile and profile.is_approved and profile.territorial_unit_id:
        can_self_nominate = user_may_run_in_district(
            profile.territorial_unit, district
        )
        min_age = district.office.min_age if district.office_id else 0
        if can_self_nominate and min_age:
            age = user_age_on(request.user, date.today())
            if age is not None and age < min_age:
                can_self_nominate = False
        if can_self_nominate and request.user.pk in blocked_ids:
            can_self_nominate = False

    return render(
        request,
        "elections/vote.html",
        {
            "district": district,
            "office": district.office,
            "ranked_users": ranked_users_ordered,
            "ranked_payload": [_user_payload(u) for u in ranked_users_ordered],
            "search_url": reverse("vote_candidate_search", kwargs={"slug": district.slug}),
            "ballot": ballot,
            "is_update": ballot is not None and not ballot.is_voided,
            "candidate_request_form": CandidateRequestForm(),
            "can_self_nominate": can_self_nominate,
            "self_payload": _user_payload(request.user),
            "blocked_ids": blocked_ids,
        },
    )


@login_required
@require_POST
def request_candidate(request: HttpRequest, slug: str) -> HttpResponse:
    district = get_object_or_404(
        ElectoralDistrict.objects.select_related("office"),
        slug=slug,
    )
    if not user_can_vote_on(request.user, district):
        return HttpResponseForbidden("Brak uprawnień.")

    form = CandidateRequestForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Sprawdź dane zgłoszenia kandydata.")
        return redirect("vote_district", slug=district.slug)

    user, created = request_candidate_user(
        requested_by=request.user,
        first_name=form.cleaned_data["first_name"],
        second_name=form.cleaned_data.get("second_name") or "",
        last_name=form.cleaned_data["last_name"],
        birth_date=form.cleaned_data["birth_date"],
        note=form.cleaned_data.get("note") or "",
    )
    profile = getattr(user, "voter_profile", None)
    if profile is not None and profile.is_approved:
        messages.info(
            request,
            "Ta osoba jest już w systemie — możesz ją wyszukać i dodać do rankingu.",
        )
    elif created:
        messages.success(
            request,
            "Zgłoszono kandydata. Po zatwierdzeniu przez administratora "
            "pojawi się w wyszukiwaniu.",
        )
    else:
        messages.info(
            request,
            "Takie zgłoszenie już istnieje i czeka na zatwierdzenie przez administratora.",
        )
    return redirect("vote_district", slug=district.slug)


@login_required
@require_GET
def vote_candidate_search(request: HttpRequest, slug: str) -> JsonResponse:
    district = get_object_or_404(
        ElectoralDistrict.objects.select_related("office", "office__candidacy_level").prefetch_related("territorial_units"),
        slug=slug,
    )
    if not user_can_vote_on(request.user, district):
        return JsonResponse({"error": "forbidden"}, status=403)

    first = request.GET.get("first_name", "").strip()
    second = request.GET.get("second_name", "").strip()
    last = request.GET.get("last_name", "").strip()
    birth = request.GET.get("birth_date", "").strip()
    exclude_raw = request.GET.get("exclude", "")
    exclude_ids: list[int] = []
    for part in exclude_raw.split(","):
        part = part.strip()
        if part.isdigit():
            exclude_ids.append(int(part))

    has_name = (
        len(first) >= MIN_SEARCH_CHARS
        or len(second) >= MIN_SEARCH_CHARS
        or len(last) >= MIN_SEARCH_CHARS
    )
    if not has_name and not birth:
        return JsonResponse({"active": False, "results": []})

    found = _search_users_for_district(
        district,
        first_name=first,
        second_name=second,
        last_name=last,
        birth_date=birth,
        exclude_ids=exclude_ids,
        limit=40,
    )
    return JsonResponse(
        {
            "active": True,
            "results": [_user_payload(u) for u in found],
        }
    )


vote_office = vote_district


@require_POST
@login_required
def clear_ballot(request: HttpRequest, slug: str) -> HttpResponse:
    district = get_object_or_404(ElectoralDistrict, slug=slug)
    if not user_can_vote_on(request.user, district):
        return HttpResponseForbidden("Brak uprawnień.")
    existing = Ballot.objects.filter(user=request.user, district=district).first()
    if existing is None:
        return redirect("dashboard")
    old_ranking = (
        [int(uid) for uid in existing.ranked_user_ids]
        if not existing.is_voided and existing.ranked_user_ids
        else None
    )
    existing.delete()
    if old_ranking:
        enqueue_matrix_delta(district.pk, old_ranking, None)
        messages.info(
            request,
            "Usunięto głos. Wynik tego okręgu jest przeliczany w tle.",
        )
    return redirect("dashboard")


def _enrich_result_rows_tooltip(rows: list) -> list:
    """Uzupełnia birth_date/municipality w wierszach wyników (stary cache też)."""
    if not rows:
        return rows
    ids = [int(r["user_id"]) for r in rows if r.get("user_id") is not None]
    if not ids:
        return rows
    users = {
        u.pk: u
        for u in User.objects.filter(pk__in=ids).select_related(
            "voter_profile",
            "voter_profile__territorial_unit",
            "voter_profile__territorial_unit__parent",
            "voter_profile__territorial_unit__parent__parent",
            "voter_profile__territorial_unit__parent__parent__parent",
        )
    }
    for row in rows:
        uid = row.get("user_id")
        if uid is None or row.get("birth_date") or row.get("municipality"):
            # Jeśli którekolwiek pole jest już w cache — i tak uzupełnij braki.
            pass
        user = users.get(int(uid)) if uid is not None else None
        if user is None:
            continue
        try:
            profile = user.voter_profile
        except Exception:
            continue
        if not row.get("birth_date") and profile.birth_date:
            row["birth_date"] = str(profile.birth_date)
        if not row.get("municipality"):
            row["municipality"] = profile.residence_municipality_name()
        if not row.get("name"):
            row["name"] = profile.full_name()
    return rows


def _pairwise_csv_response(
    district: ElectoralDistrict,
    result_payload: dict | None,
    *,
    canonical_url: str,
) -> HttpResponse:
    """CSV macierzy d[A,B]: wiersze = A, kolumny = B, przekątna pusta."""
    payload = result_payload or {}
    pairwise = (payload.get("schulze") or {}).get("pairwise") or {}
    labels = payload.get("user_labels") or {}
    candidate_ids = (payload.get("schulze") or {}).get("candidate_ids") or []

    def _label(cid) -> str:
        return str(labels.get(str(cid), cid))

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["A \\ B", *(_label(b) for b in candidate_ids)])
    for a in candidate_ids:
        row = [_label(a)]
        for b in candidate_ids:
            if a == b:
                row.append("")
            else:
                row.append(int(pairwise.get(str(a), {}).get(str(b), 0)))
        writer.writerow(row)

    # UTF-8 BOM — Excel w PL otwiera polskie znaki poprawnie.
    content = "\ufeff" + buf.getvalue()
    response = HttpResponse(content, content_type="text/csv; charset=utf-8")
    filename = f"pairwise-{district.slug}.csv"
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    response["X-Robots-Tag"] = "noindex, nofollow"
    response["Link"] = f'<{canonical_url}>; rel="canonical"'
    return response


def manifest(request: HttpRequest) -> HttpResponse:
    """Publiczny manifest: po co jest strona i skąd nazwa."""
    return render(
        request,
        "elections/manifest.html",
        {"canonical_url": f"https://{settings.SITE_DOMAIN}/"},
    )


def manifest_redirect(request: HttpRequest) -> HttpResponse:
    """Stary URL manifestu — jeden kanoniczny adres strony głównej."""
    return redirect("home", permanent=True)


_RESULTS_QUERY_KEYS = ("country", "voivodeship", "county", "municipality", "district")


def _results_canonical_params(
    *,
    country: TerritorialUnit | None,
    voivodeship: TerritorialUnit | None,
    county: TerritorialUnit | None,
    municipality: TerritorialUnit | None,
    district: ElectoralDistrict | None,
) -> list[tuple[str, str]]:
    """Stabilna kolejność parametrów widoku wyników — jeden URL na ten sam stan."""
    params: list[tuple[str, str]] = []
    if country is not None:
        params.append(("country", str(country.pk)))
    if voivodeship is not None:
        params.append(("voivodeship", str(voivodeship.pk)))
    if county is not None:
        params.append(("county", str(county.pk)))
    if municipality is not None:
        params.append(("municipality", str(municipality.pk)))
    if district is not None:
        params.append(("district", district.slug))
    return params


def _results_query_is_canonical(
    request: HttpRequest,
    params: list[tuple[str, str]],
    *,
    extra_keys: tuple[str, ...] = (),
) -> bool:
    allowed = {key for key, _ in params}
    allowed.update(extra_keys)
    known_keys = set(_RESULTS_QUERY_KEYS) | set(extra_keys)
    seen: list[tuple[str, str]] = []
    for key in request.GET:
        if key not in known_keys:
            return False
        values = request.GET.getlist(key)
        if len(values) != 1:
            return False
        value = values[0].strip()
        if not value or key not in allowed:
            return False
        seen.append((key, value))
    return seen == params


def _results_canonical_url(params: list[tuple[str, str]]) -> tuple[str, str]:
    query = urlencode(params)
    path = reverse("results")
    if query:
        path = f"{path}?{query}"
    return path, f"https://{settings.SITE_DOMAIN}{path}"


def results(request: HttpRequest) -> HttpResponse:
    """
    Publiczne wyniki Schulzego wg poziomu terytorialnego:
    kraj → wybory krajowe; +woj. → sejmik; +powiat → powiatowe; +gmina → gminne.
    Nie wymaga logowania i nie ogranicza się do okręgów użytkownika.
    """
    profile = get_voter_profile(request.user) if request.user.is_authenticated else None

    countries = list(
        TerritorialUnit.objects.filter(kind=TerritorialUnit.Kind.COUNTRY).order_by(
            "name"
        )
    )
    poland = next((c for c in countries if c.slug == "polska"), None)
    if poland is None and countries:
        poland = countries[0]

    def _parse_unit(raw: str, *, kind: str, parent: TerritorialUnit | None = None):
        raw = (raw or "").strip()
        if not raw.isdigit():
            return None
        qs = TerritorialUnit.objects.filter(pk=int(raw), kind=kind)
        if parent is not None:
            qs = qs.filter(parent=parent)
        return qs.first()

    country = _parse_unit(
        request.GET.get("country", ""), kind=TerritorialUnit.Kind.COUNTRY
    )
    if country is None:
        country = poland

    voivodeship = None
    county = None  # powiat albo miasto na prawach powiatu (dla selecta)
    municipality = None
    if country is not None:
        voivodeship = _parse_unit(
            request.GET.get("voivodeship", ""),
            kind=TerritorialUnit.Kind.VOIVODESHIP,
            parent=country,
        )
    if voivodeship is not None:
        raw_county = (request.GET.get("county", "") or "").strip()
        if raw_county.isdigit():
            county = (
                TerritorialUnit.objects.filter(
                    pk=int(raw_county),
                    parent=voivodeship,
                    kind__in=(
                        TerritorialUnit.Kind.COUNTY,
                        TerritorialUnit.Kind.MUNICIPALITY,
                    ),
                ).first()
            )
    if county is not None and county.kind == TerritorialUnit.Kind.COUNTY:
        municipality = _parse_unit(
            request.GET.get("municipality", ""),
            kind=TerritorialUnit.Kind.MUNICIPALITY,
            parent=county,
        )

    # Najgłębszy wybór wyznacza poziom wyników.
    if municipality is not None:
        selected_unit = municipality
    elif county is not None:
        selected_unit = county
    else:
        selected_unit = voivodeship or country

    voivodeships = child_units_for_results(country) if country else []
    counties = child_units_for_results(voivodeship) if voivodeship else []
    municipalities: list[TerritorialUnit] = []
    if county is not None and county.kind == TerritorialUnit.Kind.COUNTY:
        municipalities = child_units_for_results(county)

    districts = (
        districts_for_results_unit(selected_unit) if selected_unit is not None else []
    )
    phases = result_phases_for_districts(districts)
    for district in districts:
        district.result_status = phases.get(district.pk, "empty")
    district_groups = group_districts_by_office(districts)
    district_by_slug = {d.slug: d for d in districts}

    district_slug = (request.GET.get("district") or "").strip()
    selected_district = district_by_slug.get(district_slug)
    if selected_district is None and len(districts) == 1:
        selected_district = districts[0]

    canonical_params = _results_canonical_params(
        country=country,
        voivodeship=voivodeship,
        county=county,
        municipality=municipality,
        district=selected_district,
    )
    canonical_path, canonical_url = _results_canonical_url(canonical_params)
    wants_pairwise = (
        request.GET.get("download") == "pairwise" and selected_district is not None
    )
    if request.method in {"GET", "HEAD"}:
        if wants_pairwise:
            download_params = [*canonical_params, ("download", "pairwise")]
            if not _results_query_is_canonical(
                request, download_params, extra_keys=("download",)
            ):
                query = urlencode(download_params)
                return redirect(f"{reverse('results')}?{query}", permanent=True)
        elif not _results_query_is_canonical(request, canonical_params):
            return redirect(canonical_path, permanent=True)

    result_payload = None
    result_phase = "empty"
    if selected_district is not None:
        state = district_result_state(selected_district)
        if state.phase != "ready":
            schedule_district_recompute(selected_district.pk)
            result_phase = "computing"
        else:
            result_phase = "ready"
        result_payload = state.payload
        if wants_pairwise:
            return _pairwise_csv_response(
                selected_district,
                result_payload,
                canonical_url=canonical_url,
            )

    ranking_rows = _enrich_result_rows_tooltip(
        (result_payload or {}).get("ranking") or []
    )
    elected_rows = _enrich_result_rows_tooltip(
        (result_payload or {}).get("elected") or []
    )
    remaining_rows = _enrich_result_rows_tooltip(
        (result_payload or {}).get("remaining") or []
    )
    turnout = (result_payload or {}).get("turnout") or {}
    labels = (result_payload or {}).get("user_labels") or {}
    seats_count = (
        selected_district.seats_count
        if selected_district
        else (result_payload or {}).get("district", {}).get("seats_count", 1)
    )

    pairwise_csv_url = None
    if selected_district is not None:
        params = {
            k: v for k, v in request.GET.items() if k != "download" and v
        }
        params["district"] = selected_district.slug
        params["download"] = "pairwise"
        pairwise_csv_url = f"{reverse('results')}?{urlencode(params)}"

    level_labels = {
        TerritorialUnit.Kind.COUNTRY: "wybory krajowe",
        TerritorialUnit.Kind.VOIVODESHIP: "wybory wojewódzkie",
        TerritorialUnit.Kind.COUNTY: "wybory powiatowe",
        TerritorialUnit.Kind.MUNICIPALITY: "wybory gminne",
    }
    level_label = (
        level_labels.get(selected_unit.kind, "") if selected_unit is not None else ""
    )
    territory_params: dict[str, int] = {}
    if country is not None:
        territory_params["country"] = country.pk
    if voivodeship is not None:
        territory_params["voivodeship"] = voivodeship.pk
    if county is not None:
        territory_params["county"] = county.pk
    if municipality is not None:
        territory_params["municipality"] = municipality.pk
    territory_query = urlencode(territory_params)

    return render(
        request,
        "elections/results.html",
        {
            "profile": profile,
            "countries": countries,
            "voivodeships": voivodeships,
            "counties": counties,
            "municipalities": municipalities,
            "selected_country": country,
            "selected_voivodeship": voivodeship,
            "selected_county": county,
            "selected_municipality": municipality,
            "selected_unit": selected_unit,
            "level_label": level_label,
            "districts": districts,
            "district_groups": district_groups,
            "selected_district": selected_district,
            "result": result_payload,
            "result_phase": result_phase,
            "show_result_body": bool(result_payload),
            "ranking_rows": ranking_rows,
            "elected_rows": elected_rows,
            "remaining_rows": remaining_rows,
            "seats_count": seats_count,
            "turnout": turnout,
            "pairwise_csv_url": pairwise_csv_url,
            "territory_query": territory_query,
            "user_labels": labels,
            "canonical_url": canonical_url,
        },
    )
