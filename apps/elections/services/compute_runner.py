"""Liczenie wyników: macierz na bieżąco, ścieżki na kopii.

Głos nie przerywa liczenia ścieżek. Dopisuje deltę do kolejki żywej macierzy.
Gdy kolejka jest pusta, bierzemy kopię macierzy i liczymy ścieżki Schulzego.
W trakcie nowe delty idą tylko do żywej macierzy. Po ścieżkach, jeśli macierz
jest nowsza, bierzemy kolejną kopię. Trzymane są tylko te dwie macierze.
"""

from __future__ import annotations

import hashlib
import logging
import threading
import uuid
from datetime import timedelta

from django.db import close_old_connections, connection, transaction
from django.utils import timezone

from elections.models import (
    Ballot,
    ElectionResultCache,
    ElectoralDistrict,
    ResultMatrixDelta,
)
from elections.services.matrix_state import (
    apply_delta,
    dump_state,
    load_state,
    matrix_from_rankings,
    matrix_ready,
)

logger = logging.getLogger(__name__)

LOCK_STALE_AFTER = timedelta(seconds=90)

_guard = threading.Lock()
_inflight: set[int] = set()


class LostPathLock(Exception):
    """Inny proces przejął liczenie ścieżek (poprzedni worker nie żyje)."""


def schedule_district_recompute(district_id: int) -> None:
    """Uruchom worker po zatwierdzeniu transakcji, która zmieniła głosy."""

    def _kick() -> None:
        with _guard:
            if district_id in _inflight:
                return
            _inflight.add(district_id)

        def _run() -> None:
            outcome = "failed"
            try:
                close_old_connections()
                outcome = compute_until_settled(district_id)
            except Exception:
                logger.exception("Nie udało się przeliczyć okręgu %s", district_id)
            finally:
                with _guard:
                    _inflight.discard(district_id)
                retry = outcome == "lost" or (
                    outcome == "settled" and _still_pending(district_id)
                )
                connection.close()
                if retry:
                    schedule_district_recompute(district_id)

        threading.Thread(
            target=_run,
            name=f"schulze-{district_id}",
            daemon=True,
        ).start()

    transaction.on_commit(_kick)


def compute_until_settled(district_id: int, *, quiet_seconds: float = 0.0) -> str:
    """Nanos delty, potem ścieżki na kopii, aż wynik dogoni żywą macierz.

    `quiet_seconds` zostaje dla zgodności wywołań i nie wstrzymuje biegu:
    ścieżki startują, gdy kolejka delt jest pusta.
    """
    del quiet_seconds
    from elections.services.results import ensure_result_cache

    ensure_result_cache(district_id)
    token = uuid.uuid4().hex
    while True:
        drain_matrix(district_id)
        action, snapshot, generation = _begin_paths(district_id, token)
        if action == "busy":
            return "busy"
        if action == "settled":
            return "settled"
        if action == "retry":
            continue
        assert snapshot is not None and generation is not None
        try:
            payload, ballot_count, fingerprint = _paths_from_snapshot(
                district_id, token, snapshot
            )
        except LostPathLock:
            # Blokada ścieżek została zdjęta (np. pełne przeliczenie po blokadzie
            # kandydata). Trzeba wystartować od nowa, a nie oddać kolejkę.
            return "lost"
        except Exception:
            logger.exception("Nie udało się policzyć ścieżek okręgu %s", district_id)
            ElectionResultCache.objects.filter(
                district_id=district_id, lock_token=token
            ).update(lock_token="", locked_at=None)
            return "failed"
        if _publish(
            district_id,
            token,
            generation,
            payload=payload,
            ballot_count=ballot_count,
            fingerprint=fingerprint,
        ):
            return "settled"
        continue


def drain_matrix(district_id: int) -> None:
    """Nanieś całą kolejkę delt albo zbuduj macierz z kart, jeśli jej nie ma."""
    from elections.services.blocks import (
        blocked_user_ids_for_district,
        ranking_without_blocked,
    )

    blocked = blocked_user_ids_for_district(district_id)
    with transaction.atomic():
        cache = (
            ElectionResultCache.objects.select_for_update()
            .get(district_id=district_id)
        )
        deltas = list(
            ResultMatrixDelta.objects.filter(district_id=district_id).order_by("id")
        )
        if not matrix_ready(cache.live_state):
            rankings = Ballot.objects.filter(
                district_id=district_id, is_voided=False
            ).values_list("ranked_user_ids", flat=True)
            state = matrix_from_rankings(
                ranking_without_blocked(list(row or []), blocked) for row in rankings
            )
            state["generation"] = _opened_generation(cache)
            cache.live_state = dump_state(state)
            cache.generation = state["generation"]
            cache.status = ElectionResultCache.Status.COMPUTING
            cache.is_stale = cache.generation != cache.computed_generation
            cache.save(
                update_fields=[
                    "live_state",
                    "generation",
                    "status",
                    "is_stale",
                    "updated_at",
                ]
            )
            if deltas:
                ResultMatrixDelta.objects.filter(
                    pk__in=[delta.pk for delta in deltas]
                ).delete()
            return

        if not deltas:
            return
        state = load_state(cache.live_state)
        for delta in deltas:
            apply_delta(
                state,
                ranking_without_blocked(delta.old_ranking, blocked),
                ranking_without_blocked(delta.new_ranking, blocked),
            )
        cache.live_state = dump_state(state)
        cache.generation = state["generation"]
        cache.status = ElectionResultCache.Status.COMPUTING
        cache.is_stale = True
        cache.save(
            update_fields=["live_state", "generation", "status", "is_stale", "updated_at"]
        )
        ResultMatrixDelta.objects.filter(pk__in=[delta.pk for delta in deltas]).delete()


