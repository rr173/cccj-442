"""HTTP-level tests for defense scheduling routes, auth and error envelopes."""

from __future__ import annotations

import unittest

from rs_challenge.challenge_board_factory import build_published_board
from rs_challenge.http_harness import ServerHarness

ADMIN = "http-admin-token"
TEAMS = [f"team-{c}" for c in "ABCDE"]
TOKENS = {t: f"tk-{t}" for t in TEAMS}


def slot(slot_id: str, room: str, start: str, end: str) -> dict:
    return {"slot_id": slot_id, "room": room,
            "start_at": f"2026-12-20T{start}:00.000000Z",
            "end_at": f"2026-12-20T{end}:00.000000Z"}


SLOTS = [
    slot("s1", "R1", "09:00", "09:30"), slot("s2", "R1", "09:30", "10:00"),
    slot("s3", "R1", "10:00", "10:30"), slot("s4", "R2", "09:00", "09:30"),
]


class DefenseHttpTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = ServerHarness(admin_token=ADMIN)
        self.client = self.harness.client
        for team_id in TEAMS:
            self.client.post("/api/admin/teams",
                             {"team_id": team_id, "name": team_id, "token": TOKENS[team_id]})
        self.early = build_published_board(
            self.harness.service, "round-early", TEAMS,
            correct={"team-A": 3, "team-B": 3, "team-C": 2,
                     "team-D": 1, "team-E": 1})["board_id"]
        build_published_board(
            self.harness.service, "round-late", TEAMS,
            correct={"team-D": 3, "team-E": 2, "team-A": 1,
                     "team-B": 1, "team-C": 0})
        self.client.post("/api/admin/defense/events", {
            "event_id": "ev", "title": "答辩",
            "early_round_id": "round-early", "late_round_id": "round-late",
            "first_quota": 2, "second_quota": 2,
        })
        self.client.put("/api/admin/defense/events/ev/slots", {"slots": SLOTS})
        self.client.put("/api/admin/defense/events/ev/team-slots", {
            "entries": [{"team_id": t, "slot_ids": [s["slot_id"] for s in SLOTS]}
                        for t in TEAMS]})
        self.client.post("/api/admin/defense/events/ev/combinations", {
            "combo_id": "c1", "first_teams": ["team-A", "team-B"],
            "second_teams": ["team-D", "team-E"]})

    def tearDown(self) -> None:
        self.harness.close()

    def test_unknown_route_returns_404(self) -> None:
        status, payload = self.client.get(
            "/api/admin/defense/events/ev/nope", expect_error=True)
        self.assertEqual(status, 404)
        self.assertEqual(payload["error"]["code"], "ROUTE_NOT_FOUND")

    def test_admin_routes_require_admin_token(self) -> None:
        status, payload = self.client.get(
            "/api/admin/defense/events", token="", expect_error=True)
        self.assertEqual(status, 401)
        self.assertEqual(payload["error"]["code"], "ADMIN_AUTH_REQUIRED")
        status, payload = self.client.get(
            "/api/admin/defense/events", token=TOKENS["team-A"], expect_error=True)
        self.assertEqual(status, 401)

    def test_team_notification_route_requires_team_token(self) -> None:
        status, payload = self.client.get(
            "/api/team/defense/notifications", token="", expect_error=True)
        self.assertEqual(status, 401)
        self.assertEqual(payload["error"]["code"], "AUTHENTICATION_REQUIRED")

    def test_full_happy_path_over_http(self) -> None:
        # Infeasible config (all teams limited to two slots) is refused.
        self.client.put("/api/admin/defense/events/ev/team-slots", {
            "entries": [{"team_id": t, "slot_ids": ["s1", "s2"]} for t in TEAMS]})
        status, payload = self.client.post(
            "/api/admin/defense/events/ev/activate", {}, expect_error=True)
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"]["code"], "DEFENSE_INFEASIBLE")

        # Restore usable slots, then activation succeeds.
        self.client.put("/api/admin/defense/events/ev/team-slots", {
            "entries": [{"team_id": t, "slot_ids": [s["slot_id"] for s in SLOTS]}
                        for t in TEAMS]})
        _, activated = self.client.post("/api/admin/defense/events/ev/activate", {})
        self.assertEqual(activated["event"]["status"], "active")

        # First confirmation sends two notifications.
        _, first = self.client.post(
            "/api/admin/defense/events/ev/confirm-first", {"board_id": self.early})
        self.assertEqual(first["teams"], ["team-A", "team-B"])
        self.assertEqual(len(first["notifications"]), 2)

        # The team endpoint shows the team its own notice.
        _, view = self.client.get(
            "/api/team/defense/notifications", token=TOKENS["team-A"])
        self.assertEqual(len(view["notifications"]), 1)
        self.assertEqual(view["notifications"][0]["team_id"], "team-A")

        # Event log records the lifecycle.
        _, log = self.client.get("/api/admin/defense/events/ev/log")
        kinds = [e["event_type"] for e in log["events"]]
        self.assertIn("event_activated", kinds)
        self.assertIn("first_batch_confirmed", kinds)


if __name__ == "__main__":
    unittest.main()
