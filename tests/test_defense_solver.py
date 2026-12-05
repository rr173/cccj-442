"""Unit tests for the pure defense slot scheduling solver."""

from __future__ import annotations

import unittest

from rs_challenge.defense_solver import bipartite_match, robust_first_assignment


class BipartiteMatchTests(unittest.TestCase):
    def test_finds_distinct_slots_for_every_team(self) -> None:
        allowed = {
            "A": ["r1", "r2"],
            "B": ["r1"],
            "C": ["r1", "r2", "r3"],
        }
        match = bipartite_match(["A", "B", "C"], allowed, set())
        self.assertIsNotNone(match)
        self.assertEqual(len(set(match.values())), 3)
        for team, slot in match.items():
            self.assertIn(slot, allowed[team])
        # Deterministic: the constrained team B takes r1 first.
        self.assertEqual(match["B"], "r1")

    def test_returns_none_when_hall_condition_fails(self) -> None:
        allowed = {"A": ["r1"], "B": ["r1"]}
        self.assertIsNone(bipartite_match(["A", "B"], allowed, set()))

    def test_blocked_slots_are_unavailable(self) -> None:
        allowed = {"A": ["r1", "r2"], "B": ["r2"]}
        # Blocking r2 leaves B without any slot.
        self.assertIsNone(bipartite_match(["A", "B"], allowed, {"r2"}))
        # Blocking r1 still leaves a perfect matching: B takes r2, A has no
        # alternative left either -> infeasible; a fresh unblocked call works.
        self.assertIsNone(bipartite_match(["A", "B"], allowed, {"r1"}))
        match = bipartite_match(["A", "B"], allowed, set())
        self.assertEqual(match["B"], "r2")
        self.assertEqual(match["A"], "r1")
        self.assertEqual(len(set(match.values())), 2)

    def test_team_without_allowed_slot_fails(self) -> None:
        self.assertIsNone(bipartite_match(["A", "B"], {"A": ["r1"], "B": []}, set()))


class RobustFirstAssignmentTests(unittest.TestCase):
    def test_assignment_rejected_when_no_choice_protects_every_roster(self) -> None:
        # First batch A,B; second batch is either (C,D) or (C,E).  B only has
        # s1, so A must take s2.  But E only has s2: the (C,E) roster can then
        # never fit.  The robust search must reject instead of committing A.
        allowed = {
            "A": ["s1", "s2"],
            "B": ["s1"],
            "C": ["s2", "s3"],
            "D": ["s3"],
            "E": ["s2"],
        }
        assignment = robust_first_assignment(
            ["A", "B"], [["C", "D"], ["C", "E"]], allowed, set()
        )
        self.assertIsNone(assignment)

    def test_feasible_when_first_batch_has_a_safe_choice(self) -> None:
        allowed = {
            "A": ["s1", "s2", "s4"],
            "B": ["s1"],
            "C": ["s2", "s3"],
            "D": ["s3"],
            "E": ["s2"],
        }
        assignment = robust_first_assignment(
            ["A", "B"], [["C", "D"], ["C", "E"]], allowed, set()
        )
        # A can avoid s2 by taking s4; B takes s1.
        self.assertIsNotNone(assignment)
        self.assertEqual(assignment["B"], "s1")
        self.assertEqual(assignment["A"], "s4")
        used = set(assignment.values())
        for roster in (["C", "D"], ["C", "E"]):
            self.assertIsNotNone(bipartite_match(roster, allowed, set(used)))

    def test_blocked_slots_are_respected(self) -> None:
        allowed = {"A": ["s1"], "B": ["s2"], "C": ["s2"], "D": ["s1"]}
        # With s4.. only s1,s2 available, two second teams C,D cannot both fit.
        self.assertIsNone(
            robust_first_assignment(["A"], [["C", "D"]], allowed, set())
        )

    def test_second_roster_impossible_even_alone_rejects(self) -> None:
        allowed = {"A": ["s1", "s2"], "C": ["s1"], "D": ["s1"]}
        self.assertIsNone(
            robust_first_assignment(["A"], [["C", "D"]], allowed, set())
        )

    def test_duplicate_second_rosters_are_deduplicated(self) -> None:
        allowed = {"A": ["s1"], "C": ["s2"], "D": ["s3"]}
        assignment = robust_first_assignment(
            ["A"], [["C", "D"], ["D", "C"]], allowed, set()
        )
        self.assertEqual(assignment, {"A": "s1"})

    def test_deterministic_and_complete_on_tight_case(self) -> None:
        # Every first team has two options; only one global choice leaves room
        # for the single possible second roster.
        allowed = {
            "A": ["s1", "s2"],
            "B": ["s2", "s3"],
            "C": ["s3", "s4"],
            "D": ["s4"],
        }
        assignment = robust_first_assignment(["A", "B"], [["C", "D"]], allowed, set())
        self.assertIsNotNone(assignment)
        used = set(assignment.values())
        # D must keep s4, so C needs s3; B must therefore avoid s3.
        self.assertEqual(assignment["B"], "s2")
        self.assertEqual(assignment["A"], "s1")
        self.assertIsNotNone(bipartite_match(["C", "D"], allowed, used))


if __name__ == "__main__":
    unittest.main()
