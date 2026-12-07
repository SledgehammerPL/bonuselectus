"""Cache wyników Schulzego per okręg + frekwencja."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from django.contrib.auth import get_user_model
from django.db.models import Count, F
from django.utils import timezone

from elections.models import (
    Ballot,
    ElectionResultCache,
    ElectoralDistrict,
    Office,
    ResultMatrixDelta,
    VoterProfile,
)
from elections.services.schulze import SchulzeResult, compute_schulze
from geo.models import TerritorialUnit

User = get_user_model()


def voters_who_voted_count() -> int:
    """Liczba osób, które oddały choć jeden głos.

    Liczy użytkownika raz, także gdy głosował w wielu okręgach albo głos
    został później unieważniony. Pusty ranking nie jest głosem.
    """
    return (
        Ballot.objects.exclude(ranked_user_ids=[])
        .aggregate(n=Count("user_id", distinct=True))["n"]
    )


def eligible_voter_count(
    district: ElectoralDistrict,
    *,
    should_abort: Callable[[], None] | None = None,
    on_progress: Callable[[], None] | None = None,
) -> int:
    """
    Liczba wyborców uprawnionych do głosowania w okręgu.

    Iteruje profile z obwodem (jest ich mało względem drzewa PKW) i sprawdza,
    czy obwód leży w poddrzewie jednostek okręgu — zamiast BFS po wszystkich
    obwodach województwa.
    """
    from elections.models import unit_is_descendant_of_any

    district_unit_ids = set(
        district.territorial_units.values_list("pk", flat=True)
    )
    if not district_unit_ids:
        return 0

    profiles = (
        VoterProfile.objects.filter(
            territorial_unit__kind=TerritorialUnit.Kind.PRECINCT,
        )
        .select_related(
            "territorial_unit",
            "territorial_unit__parent",
            "territorial_unit__parent__parent",
            "territorial_unit__parent__parent__parent",
            "territorial_unit__parent__parent__parent__parent",
        )
        .iterator(chunk_size=2000)
    )
    total = 0
    for index, profile in enumerate(profiles, start=1):
        if index % 2000 == 0:
            if should_abort is not None:
                should_abort()
            if on_progress is not None:
                on_progress()
        if profile.territorial_unit_id and unit_is_descendant_of_any(
            profile.territorial_unit, district_unit_ids
        ):
            total += 1
    return total


def ballot_fingerprint(
    district: ElectoralDistrict,
    *,
    should_abort: Callable[[], None] | None = None,
) -> str:
    rows = (
        Ballot.objects.filter(district=district, is_voided=False)
        .order_by("id")
        .values_list("id", "updated_at", "ranked_user_ids", "is_voided")
        .iterator(chunk_size=2000)
    )
    h = hashlib.sha256()
    for index, (pk, updated, ranked, is_voided) in enumerate(rows, start=1):
        if should_abort is not None and index % 2000 == 0:
            should_abort()
        h.update(f"{pk}:{updated.isoformat()}:{ranked}:{is_voided}".encode())
    from elections.services.blocks import blocked_user_ids_for_district

    blocked = sorted(blocked_user_ids_for_district(district.pk, district.office_id))
    h.update(
        f"|seats:{district.seats_count}|district:{district.pk}|blocked:{blocked}".encode()
    )
    return h.hexdigest()


def compute_district_schulze(
    district: ElectoralDistrict,
    *,
    should_abort: Callable[[], None] | None = None,
) -> SchulzeResult:
    """Osoby z kart tego okręgu, bez aktywnie zablokowanych kandydatów."""
    from elections.services.blocks import (
        blocked_user_ids_for_district,
        ranking_without_blocked,
    )

    blocked = blocked_user_ids_for_district(district.pk, district.office_id)
    ids: set[int] = set()
    rankings: list[list[int]] = []
    ballots = (
        Ballot.objects.filter(district=district, is_voided=False)
        .values_list("ranked_user_ids", flat=True)
        .iterator(chunk_size=2000)
    )
    for index, ranked in enumerate(ballots, start=1):
        if should_abort is not None and index % 2000 == 0:
            should_abort()
        row = ranking_without_blocked(list(ranked or []), blocked) or []
        rankings.append(row)
        ids.update(row)
    if should_abort is not None:
        should_abort()
    return compute_schulze(
        sorted(ids),
        rankings,
        seats_count=district.seats_count,
        should_abort=should_abort,
    )


compute_office_schulze = compute_district_schulze


def build_result_payload(
    district: ElectoralDistrict,
    result: SchulzeResult,
    *,
    should_abort: Callable[[], None] | None = None,
    on_progress: Callable[[], None] | None = None,
) -> dict[str, Any]:
    user_ids = result.candidate_ids
    users = {
        u.pk: u
        for u in User.objects.filter(pk__in=user_ids).select_related(
            "voter_profile",
            "voter_profile__territorial_unit",
            "voter_profile__territorial_unit__parent",
            "voter_profile__territorial_unit__parent__parent",
            "voter_profile__territorial_unit__parent__parent__parent",
        )
    }

    def user_label(uid: int) -> str:
        u = users.get(uid)
        if u is None:
            return str(uid)
        try:
            return u.voter_profile.full_name()
        except Exception:
            full = f"{u.first_name} {u.last_name}".strip()
            return full or u.email or str(uid)

    def user_tooltip(uid: int) -> dict[str, Any]:
        u = users.get(uid)
        if u is None:
            return {"birth_date": None, "municipality": None}
        try:
            profile = u.voter_profile
        except Exception:
            return {"birth_date": None, "municipality": None}
        birth = str(profile.birth_date) if profile.birth_date else None
        municipality = profile.residence_municipality_name()
        return {"birth_date": birth, "municipality": municipality}

    eligible = eligible_voter_count(
        district, should_abort=should_abort, on_progress=on_progress
    )
    ballots = result.ballot_count
    turnout_pct = round((ballots / eligible) * 100, 1) if eligible else 0.0

    ranking_rows = []
    for row in result.ranking:
        uid = row.candidate_id
        if row.is_tied_at_threshold:
            status = "Remis na progu mandatowym"
        elif row.is_elected:
            status = "Wybrany"
        else:
            status = "Nieobsadzony"
        tip = user_tooltip(uid)
        ranking_rows.append(
            {
                "user_id": uid,
                "name": user_label(uid),
                "birth_date": tip["birth_date"],
                "municipality": tip["municipality"],
                "place": row.place,
                "schulze_wins": row.schulze_wins,
                "first_preferences": row.first_preferences,
                "is_winner": row.is_elected,
                "is_elected": row.is_elected,
                "is_tied_winner": row.is_tied_winner,
                "is_tied_at_threshold": row.is_tied_at_threshold,
                "status": status,
            }
        )

    labels = {str(uid): user_label(uid) for uid in user_ids}
    elected_rows = [r for r in ranking_rows if r["is_elected"]]
    remaining_rows = [r for r in ranking_rows if not r["is_elected"]]

    return {
        "district": {
            "id": district.pk,
            "slug": district.slug,
            "name": district.name,
            "seats_count": district.seats_count,
        },
        "office": {
            "id": district.office_id,
            "slug": district.office.slug,
            "name": district.office.name,
        },
        "schulze": result.to_payload(),
        "ranking": ranking_rows,
        "elected": elected_rows,
        "remaining": remaining_rows,
        "user_labels": labels,
        "turnout": {
            "ballots": ballots,
            "eligible_voters": eligible,
            "percent": turnout_pct,
        },
        "computed_at": timezone.now().isoformat(),
    }


def ensure_result_cache(district_id: int) -> ElectionResultCache:
    cache, _created = ElectionResultCache.objects.get_or_create(
        district_id=district_id,
        defaults={
            "is_stale": True,
            "status": ElectionResultCache.Status.COMPUTING,
            "payload": {},
        },
    )
    return cache


def enqueue_matrix_delta(
    district_id: int,
    old_ranking: list[int] | None,
    new_ranking: list[int] | None,
) -> None:
    """Dopisz zmianę głosu do kolejki żywej macierzy. Ścieżek nie przerywa."""
    if old_ranking == new_ranking:
        return
    ensure_result_cache(district_id)
    ResultMatrixDelta.objects.create(
        district_id=district_id,
        old_ranking=old_ranking,
        new_ranking=new_ranking,
    )
    ElectionResultCache.objects.filter(district_id=district_id).update(
        is_stale=True,
        status=ElectionResultCache.Status.COMPUTING,
    )
    from elections.services.compute_runner import schedule_district_recompute

    schedule_district_recompute(district_id)


def invalidate_district_results(district: ElectoralDistrict | int) -> None:
    """Wymuś odbudowę macierzy z kart (np. po zmianie spoza kolejki delt)."""
    district_id = district.pk if isinstance(district, ElectoralDistrict) else district
    ensure_result_cache(district_id)
    ResultMatrixDelta.objects.filter(district_id=district_id).delete()
    ElectionResultCache.objects.filter(district_id=district_id).update(
        live_state={},
        snapshot_state={},
        is_stale=True,
        status=ElectionResultCache.Status.COMPUTING,
        generation=F("generation") + 1,
        lock_token="",
        locked_at=None,
    )
    from elections.services.compute_runner import schedule_district_recompute

    schedule_district_recompute(district_id)


invalidate_office_results = invalidate_district_results


def recompute_district_results(district: ElectoralDistrict) -> ElectionResultCache:
    """Odbuduj macierz z kart i policz ścieżki synchronicznie."""
    ensure_result_cache(district.pk)
    ResultMatrixDelta.objects.filter(district_id=district.pk).delete()
    ElectionResultCache.objects.filter(district_id=district.pk).update(
        live_state={},
        snapshot_state={},
        is_stale=True,
        status=ElectionResultCache.Status.COMPUTING,
        generation=F("generation") + 1,
        lock_token="",
        locked_at=None,
    )
    from elections.services.compute_runner import compute_until_settled

    compute_until_settled(district.pk)
    return ElectionResultCache.objects.get(district_id=district.pk)


recompute_office_results = recompute_district_results


def get_cached_result(
    district: ElectoralDistrict, *, recompute_if_stale: bool = False
) -> dict[str, Any] | None:
    """Odczyt cache. Liczy synchronicznie tylko gdy `recompute_if_stale=True`."""
    cache = ElectionResultCache.objects.filter(district=district).first()
    if cache is not None and cache.includes_all_votes:
        return cache.payload
    if not recompute_if_stale:
        if cache is not None and cache.computed_at is not None:
            return cache.payload
        return None
    from elections.services.compute_runner import compute_until_settled

    ensure_result_cache(district.pk)
    compute_until_settled(district.pk, quiet_seconds=0)
    cache = ElectionResultCache.objects.get(district_id=district.pk)
    return cache.payload


@dataclass(frozen=True)
class DistrictResultState:
    payload: dict[str, Any] | None
    phase: str
    includes_all_votes: bool


def _phase_of(cache: ElectionResultCache | None) -> str:
    if cache is None:
        return "empty"
    if cache.includes_all_votes:
        return "ready"
    pending = (
        cache.is_stale
        or cache.status == ElectionResultCache.Status.COMPUTING
        or cache.generation != cache.computed_generation
    )
    if pending:
        return "computing"
    if cache.computed_at is not None:
        return "ready"
    return "empty"


def district_result_state(district: ElectoralDistrict) -> DistrictResultState:
    cache = ElectionResultCache.objects.filter(district=district).first()
    payload = None
    if cache is not None and cache.computed_at is not None and cache.payload:
        payload = cache.payload
    return DistrictResultState(
        payload=payload,
        phase=_phase_of(cache),
        includes_all_votes=bool(cache and cache.includes_all_votes),
    )


def result_phases_for_districts(
    districts: list[ElectoralDistrict],
) -> dict[int, str]:
    if not districts:
        return {}
    caches = ElectionResultCache.objects.filter(
        district_id__in=[district.pk for district in districts]
    ).only(
        "district_id",
        "status",
        "is_stale",
        "generation",
        "computed_generation",
        "computed_at",
    )
    return {cache.district_id: _phase_of(cache) for cache in caches}


def recompute_all_results() -> int:
    count = 0
    for district in ElectoralDistrict.objects.select_related("office").iterator():
        recompute_district_results(district)
        count += 1
    return count


# Poziomy filtra wyników (bez obwodów).
_RESULTS_FILTER_KINDS = (
    TerritorialUnit.Kind.COUNTRY,
    TerritorialUnit.Kind.VOIVODESHIP,
    TerritorialUnit.Kind.COUNTY,
    TerritorialUnit.Kind.MUNICIPALITY,
)


def offices_for_results_level(kind: str) -> list[Office]:
    """Urzędy widoczne w wynikach na danym poziomie (`results_visibility_level`)."""
    return list(
        Office.objects.filter(results_visibility_level__slug=kind)
        .select_related("results_visibility_level", "candidacy_level")
        .order_by("display_order", "name")
    )


def _district_covers_unit_q(unit: TerritorialUnit):
    """
    Okręg „należy” do jednostki, gdy ma powiązanie z nią, jej potomkiem
    albo jej przodkiem (do 3 poziomów w dół — kraj→…→obwód).
    """
    from django.db.models import Q

    ancestor_ids = [u.pk for u in unit.get_ancestors(include_self=True)]
    q = Q(territorial_units__pk__in=ancestor_ids)
    q |= Q(territorial_units=unit)
    q |= Q(territorial_units__parent=unit)
    q |= Q(territorial_units__parent__parent=unit)
    q |= Q(territorial_units__parent__parent__parent=unit)
    return q


def districts_for_results_unit(unit: TerritorialUnit) -> list[ElectoralDistrict]:
    """
    Okręgi urzędów z `results_visibility_level == unit.kind`, w zasięgu jednostki.

    Kraj → np. prezydent (wybory wspólne dla kraju).
    Województwo → Sejm / Senat / PE / sejmik w tym województwie.
    Powiat → rada powiatu.
    Gmina → rada gminy + wójt/burmistrz/prezydent.
    """
    if unit.kind not in _RESULTS_FILTER_KINDS:
        return []

    offices = offices_for_results_level(unit.kind)
    if not offices:
        return []

    office_ids = [o.pk for o in offices]
    qs = (
        ElectoralDistrict.objects.filter(office_id__in=office_ids)
        .select_related(
            "office",
            "office__candidacy_level",
            "office__results_visibility_level",
        )
        .order_by("office__display_order", "display_order", "name")
    )

    if unit.kind == TerritorialUnit.Kind.COUNTRY:
        return list(qs.distinct())

    return list(qs.filter(_district_covers_unit_q(unit)).distinct())


def group_districts_by_office(
    districts: list[ElectoralDistrict],
) -> list[dict[str, Any]]:
    groups: list[dict[str, Any]] = []
    by_office: dict[int, dict[str, Any]] = {}
    for district in districts:
        office = district.office
        bucket = by_office.get(office.pk)
        if bucket is None:
            bucket = {"office": office, "districts": []}
            by_office[office.pk] = bucket
            groups.append(bucket)
        bucket["districts"].append(district)
    return groups


def child_units_for_results(parent: TerritorialUnit) -> list[TerritorialUnit]:
    """Dzieci do selectów wyników (woj. → powiaty + gminy na prawach powiatu)."""
    if parent.kind == TerritorialUnit.Kind.COUNTRY:
        return list(
            TerritorialUnit.objects.filter(
                parent=parent, kind=TerritorialUnit.Kind.VOIVODESHIP
            ).order_by("name")
        )
    if parent.kind == TerritorialUnit.Kind.VOIVODESHIP:
        counties = list(
            TerritorialUnit.objects.filter(
                parent=parent, kind=TerritorialUnit.Kind.COUNTY
            ).order_by("name")
        )
        cities = list(
            TerritorialUnit.objects.filter(
                parent=parent, kind=TerritorialUnit.Kind.MUNICIPALITY
            ).order_by("name")
        )
        return counties + cities
    if parent.kind == TerritorialUnit.Kind.COUNTY:
        return list(
            TerritorialUnit.objects.filter(
                parent=parent, kind=TerritorialUnit.Kind.MUNICIPALITY
            ).order_by("name")
        )
    return []

