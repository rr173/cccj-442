"""HTTP-level tests for equipment custody routes, auth and error envelopes."""

from __future__ import annotations

import unittest

from rs_challenge.http_harness import ServerHarness

ADMIN = "http-admin-token"
TOKENS = {"team-a": "tok-a", "team-b": "tok-b"}


class CustodyHttpTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = ServerHarness(admin_token=ADMIN)
        self.client = self.harness.client
        for team, token in TOKENS.items():
            self.client.post(
                "/api/admin/teams",
                {"team_id": team, "name": team.upper(), "token": token},
            )
        for serial in ("SN1", "SN2", "SN3"):
            self.client.post(
                "/api/admin/equipment",
                {"serial_no": serial, "kind": "collector", "name": serial},
            )

    def tearDown(self) -> None:
        self.harness.close()

    def test_unknown_route_is_404(self) -> None:
        status, payload = self.client.get(
            "/api/inventory/nope", token=ADMIN, expect_error=True)
        self.assertEqual(status, 404)
        self.assertEqual(payload["error"]["code"], "ROUTE_NOT_FOUND")

    def test_admin_endpoints_reject_team_and_anonymous_callers(self) -> None:
        status, payload = self.client.post(
            "/api/admin/equipment",
            {"serial_no": "X", "kind": "k", "name": "x"},
            token=TOKENS["team-a"], expect_error=True)
        self.assertEqual(status, 401)
        self.assertEqual(payload["error"]["code"], "ADMIN_AUTH_REQUIRED")
        status, payload = self.client.post(
            "/api/admin/recalls", {"serial_no": "SN1"},
            token=TOKENS["team-a"], expect_error=True)
        self.assertEqual(status, 401)
        status, payload = self.client.get(
            "/api/inventory/holdings", token="", expect_error=True)
        self.assertEqual(status, 401)

    def test_full_pack_handover_loan_return_cycle(self) -> None:
        c = self.client
        c.post("/api/inventory/containers",
               {"container_id": "box", "name": "外箱"}, token=ADMIN)
        for serial in ("SN1", "SN2"):
            c.post("/api/inventory/pack",
                   {"item_kind": "equipment", "item_id": serial,
                    "container_id": "box"}, token=ADMIN)
        # team-a creates a handover of property it does not own -> forbidden
        status, payload = c.post(
            "/api/inventory/handovers",
            {"item_kind": "container", "item_id": "box",
             "to_custodian": "team-b", "handover_id": "h-wrong"},
            token=TOKENS["team-a"], expect_error=True)
        self.assertEqual(status, 403)
        self.assertEqual(payload["error"]["code"], "NOT_YOUR_CUSTODY")

        status, body = c.post(
            "/api/inventory/handovers",
            {"item_kind": "container", "item_id": "box",
             "to_custodian": "team-a", "handover_id": "h1"}, token=ADMIN)
        self.assertEqual(status, 201)
        # unknown receiver is rejected at creation
        status, payload = c.post(
            "/api/inventory/handovers",
            {"item_kind": "equipment", "item_id": "SN3",
             "to_custodian": "team-ghost"}, expect_error=True)
        self.assertEqual(status, 404)
        self.assertEqual(payload["error"]["code"], "TEAM_NOT_FOUND")

        # only team-a can confirm
        status, payload = c.post(
            "/api/inventory/handovers/h1/confirm",
            {"checked_serials": ["SN1", "SN2"]},
            token=TOKENS["team-b"], expect_error=True)
        self.assertEqual(status, 403)
        self.assertEqual(payload["error"]["code"], "NOT_DESIGNATED_RECEIVER")

        status, body = c.post(
            "/api/inventory/handovers/h1/confirm",
            {"checked_serials": ["SN1", "SN2"]}, token=TOKENS["team-a"])
        self.assertEqual(status, 201)
        receipt_id = body["receipt"]["receipt_id"]

        # idempotent retry returns the same receipt
        status, retry = c.post(
            "/api/inventory/handovers/h1/confirm", {}, token=TOKENS["team-a"])
        self.assertEqual(status, 200)
        self.assertTrue(retry["idempotent_retry"])
        self.assertEqual(retry["receipt"]["receipt_id"], receipt_id)

        # the room sees the open loans against the receipt
        status, loan = c.get(f"/api/admin/receipts/{receipt_id}/loan-status")
        self.assertEqual(loan["outstanding_serials"], ["SN1", "SN2"])

        # team-a holdings show the package and no recalled items yet
        status, holdings = c.get("/api/inventory/holdings", token=TOKENS["team-a"])
        self.assertEqual(holdings["equipment_count"], 2)
        self.assertEqual(holdings["recalled_serials"], [])
        self.assertEqual(
            [p["container_id"] for p in holdings["top_level_packages"]], ["box"])

        # partial return: unpack SN1 then hand the loose item back
        c.post("/api/inventory/unpack",
               {"item_kind": "equipment", "item_id": "SN1"}, token=TOKENS["team-a"])
        c.post("/api/inventory/handovers",
               {"item_kind": "equipment", "item_id": "SN1",
                "to_custodian": "room", "handover_id": "h2"},
               token=TOKENS["team-a"])
        status, _ = c.post(
            "/api/inventory/handovers/h2/confirm",
            {"checked_serials": ["SN1"]}, token=ADMIN)
        self.assertEqual(status, 201)
        status, loan = c.get(f"/api/admin/receipts/{receipt_id}/loan-status")
        self.assertEqual(loan["returned_serials"], ["SN1"])
        self.assertEqual(loan["outstanding_serials"], ["SN2"])

    def test_stale_handover_after_repack(self) -> None:
        c = self.client
        c.post("/api/inventory/containers",
               {"container_id": "box", "name": "箱"}, token=ADMIN)
        c.post("/api/inventory/pack",
               {"item_kind": "equipment", "item_id": "SN1",
                "container_id": "box"}, token=ADMIN)
        c.post("/api/inventory/handovers",
               {"item_kind": "container", "item_id": "box",
                "to_custodian": "team-a", "handover_id": "h1"}, token=ADMIN)
        c.post("/api/inventory/unpack",
               {"item_kind": "equipment", "item_id": "SN1"}, token=ADMIN)
        status, payload = c.post(
            "/api/inventory/handovers/h1/confirm", {},
            token=TOKENS["team-a"], expect_error=True)
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"]["code"], "HANDOVER_STALE")

    def test_recall_blocks_lending_and_appears_in_team_holdings(self) -> None:
        c = self.client
        # lend SN3 then recall it while team-a holds it
        c.post("/api/inventory/handovers",
               {"item_kind": "equipment", "item_id": "SN3",
                "to_custodian": "team-a", "handover_id": "h1"}, token=ADMIN)
        c.post("/api/inventory/handovers/h1/confirm",
               {"checked_serials": ["SN3"]}, token=TOKENS["team-a"])
        c.post("/api/admin/recalls",
               {"serial_no": "SN3", "recall_id": "r1", "reason": "电池问题"})
        status, detail = c.get("/api/admin/equipment/SN3")
        self.assertEqual(detail["equipment"]["active_recalls"], ["r1"])
        status, holdings = c.get("/api/inventory/holdings", token=TOKENS["team-a"])
        self.assertEqual(holdings["recalled_serials"], ["SN3"])
        # a second active recall, then release the first: still blocked
        c.post("/api/admin/recalls", {"serial_no": "SN3", "recall_id": "r2"})
        c.post("/api/admin/recalls/r1/release")
        c.post("/api/inventory/handovers",
               {"item_kind": "equipment", "item_id": "SN3",
                "to_custodian": "team-b", "handover_id": "h2"},
               token=TOKENS["team-a"])
        status, payload = c.post(
            "/api/inventory/handovers/h2/confirm",
            {"checked_serials": ["SN3"]},
            token=TOKENS["team-b"], expect_error=True)
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"]["code"], "RECALL_BLOCKS_HANDOVER")
        # returning the recalled item to the room remains allowed
        c.post("/api/inventory/handovers",
               {"item_kind": "equipment", "item_id": "SN3",
                "to_custodian": "room", "handover_id": "h3"},
               token=TOKENS["team-a"])
        status, _ = c.post(
            "/api/inventory/handovers/h3/confirm",
            {"checked_serials": ["SN3"]}, token=ADMIN)
        self.assertEqual(status, 201)

    def test_team_sees_only_own_handovers(self) -> None:
        c = self.client
        c.post("/api/inventory/handovers",
               {"item_kind": "equipment", "item_id": "SN1",
                "to_custodian": "team-a", "handover_id": "h-a"}, token=ADMIN)
        c.post("/api/inventory/handovers",
               {"item_kind": "equipment", "item_id": "SN2",
                "to_custodian": "team-b", "handover_id": "h-b"}, token=ADMIN)
        status, body = c.get("/api/inventory/handovers", token=TOKENS["team-a"])
        ids = {h["handover_id"] for h in body["handovers"]}
        self.assertIn("h-a", ids)
        self.assertNotIn("h-b", ids)
        # room sees every handover
        status, body = c.get("/api/inventory/handovers", token=ADMIN)
        ids = {h["handover_id"] for h in body["handovers"]}
        self.assertEqual(ids, {"h-a", "h-b"})


if __name__ == "__main__":
    unittest.main()
