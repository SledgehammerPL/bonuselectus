"""
Zmiana obwodu wyborczego użytkownika (UI: wybór komisji → zapis precinct)
z zamrażaniem / przywracaniem głosów.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from django.contrib.auth.models import AbstractBaseUser
from django.db import transaction
from django.utils import timezone

from elections.models import Ballot, ElectoralDistrict, VoterProfile
from elections.services.eligibility import get_eligible_districts, get_voter_profile
from elections.services.results import enqueue_matrix_delta
from geo.models import PollingStation, TerritorialUnit


VOID_REASON_STATION_CHANGE = Ballot.VoidReason.CHANGE_OF_POLLING_STATION


@dataclass
class StationChangePreview:
    current_precinct: TerritorialUnit | None
    new_station: PollingStation
    new_precinct: TerritorialUnit
    districts_to_void: list[ElectoralDistrict] = field(default_factory=list)
    districts_to_restore: list[ElectoralDistrict] = field(default_factory=list)
    districts_unchanged_active: list[ElectoralDistrict] = field(default_factory=list)

    @property
    def offices_to_void(self) -> list[ElectoralDistrict]:
        return self.districts_to_void

    @property
    def offices_to_restore(self) -> list[ElectoralDistrict]:
        return self.districts_to_restore

    @property
    def current_station(self) -> PollingStation | None:
        """Komisja reprezentująca aktualny obwód (do UI)."""
        if self.current_precinct is None:
            return None
        return self.current_precinct.polling_station()


@dataclass
class StationChangeResult:
    previous_precinct: TerritorialUnit | None
    new_precinct: TerritorialUnit
    new_station: PollingStation
    voided_districts: list[ElectoralDistrict]
    restored_districts: list[ElectoralDistrict]
    active_ballots: int
    voided_ballots: int

    @property
    def previous_station(self) -> PollingStation | None:
        if self.previous_precinct is None:
            return None
        return self.previous_precinct.polling_station()

    @property
    def voided_offices(self) -> list[ElectoralDistrict]:
        return self.voided_districts

    @property
    def restored_offices(self) -> list[ElectoralDistrict]:
        return self.restored_districts


def council_slices(precinct: TerritorialUnit):
    return TerritorialUnit.objects.filter(
        parent=precinct,
        kind=TerritorialUnit.Kind.PRECINCT,
        electoral_districts__office__slug="radny-gminy",
    ).distinct()


def voting_unit_for_station(
    station: PollingStation, area_id: int | None
) -> TerritorialUnit:
    """
    Obwód zapisywany w profilu.

    Komisja z jednym okręgiem rady gminy → jej obwód.
    Komisja z kilkoma jednomandatowymi okręgami → wybrany węzeł okręgu.
    """
    if station.precinct_id is None:
        raise ValueError("Komisja nie ma przypisanego obwodu.")
    precinct = station.precinct
    slices = {u.pk: u for u in council_slices(precinct)}
    if not slices:
        return precinct
    if area_id is None:
        if len(slices) == 1:
            return next(iter(slices.values()))
        raise ValueError("Wybierz okręg do rady gminy — ta komisja obsługuje kilka.")
    unit = slices.get(area_id)
    if unit is None:
        raise ValueError("Wybrany okręg nie należy do tej komisji.")
    return unit


def preview_station_change(
    user: AbstractBaseUser,
    new_station: PollingStation,
    *,
    area_id: int | None = None,
) -> StationChangePreview:
    profile = get_voter_profile(user)
    current = profile.territorial_unit if profile else None
    new_precinct = voting_unit_for_station(new_station, area_id)

    new_eligible_ids = set(
        get_eligible_districts(precinct=new_precinct, only_open=False).values_list(
            "pk", flat=True
        )
    )
    ballots = list(
        Ballot.objects.filter(user=user).select_related("district", "district__office")
    )

    to_void: list[ElectoralDistrict] = []
    to_restore: list[ElectoralDistrict] = []
    unchanged: list[ElectoralDistrict] = []

    for ballot in ballots:
        district = ballot.district
        eligible = district.pk in new_eligible_ids
        if eligible:
            if ballot.is_voided:
                to_restore.append(district)
            else:
                unchanged.append(district)
        elif not ballot.is_voided:
            to_void.append(district)

    return StationChangePreview(
        current_precinct=current,
        new_station=new_station,
        new_precinct=new_precinct,
        districts_to_void=to_void,
        districts_to_restore=to_restore,
        districts_unchanged_active=unchanged,
    )


@transaction.atomic
def change_user_polling_station(
    user: AbstractBaseUser,
    new_station: PollingStation,
    *,
    area_id: int | None = None,
) -> StationChangeResult:
    """UI wybiera komisję; w modelu zapisujemy obwód albo jeden okręg rady gminy."""
    new_precinct = voting_unit_for_station(new_station, area_id)

    profile = get_voter_profile(user)
    if profile is None:
        profile = VoterProfile.objects.create(
            user=user,
            territorial_unit=new_precinct,
        )
        previous = None
    else:
        previous = profile.territorial_unit
        if previous and previous.pk == new_precinct.pk:
            active = Ballot.objects.filter(user=user, is_voided=False).count()
            voided = Ballot.objects.filter(user=user, is_voided=True).count()
            return StationChangeResult(
                previous_precinct=previous,
                new_precinct=new_precinct,
                new_station=new_station,
                voided_districts=[],
                restored_districts=[],
                active_ballots=active,
                voided_ballots=voided,
            )
        profile.territorial_unit = new_precinct
        profile.save(update_fields=["territorial_unit"])

    new_eligible_ids = set(
        get_eligible_districts(precinct=new_precinct, only_open=False).values_list(
            "pk", flat=True
        )
    )

    ballots = list(Ballot.objects.filter(user=user).select_related("district"))
    now = timezone.now()
    voided_districts: list[ElectoralDistrict] = []
    restored_districts: list[ElectoralDistrict] = []

    for ballot in ballots:
        district = ballot.district
        eligible = district.pk in new_eligible_ids
        ranking = [int(uid) for uid in ballot.ranked_user_ids or []]

        if eligible:
            if ballot.is_voided:
                if ranking:
                    enqueue_matrix_delta(district.pk, None, ranking)
                ballot.is_voided = False
                ballot.void_reason = ""
                ballot.voided_at = None
                ballot.save(
                    update_fields=["is_voided", "void_reason", "voided_at", "updated_at"]
                )
                restored_districts.append(district)
        else:
            if not ballot.is_voided:
                if ranking:
                    enqueue_matrix_delta(district.pk, ranking, None)
                ballot.is_voided = True
                ballot.void_reason = VOID_REASON_STATION_CHANGE
                ballot.voided_at = now
                ballot.save(
                    update_fields=["is_voided", "void_reason", "voided_at", "updated_at"]
                )
                voided_districts.append(district)

    active = Ballot.objects.filter(user=user, is_voided=False).count()
    voided = Ballot.objects.filter(user=user, is_voided=True).count()

    return StationChangeResult(
        previous_precinct=previous,
        new_precinct=new_precinct,
        new_station=new_station,
        voided_districts=voided_districts,
        restored_districts=restored_districts,
        active_ballots=active,
        voided_ballots=voided,
    )
