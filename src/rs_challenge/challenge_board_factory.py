"""Helpers for building deterministic published challenge boards.

The defense workflow references *currently valid public boards* of the early
and late preliminary rounds.  Tests and the end-to-end reproduction script
need a compact way to create a round, give every team an on-time valid
submission with an exact correct count, and freeze/publish it.  Ties on the
correct count are broken by team id (all submissions share one timestamp), so
the resulting ranking is fully deterministic.
"""

from __future__ import annotations

from typing import Any, Mapping

from .service import ChallengeService


def build_published_board(
    service: ChallengeService,
    round_id: str,
    team_ids: list[str],
    *,
    correct: Mapping[str, int],
    manifest: list[str] | None = None,
    same_time: str = "2026-12-01T00:00:00.000000Z",
    create_round: bool = True,
) -> dict[str, Any]:
    """Create, score and publish a board with per-team correct counts.

    Each team's prediction is correct on the first ``correct[team]`` manifest
    samples and wrong on the rest.  All submissions share ``same_time`` so the
    ranking orders ties by team id.  Pass ``create_round=False`` to add a new
    freeze/publish cycle to an already created (e.g. makeup) round.
    """

    samples = list(manifest) if manifest is not None else ["X", "Y", "Z", "W"]
    if create_round:
        target_samples = [
            {"sample_id": sid, "true_label": 1} for sid in samples
        ]
        service.create_round({
            "round_id": round_id,
            "title": f"Preliminary round {round_id}",
            "manifest": samples,
            "allowed_labels": [0, 1],
            "target_samples": target_samples,
        })
    for team_id in team_ids:
        count = int(correct.get(team_id, 0))
        count = max(0, min(count, len(samples)))
        predictions = {
            sid: (1 if index < count else 0)
            for index, sid in enumerate(samples)
        }
        service.submit_prediction(
            round_id, team_id, {"predictions": predictions}, now=same_time
        )
    board = service.freeze_board(round_id, now=same_time)
    return service.publish_board(board["board_id"])