def _opened_generation(cache: ElectionResultCache) -> int:
    if cache.generation > cache.computed_generation:
        return cache.generation
    return cache.computed_generation + 1


def _begin_paths(
    district_id: int, token: str
) -> tuple[str, dict | None, int | None]:
    now = timezone.now()
    stale_before = now - LOCK_STALE_AFTER
    with transaction.atomic():
        cache = (
            ElectionResultCache.objects.select_for_update()
            .get(district_id=district_id)
        )
        if ResultMatrixDelta.objects.filter(district_id=district_id).exists():
            return "retry", None, None
        if not matrix_ready(cache.live_state):
            return "retry", None, None
        caught_up = (
            cache.computed_at is not None
            and cache.generation == cache.computed_generation
            and not cache.is_stale
            and cache.status == ElectionResultCache.Status.READY
        )
        if caught_up:
            return "settled", None, None
        other_live = bool(
            cache.lock_token
            and cache.lock_token != token
            and cache.locked_at is not None
            and cache.locked_at >= stale_before
        )
        if other_live:
            return "busy", None, None
        snapshot = load_state(cache.live_state)
        generation = int(snapshot["generation"])
        cache.snapshot_state = dump_state(snapshot)
        cache.lock_token = token
        cache.locked_at = now
        cache.claimed_generation = generation
        cache.status = ElectionResultCache.Status.COMPUTING
        cache.is_stale = True
        cache.save(
            update_fields=[
                "snapshot_state",
                "lock_token",
                "locked_at",
                "claimed_generation",
                "status",
                "is_stale",
                "updated_at",
            ]
        )
        return "run", snapshot, generation


def _paths_from_snapshot(
    district_id: int, token: str, snapshot: dict
) -> tuple[dict, int, str]:
    from elections.services.results import build_result_payload
    from elections.services.schulze import compute_schulze_from_matrix

    district = ElectoralDistrict.objects.select_related("office").get(pk=district_id)

    def beat() -> None:
        updated = ElectionResultCache.objects.filter(
            district_id=district_id, lock_token=token
        ).update(locked_at=timezone.now())
        if not updated:
            raise LostPathLock()

    result = compute_schulze_from_matrix(
        snapshot["candidates"],
        snapshot["pairwise"],
        snapshot["first_prefs"],
        ballot_count=int(snapshot["ballot_count"]),
        seats_count=district.seats_count,
        on_progress=beat,
    )
    beat()
    payload = build_result_payload(district, result, on_progress=beat)
    beat()
    fingerprint = hashlib.sha256(
        f"{snapshot['generation']}:{result.ballot_count}:{len(snapshot['candidates'])}".encode()
    ).hexdigest()
    return payload, result.ballot_count, fingerprint


def _publish(
    district_id: int,
    token: str,
    generation: int,
    *,
    payload: dict,
    ballot_count: int,
    fingerprint: str,
) -> bool:
    """Zapisz wynik kopii. Zwraca True, gdy żywa macierz nie jest nowsza."""
    with transaction.atomic():
        cache = (
            ElectionResultCache.objects.select_for_update()
            .get(district_id=district_id)
        )
        if cache.lock_token != token:
            return False
        pending = ResultMatrixDelta.objects.filter(district_id=district_id).exists()
        caught_up = cache.generation == generation and not pending
        cache.payload = payload
        cache.ballot_count = ballot_count
        cache.fingerprint = fingerprint
        cache.computed_generation = generation
        cache.computed_at = timezone.now()
        cache.lock_token = ""
        cache.locked_at = None
        if caught_up:
            cache.status = ElectionResultCache.Status.READY
            cache.is_stale = False
        else:
            cache.status = ElectionResultCache.Status.COMPUTING
            cache.is_stale = True
        cache.save(
            update_fields=[
                "payload",
                "ballot_count",
                "fingerprint",
                "computed_generation",
                "computed_at",
                "lock_token",
                "locked_at",
                "status",
                "is_stale",
                "updated_at",
            ]
        )
        return caught_up


def _still_pending(district_id: int) -> bool:
    row = (
        ElectionResultCache.objects.filter(district_id=district_id)
        .values("generation", "computed_generation", "is_stale", "computed_at")
        .first()
    )
    if row is None or row["computed_at"] is None:
        return row is not None
    if row["is_stale"] or row["generation"] != row["computed_generation"]:
        return True
    return ResultMatrixDelta.objects.filter(district_id=district_id).exists()
