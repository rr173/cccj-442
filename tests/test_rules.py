"""Unit tests for deterministic scoring and validation rules."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from rs_challenge.errors import ApiError
from rs_challenge.service import ChallengeService


class RuleUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(prefix="rs-challenge-unit-")
        self.db_path = Path(self.temp_dir.name) / "unit.db"
        self.service = ChallengeService(str(self.db_path), admin_token="unit-admin")
        self.service.create_team("team-a", "A", "token-a")
        self.service.create_team("team-b", "B", "token-b")

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def create_binary_round(self, round_id: str = "round-unit") -> None:
        self.service.create_round(
            {
                "round_id": round_id,
                "title": "Unit round",
                "manifest": ["X", "Y"],
                "allowed_labels": [0, 1],
                "feature_fields": ["f"],
                "target_samples": [
                    {"sample_id": "X", "true_label": 0, "features": {"f": 1}},
                    {"sample_id": "Y", "true_label": 1, "features": {"f": 2}},
                ],
            }
        )

    def test_missing_prediction_rejects_whole_submission_and_does_not_store(self) -> None:
        self.create_binary_round()
        with self.assertRaises(ApiError) as ctx:
            self.service.submit_prediction(
                "round-unit", "team-a", {"predictions": {"X": 0}}
            )
        self.assertEqual(ctx.exception.status, 400)
        self.assertEqual(ctx.exception.code, "PREDICTION_MANIFEST_MISMATCH")
        self.assertEqual(ctx.exception.details["missing"], ["Y"])
        self.assertIsNone(self.service.current_prediction("round-unit", "team-a"))

    def test_extra_and_illegal_labels_are_rejected(self) -> None:
        self.create_binary_round()
        with self.assertRaises(ApiError) as extra:
            self.service.submit_prediction(
                "round-unit",
                "team-a",
                {"predictions": {"X": 0, "Y": 1, "Z": 0}},
            )
        self.assertEqual(extra.exception.details["extra"], ["Z"])

        with self.assertRaises(ApiError) as illegal:
            self.service.submit_prediction(
                "round-unit",
                "team-a",
                {"predictions": {"X": 2, "Y": 1}},
            )
        self.assertEqual(illegal.exception.code, "PREDICTION_LABEL_ILLEGAL")
        self.assertIsNone(self.service.current_prediction("round-unit", "team-a"))

    def test_invalid_update_keeps_last_valid_version(self) -> None:
        self.create_binary_round()
        accepted = self.service.submit_prediction(
            "round-unit", "team-a", {"predictions": {"X": 0, "Y": 1}}
        )
        self.assertEqual(accepted["version"], 1)
        with self.assertRaises(ApiError):
            self.service.submit_prediction(
                "round-unit", "team-a", {"predictions": {"X": 0}}
            )
        current = self.service.current_prediction("round-unit", "team-a")
        self.assertIsNotNone(current)
        self.assertEqual(current["submission_id"], accepted["submission_id"])
        self.assertEqual(current["version"], 1)

    def test_tie_breaks_by_submitted_at_then_team_id(self) -> None:
        self.create_binary_round("tie-round")
        same_time = "2026-01-01T00:00:00.000000Z"
        # Insert B first, but both effective timestamps are identical.
        self.service.submit_prediction(
            "tie-round",
            "team-b",
            {"predictions": {"X": 0, "Y": 0}},
            now=same_time,
        )
        self.service.submit_prediction(
            "tie-round",
            "team-a",
            {"predictions": {"X": 0, "Y": 0}},
            now=same_time,
        )
        board = self.service.freeze_board(
            "tie-round", now="2026-01-01T00:01:00.000000Z"
        )
        self.assertEqual(board["status"], "locked")
        self.assertEqual(
            [(item["team_id"], item["rank"], item["correct_count"]) for item in board["ranking"]],
            [("team-a", 1, 1), ("team-b", 2, 1)],
        )

    def test_empty_common_intersection_blocks_publication(self) -> None:
        self.create_binary_round("empty-round")
        self.service.submit_prediction(
            "empty-round", "team-a", {"predictions": {"X": 0, "Y": 1}}
        )
        self.service.apply_attribution_changes(
            [
                {"sample_id": "X", "attribution": "public"},
                {"sample_id": "Y", "attribution": "public"},
            ],
            reason="Both targets became public",
        )
        board = self.service.freeze_board("empty-round")
        self.assertEqual(board["status"], "blocked_empty")
        self.assertEqual(board["common_sample_ids"], [])
        with self.assertRaises(ApiError) as ctx:
            self.service.publish_board(board["board_id"])
        self.assertEqual(ctx.exception.code, "COMMON_SAMPLES_EMPTY")

    def test_makeup_requires_source_team_and_allows_one_valid_submission(self) -> None:
        self.create_binary_round("old-round")
        self.service.create_team("team-c", "C", "token-c")
        self.service.submit_prediction(
            "old-round", "team-a", {"predictions": {"X": 0, "Y": 1}}
        )
        old_board = self.service.freeze_board("old-round")
        self.service.publish_board(old_board["board_id"])

        makeup = self.service.invalidate_board_and_create_makeup(
            old_board["board_id"],
            {"reason": "Leak found", "leak_sample_ids": ["X"]},
        )
        makeup_round_id = makeup["makeup_round"]["round_id"]
        self.assertEqual(makeup["eligible_team_ids"], ["team-a"])

        with self.assertRaises(ApiError) as denied:
            self.service.submit_prediction(
                makeup_round_id,
                "team-b",
                {"predictions": {"X": 0, "Y": 1}},
            )
        self.assertEqual(denied.exception.code, "NOT_MAKEUP_ELIGIBLE")

        first = self.service.submit_prediction(
            makeup_round_id, "team-a", {"predictions": {"X": 0, "Y": 1}}
        )
        with self.assertRaises(ApiError) as once:
            self.service.submit_prediction(
                makeup_round_id, "team-a", {"predictions": {"X": 1, "Y": 0}}
            )
        self.assertEqual(once.exception.code, "MAKEUP_SUBMISSION_ALREADY_ACCEPTED")

        makeup_board = self.service.freeze_board(makeup_round_id)
        self.assertEqual(makeup_board["source_board_id"], old_board["board_id"])
        # X was made public; inherited/no report leaves Y as the common sample.
        self.assertEqual(makeup_board["common_sample_ids"], ["Y"])
        self.service.publish_board(makeup_board["board_id"])
        trace = self.service.get_trace(old_board["board_id"])
        self.assertTrue(trace["checks"]["checks"]["all_passed"])
        self.assertEqual(
            trace["replacement_board"]["board_id"], makeup_board["board_id"]
        )


if __name__ == "__main__":
    unittest.main()
