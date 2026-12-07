"""Blokady kandydowania.

Zapisane karty zostają. Do macierzy osoba wchodzi tylko wtedy,
gdy w danym okręgu nie ma aktywnej blokady. Nałożenie i zdjęcie
blokady przebudowuje macierz z kart, zamiast dokładać deltę.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass

from django.db.models import Q

from elections.models import Ballot, CandidacyBlock, ElectoralDistrict

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BlockSnapshot:
    user_id: int
    kind: str
    office_id: int | None
    district_ids: frozenset[int]
    is_active: bool


def snapshot_block(block: CandidacyBlock) -> BlockSnapshot:
    return BlockSnapshot(
        user_id=block.user_id,
        kind=block.kind,
        office_id=block.office_id,
        district_ids=frozenset(block.districts.values_list("pk", flat=True)),
        is_active=block.is_active,
    )


def blocked_user_ids_for_district(
    district_id: int, office_id: int | None = None
) -> set[int]:
    """Osoby, które w tym okręgu nie mogą kandydować."""
    if office_id is None:
        office_id = (
            ElectoralDistrict.objects.filter(pk=district_id)
            .values_list("office_id", flat=True)
            .first()
        )
    covered = Q(kind=CandidacyBlock.Kind.ALL) | Q(
        kind=CandidacyBlock.Kind.ELECTIONS, districts__pk=district_id
    )
    if office_id is not None:
        covered |= Q(kind=CandidacyBlock.Kind.OFFICE, office_id=office_id)
    return set(
        CandidacyBlock.objects.filter(is_active=True)
        .filter(covered)
        .values_list("user_id", flat=True)
        .distinct()
    )


def ranking_without_blocked(
    ranking: Sequence[int] | None,
    blocked: set[int],
) -> list[int] | None:
    """Zostaw kolejność. None = brak karty. Pusta lista = karta bez dopuszczonych osób."""
    if ranking is None:
        return None
    if not blocked:
        return [int(item) for item in ranking]
    return [int(item) for item in ranking if int(item) not in blocked]


def _districts_touched(snap: BlockSnapshot) -> set[int]:
    if not snap.is_active:
        return set()
    qs = Ballot.objects.filter(
        is_voided=False,
        ranked_user_ids__contains=[snap.user_id],
    )
    if snap.kind == CandidacyBlock.Kind.OFFICE:
        if snap.office_id is None:
            return set()
        qs = qs.filter(district__office_id=snap.office_id)
    elif snap.kind == CandidacyBlock.Kind.ELECTIONS:
        if not snap.district_ids:
            return set()
        qs = qs.filter(district_id__in=snap.district_ids)
    elif snap.kind != CandidacyBlock.Kind.ALL:
        return set()
    return set(qs.values_list("district_id", flat=True).distinct())


def apply_block_transition(
    before: BlockSnapshot | None,
    after: BlockSnapshot | None,
) -> set[int] | None:
    """Przelicz okręgi, w których zakres blokady realnie się zmienił.

    Zwraca None, gdy zapis nic nie zmienia w macierzy (np. sama poprawka powodu).
    W przeciwnym razie zbiór okręgów oddanych do pełnego przeliczenia
    — może być pusty, gdy osoba nie występuje na żadnej karcie.
    """
    if (
        before is not None
        and after is not None
        and before.user_id == after.user_id
        and before.kind == after.kind
        and before.office_id == after.office_id
        and before.district_ids == after.district_ids
        and before.is_active == after.is_active
    ):
        return None

    touched = _districts_touched(before) if before is not None else set()
    if after is not None:
        touched |= _districts_touched(after)
    if not touched:
        return set()

    from elections.services.results import invalidate_district_results

    for district_id in touched:
        invalidate_district_results(district_id)
    user_id = (after or before).user_id if (after or before) else None
    logger.info(
        "Blokada użytkownika %s: pełne przeliczenie macierzy w %s okręgach",
        user_id,
        len(touched),
    )
    return touched
