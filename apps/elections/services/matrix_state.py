"""Przyrostowa macierz pojedynków Schulzego.

Żywa macierz dostaje głosy na bieżąco. Ścieżki liczy się z jej kopii.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any


def empty_state() -> dict[str, Any]:
    return {
        "generation": 0,
        "ballot_count": 0,
        "candidates": [],
        "pairwise": {},
        "first_prefs": {},
        "times_ranked": {},
    }


def matrix_ready(raw: dict | None) -> bool:
    return bool(raw) and "candidates" in raw


def dump_state(state: dict[str, Any]) -> dict[str, Any]:
    pairwise = state["pairwise"]
    return {
        "generation": int(state["generation"]),
        "ballot_count": int(state["ballot_count"]),
        "candidates": [int(c) for c in state["candidates"]],
        "pairwise": {
            str(a): {str(b): int(n) for b, n in row.items()}
            for a, row in pairwise.items()
        },
        "first_prefs": {str(k): int(v) for k, v in state["first_prefs"].items()},
        "times_ranked": {str(k): int(v) for k, v in state["times_ranked"].items()},
    }


def load_state(raw: dict | None) -> dict[str, Any]:
    if not matrix_ready(raw):
        return empty_state()
    assert raw is not None
    candidates = [int(c) for c in raw["candidates"]]
    pairwise = {
        int(a): {int(b): int(n) for b, n in row.items()}
        for a, row in raw["pairwise"].items()
    }
    return {
        "generation": int(raw.get("generation") or 0),
        "ballot_count": int(raw.get("ballot_count") or 0),
        "candidates": candidates,
        "pairwise": pairwise,
        "first_prefs": {int(k): int(v) for k, v in raw["first_prefs"].items()},
        "times_ranked": {int(k): int(v) for k, v in raw["times_ranked"].items()},
    }


def matrix_from_rankings(rankings: Iterable[Sequence[int]]) -> dict[str, Any]:
    state = empty_state()
    for ranking in rankings:
        apply_ranking(state, ranking, +1)
    return state


def apply_delta(
    state: dict[str, Any],
    old_ranking: Sequence[int] | None,
    new_ranking: Sequence[int] | None,
) -> None:
    """Odejmij poprzedni głos i dodaj nowy.

    None oznacza brak karty. Pusta lista to karta, na której nikt
    nie wchodzi do macierzy (np. sami zablokowani kandydaci).
    """
    if old_ranking is not None:
        apply_ranking(state, old_ranking, -1)
    if new_ranking is not None:
        apply_ranking(state, new_ranking, +1)
    state["generation"] = int(state["generation"]) + 1


def apply_ranking(state: dict[str, Any], ranking: Sequence[int], sign: int) -> None:
    ranked = _dedupe(ranking)
    if not ranked:
        state["ballot_count"] = int(state["ballot_count"]) + sign
        return
    if sign > 0:
        _ensure_candidates(state, ranked)
    candidates: list[int] = state["candidates"]
    present = [cid for cid in ranked if cid in state["pairwise"]]
    if not present and sign < 0:
        return
    ranked_set = set(present)
    unranked = [cid for cid in candidates if cid not in ranked_set]
    pairwise = state["pairwise"]
    for index, left in enumerate(present):
        for right in present[index + 1 :]:
            pairwise[left][right] += sign
        for right in unranked:
            pairwise[left][right] += sign
    if present:
        state["first_prefs"][present[0]] = state["first_prefs"].get(present[0], 0) + sign
        for cid in present:
            state["times_ranked"][cid] = state["times_ranked"].get(cid, 0) + sign
    state["ballot_count"] = int(state["ballot_count"]) + sign
    if sign < 0:
        _drop_unmentioned(state)


def _dedupe(ranking: Sequence[int]) -> list[int]:
    seen: set[int] = set()
    ordered: list[int] = []
    for cid in ranking:
        cid = int(cid)
        if cid in seen:
            continue
        seen.add(cid)
        ordered.append(cid)
    return ordered


def _ensure_candidates(state: dict[str, Any], ranked: list[int]) -> None:
    existing = set(state["candidates"])
    for cid in ranked:
        if cid in existing:
            continue
        pairwise = state["pairwise"]
        pairwise[cid] = {other: 0 for other in state["candidates"]}
        pairwise[cid][cid] = 0
        times_ranked = state["times_ranked"]
        for other in state["candidates"]:
            pairwise[other][cid] = int(times_ranked.get(other, 0))
        state["candidates"].append(cid)
        state["first_prefs"][cid] = 0
        state["times_ranked"][cid] = 0
        existing.add(cid)


def _drop_unmentioned(state: dict[str, Any]) -> None:
    drop = {
        cid
        for cid in state["candidates"]
        if int(state["times_ranked"].get(cid, 0)) <= 0
    }
    if not drop:
        return
    state["candidates"] = [cid for cid in state["candidates"] if cid not in drop]
    for cid in drop:
        state["first_prefs"].pop(cid, None)
        state["times_ranked"].pop(cid, None)
        state["pairwise"].pop(cid, None)
    for cid in state["candidates"]:
        row = state["pairwise"][cid]
        for gone in drop:
            row.pop(gone, None)
