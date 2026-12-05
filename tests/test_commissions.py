"""Unit/regression tests for the independent reproduction-commission service."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from rs_challenge.errors import ApiError
from rs_challenge.repro_service import ReproductionService
from rs_challenge.service import ChallengeService


class ReproductionServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(prefix="rs-commission-unit-")
        self.db_path = str(Path(self.temp_dir.name) / "commission.db")
        self.challenge = ChallengeService(self.db_path, admin_token="unit-admin")
        self.repro = ReproductionService(self.db_path, admin_token="unit-admin")
        self.challenge.create_team("team-a", "A", "token-a")
        self.challenge.create_round(
            {
                "round_id": "basis-round",
                "title": "Basis",
                "manifest": ["X", "Y"],
                "allowed_labels": [0, 1],
                "target_samples": [
                    {"sample_id": "X", "true_label": 0},
                    {"sample_id": "Y", "true_label": 1},
                ],
            }
        )
        self.baseline = {"X": 0, "Y": 1}
        self.challenge.submit_prediction(
            "basis-round", "team-a", {"predictions": self.baseline}
        )
        board = self.challenge.freeze_board("basis-round")
        self.challenge.publish_board(board["board_id"])
        self.board_id = board["board_id"]
        self.repro.create_school({"school_id": "north", "name": "North"})
        self.repro.create_school({"school_id": "south", "name": "South"})
        self.repro.create_lab(
            {"lab_id": "lab-n", "school_id": "north", "name": "N", "token": "n-token"}
        )
        self.repro.create_lab(
            {"lab_id": "lab-s", "school_id": "south", "name": "S", "token": "s-token"}
        )
        self.repro.set_budget({"total_minutes": 100})

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def mandate(self, version: str = "v1", cap: int = 10) -> dict:
        _, body = self.repro.create_mandate(
            {
                "board_id": self.board_id,
                "team_id": "team-a",
                "materials_version": version,
                "per_dispatch_cap_minutes": cap,
            }
        )
        return body["mandate"]

    def dispatch(self, mandate_id: str, lab_id: str, deadline_minutes: int = 10) -> dict:
        _, body = self.repro.dispatch_mandate(
            mandate_id,
            {"lab_id": lab_id, "deadline_minutes": deadline_minutes},
        )
        return body["dispatch"]

    def test_retry_keys_distinguish_identical_from_changed_content(self) -> None:
        payload = {
            "board_id": self.board_id,
            "team_id": "team-a",
            "materials_version": "v-idem",
            "per_dispatch_cap_minutes": 10,
            "request_id": "req-1",
        }
        _, first = self.repro.create_mandate(payload)
        _, second = self.repro.create_mandate(payload)
        self.assertEqual(
            first["mandate"]["mandate_id"], second["mandate"]["mandate_id"]
        )
        with self.assertRaises(ApiError) as ctx:
            self.repro.create_mandate({**payload, "per_dispatch_cap_minutes": 11})
        self.assertEqual(ctx.exception.code, "IDEMPOTENCY_KEY_REUSED")

    def test_dispatch_reserves_cap_and_enforces_one_live_dispatch(self) -> None:
        mandate = self.mandate()
        dispatch = self.dispatch(mandate["mandate_id"], "lab-n")
        self.assertEqual(dispatch["reserved_minutes"], 10)
        budget = self.repro.budget_summary()
        self.assertEqual(budget["reserved_minutes"], 10)
        self.assertEqual(budget["available_minutes"], 90)
        with self.assertRaises(ApiError) as ctx:
            self.repro.dispatch_mandate(
                mandate["mandate_id"],
                {"lab_id": "lab-s", "deadline_minutes": 10},
            )
        self.assertEqual(ctx.exception.code, "ACTIVE_DISPATCH_EXISTS")
        self.assertEqual(self.repro.budget_summary()["reserved_minutes"], 10)

    def test_report_charges_actual_minutes_and_releases_reservation(self) -> None:
        mandate = self.mandate()
        dispatch = self.dispatch(mandate["mandate_id"], "lab-n")
        _, result = self.repro.report_dispatch(
            "lab-n",
            dispatch["dispatch_id"],
            {"elapsed_minutes": 4, "predictions": self.baseline},
        )
        self.assertEqual(result["settlement"], {"charged_minutes": 4, "released_minutes": 6})
        budget = self.repro.budget_summary()
        self.assertEqual(budget["spent_minutes"], 4)
        self.assertEqual(budget["reserved_minutes"], 0)
        self.assertEqual(budget["available_minutes"], 96)
        with self.assertRaises(ApiError) as ctx:
            self.repro.report_dispatch(
                "lab-n",
                dispatch["dispatch_id"],
                {"elapsed_minutes": 1, "predictions": self.baseline},
            )
        self.assertEqual(ctx.exception.code, "DISPATCH_ALREADY_REPORTED")

    def test_elapsed_minutes_must_be_integer_within_cap_and_allow_zero(self) -> None:
        mandate = self.mandate(cap=5)
        dispatch = self.dispatch(mandate["mandate_id"], "lab-n")
        with self.assertRaises(ApiError) as too_big:
            self.repro.report_dispatch(
                "lab-n", dispatch["dispatch_id"],
                {"elapsed_minutes": 6, "predictions": self.baseline},
            )
        self.assertEqual(too_big.exception.code, "MINUTES_EXCEED_DISPATCH_CAP")
        with self.assertRaises(ApiError) as fractional:
            self.repro.report_dispatch(
                "lab-n", dispatch["dispatch_id"],
                {"elapsed_minutes": 1.5, "predictions": self.baseline},
            )
        self.assertEqual(fractional.exception.code, "INVALID_MINUTES")
        _, result = self.repro.report_dispatch(
            "lab-n", dispatch["dispatch_id"],
            {"elapsed_minutes": 0, "predictions": self.baseline},
        )
        self.assertEqual(result["settlement"]["charged_minutes"], 0)
        self.assertEqual(self.repro.budget_summary()["spent_minutes"], 0)

    def test_one_mismatch_concludes_not_reproduced_and_two_schools_reproduce(self) -> None:
        mandate = self.mandate()
        d1 = self.dispatch(mandate["mandate_id"], "lab-n")
        _, first = self.repro.report_dispatch(
            "lab-n", d1["dispatch_id"],
            {"elapsed_minutes": 2, "predictions": self.baseline},
        )
        self.assertEqual(first["mandate_status"], "pending")
        d2 = self.dispatch(mandate["mandate_id"], "lab-s")
        _, second = self.repro.report_dispatch(
            "lab-s", d2["dispatch_id"],
            {"elapsed_minutes": 3, "predictions": self.baseline},
        )
        self.assertEqual(second["mandate_status"], "reproduced")
        detail = self.repro.get_mandate(mandate["mandate_id"])
        self.assertEqual(detail["status"], "reproduced")
        self.assertEqual(
            detail["conclusion"]["basis"]["school_ids"], ["north", "south"]
        )

        wrong_mandate = self.mandate(version="v-wrong")
        dw = self.dispatch(wrong_mandate["mandate_id"], "lab-n")
        _, wrong = self.repro.report_dispatch(
            "lab-n", dw["dispatch_id"],
            {"elapsed_minutes": 2, "predictions": {"X": 1, "Y": 1}},
        )
        self.assertEqual(wrong["mandate_status"], "not_reproduced")
        detail = self.repro.get_mandate(wrong_mandate["mandate_id"])
        self.assertEqual(detail["conclusion"]["basis"]["mismatch_sample_ids"], ["X"])

    def test_same_school_never_counts_twice(self) -> None:
        self.repro.create_lab(
            {"lab_id": "lab-n2", "school_id": "north", "name": "N2", "token": "n2-token"}
        )
        mandate = self.mandate()
        d1 = self.dispatch(mandate["mandate_id"], "lab-n")
        self.repro.report_dispatch(
            "lab-n", d1["dispatch_id"],
            {"elapsed_minutes": 1, "predictions": self.baseline},
        )
        d2 = self.dispatch(mandate["mandate_id"], "lab-n2")
        self.repro.report_dispatch(
            "lab-n2", d2["dispatch_id"],
            {"elapsed_minutes": 1, "predictions": self.baseline},
        )
        detail = self.repro.get_mandate(mandate["mandate_id"])
        self.assertEqual(detail["status"], "pending")
        counted = [r for r in detail["reports"] if r["counted_for_conclusion"]]
        self.assertEqual(len(counted), 1)
        self.assertEqual(self.repro.budget_summary()["spent_minutes"], 2)

    def test_lab_never_sees_baseline_or_other_labs(self) -> None:
        mandate = self.mandate()
        d1 = self.dispatch(mandate["mandate_id"], "lab-n")
        view = self.repro.lab_dispatch("lab-n", d1["dispatch_id"])
        self.assertNotIn("comparison_basis", view)
        self.assertEqual(view["target_sample_ids"], ["X", "Y"])
        self.assertIsNone(view["my_report"])
        with self.assertRaises(ApiError) as denied:
            self.repro.lab_dispatch("lab-s", d1["dispatch_id"])
        self.assertEqual(denied.exception.code, "DISPATCH_NOT_ASSIGNED_TO_LAB")
        self.assertEqual(self.repro.lab_dispatches("lab-s"), [])

    def test_late_report_is_charged_but_ignored(self) -> None:
        mandate = self.mandate(cap=5)
        dispatch = self.dispatch(mandate["mandate_id"], "lab-n", deadline_minutes=1)
        # Rewind the deadline directly to simulate a lost laboratory.
        import sqlite3

        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "UPDATE reproduction_dispatches SET deadline = ? WHERE dispatch_id = ?",
                ("2020-01-01T00:00:00.000000Z", dispatch["dispatch_id"]),
            )
            conn.commit()
        finally:
            conn.close()
        _, result = self.repro.report_dispatch(
            "lab-n", dispatch["dispatch_id"],
            {"elapsed_minutes": 3, "predictions": self.baseline},
        )
        self.assertFalse(result["report"]["on_time"])
        self.assertFalse(result["report"]["prediction_usable"])
        self.assertEqual(result["report"]["ignored_reason"], "late")
        self.assertEqual(result["settlement"]["charged_minutes"], 3)
        self.assertEqual(result["settlement"]["released_minutes"], 2)
        self.assertEqual(self.repro.get_mandate(mandate["mandate_id"])["status"], "pending")

        # The mandate can be re-dispatched even though the late report holds its
        # reservation until it is settled.
        replacement = self.dispatch(mandate["mandate_id"], "lab-s")
        self.assertEqual(replacement["lab_id"], "lab-s")

    def test_invalidated_board_stops_new_work_but_accepts_settlement(self) -> None:
        mandate = self.mandate()
        dispatch = self.dispatch(mandate["mandate_id"], "lab-n")
        self.challenge.invalidate_board_and_create_makeup(
            self.board_id, {"reason": "leak", "leak_sample_ids": ["X"]},
        )
        with self.assertRaises(ApiError) as new_mandate:
            self.repro.create_mandate(
                {"board_id": self.board_id, "team_id": "team-a",
                 "materials_version": "v-new", "per_dispatch_cap_minutes": 5}
            )
        self.assertEqual(new_mandate.exception.code, "BOARD_INVALIDATED")
        with self.assertRaises(ApiError) as new_dispatch:
            self.repro.dispatch_mandate(
                mandate["mandate_id"],
                {"lab_id": "lab-s", "deadline_minutes": 5},
            )
        self.assertEqual(new_dispatch.exception.code, "BOARD_INVALIDATED")
        _, result = self.repro.report_dispatch(
            "lab-n", dispatch["dispatch_id"],
            {"elapsed_minutes": 3, "predictions": self.baseline},
        )
        self.assertEqual(result["report"]["ignored_reason"], "board_invalidated")
        self.assertEqual(result["settlement"]["charged_minutes"], 3)
        detail = self.repro.get_mandate(mandate["mandate_id"])
        self.assertTrue(detail["board_invalidated"])
        self.assertEqual(detail["status"], "pending")

    def test_insufficient_budget_blocks_dispatch(self) -> None:
        mandate = self.mandate(cap=20)
        self.repro.set_budget({"total_minutes": 10})
        with self.assertRaises(ApiError) as ctx:
            self.repro.dispatch_mandate(
                mandate["mandate_id"],
                {"lab_id": "lab-n", "deadline_minutes": 10},
            )
        self.assertEqual(ctx.exception.code, "INSUFFICIENT_REPRODUCTION_BUDGET")
        self.assertEqual(ctx.exception.details["required_reservation_minutes"], 20)
        self.assertEqual(self.repro.budget_summary()["reserved_minutes"], 0)

    def test_not_produced_settlement_releases_and_does_not_conclude(self) -> None:
        mandate = self.mandate()
        dispatch = self.dispatch(mandate["mandate_id"], "lab-n")
        _, result = self.repro.report_dispatch(
            "lab-n", dispatch["dispatch_id"], {"elapsed_minutes": 3, "produced": False},
        )
        self.assertFalse(result["report"]["produced"])
        self.assertEqual(result["report"]["ignored_reason"], "not_produced")
        self.assertEqual(self.repro.budget_summary()["reserved_minutes"], 0)
        self.assertEqual(self.repro.get_mandate(mandate["mandate_id"])["status"], "pending")
        with self.assertRaises(ApiError) as ctx:
            self.repro.report_dispatch(
                "lab-n", dispatch["dispatch_id"],
                {"elapsed_minutes": 1, "predictions": self.baseline},
            )
        self.assertEqual(ctx.exception.code, "DISPATCH_ALREADY_REPORTED")


if __name__ == "__main__":
    unittest.main()
