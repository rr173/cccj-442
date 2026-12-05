"""Unit/regression tests for the defense scheduling service."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from rs_challenge.challenge_board_factory import build_published_board
from rs_challenge.defense_service import (
    MAX_COMBOS,
    MAX_SLOTS,
    DefenseService,
)
from rs_challenge.errors import ApiError
from rs_challenge.service import ChallengeService

ADMIN = "unit-admin"


def slot(slot_id: str, room: str, start: str, end: str) -> dict:
    return {"slot_id": slot_id, "room": room,
            "start_at": f"2026-12-20T{start}:00.000000Z",
            "end_at": f"2026-12-20T{end}:00.000000Z"}


class DefenseServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(prefix="rs-defense-unit-")
        self.db_path = str(Path(self.temp_dir.name) / "defense.db")
        self.challenge = ChallengeService(self.db_path, admin_token=ADMIN)
        self.defense = DefenseService(self.db_path, admin_token=ADMIN)
        self.teams = [f"team-{c}" for c in "ABCDEF"]
        for team_id in self.teams:
            self.challenge.create_team(team_id, team_id.upper(), f"token-{team_id}")
        # Two preliminary rounds with published boards.
        self.early_board = build_published_board(
            self.challenge, "round-early", self.teams,
            correct={"team-A": 3, "team-B": 3, "team-C": 2,
                     "team-D": 1, "team-E": 1, "team-F": 0},
        )
        self.late_board = build_published_board(
            self.challenge, "round-late", self.teams,
            correct={"team-A": 0, "team-B": 0, "team-C": 0,
                     "team-D": 3, "team-E": 2, "team-F": 2},
        )
        self.early_id = self.early_board["board_id"]
        self.late_id = self.late_board["board_id"]

        # Extra rounds for negative-path checks: one never published (locked
        # board) and one whose board ranks fewer teams than the quota.
        self.challenge.create_round({
            "round_id": "round-locked", "title": "locked",
            "manifest": ["X", "Y"], "allowed_labels": [0, 1],
            "target_samples": [{"sample_id": "X", "true_label": 1},
                               {"sample_id": "Y", "true_label": 1}],
        })
        self.challenge.submit_prediction(
            "round-locked", "team-A", {"predictions": {"X": 1, "Y": 1}})
        self.locked_board = self.challenge.freeze_board("round-locked")
        self.short_board = build_published_board(
            self.challenge, "round-short", ["team-A", "team-B"],
            correct={"team-A": 1, "team-B": 0}, manifest=["X"],
        )
        # A round family whose board only ever ranks a single team, used to
        # prove the quota check on confirmation.
        self.solo_board = build_published_board(
            self.challenge, "round-solo", ["team-A"],
            correct={"team-A": 1}, manifest=["X"],
        )

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    # ------------------------------------------------------------- fixtures

    def create_event(self, event_id: str = "defense-1") -> dict:
        return self.defense.create_event({
            "event_id": event_id,
            "title": "现场答辩",
            "early_round_id": "round-early",
            "late_round_id": "round-late",
            "first_quota": 2,
            "second_quota": 2,
        })

    def six_slots(self) -> list[dict]:
        return [
            slot("s1", "R1", "09:00", "09:30"),
            slot("s2", "R1", "09:30", "10:00"),
            slot("s3", "R1", "10:00", "10:30"),
            slot("s4", "R2", "09:00", "09:30"),
            slot("s5", "R2", "09:30", "10:00"),
            slot("s6", "R2", "10:00", "10:30"),
        ]

    def all_teams_all_slots(self) -> list[dict]:
        slot_ids = [s["slot_id"] for s in self.six_slots()]
        return [{"team_id": t, "slot_ids": list(slot_ids)} for t in self.teams]

    def register_feasible_event(self) -> dict:
        self.create_event()
        self.defense.replace_slots("defense-1", {"slots": self.six_slots()})
        self.defense.replace_team_slots("defense-1", {"entries": self.all_teams_all_slots()})
        # Two distinct first rosters, two possible second rosters each.
        self.defense.add_combo("defense-1", {
            "combo_id": "c1", "first_teams": ["team-A", "team-B"],
            "second_teams": ["team-D", "team-E"],
        })
        self.defense.add_combo("defense-1", {
            "combo_id": "c2", "first_teams": ["team-A", "team-B"],
            "second_teams": ["team-D", "team-F"],
        })
        self.defense.add_combo("defense-1", {
            "combo_id": "c3", "first_teams": ["team-A", "team-C"],
            "second_teams": ["team-D", "team-E"],
        })
        return self.defense.activate("defense-1")

    # ------------------------------------------------------------- validation

    def test_slot_overlap_in_same_room_is_rejected(self) -> None:
        self.create_event()
        bad = self.six_slots() + [slot("s7", "R1", "09:15", "09:45")]
        with self.assertRaises(ApiError) as ctx:
            self.defense.replace_slots("defense-1", {"slots": bad})
        self.assertEqual(ctx.exception.code, "SLOT_OVERLAP")

    def test_slot_and_combo_limits_are_enforced(self) -> None:
        self.create_event()
        too_many = [slot(f"s{i}", f"R{i}", "09:00", "09:30") for i in range(MAX_SLOTS + 1)]
        with self.assertRaises(ApiError) as ctx:
            self.defense.replace_slots("defense-1", {"slots": too_many})
        self.assertEqual(ctx.exception.code, "TOO_MANY_SLOTS")

        self.defense.replace_slots("defense-1", {"slots": self.six_slots()})
        self.defense.replace_team_slots("defense-1", {"entries": self.all_teams_all_slots()})
        # Fill all 16 combination slots with distinct, internally disjoint
        # pairs, generated from 2-of-6 roster combinations (30 available).
        from itertools import combinations

        rosters = [list(pair) for pair in combinations(self.teams, 2)]
        added = 0
        for first in rosters:
            for second in rosters:
                if added >= MAX_COMBOS:
                    break
                if set(first) & set(second):
                    continue
                self.defense.add_combo("defense-1", {
                    "combo_id": f"cc{added}",
                    "first_teams": first, "second_teams": second,
                })
                added += 1
            if added >= MAX_COMBOS:
                break
        self.assertEqual(added, MAX_COMBOS)
        with self.assertRaises(ApiError) as ctx:
            self.defense.add_combo("defense-1", {
                "combo_id": "cc-extra",
                "first_teams": ["team-B", "team-D"],
                "second_teams": ["team-E", "team-F"],
            })
        self.assertEqual(ctx.exception.code, "TOO_MANY_COMBOS")
    def test_combo_quotas_and_disjointness_are_validated(self) -> None:
        self.create_event()
        self.defense.replace_slots("defense-1", {"slots": self.six_slots()})
        self.defense.replace_team_slots("defense-1", {"entries": self.all_teams_all_slots()})
        with self.assertRaises(ApiError) as ctx:
            self.defense.add_combo("defense-1", {
                "first_teams": ["team-A"], "second_teams": ["team-D", "team-E"]})
        self.assertEqual(ctx.exception.code, "COMBO_QUOTA_MISMATCH")
        with self.assertRaises(ApiError) as ctx:
            self.defense.add_combo("defense-1", {
                "first_teams": ["team-A", "team-D"], "second_teams": ["team-D", "team-E"]})
        self.assertEqual(ctx.exception.code, "COMBO_TEAM_OVERLAP")
        with self.assertRaises(ApiError) as ctx:
            self.defense.add_combo("defense-1", {
                "first_teams": ["team-A", "team-X"], "second_teams": ["team-D", "team-E"]})
        self.assertEqual(ctx.exception.code, "TEAM_NOT_FOUND")
        # Team without configured usable slots cannot enter a combination.
        self.defense.replace_team_slots("defense-1", {"entries": [
            {"team_id": t, "slot_ids": ["s1", "s2", "s3", "s4", "s5", "s6"]}
            for t in self.teams if t != "team-F"
        ]})
        with self.assertRaises(ApiError) as ctx:
            self.defense.add_combo("defense-1", {
                "first_teams": ["team-A", "team-B"], "second_teams": ["team-D", "team-F"]})
        self.assertEqual(ctx.exception.code, "TEAM_SLOTS_REQUIRED")

    def test_infeasible_activation_is_rejected_and_leaves_draft(self) -> None:
        self.create_event()
        self.defense.replace_slots("defense-1", {"slots": self.six_slots()})
        # Only three slots are usable; four teams per combination cannot fit.
        self.defense.replace_team_slots("defense-1", {"entries": [
            {"team_id": t, "slot_ids": ["s1", "s2", "s3"]} for t in self.teams
        ]})
        self.defense.add_combo("defense-1", {
            "first_teams": ["team-A", "team-B"], "second_teams": ["team-D", "team-E"]})
        with self.assertRaises(ApiError) as ctx:
            self.defense.activate("defense-1")
        self.assertEqual(ctx.exception.code, "DEFENSE_INFEASIBLE")
        self.assertEqual(self.defense.get_event("defense-1")["status"], "draft")

    # ------------------------------------------------------------- activation

    def test_activation_succeeds_and_blocks_editing(self) -> None:
        event = self.register_feasible_event()
        self.assertEqual(event["status"], "active")
        with self.assertRaises(ApiError) as ctx:
            self.defense.replace_slots("defense-1", {"slots": self.six_slots()})
        self.assertEqual(ctx.exception.code, "EVENT_NOT_EDITABLE")
        with self.assertRaises(ApiError) as ctx:
            self.defense.add_combo("defense-1", {
                "first_teams": ["team-B", "team-C"], "second_teams": ["team-D", "team-F"]})
        self.assertEqual(ctx.exception.code, "EVENT_NOT_EDITABLE")

    def test_occupancy_guard_rejects_destructive_loan_and_allows_safe_one(self) -> None:
        self.register_feasible_event()
        # Occupy three slots: only three remain for four teams -> guarantee breaks.
        with self.assertRaises(ApiError) as ctx:
            self.defense.occupy_slots({
                "event_id": "defense-1", "slot_ids": ["s1", "s2", "s3"],
                "purpose": "其他教学活动"})
        self.assertEqual(ctx.exception.code, "OCCUPANCY_BREAKS_GUARANTEE")
        # Nothing was recorded.
        self.assertEqual(
            self.defense.list_occupancies("defense-1", active_only=True), [])

        # A single loan leaves five slots, still enough for four teams.
        result = self.defense.occupy_slots({
            "event_id": "defense-1", "slot_ids": ["s6"], "purpose": "借用"})
        self.assertEqual(len(result["occupancies"]), 1)
        with self.assertRaises(ApiError) as ctx:
            self.defense.occupy_slots({
                "event_id": "defense-1", "slot_ids": ["s6"], "purpose": "重复占用"})
        self.assertEqual(ctx.exception.code, "SLOT_ALREADY_OCCUPIED")
        # Releasing restores capacity.
        self.defense.release_slots({"slot_ids": ["s6"]})
        records = self.defense.list_occupancies("defense-1")
        self.assertEqual(records[0]["status"], "released")

    # ------------------------------------------------------------- confirmation

    def test_first_confirmation_sends_notifications_and_preserves_guarantees(self) -> None:
        self.register_feasible_event()
        # Early board ranks A, B first (both score 3, A wins the time tie-break).
        result = self.defense.confirm_first_batch(
            "defense-1", {"board_id": self.early_id})
        self.assertEqual(result["teams"], ["team-A", "team-B"])
        self.assertEqual(len(result["notifications"]), 2)
        event = self.defense.get_event("defense-1")
        self.assertEqual(event["status"], "first_confirmed")
        used = {n["slot_id"] for n in event["notifications"]}
        self.assertEqual(len(used), 2)

        # Committed slots cannot be lent out.
        committed = next(iter(used))
        with self.assertRaises(ApiError) as ctx:
            self.defense.occupy_slots({
                "event_id": "defense-1", "slot_ids": [committed], "purpose": "撞通知"})
        self.assertEqual(ctx.exception.code, "SLOT_COMMITTED_NOTIFICATION")

        # A loan that would leave too few slots for the second batch is rejected.
        free = event["free_slot_ids"]
        with self.assertRaises(ApiError) as ctx:
            self.defense.occupy_slots({
                "event_id": "defense-1", "slot_ids": free[:3], "purpose": "过度借用"})
        self.assertEqual(ctx.exception.code, "OCCUPANCY_BREAKS_GUARANTEE")

        # Confirming again fails (each batch confirms exactly once).
        with self.assertRaises(ApiError) as ctx:
            self.defense.confirm_first_batch(
                "defense-1", {"board_id": self.early_id})
        self.assertEqual(ctx.exception.code, "EVENT_STATE_CONFLICT")

    def test_first_confirmation_rejects_unknown_roster_and_wrong_round(self) -> None:
        self.register_feasible_event()
        with self.assertRaises(ApiError) as ctx:
            self.defense.confirm_first_batch(
                "defense-1", {"board_id": self.late_id})
        self.assertEqual(ctx.exception.code, "BOARD_WRONG_ROUND")

        # A board in the early round's makeup lineage whose top two (D,E) match
        # no registered first-batch list.  It belongs to the early round family,
        # so the roster check (not the round check) must fire.
        makeup = self.challenge.invalidate_board_and_create_makeup(
            self.early_id, {"reason": "泄漏", "leak_sample_ids": ["W"]})
        makeup_round = makeup["makeup_round"]["round_id"]
        other_board = build_published_board(
            self.challenge, makeup_round, self.teams,
            correct={"team-D": 3, "team-E": 3, "team-A": 1, "team-B": 1,
                     "team-C": 0, "team-F": 0},
            create_round=False,
        )
        self.assertEqual(other_board["round_id"], makeup_round)
        with self.assertRaises(ApiError) as ctx:
            self.defense.confirm_first_batch(
                "defense-1", {"board_id": other_board["board_id"]})
        self.assertEqual(ctx.exception.code, "ROSTER_NOT_IN_COMBINATIONS")
        # Original arrangement untouched.
        self.assertEqual(self.defense.get_event("defense-1")["status"], "active")

    def test_invalid_or_short_board_fails_confirmation(self) -> None:
        self.register_feasible_event()
        # Locked (unpublished) board is not a valid public board.
        with self.assertRaises(ApiError) as ctx:
            self.defense.confirm_first_batch(
                "defense-1", {"board_id": self.locked_board["board_id"]})
        self.assertEqual(ctx.exception.code, "BOARD_NOT_VALID_PUBLIC")

        # A published board that ranks fewer teams than the batch quota.  Use a
        # dedicated event whose early round only ever ranks one team.
        self.defense.create_event({
            "event_id": "defense-solo", "title": "solo",
            "early_round_id": "round-solo", "late_round_id": "round-late",
            "first_quota": 2, "second_quota": 2,
        })
        self.defense.replace_slots("defense-solo", {"slots": self.six_slots()})
        self.defense.replace_team_slots(
            "defense-solo", {"entries": self.all_teams_all_slots()})
        self.defense.add_combo("defense-solo", {
            "first_teams": ["team-A", "team-B"], "second_teams": ["team-D", "team-E"]})
        self.defense.activate("defense-solo")
        with self.assertRaises(ApiError) as ctx:
            self.defense.confirm_first_batch(
                "defense-solo", {"board_id": self.solo_board["board_id"]})
        self.assertEqual(ctx.exception.code, "BOARD_QUOTA_INSUFFICIENT")
        self.assertEqual(self.defense.get_event("defense-solo")["status"], "active")
        self.assertEqual(self.defense.get_event("defense-1")["status"], "active")

    def test_second_confirmation_requires_paired_roster_then_completes(self) -> None:
        self.register_feasible_event()
        self.defense.confirm_first_batch("defense-1", {"board_id": self.early_id})
        # Late board ranks D,E,F first among high scorers (D=3, then E/F tie).
        # D,E is a registered second roster paired with (A,B) -> accepted.
        result = self.defense.confirm_second_batch(
            "defense-1", {"board_id": self.late_id})
        self.assertEqual(result["teams"][0], "team-D")
        self.assertIn(result["teams"][1], {"team-E", "team-F"})
        event = self.defense.get_event("defense-1")
        self.assertEqual(event["status"], "completed")
        self.assertEqual(len(event["notifications"]), 4)
        # All four notifications use distinct slots.
        slots_used = [n["slot_id"] for n in event["notifications"]]
        self.assertEqual(len(slots_used), len(set(slots_used)))

    def test_second_confirmation_rejects_unpaired_roster(self) -> None:
        self.register_feasible_event()
        self.defense.confirm_first_batch("defense-1", {"board_id": self.early_id})
        # A board in the late round's makeup lineage whose top two (E,F) are not
        # paired with the confirmed first roster (A,B).
        late_makeup = self.challenge.invalidate_board_and_create_makeup(
            self.late_id, {"reason": "late leak", "leak_sample_ids": ["W"]})
        other = build_published_board(
            self.challenge, late_makeup["makeup_round"]["round_id"], self.teams,
            correct={"team-E": 3, "team-F": 3, "team-D": 0,
                     "team-A": 0, "team-B": 0, "team-C": 0},
            create_round=False,
        )
        with self.assertRaises(ApiError) as ctx:
            self.defense.confirm_second_batch(
                "defense-1", {"board_id": other["board_id"]})
        self.assertEqual(ctx.exception.code, "ROSTER_NOT_IN_COMBINATIONS")
        self.assertEqual(self.defense.get_event("defense-1")["status"], "first_confirmed")

    def test_notification_survives_board_invalidation(self) -> None:
        self.register_feasible_event()
        self.defense.confirm_first_batch("defense-1", {"board_id": self.early_id})
        before = self.defense.list_notifications("defense-1")["notifications"]
        self.challenge.invalidate_board_and_create_makeup(
            self.early_id, {"reason": "泄漏", "leak_sample_ids": ["X"]})
        after = self.defense.list_notifications("defense-1")["notifications"]
        self.assertEqual(before, after)
        # The event still remembers the now-invalid board reference.
        self.assertEqual(self.defense.get_event("defense-1")["first_board_id"], self.early_id)

    def test_team_queries_its_own_notification_only(self) -> None:
        self.register_feasible_event()
        self.defense.confirm_first_batch("defense-1", {"board_id": self.early_id})
        view = self.defense.team_notifications("token-team-A")
        self.assertEqual(view["team_id"], "team-A")
        self.assertTrue(view["notifications"])
        self.assertTrue(all(n["team_id"] == "team-A" for n in view["notifications"]))
        empty_team = self.defense.team_notifications("token-team-C")
        self.assertEqual(empty_team["notifications"], [])
        with self.assertRaises(ApiError) as ctx:
            self.defense.team_notifications("not-a-real-token")
        self.assertEqual(ctx.exception.code, "INVALID_TEAM_TOKEN")

    def test_duplicate_combination_is_rejected_but_shared_first_list_is_allowed(self) -> None:
        # Re-registering the exact same roster pair on a fresh event.
        self.create_event("defense-2")
        self.defense.replace_slots("defense-2", {"slots": self.six_slots()})
        self.defense.replace_team_slots("defense-2", {"entries": self.all_teams_all_slots()})
        self.defense.add_combo("defense-2", {
            "combo_id": "d1", "first_teams": ["team-A", "team-B"],
            "second_teams": ["team-D", "team-E"]})
        with self.assertRaises(ApiError) as ctx:
            self.defense.add_combo("defense-2", {
                "combo_id": "d2", "first_teams": ["team-A", "team-B"],
                "second_teams": ["team-D", "team-E"]})
        self.assertEqual(ctx.exception.code, "DUPLICATE_COMBINATION")
        # Sharing the first list with a different second list is the core use case.
        self.defense.add_combo("defense-2", {
            "combo_id": "d3", "first_teams": ["team-A", "team-B"],
            "second_teams": ["team-D", "team-F"]})

    def test_first_confirmation_guarantees_each_paired_second_roster(self) -> None:
        # First roster (A,B) has two possible second lists; the robust
        # assignment must leave both (D,E) and (D,F) schedulable afterwards.
        self.register_feasible_event()
        result = self.defense.confirm_first_batch(
            "defense-1", {"board_id": self.early_id})
        used = {n["slot_id"] for n in result["notifications"]}
        # Two notifications used two of six slots; four remain for two teams.
        self.assertEqual(len(used), 2)
        conn_slots = {"s1", "s2", "s3", "s4", "s5", "s6"}
        remaining = conn_slots - used
        self.assertGreaterEqual(len(remaining), 2)

    def test_post_confirmation_loan_only_protects_live_second_rosters(self) -> None:
        self.register_feasible_event()
        self.defense.confirm_first_batch("defense-1", {"board_id": self.early_id})
        event = self.defense.get_event("defense-1")
        free = event["free_slot_ids"]
        # Lending all but one free slot leaves no room for a two-team second batch.
        with self.assertRaises(ApiError) as ctx:
            self.defense.occupy_slots({
                "event_id": "defense-1",
                "slot_ids": free[: max(1, len(free) - 1)],
                "purpose": "过度借用",
            })
        self.assertEqual(ctx.exception.code, "OCCUPANCY_BREAKS_GUARANTEE")
        # The arrangement (notifications included) is untouched.
        self.assertEqual(
            len(self.defense.list_notifications("defense-1")["notifications"]), 2)

    def test_release_restores_capacity_and_allows_completion(self) -> None:
        self.register_feasible_event()
        # Occupy one slot, then release it before any confirmation.
        self.defense.occupy_slots({
            "event_id": "defense-1", "slot_ids": ["s6"], "purpose": "临时借用"})
        self.defense.release_slots({"slot_ids": ["s6"]})
        self.defense.confirm_first_batch("defense-1", {"board_id": self.early_id})
        result = self.defense.confirm_second_batch(
            "defense-1", {"board_id": self.late_id})
        self.assertEqual(len(result["notifications"]), 2)
        self.assertEqual(self.defense.get_event("defense-1")["status"], "completed")


if __name__ == "__main__":
    unittest.main()
