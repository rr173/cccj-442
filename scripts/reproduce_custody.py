#!/usr/bin/env python3
"""End-to-end verification of equipment handover and recall (器材交接与召回).

A real ``ThreadingHTTPServer`` is started on an ephemeral port with a temporary
SQLite database and driven entirely over HTTP.  The script follows the field
story of the remote-sensing challenge equipment room:

* the administrator registers uniquely serialized collectors, lenses and
  batteries that all start in the equipment room;
* the room and the teams build nested boxes/bags, repack within their own
  custody, and are refused cross-custody packing, self-nesting and handing
  over a non-top-level item;
* a handover is initiated by the releasing party and only the designated
  receiver can confirm, after its serial manifest matches the physical check;
* moving or repacking a pending handover object invalidates it permanently
  (restoring the shape never revives it), while unrelated packing leaves it
  alone;
* confirmation flips the whole nested package atomically, stores a queryable
  receipt, and the same receiver retrying gets the same receipt;
* room -> team receipts are the loan credential.  Team-to-team transfers and
  mixed packing keep the original loan rows; partial returns close only the
  returned serial; re-lending a returned item opens a new loan;
* recalls follow individual equipment: they block lending out of the room and
  team-to-team transfer of a recalled item, but never block packing,
  transferring recall-free packages, or returning a recalled item to the room.
  Releasing one of several recalls leaves the others active;
* a recall registered while a team holds the item appears on that team's
  holdings, and the recall-vs-confirmation race always resolves to one complete
  pre- or post-handover state;
* every state survives a full server restart, including a still-pending
  handover that can be confirmed afterwards.

Run with::

    PYTHONPATH=src python3 -I scripts/reproduce_custody.py
"""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rs_challenge.http_harness import HttpClient, ServerHarness  # noqa: E402

ADMIN_TOKEN = "repro-admin-token"
TOKENS = {"team-a": "token-a", "team-b": "token-b", "team-c": "token-c"}
CHECKS: list[dict[str, Any]] = []


def check(ok: bool, message: str, detail: Any = None) -> None:
    CHECKS.append({"ok": bool(ok), "message": message})
    if not ok:
        raise AssertionError(f"CHECK FAILED: {message} :: {detail}")


def must(client: HttpClient, method: str, path: str, *,
         body: Any = None, token: str | None = None) -> Any:
    status, payload = client.request(method, path, body=body, token=token)
    check(status < 400, f"{method} {path} succeeds", (status, payload))
    return payload


def expect(client: HttpClient, method: str, path: str, *,
           body: Any = None, token: str | None = None,
           status: int, code: str) -> dict[str, Any]:
    got, payload = client.request(
        method, path, body=body, token=token, expect_error=True)
    check(got == status, f"{path} returns {status}", (got, payload))
    check(payload["error"]["code"] == code, f"{path} error code is {code}", payload)
    return payload


def seed(client: HttpClient) -> None:
    for team, token in TOKENS.items():
        must(client, "POST", "/api/admin/teams",
             body={"team_id": team, "name": team.upper(), "token": token})
    for serial, kind in [
        ("COL-1", "collector"), ("COL-2", "collector"),
        ("LENS-1", "lens"), ("LENS-2", "lens"),
        ("BATT-1", "battery"), ("BATT-2", "battery"),
        ("BATT-3", "battery"),
    ]:
        must(client, "POST", "/api/admin/equipment",
             body={"serial_no": serial, "kind": kind, "name": serial})
    listing = must(client, "GET", "/api/admin/equipment")["equipment"]
    check(len(listing) == 7, "seven items registered", len(listing))
    check(all(e["custodian"] == "room" for e in listing),
          "all registered items start in the room")


