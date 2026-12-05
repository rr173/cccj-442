"""Unit/regression tests for the equipment custody service.

These tests drive ``CustodyService`` directly (no HTTP) and pin down the
invariants the field workflow relies on: custody never changes on packing,
nested containers transfer atomically, pending handovers die on any change to
their object and never revive, recalls follow individual equipment, and loans
are keyed to the original room->team receipt.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from rs_challenge.custody_service import ROOM, CustodyService
from rs_challenge.errors import ApiError
from rs_challenge.service import ChallengeService

ADMIN = "unit-admin"


class CustodyServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(prefix="rs-custody-unit-")
        self.db_path = str(Path(self.temp_dir.name) / "custody.db")
        self.challenge = ChallengeService(self.db_path, admin_token=ADMIN)
        self.custody = CustodyService(self.db_path, admin_token=ADMIN)
        for team in ("team-a", "team-b"):
            self.challenge.create_team(team, team.upper(), f"token-{team}")
        for serial in ("SN1", "SN2", "SN3", "SN4"):
            self.custody.register_equipment(
                ADMIN, {"serial_no": serial, "kind": "collector", "name": serial}
            )

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    # ------------------------------------------------------------ registration

    def test_equipment_starts_in_room_and_needs_admin(self) -> None:
        detail = self.custody.equipment_detail("SN1")
        self.assertEqual(detail["custodian"], ROOM)
        self.assertIsNone(detail["container_id"])
        with self.assertRaises(ApiError) as ctx:
            self.custody.register_equipment(
                "token-team-a", {"serial_no": "SNX", "kind": "k", "name": "x"}
            )
        self.assertEqual(ctx.exception.code, "ADMIN_AUTH_REQUIRED")
        with self.assertRaises(ApiError) as ctx:
            self.custody.register_equipment(
                ADMIN, {"serial_no": "SN1", "kind": "k", "name": "dup"}
            )
        self.assertEqual(ctx.exception.code, "EQUIPMENT_ALREADY_EXISTS")

    def test_actor_resolution_room_vs_team(self) -> None:
        self.assertEqual(self.custody._resolve_actor(ADMIN), ROOM)
        self.assertEqual(
            self.custody.authenticate_team("token-team-a")["team_id"], "team-a"
        )
        with self.assertRaises(ApiError) as ctx:
            self.custody._resolve_actor("bogus")
        self.assertEqual(ctx.exception.code, "INVALID_TEAM_TOKEN")

    # --------------------------------------------------------------- packing

    def test_packing_keeps_custody_and_enforces_single_parent_and_cycles(self) -> None:
        self.custody.create_container(ADMIN, {"container_id": "box", "name": "箱"})
        self.custody.create_container(ADMIN, {"container_id": "bag", "name": "袋"})
        self.custody.pack(ADMIN, {
            "item_kind": "equipment", "item_id": "SN1", "container_id": "box"})
        # custody unchanged
        self.assertEqual(self.custody.equipment_detail("SN1")["custodian"], ROOM)
        # nest bag in box
        self.custody.pack(ADMIN, {
            "item_kind": "container", "item_id": "bag", "container_id": "box"})
        # cannot pack a container into its own descendant
        with self.assertRaises(ApiError) as ctx:
            self.custody.pack(ADMIN, {
                "item_kind": "container", "item_id": "box", "container_id": "bag"})
        self.assertEqual(ctx.exception.code, "CONTAINER_CYCLE")
        with self.assertRaises(ApiError) as ctx:
            self.custody.pack(ADMIN, {
                "item_kind": "container", "item_id": "box", "container_id": "box"})
        self.assertEqual(ctx.exception.code, "CONTAINER_CYCLE")
        # re-packing into the same parent is a no-op rejection
        with self.assertRaises(ApiError) as ctx:
            self.custody.pack(ADMIN, {
                "item_kind": "equipment", "item_id": "SN1", "container_id": "box"})
        self.assertEqual(ctx.exception.code, "ALREADY_PACKED")
        # unpack an already loose item
        with self.assertRaises(ApiError) as ctx:
            self.custody.unpack(ADMIN, {"item_kind": "equipment", "item_id": "SN2"})
        self.assertEqual(ctx.exception.code, "NOT_PACKED")

    def test_team_cannot_pack_room_property_and_room_cannot_pack_team_property(self) -> None:
        self.custody.create_container(ADMIN, {"container_id": "box", "name": "箱"})
        self.custody.create_container(
            "token-team-a", {"container_id": "abox", "name": "队箱"})
        # team-a's container is held by team-a
        self.assertEqual(
            self.custody.get_container("abox")["custodian"], "team-a")
        with self.assertRaises(ApiError) as ctx:
            self.custody.pack("token-team-a", {
                "item_kind": "equipment", "item_id": "SN1", "container_id": "abox"})
        self.assertEqual(ctx.exception.code, "NOT_YOUR_CUSTODY")
        with self.assertRaises(ApiError) as ctx:
            self.custody.pack(ADMIN, {
                "item_kind": "container", "item_id": "abox", "container_id": "box"})
        self.assertEqual(ctx.exception.code, "NOT_YOUR_CUSTODY")

    # -------------------------------------------------------------- handovers

    def _build_nested_package(self) -> None:
        self.custody.create_container(ADMIN, {"container_id": "box", "name": "外箱"})
        self.custody.create_container(ADMIN, {"container_id": "bag", "name": "内袋"})
        self.custody.pack(ADMIN, {
            "item_kind": "container", "item_id": "bag", "container_id": "box"})
        for serial in ("SN1", "SN2"):
            self.custody.pack(ADMIN, {
                "item_kind": "equipment", "item_id": serial, "container_id": "box"})
        self.custody.pack(ADMIN, {
            "item_kind": "equipment", "item_id": "SN3", "container_id": "bag"})

    def test_nested_package_transfers_atomically_and_creates_loans(self) -> None:
        self._build_nested_package()
        handover = self.custody.create_handover(ADMIN, {
            "item_kind": "container", "item_id": "box",
            "to_custodian": "team-a", "handover_id": "h1",
        })
        self.assertEqual(handover["status"], "pending")
        self.assertEqual(handover["manifest_serials"], ["SN1", "SN2", "SN3"])
        # before confirmation the room still keeps everything
        self.assertEqual(self.custody.equipment_detail("SN1")["custodian"], ROOM)
        status, body = self.custody.confirm_handover("token-team-a", "h1", {
            "checked_serials": ["SN1", "SN2", "SN3"]})
        self.assertEqual(status, 201)
        receipt = body["receipt"]
        self.assertEqual(receipt["manifest_serials"], ["SN1", "SN2", "SN3"])
        self.assertEqual(receipt["container_ids"], ["bag", "box"])
        # whole package flipped, including the nested bag
        for serial in ("SN1", "SN2", "SN3"):
            self.assertEqual(
                self.custody.equipment_detail(serial)["custodian"], "team-a")
        self.assertEqual(
            self.custody.get_container("bag")["custodian"], "team-a")
        # one open loan per serial keyed to the receipt
        status = self.custody.loan_status_for_receipt(receipt["receipt_id"])
        self.assertEqual(status["outstanding_serials"], ["SN1", "SN2", "SN3"])
        # idempotent retry returns the same receipt
        status2, body2 = self.custody.confirm_handover("token-team-a", "h1", {})
        self.assertEqual(status2, 200)
        self.assertTrue(body2["idempotent_retry"])
        self.assertEqual(body2["receipt"]["receipt_id"], receipt["receipt_id"])

    def test_only_designated_receiver_confirms_and_manifest_must_match(self) -> None:
        self._build_nested_package()
        self.custody.create_handover(ADMIN, {
            "item_kind": "container", "item_id": "box",
            "to_custodian": "team-a", "handover_id": "h1"})
        with self.assertRaises(ApiError) as ctx:
            self.custody.confirm_handover("token-team-b", "h1", {})
        self.assertEqual(ctx.exception.code, "NOT_DESIGNATED_RECEIVER")
        with self.assertRaises(ApiError) as ctx:
            self.custody.confirm_handover("token-team-a", "h1", {
                "checked_serials": ["SN1", "SN2"]})
        self.assertEqual(ctx.exception.code, "CHECK_MANIFEST_MISMATCH")
        # nothing moved after the failed attempts
        self.assertEqual(self.custody.equipment_detail("SN1")["custodian"], ROOM)

    def test_handover_requires_top_level_unit(self) -> None:
        self._build_nested_package()
        with self.assertRaises(ApiError) as ctx:
            self.custody.create_handover(ADMIN, {
                "item_kind": "equipment", "item_id": "SN3",
                "to_custodian": "team-a"})
        self.assertEqual(ctx.exception.code, "NOT_TOP_LEVEL")

    def test_packing_change_invalidates_pending_handover_even_when_restored(self) -> None:
        self._build_nested_package()
        self.custody.create_handover(ADMIN, {
            "item_kind": "container", "item_id": "box",
            "to_custodian": "team-a", "handover_id": "h1"})
        # mutate the package
        self.custody.unpack(ADMIN, {"item_kind": "equipment", "item_id": "SN2"})
        with self.assertRaises(ApiError) as ctx:
            self.custody.confirm_handover("token-team-a", "h1", {})
        self.assertEqual(ctx.exception.code, "HANDOVER_STALE")
        # restore the exact original shape: still invalid
        self.custody.pack(ADMIN, {
            "item_kind": "equipment", "item_id": "SN2", "container_id": "box"})
        with self.assertRaises(ApiError) as ctx:
            self.custody.confirm_handover("token-team-a", "h1", {})
        self.assertEqual(ctx.exception.code, "HANDOVER_STALE")
        self.assertEqual(
            self.custody.get_handover("h1")["status"], "invalid")

    def test_unrelated_packing_leaves_pending_handover_intact(self) -> None:
        self._build_nested_package()
        self.custody.create_container(ADMIN, {"container_id": "other", "name": "别的"})
        self.custody.pack(ADMIN, {
            "item_kind": "equipment", "item_id": "SN4", "container_id": "other"})
        self.custody.create_handover(ADMIN, {
            "item_kind": "container", "item_id": "box",
            "to_custodian": "team-a", "handover_id": "h1"})
        # packing/unpacking the unrelated package must not touch h1
        self.custody.unpack(ADMIN, {"item_kind": "equipment", "item_id": "SN4"})
        handover = self.custody.get_handover("h1")
        self.assertEqual(handover["status"], "pending")
        status, _ = self.custody.confirm_handover("token-team-a", "h1", {
            "checked_serials": ["SN1", "SN2", "SN3"]})
        self.assertEqual(status, 201)

    def test_team_transfer_keeps_original_loan_and_partial_return_closes_one(self) -> None:
        self._build_nested_package()
        self.custody.create_handover(ADMIN, {
            "item_kind": "container", "item_id": "box",
            "to_custodian": "team-a", "handover_id": "h1"})
        _, body = self.custody.confirm_handover("token-team-a", "h1", {
            "checked_serials": ["SN1", "SN2", "SN3"]})
        original_receipt = body["receipt"]["receipt_id"]

        # team-a -> team-b: original room loan credential is unchanged
        self.custody.create_handover("token-team-a", {
            "item_kind": "container", "item_id": "box",
            "to_custodian": "team-b", "handover_id": "h2"})
        self.custody.confirm_handover("token-team-b", "h2", {
            "checked_serials": ["SN1", "SN2", "SN3"]})
        status = self.custody.loan_status_for_receipt(original_receipt)
        self.assertEqual(status["current_holders"], {
            "SN1": "team-b", "SN2": "team-b", "SN3": "team-b"})

        # team-b unpacks SN1 and returns just that loose item
        self.custody.unpack("token-team-b", {"item_kind": "equipment", "item_id": "SN1"})
        self.custody.create_handover("token-team-b", {
            "item_kind": "equipment", "item_id": "SN1",
            "to_custodian": ROOM, "handover_id": "h3"})
        self.custody.confirm_handover(ADMIN, "h3", {"checked_serials": ["SN1"]})
        status = self.custody.loan_status_for_receipt(original_receipt)
        self.assertEqual(status["returned_serials"], ["SN1"])
        self.assertEqual(status["outstanding_serials"], ["SN2", "SN3"])
        # SN1 is physically back in the room
        self.assertEqual(self.custody.equipment_detail("SN1")["custodian"], ROOM)

    # ---------------------------------------------------------------- recalls

    def test_recall_blocks_outbound_but_allows_return_and_independent_release(self) -> None:
        self.custody.create_handover(ADMIN, {
            "item_kind": "equipment", "item_id": "SN1",
            "to_custodian": "team-a", "handover_id": "h1"})
        self.custody.confirm_handover("token-team-a", "h1", {"checked_serials": ["SN1"]})
        self.custody.register_recall(ADMIN, {
            "serial_no": "SN1", "recall_id": "r1", "reason": "召回"})
        # team cannot hand a recalled item to another team
        self.custody.create_handover("token-team-a", {
            "item_kind": "equipment", "item_id": "SN1",
            "to_custodian": "team-b", "handover_id": "h2"})
        with self.assertRaises(ApiError) as ctx:
            self.custody.confirm_handover("token-team-b", "h2", {
                "checked_serials": ["SN1"]})
        self.assertEqual(ctx.exception.code, "RECALL_BLOCKS_HANDOVER")
        # but returning it to the room is allowed
        self.custody.create_handover("token-team-a", {
            "item_kind": "equipment", "item_id": "SN1",
            "to_custodian": ROOM, "handover_id": "h3"})
        status, _ = self.custody.confirm_handover(ADMIN, "h3", {
            "checked_serials": ["SN1"]})
        self.assertEqual(status, 201)
        # room still cannot lend it back out while recalled
        self.custody.create_handover(ADMIN, {
            "item_kind": "equipment", "item_id": "SN1",
            "to_custodian": "team-a", "handover_id": "h4"})
        with self.assertRaises(ApiError) as ctx:
            self.custody.confirm_handover("token-team-a", "h4", {
                "checked_serials": ["SN1"]})
        self.assertEqual(ctx.exception.code, "RECALL_BLOCKS_HANDOVER")
        # multiple recalls: releasing one keeps the other active
        self.custody.register_recall(ADMIN, {"serial_no": "SN1", "recall_id": "r2"})
        self.custody.release_recall(ADMIN, "r1")
        with self.assertRaises(ApiError) as ctx:
            self.custody.confirm_handover("token-team-a", "h4", {
                "checked_serials": ["SN1"]})
        self.assertEqual(ctx.exception.code, "RECALL_BLOCKS_HANDOVER")
        self.custody.release_recall(ADMIN, "r2")
        # now the lend succeeds and creates a brand new open loan
        status, body = self.custody.confirm_handover("token-team-a", "h4", {
            "checked_serials": ["SN1"]})
        self.assertEqual(status, 201)
        self.assertTrue(body["receipt"]["receipt_id"])

    def test_recall_followed_by_confirmation_is_seen_by_receiver(self) -> None:
        # Recall registered while the item is already on a team: it shows up in
        # that team's holdings without any handover taking place.
        self.custody.create_handover(ADMIN, {
            "item_kind": "equipment", "item_id": "SN2",
            "to_custodian": "team-a", "handover_id": "h1"})
        self.custody.confirm_handover("token-team-a", "h1", {"checked_serials": ["SN2"]})
        self.custody.register_recall(ADMIN, {"serial_no": "SN2", "recall_id": "r1"})
        holdings = self.custody.holdings("team-a")
        self.assertEqual(holdings["recalled_serials"], ["SN2"])
        room = self.custody.holdings(ROOM)
        self.assertNotIn("SN2", room["recalled_serials"])

    # ------------------------------------------------------------------ loans

    def test_counter_return_requires_room_custody(self) -> None:
        self.custody.create_handover(ADMIN, {
            "item_kind": "equipment", "item_id": "SN4",
            "to_custodian": "team-a", "handover_id": "h1"})
        self.custody.confirm_handover("token-team-a", "h1", {"checked_serials": ["SN4"]})
        with self.assertRaises(ApiError) as ctx:
            self.custody.register_return(ADMIN, {"serial_nos": ["SN4"]})
        self.assertEqual(ctx.exception.code, "EQUIPMENT_NOT_IN_ROOM")
        # once physically back, the admin can book the counter return
        self.custody.create_handover("token-team-a", {
            "item_kind": "equipment", "item_id": "SN4",
            "to_custodian": ROOM, "handover_id": "h2"})
        self.custody.confirm_handover(ADMIN, "h2", {"checked_serials": ["SN4"]})
        result = self.custody.register_return(ADMIN, {"serial_nos": ["SN4"]})
        self.assertEqual(result["returned_serials"], ["SN4"])


if __name__ == "__main__":
    unittest.main()
