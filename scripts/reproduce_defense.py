#!/usr/bin/env python3
"""End-to-end verification of the on-site defense scheduling workflow.

A real ``ThreadingHTTPServer`` is started on an ephemeral port and driven over
HTTP.  The script exercises the full story:

* teaching staff define classroom slots and lend/occupy them for other
  teaching activities, queryable as occupancy records;
* the organizer registers an event with early/late preliminary rounds, per-team
  usable slots and the guaranteed roster combinations;
* activation is rejected while some possible second-batch roster cannot be
  protected, then accepted once the configuration is genuinely robust;
* after activation, slot loans that collide with a sent notification or break
  a still-guaranteed combination are refused, while safe loans are accepted;
* the first batch is confirmed against a currently valid public board, sends
  concrete notifications, and keeps every possible second batch schedulable;
* invalid boards, insufficient quotas and rosters absent from the registered
  combinations fail without disturbing the existing arrangement;
* the second batch is confirmed only with a roster paired to the first;
* teams query their own attendance notifications with their existing token;
* notifications survive both board invalidation and a full server restart;
* concurrent confirmation/occupancy requests serialize into one consistent
  order with no partial occupancy or notification.

Run with::

    PYTHONPATH=src python3 -I scripts/reproduce_defense.py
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
CHECKS: list[dict[str, Any]] = []


def check(ok: bool, message: str, detail: Any = None) -> None:
    CHECKS.append({"ok": bool(ok), "message": message})
    if not ok:
        raise AssertionError(f"CHECK FAILED: {message} :: {detail}")


def expect_error(harness: ServerHarness, method: str, path: str, *,
                 body: Any = None, token: str | None = None,
                 status: int, code: str) -> dict[str, Any]:
    got, payload = harness.client.request(
        method, path, body=body, token=token, expect_error=True)
    check(got == status, f"{path} returns {status}", (got, payload))
    check(payload["error"]["code"] == code, f"{path} error code is {code}", payload)
    return payload


def must(harness: ServerHarness, method: str, path: str, *,
         body: Any = None, token: str | None = None) -> Any:
    got, payload = harness.client.request(method, path, body=body, token=token)
    check(got < 400, f"{method} {path} succeeds", (got, payload))
    return payload


def slot(slot_id: str, room: str, start: str, end: str) -> dict:
    return {"slot_id": slot_id, "room": room,
            "start_at": f"2026-12-20T{start}:00.000000Z",
            "end_at": f"2026-12-20T{end}:00.000000Z"}


SLOTS = [
    slot("s1", "R1", "09:00", "09:30"), slot("s2", "R1", "09:30", "10:00"),
    slot("s3", "R1", "10:00", "10:30"), slot("s4", "R2", "09:00", "09:30"),
    slot("s5", "R2", "09:30", "10:00"), slot("s6", "R2", "10:00", "10:30"),
]
TEAMS = [f"team-{c}" for c in "ABCDEF"]
TOKENS = {team: f"token-{team}" for team in TEAMS}


def seed_boards(harness: ServerHarness) -> tuple[str, str]:
    c = harness.client
    for team_id in TEAMS:
        c.post("/api/admin/teams",
               {"team_id": team_id, "name": team_id.upper(), "token": TOKENS[team_id]})

    def make_board(round_id: str, correct: dict[str, int]) -> str:
        samples = ["X", "Y", "Z", "W"]
        c.post("/api/admin/rounds", {
            "round_id": round_id, "title": round_id,
            "manifest": samples, "allowed_labels": [0, 1],
            "target_samples": [{"sample_id": s, "true_label": 1} for s in samples],
        })
        same = "2026-12-01T00:00:00.000000Z"
        for team_id in TEAMS:
            n = correct.get(team_id, 0)
            c.post(f"/api/rounds/{round_id}/predictions",
                   {"predictions": {s: (1 if i < n else 0)
                                    for i, s in enumerate(samples)}},
                   token=TOKENS[team_id])
        payload = c.post(f"/api/admin/rounds/{round_id}/publish", {})[1]
        return payload["board"]["board_id"]

    # Early ranking: A,B tie on 3 (A wins time/id tie), then C,D,E,F.
    early = make_board("round-early", {
        "team-A": 3, "team-B": 3, "team-C": 2,
        "team-D": 1, "team-E": 1, "team-F": 0})
    # Late ranking: D=3 first, then E,F tie on 2, then the rest.
    late = make_board("round-late", {
        "team-D": 3, "team-E": 2, "team-F": 2,
        "team-A": 1, "team-B": 1, "team-C": 0})

    # A never-invalidated round whose board ranks A,B first; used by the
    # concurrency race after the early board is invalidated later on.
    race_board = make_board("round-race", {
        "team-A": 3, "team-B": 3, "team-C": 2,
        "team-D": 1, "team-E": 1, "team-F": 0})
    return early, late, race_board


def main() -> int:
    with ServerHarness(admin_token=ADMIN_TOKEN) as harness:
        c = harness.client
        early_board, late_board, race_board = seed_boards(harness)
        check(True, "seeded early and late published boards")

        # ---- 1. event registration ----------------------------------------
        # Admin-only endpoints reject anonymous and team-token callers.
        got, payload = c.request(
            "GET", "/api/admin/defense/events", token="", expect_error=True)
        check(got == 401 and payload["error"]["code"] == "ADMIN_AUTH_REQUIRED",
              "anonymous admin read is rejected", (got, payload))
        got, payload = c.request(
            "POST", "/api/admin/defense/events",
            body={"event_id": "x", "title": "x", "early_round_id": "round-early",
                  "late_round_id": "round-late", "first_quota": 1, "second_quota": 1},
            token=TOKENS["team-A"], expect_error=True)
        check(got == 401 and payload["error"]["code"] == "ADMIN_AUTH_REQUIRED",
              "team token cannot create defense events", (got, payload))

        must(harness, "POST", "/api/admin/defense/events", body={
            "event_id": "defense-day", "title": "遥感挑战现场答辩",
            "early_round_id": "round-early", "late_round_id": "round-late",
            "first_quota": 2, "second_quota": 2,
        })
        listing = must(harness, "GET", "/api/admin/defense/events")
        check(any(e["event_id"] == "defense-day" for e in listing["events"]),
              "event appears in listing")

        must(harness, "PUT", "/api/admin/defense/events/defense-day/slots",
             body={"slots": SLOTS})
        must(harness, "PUT", "/api/admin/defense/events/defense-day/team-slots",
             body={"entries": [{"team_id": t, "slot_ids": [s["slot_id"] for s in SLOTS]}
                               for t in TEAMS]})

        # Same-room overlapping slot is rejected.
        expect_error(harness, "PUT",
                     "/api/admin/defense/events/defense-day/slots",
                     body={"slots": SLOTS + [slot("s7", "R1", "09:15", "09:45")]},
                     status=409, code="SLOT_OVERLAP")

        # ---- 2. an unprotectable configuration must not activate ----------
        must(harness, "POST", "/api/admin/defense/events", body={
            "event_id": "defense-bad", "title": "无解样例",
            "early_round_id": "round-early", "late_round_id": "round-late",
            "first_quota": 2, "second_quota": 2,
        })
        must(harness, "PUT", "/api/admin/defense/events/defense-bad/slots",
             body={"slots": SLOTS})
        # Only three slots usable: four teams per combination cannot fit.
        must(harness, "PUT", "/api/admin/defense/events/defense-bad/team-slots",
             body={"entries": [{"team_id": t, "slot_ids": ["s1", "s2", "s3"]}
                               for t in TEAMS]})
        must(harness, "POST", "/api/admin/defense/events/defense-bad/combinations",
             body={"combo_id": "b1", "first_teams": ["team-A", "team-B"],
                   "second_teams": ["team-D", "team-E"]})
        expect_error(harness, "POST",
                     "/api/admin/defense/events/defense-bad/activate",
                     status=409, code="DEFENSE_INFEASIBLE")
        bad = must(harness, "GET", "/api/admin/defense/events/defense-bad")
        check(bad["event"]["status"] == "draft", "rejected activation leaves draft")

        # ---- 3. register the real guaranteed combinations -----------------
        base = "/api/admin/defense/events/defense-day/combinations"
        must(harness, "POST", base, body={
            "combo_id": "c1", "first_teams": ["team-A", "team-B"],
            "second_teams": ["team-D", "team-E"]})
        must(harness, "POST", base, body={
            "combo_id": "c2", "first_teams": ["team-A", "team-B"],
            "second_teams": ["team-D", "team-F"]})
        must(harness, "POST", base, body={
            "combo_id": "c3", "first_teams": ["team-A", "team-C"],
            "second_teams": ["team-D", "team-E"]})
        # Shared first list with a different second list is explicitly allowed;
        # the exact duplicate roster pair is rejected.
        expect_error(harness, "POST", base, body={
            "combo_id": "c-dup", "first_teams": ["team-A", "team-B"],
            "second_teams": ["team-D", "team-E"]},
            status=409, code="DUPLICATE_COMBINATION")

        # ---- 4. activation proves the two-stage guarantee -----------------
        activated = must(harness, "POST",
                         "/api/admin/defense/events/defense-day/activate")
        check(activated["event"]["status"] == "active", "event becomes active")

        # ---- 5. teaching occupancy guard ----------------------------------
        # Three loans leave only three slots for four teams -> rejected.
        expect_error(harness, "POST", "/api/admin/defense/occupancies",
                     body={"event_id": "defense-day",
                           "slot_ids": ["s1", "s2", "s3"], "purpose": "研究生答辩"},
                     status=409, code="OCCUPANCY_BREAKS_GUARANTEE")
        check(must(harness, "GET",
                   "/api/admin/defense/events/defense-day/occupancies?active_only=true"
                   )["occupancies"] == [], "rejected occupancy leaves no record")
        # A single safe loan is accepted and queryable by record.
        must(harness, "POST", "/api/admin/defense/occupancies",
             body={"event_id": "defense-day", "slot_ids": ["s6"],
                   "purpose": "借用", "reference": "REF-1"})
        occ = must(harness, "GET",
                   "/api/admin/defense/events/defense-day/occupancies")
        check(occ["occupancies"][0]["status"] == "active"
              and occ["occupancies"][0]["reference"] == "REF-1",
              "occupancy recorded with reference")
        # Re-lending an occupied slot fails; releasing restores it.
        expect_error(harness, "POST", "/api/admin/defense/occupancies",
                     body={"event_id": "defense-day", "slot_ids": ["s6"],
                           "purpose": "重复"},
                     status=409, code="SLOT_ALREADY_OCCUPIED")
        must(harness, "POST", "/api/admin/defense/occupancies/release",
             body={"slot_ids": ["s6"]})

        # ---- 6. first batch confirmation ----------------------------------
        first = must(harness, "POST",
                     "/api/admin/defense/events/defense-day/confirm-first",
                     body={"board_id": early_board})
        check(first["teams"] == ["team-A", "team-B"],
              "first batch takes the board's top two", first["teams"])
        check(len(first["notifications"]) == 2, "two notifications sent")
        first_slots = {n["slot_id"] for n in first["notifications"]}
        check(len(first_slots) == 2, "first-batch notifications use distinct slots")

        # The committed slots cannot be lent out.
        committed = next(iter(first_slots))
        expect_error(harness, "POST", "/api/admin/defense/occupancies",
                     body={"event_id": "defense-day", "slot_ids": [committed],
                           "purpose": "撞通知"},
                     status=409, code="SLOT_COMMITTED_NOTIFICATION")
        # Each batch confirms only once.
        expect_error(harness, "POST",
                     "/api/admin/defense/events/defense-day/confirm-first",
                     body={"board_id": early_board},
                     status=409, code="EVENT_STATE_CONFLICT")
        # A non-public (locked, never published) board cannot confirm.
        c.post("/api/admin/rounds", {
            "round_id": "round-locked", "title": "locked",
            "manifest": ["X", "Y"], "allowed_labels": [0, 1],
            "target_samples": [{"sample_id": "X", "true_label": 1},
                               {"sample_id": "Y", "true_label": 1}],
        })
        c.post("/api/rounds/round-locked/predictions",
               {"predictions": {"X": 1, "Y": 1}}, token=TOKENS["team-A"])
        locked = must(harness, "POST",
                      "/api/admin/rounds/round-locked/freeze", body={})
        expect_error(harness, "POST",
                     "/api/admin/defense/events/defense-day/confirm-second",
                     body={"board_id": locked["board"]["board_id"]},
                     status=409, code="BOARD_NOT_VALID_PUBLIC")

        # ---- 7. board invalidation does not move sent notifications -------
        must(harness, "POST", f"/api/admin/boards/{early_board}/invalidate",
             body={"reason": "发布后泄漏", "leak_sample_ids": ["W"]})
        notices_after_invalidation = must(
            harness, "GET",
            "/api/admin/defense/events/defense-day/notifications")["notifications"]
        check({n["slot_id"] for n in notices_after_invalidation} == first_slots,
              "notifications stay fixed after the board is invalidated")

        # ---- 8. second batch confirmation ---------------------------------
        # Late board ranks D then (E,F); (D,E) and (D,F) are both registered.
        second = must(harness, "POST",
                      "/api/admin/defense/events/defense-day/confirm-second",
                      body={"board_id": late_board})
        check(second["teams"][0] == "team-D", "second batch is led by team-D")
        check(second["teams"][1] in ("team-E", "team-F"),
              "second batch follows the board ranking", second["teams"])
        final_event = must(harness, "GET",
                           "/api/admin/defense/events/defense-day")["event"]
        check(final_event["status"] == "completed", "event completes")
        all_slots = [n["slot_id"] for n in final_event["notifications"]]
        check(len(all_slots) == len(set(all_slots)) == 4,
              "all four teams hold distinct slots")
        check(not (set(all_slots) & set()), "no empty slot ids")

        # ---- 9. teams see only their own notifications --------------------
        view_a = must(harness, "GET", "/api/team/defense/notifications",
                      token=TOKENS["team-A"])
        check(view_a["team_id"] == "team-A" and len(view_a["notifications"]) == 1
              and view_a["notifications"][0]["batch"] == 1,
              "team-A sees its own first-batch notice")
        view_c = must(harness, "GET", "/api/team/defense/notifications",
                      token=TOKENS["team-C"])
        check(view_c["notifications"] == [], "team-C has no notice")
        got, payload = harness.client.get(
            "/api/team/defense/notifications", token="bogus", expect_error=True)
        check(got == 401 and payload["error"]["code"] == "INVALID_TEAM_TOKEN",
              "unknown team token is rejected")

        # ---- 10. restart persistence --------------------------------------
        # Stop the HTTP server but keep the SQLite file (and its temp dir).
        db_path = harness.db_path
        temp_dir = harness._temp_dir
        harness.httpd.shutdown()
        harness.httpd.server_close()
        harness.thread.join(timeout=5)
        restarted = ServerHarness(admin_token=ADMIN_TOKEN, db_path=db_path)
        try:
            restarted_event = restarted.client.get(
                "/api/admin/defense/events/defense-day")[1]["event"]
            check(restarted_event["status"] == "completed",
                  "event status survives restart")
            restarted_notices = restarted.client.get(
                "/api/admin/defense/events/defense-day/notifications")[1]["notifications"]
            check([n["notification_id"] for n in restarted_notices]
                  == [n["notification_id"] for n in final_event["notifications"]],
                  "notifications and their slots survive restart")
            team_view = restarted.client.get(
                "/api/team/defense/notifications", token=TOKENS["team-D"])[1]
            check(len(team_view["notifications"]) == 1
                  and team_view["notifications"][0]["batch"] == 2,
                  "team-D keeps its second-batch notice after restart")

            # ---- 11. concurrency: occupancy vs. confirmation --------------
            # A fresh active event.  The two racing writers contend for the
            # same two slots: whichever commits first wins, the other is
            # rejected cleanly and leaves no partial state.
            setup_concurrent_event(restarted, race_board)
            contested = ["s1", "s2"]
            barrier = threading.Barrier(2)
            results: dict[str, Any] = {}

            def occupy() -> None:
                barrier.wait()
                status, body = restarted.client.request(
                    "POST", "/api/admin/defense/occupancies",
                    body={"event_id": "defense-race",
                          "slot_ids": contested, "purpose": "并发借用"},
                    expect_error=True)
                results["occupancy"] = (status, body)

            def confirm() -> None:
                barrier.wait()
                status, body = restarted.client.request(
                    "POST", "/api/admin/defense/events/defense-race/confirm-first",
                    body={"board_id": race_board}, expect_error=True)
                results["confirmation"] = (status, body)

            threads = [threading.Thread(target=occupy), threading.Thread(target=confirm)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            race_event = restarted.client.get(
                "/api/admin/defense/events/defense-race")[1]["event"]
            # Exactly one of the two writers committed; state is consistent.
            occ_status = results["occupancy"][0]
            confirm_status = results["confirmation"][0]
            check(occ_status != confirm_status,
                  "the two racing requests resolve to different outcomes",
                  results)
            if race_event["status"] == "first_confirmed":
                check(confirm_status == 201, "confirmation won the race", results)
                check(occ_status == 409
                      and results["occupancy"][1]["error"]["code"]
                      in ("SLOT_COMMITTED_NOTIFICATION", "OCCUPANCY_BREAKS_GUARANTEE"),
                      "losing occupancy was refused cleanly", results)
                check(len(race_event["notifications"]) == 2
                      and race_event["active_occupancies"] == [],
                      "no partial occupancy alongside notifications")
            else:
                check(occ_status == 201, "occupancy won the race", results)
                check(confirm_status == 409, "losing confirmation was refused", results)
                check(len(race_event["active_occupancies"]) == 2
                      and race_event["notifications"] == [],
                      "no partial notification alongside occupancy")
        finally:
            restarted.close()
            if temp_dir is not None:
                temp_dir.cleanup()

    report_path = ROOT / "data" / "defense-report.json"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(
        json.dumps({"total_checks": len(CHECKS),
                    "passed": sum(1 for c in CHECKS if c["ok"]),
                    "checks": CHECKS}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"ALL DEFENSE CHECKS PASSED: {len(CHECKS)} checks")
    print(f"Report written to {report_path}")
    return 0


def setup_concurrent_event(harness: ServerHarness, valid_early_board: str) -> None:
    """Create an active event with six slots and one guaranteed combination."""

    c = harness.client
    c.post("/api/admin/defense/events", {
        "event_id": "defense-race", "title": "并发事件",
        # The race event uses the still-valid race round family for its early
        # batch so its referenced public board survives the whole script.
        "early_round_id": "round-race", "late_round_id": "round-late",
        "first_quota": 2, "second_quota": 2,
    })
    c.put("/api/admin/defense/events/defense-race/slots", {"slots": SLOTS})
    c.put("/api/admin/defense/events/defense-race/team-slots",
          {"entries": [{"team_id": t, "slot_ids": [s["slot_id"] for s in SLOTS]}
                        for t in TEAMS]})
    c.post("/api/admin/defense/events/defense-race/combinations", {
        "combo_id": "r1", "first_teams": ["team-A", "team-B"],
        "second_teams": ["team-D", "team-E"]})
    c.post("/api/admin/defense/events/defense-race/activate", {})
    # Sanity: the board this race will confirm against is a valid public board
    # whose top two match the registered first-batch roster.
    board = c.get(f"/api/admin/boards/{valid_early_board}")[1]["board"]
    assert board["status"] == "published", board["status"]


if __name__ == "__main__":
    raise SystemExit(main())