def main() -> int:
    with ServerHarness(admin_token=ADMIN_TOKEN) as harness:
        client = harness.client
        seed(client)

        # ---- 1. authentication boundaries -------------------------------
        expect(client, "POST", "/api/admin/equipment",
               body={"serial_no": "X", "kind": "k", "name": "x"},
               token=TOKENS["team-a"], status=401, code="ADMIN_AUTH_REQUIRED")
        expect(client, "GET", "/api/inventory/holdings",
               token="bogus", status=401, code="INVALID_TEAM_TOKEN")
        expect(client, "GET", "/api/inventory/holdings",
               token="", status=401, code="AUTHENTICATION_REQUIRED")

        # ---- 2. nested boxes/bags and repacking rules --------------------
        must(client, "POST", "/api/inventory/containers",
             body={"container_id": "outer", "name": "外箱"})
        must(client, "POST", "/api/inventory/containers",
             body={"container_id": "inner", "name": "内袋"})
        # the room can repack its own containers and equipment
        must(client, "POST", "/api/inventory/pack",
             body={"item_kind": "container", "item_id": "inner",
                   "container_id": "outer"})
        for serial in ("COL-1", "COL-2", "LENS-1"):
            must(client, "POST", "/api/inventory/pack",
                 body={"item_kind": "equipment", "item_id": serial,
                       "container_id": "outer"})
        must(client, "POST", "/api/inventory/pack",
             body={"item_kind": "equipment", "item_id": "LENS-2",
                   "container_id": "inner"})
        # self/descendant nesting is impossible
        expect(client, "POST", "/api/inventory/pack",
               body={"item_kind": "container", "item_id": "outer",
                     "container_id": "inner"},
               status=409, code="CONTAINER_CYCLE")
        # packing never changes custody
        detail = must(client, "GET", "/api/admin/equipment/LENS-2")["equipment"]
        check(detail["custodian"] == "room" and detail["container_id"] == "inner",
              "packed equipment stays with the room", detail)
        # a team cannot repack room property
        expect(client, "POST", "/api/inventory/pack",
               body={"item_kind": "equipment", "item_id": "BATT-1",
                     "container_id": "outer"},
               token=TOKENS["team-a"], status=403, code="NOT_YOUR_CUSTODY")
        # team creates its own container
        must(client, "POST", "/api/inventory/containers",
             body={"container_id": "team-a-bag", "name": "A队袋子"},
             token=TOKENS["team-a"])
        check(must(client, "GET", "/api/inventory/containers/team-a-bag",
                   token=TOKENS["team-a"])["container"]["custodian"] == "team-a",
              "team container is held by the team")

        # ---- 3. handover creation and receiver checks --------------------
        # cannot hand over a nested item
        expect(client, "POST", "/api/inventory/handovers",
               body={"item_kind": "equipment", "item_id": "LENS-2",
                     "to_custodian": "team-a"},
               status=409, code="NOT_TOP_LEVEL")
        # unknown receiver
        expect(client, "POST", "/api/inventory/handovers",
               body={"item_kind": "equipment", "item_id": "BATT-1",
                     "to_custodian": "team-ghost"},
               status=404, code="TEAM_NOT_FOUND")
        handover = must(client, "POST", "/api/inventory/handovers", body={
            "item_kind": "container", "item_id": "outer",
            "to_custodian": "team-a", "handover_id": "hv-1",
            "note": "外箱整包交A队",
        })["handover"]
        check(handover["status"] == "pending", "handover starts pending")
        check(handover["manifest_serials"] == ["COL-1", "COL-2", "LENS-1", "LENS-2"],
              "manifest captures the whole nested package",
              handover["manifest_serials"])
        # before confirmation the room still holds everything
        check(must(client, "GET", "/api/inventory/holdings")["equipment_count"] == 7,
              "custody stays with the room before confirmation")
        # initiating does not block other handovers (a loose battery goes to B)
        must(client, "POST", "/api/inventory/handovers", body={
            "item_kind": "equipment", "item_id": "BATT-2",
            "to_custodian": "team-b", "handover_id": "hv-batt",
        })
        must(client, "POST", "/api/inventory/handovers/hv-batt/confirm",
             body={"checked_serials": ["BATT-2"]}, token=TOKENS["team-b"])

        # only the designated receiver confirms; manifest must match
        expect(client, "POST", "/api/inventory/handovers/hv-1/confirm",
               body={"checked_serials": ["COL-1"]},
               token=TOKENS["team-b"], status=403,
               code="NOT_DESIGNATED_RECEIVER")
        expect(client, "POST", "/api/inventory/handovers/hv-1/confirm",
               body={"checked_serials": ["COL-1", "COL-2", "LENS-1"]},
               token=TOKENS["team-a"], status=409,
               code="CHECK_MANIFEST_MISMATCH")

        # ---- 4. stale handover: repack then restore ----------------------
        must(client, "POST", "/api/inventory/unpack",
             body={"item_kind": "equipment", "item_id": "COL-2"})
        expect(client, "POST", "/api/inventory/handovers/hv-1/confirm",
               body={}, token=TOKENS["team-a"],
               status=409, code="HANDOVER_STALE")
        must(client, "POST", "/api/inventory/pack",
             body={"item_kind": "equipment", "item_id": "COL-2",
                   "container_id": "outer"})
        expect(client, "POST", "/api/inventory/handovers/hv-1/confirm",
               body={}, token=TOKENS["team-a"],
               status=409, code="HANDOVER_STALE")
        check(must(client, "GET", "/api/inventory/handovers/hv-1")
              ["handover"]["status"] == "invalid",
              "the handover stays invalid even after restoring the shape")

        # unrelated packing does not affect a fresh handover
        must(client, "POST", "/api/inventory/containers",
             body={"container_id": "spare", "name": "备用箱"})
        must(client, "POST", "/api/inventory/pack",
             body={"item_kind": "equipment", "item_id": "BATT-3",
                   "container_id": "spare"})
        must(client, "POST", "/api/inventory/handovers", body={
            "item_kind": "container", "item_id": "outer",
            "to_custodian": "team-a", "handover_id": "hv-2",
        })
        must(client, "POST", "/api/inventory/unpack",
             body={"item_kind": "equipment", "item_id": "BATT-3"})
        confirm = must(client, "POST", "/api/inventory/handovers/hv-2/confirm",
                       body={"checked_serials": ["COL-1", "COL-2", "LENS-1", "LENS-2"]},
                       token=TOKENS["team-a"])
        loan_receipt = confirm["receipt"]["receipt_id"]
        check(confirm["receipt"]["container_ids"] == ["inner", "outer"],
              "the receipt lists the nested boxes/bags",
              confirm["receipt"]["container_ids"])

        # ---- 5. idempotent confirmation retry -----------------------------
        retry = must(client, "POST", "/api/inventory/handovers/hv-2/confirm",
                     body={}, token=TOKENS["team-a"])
        check(retry["idempotent_retry"] is True
              and retry["receipt"]["receipt_id"] == loan_receipt,
              "retrying a confirmed handover returns the same receipt", retry)

        # ---- 6. custody flip, holdings and original loan credential -------
        holdings_a = must(client, "GET", "/api/inventory/holdings",
                          token=TOKENS["team-a"])
        check(holdings_a["equipment_count"] == 4, "team-a now holds four items")
        check({p["container_id"] for p in holdings_a["top_level_packages"]}
              == {"outer", "team-a-bag"}, "team-a sees its package and own bag")
        # nested contents are present in the tree
        outer = next(p for p in holdings_a["top_level_packages"]
                     if p["container_id"] == "outer")
        nested_ids = {c["container_id"] for c in outer["contents"]
                      if c["node_type"] == "container"}
        check(nested_ids == {"inner"}, "nested inner bag transferred too", outer)

        loan_status = must(
            client, "GET", f"/api/admin/receipts/{loan_receipt}/loan-status")
        check(loan_status["outstanding_serials"]
              == ["COL-1", "COL-2", "LENS-1", "LENS-2"],
              "the room receipt is the loan credential", loan_status)

        # team-a repacks within its own custody, then hands the whole package
        # to team-c: the original room loans must be untouched.
        must(client, "POST", "/api/inventory/handovers", body={
            "item_kind": "container", "item_id": "outer",
            "to_custodian": "team-c", "handover_id": "hv-3",
        }, token=TOKENS["team-a"])
        must(client, "POST", "/api/inventory/handovers/hv-3/confirm",
             body={"checked_serials": ["COL-1", "COL-2", "LENS-1", "LENS-2"]},
             token=TOKENS["team-c"])
        loan_status = must(
            client, "GET", f"/api/admin/receipts/{loan_receipt}/loan-status")
        check(loan_status["current_holders"] == {
            "COL-1": "team-c", "COL-2": "team-c",
            "LENS-1": "team-c", "LENS-2": "team-c"},
            "team-to-team transfer keeps the original loan but updates holder",
            loan_status)

        # ---- 7. partial return closes only the returned serial ------------
        must(client, "POST", "/api/inventory/unpack",
             body={"item_kind": "equipment", "item_id": "COL-1"},
             token=TOKENS["team-c"])
        must(client, "POST", "/api/inventory/handovers", body={
            "item_kind": "equipment", "item_id": "COL-1",
            "to_custodian": "room", "handover_id": "hv-ret-1",
        }, token=TOKENS["team-c"])
        must(client, "POST", "/api/inventory/handovers/hv-ret-1/confirm",
             body={"checked_serials": ["COL-1"]})
        loan_status = must(
            client, "GET", f"/api/admin/receipts/{loan_receipt}/loan-status")
        check(loan_status["returned_serials"] == ["COL-1"],
              "only COL-1 is checked off", loan_status)
        check(loan_status["outstanding_serials"]
              == ["COL-2", "LENS-1", "LENS-2"],
              "the other serials remain outstanding", loan_status)
        # counter return while a team still holds an item is refused
        expect(client, "POST", "/api/admin/returns",
               body={"serial_nos": ["COL-2"]},
               status=409, code="EQUIPMENT_NOT_IN_ROOM")

        # ---- 8. recalls: blocking, independence and returns ---------------
        must(client, "POST", "/api/admin/recalls", body={
            "serial_no": "LENS-1", "recall_id": "rec-1", "reason": "镜头批次召回"})
        # equipment detail shows the active recall and current holder
        eq = must(client, "GET", "/api/admin/equipment/LENS-1")["equipment"]
        check(eq["active_recalls"] == ["rec-1"]
              and eq["custodian"] == "team-c",
              "recall follows the equipment to its current holder", eq)
        holdings_c = must(client, "GET", "/api/inventory/holdings",
                          token=TOKENS["team-c"])
        check(holdings_c["recalled_serials"] == ["LENS-1"],
              "team-c sees the recalled item it must return", holdings_c)
        # team-c cannot transfer the recalled item to another team
        must(client, "POST", "/api/inventory/unpack",
             body={"item_kind": "equipment", "item_id": "LENS-1"},
             token=TOKENS["team-c"])
        must(client, "POST", "/api/inventory/handovers", body={
            "item_kind": "equipment", "item_id": "LENS-1",
            "to_custodian": "team-b", "handover_id": "hv-block",
        }, token=TOKENS["team-c"])
        expect(client, "POST", "/api/inventory/handovers/hv-block/confirm",
               body={"checked_serials": ["LENS-1"]},
               token=TOKENS["team-b"], status=409,
               code="RECALL_BLOCKS_HANDOVER")
        # a recall-free package can still move (BATT-2 already at team-b moves
        # on to team-a)
        must(client, "POST", "/api/inventory/handovers", body={
            "item_kind": "equipment", "item_id": "BATT-2",
            "to_custodian": "team-a", "handover_id": "hv-free",
        }, token=TOKENS["team-b"])
        must(client, "POST", "/api/inventory/handovers/hv-free/confirm",
             body={"checked_serials": ["BATT-2"]}, token=TOKENS["team-a"])
        # returning the recalled item to the room is always allowed
        must(client, "POST", "/api/inventory/handovers", body={
            "item_kind": "equipment", "item_id": "LENS-1",
            "to_custodian": "room", "handover_id": "hv-ret-lens",
        }, token=TOKENS["team-c"])
        must(client, "POST", "/api/inventory/handovers/hv-ret-lens/confirm",
             body={"checked_serials": ["LENS-1"]})
        # room cannot lend a recalled item back out
        must(client, "POST", "/api/inventory/handovers", body={
            "item_kind": "equipment", "item_id": "LENS-1",
            "to_custodian": "team-a", "handover_id": "hv-lend-lens",
        })
        expect(client, "POST", "/api/inventory/handovers/hv-lend-lens/confirm",
               body={"checked_serials": ["LENS-1"]},
               token=TOKENS["team-a"], status=409,
               code="RECALL_BLOCKS_HANDOVER")
        # two recalls; releasing one leaves the other active
        must(client, "POST", "/api/admin/recalls",
             body={"serial_no": "LENS-1", "recall_id": "rec-2"})
        must(client, "POST", "/api/admin/recalls/rec-1/release")
        expect(client, "POST", "/api/inventory/handovers/hv-lend-lens/confirm",
               body={"checked_serials": ["LENS-1"]},
               token=TOKENS["team-a"], status=409,
               code="RECALL_BLOCKS_HANDOVER")
        must(client, "POST", "/api/admin/recalls/rec-2/release")
        re_lend = must(client, "POST",
                       "/api/inventory/handovers/hv-lend-lens/confirm",
                       body={"checked_serials": ["LENS-1"]},
                       token=TOKENS["team-a"])
        new_receipt = re_lend["receipt"]["receipt_id"]
        check(new_receipt != loan_receipt,
              "re-lending creates a new receipt/loan, not the old one")
        new_loan = must(
            client, "GET", f"/api/admin/receipts/{new_receipt}/loan-status")
        check(new_loan["outstanding_serials"] == ["LENS-1"],
              "the new loan only tracks the re-lent serial", new_loan)
        old_loan = must(
            client, "GET", f"/api/admin/receipts/{loan_receipt}/loan-status")
        check("LENS-1" in old_loan["returned_serials"],
              "the original receipt keeps LENS-1 as returned", old_loan)

        # ---- 9. recall vs. confirmation race ------------------------------
        must(client, "POST", "/api/admin/equipment",
             body={"serial_no": "BATT-RACE", "kind": "battery", "name": "race"})
        must(client, "POST", "/api/inventory/handovers", body={
            "item_kind": "equipment", "item_id": "BATT-RACE",
            "to_custodian": "team-a", "handover_id": "hv-race",
        })
        barrier = threading.Barrier(2)
        race: dict[str, Any] = {}

        def register_recall() -> None:
            barrier.wait()
            race["recall"] = client.request(
                "POST", "/api/admin/recalls",
                body={"serial_no": "BATT-RACE", "recall_id": "rec-race"},
                expect_error=True)

        def confirm_handover() -> None:
            barrier.wait()
            race["confirm"] = client.request(
                "POST", "/api/inventory/handovers/hv-race/confirm",
                body={"checked_serials": ["BATT-RACE"]},
                token=TOKENS["team-a"], expect_error=True)

        threads = [threading.Thread(target=register_recall),
                   threading.Thread(target=confirm_handover)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        recall_status = race["recall"][0]
        confirm_status = race["confirm"][0]
        check(recall_status == 201, "the recall always commits", race)
        holder = must(client, "GET",
                      "/api/admin/equipment/BATT-RACE")["equipment"]["custodian"]
        if confirm_status == 201:
            check(holder == "team-a", "confirmation first: item moved to team-a", holder)
            check("BATT-RACE" in must(
                client, "GET", "/api/inventory/holdings",
                token=TOKENS["team-a"])["recalled_serials"],
                "recall shows up on the receiver's holdings")
        else:
            check(confirm_status == 409
                  and race["confirm"][1]["error"]["code"]
                  == "RECALL_BLOCKS_HANDOVER",
                  "recall first: confirmation blocked", race)
            check(holder == "room", "recall first: item stays in the room", holder)
        check(holder in ("room", "team-a"), "exactly one complete state, no mix")

        # ---- 10. restart persistence --------------------------------------
        db_path = harness.db_path
        temp_dir = harness._temp_dir
        # create a fresh pending handover before restart
        must(client, "POST", "/api/inventory/handovers", body={
            "item_kind": "equipment", "item_id": "BATT-1",
            "to_custodian": "team-b", "handover_id": "hv-pending",
        })
        harness.httpd.shutdown()
        harness.httpd.server_close()
        harness.thread.join(timeout=5)
        restarted = ServerHarness(admin_token=ADMIN_TOKEN, db_path=db_path)
        try:
            rc = restarted.client
            pending = rc.get("/api/inventory/handovers/hv-pending")[1]["handover"]
            check(pending["status"] == "pending",
                  "a pending handover survives restart", pending)
            status, after = rc.request(
                "POST", "/api/inventory/handovers/hv-pending/confirm",
                body={"checked_serials": ["BATT-1"]}, token=TOKENS["team-b"])
            check(status == 201, "the pending handover confirms after restart", after)
            # historical receipt remains queryable by the room and by a party
            receipt_view = rc.get(
                f"/api/inventory/receipts/{loan_receipt}")[1]["receipt"]
            check(receipt_view["receipt_id"] == loan_receipt,
                  "an old receipt is still queryable after restart")
            loans = rc.get("/api/admin/loans")[1]["loans"]
            check(any(l["serial_no"] == "BATT-1" and l["status"] == "out"
                      for l in loans),
                  "loan ledger survives restart", loans)
            # room inventory is a consistent complete post-handover state
            room_holdings = rc.get("/api/inventory/holdings")[1]
            check(isinstance(room_holdings["top_level_packages"], list)
                  and isinstance(room_holdings["loose_equipment"], list),
                  "holdings read returns a complete forest after restart")
        finally:
            restarted.close()
            if temp_dir is not None:
                temp_dir.cleanup()

    report_path = ROOT / "data" / "custody-report.json"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(
        json.dumps({"total_checks": len(CHECKS),
                    "passed": sum(1 for c in CHECKS if c["ok"]),
                    "checks": CHECKS}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"ALL CUSTODY CHECKS PASSED: {len(CHECKS)} checks")
    print(f"Report written to {report_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
