#!/usr/bin/env python3
"""End-to-end verification of the independent reproduction-commission service.

A real ``ThreadingHTTPServer`` is started on an ephemeral port and driven over
HTTP by a local client.  Two independent schools, four laboratories, one
shared machine-minute budget, retry-safe organizer/lab writes, lost-lab
re-dispatch, late reports, insufficient budgets and board invalidation are
exercised.  The server is then restarted against the same SQLite file to prove
that accounting and conclusions survive a process restart.

Run with::

    PYTHONPATH=src python3 scripts/reproduce_commissions.py
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rs_challenge.http_harness import ServerHarness  # noqa: E402

ADMIN_TOKEN = "repro-admin-token"
CHECKS: list[dict[str, Any]] = []


def check(ok: bool, message: str, detail: Any = None) -> None:
    CHECKS.append({"ok": bool(ok), "message": message})
    if not ok:
        raise AssertionError(f"CHECK FAILED: {message} :: {detail}")


def iso_in(seconds: float) -> str:
    return (
        (datetime.now(timezone.utc) + timedelta(seconds=seconds))
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z")
    )


def expect_error(
    harness: ServerHarness,
    method: str,
    path: str,
    *,
    body: Any = None,
    token: str | None = None,
    status: int,
    code: str,
) -> dict[str, Any]:
    client_status, payload = harness.client.request(
        method, path, body=body, token=token, expect_error=True
    )
    assert client_status == status, (path, client_status, payload)
    assert payload["error"]["code"] == code, (path, payload)
    return payload


def must(harness: ServerHarness, method: str, path: str, *, body: Any = None,
         token: str | None = None, status: int | None = None) -> tuple[int, Any]:
    got, payload = harness.client.request(method, path, body=body, token=token)
    if status is not None:
        assert got == status, (method, path, got, payload)
    return got, payload


def must_body(harness: ServerHarness, method: str, path: str, body: Any = None, *,
              token: str | None = None, status: int | None = None) -> Any:
    return must(harness, method, path, body=body, token=token, status=status)[1]


def post_body(harness: ServerHarness, path: str, body: Any = None, *,
              token: str | None = None, status: int | None = None) -> Any:
    got, payload = harness.client.post(path, body, token=token)
    if status is not None:
        assert got == status, (path, got, payload)
    return payload


def seed_board(harness: ServerHarness) -> dict[str, Any]:
    """Create a small published challenge board used as the reproduction basis."""

    c = harness.client
    teams = [
        ("team-remote", "Remote Team", "remote-token"),
        ("team-other", "Other Team", "other-token"),
    ]
    for team_id, name, token in teams:
        post_body(harness, "/api/admin/teams", {"team_id": team_id, "name": name, "token": token})

    truth = {"T1": 0, "T2": 1, "T3": 1, "T4": 0}
    post_body(harness, 
        "/api/admin/rounds",
        {
            "round_id": "round-repro-basis",
            "title": "复现委托基准轮",
            "manifest": list(truth),
            "allowed_labels": [0, 1],
            "feature_fields": ["ndvi"],
            "target_samples": [
                {"sample_id": sid, "true_label": label} for sid, label in truth.items()
            ],
        },
    )
    baseline = dict(truth)
    other = {"T1": 1, "T2": 1, "T3": 1, "T4": 0}
    post_body(harness, "/api/rounds/round-repro-basis/predictions",
           {"predictions": baseline}, token="remote-token")
    post_body(harness, "/api/rounds/round-repro-basis/predictions",
           {"predictions": other}, token="other-token")
    frozen = post_body(harness, "/api/admin/rounds/round-repro-basis/publish", {})
    board = frozen["board"]
    check(board["status"] == "published", "basis board is published", board)
    check(
        board["common_sample_ids"] == list(truth),
        "basis board exposes its public target list",
        board["common_sample_ids"],
    )
    return {
        "board_id": board["board_id"],
        "baseline_predictions": baseline,
        "other_submission_id": next(
            x["submission_id"] for x in board["ranking"] if x["team_id"] == "team-other"
        ),
    }


def seed_identity(harness: ServerHarness) -> dict[str, str]:
    c = harness.client
    schools = [
        ("school-north", "北方遥感学校"),
        ("school-south", "南方遥感学校"),
        ("school-west", "西部遥感学校"),
    ]
    for sid, name in schools:
        post_body(harness, "/api/admin/reproduction/schools", {"school_id": sid, "name": name})
    labs = [
        ("lab-alpha", "school-north", "Alpha 实验室", "lab-alpha-token"),
        ("lab-beta", "school-north", "Beta 实验室", "lab-beta-token"),
        ("lab-gamma", "school-south", "Gamma 实验室", "lab-gamma-token"),
        ("lab-delta", "school-west", "Delta 实验室", "lab-delta-token"),
    ]
    tokens: dict[str, str] = {}
    for lab_id, school_id, name, token in labs:
        post_body(harness, 
            "/api/admin/reproduction/labs",
            {"lab_id": lab_id, "school_id": school_id, "name": name, "token": token},
        )
        tokens[lab_id] = token
    bad = c.request(
        "POST",
        "/api/admin/reproduction/labs",
        {"lab_id": "lab-orphan", "school_id": "school-missing", "name": "X"},
        expect_error=True,
    )
    check(bad[0] == 404 and bad[1]["error"]["code"] == "SCHOOL_NOT_FOUND",
          "a lab must belong to a registered school", bad)
    return tokens


def run() -> dict[str, Any]:
    temp_dir = tempfile.TemporaryDirectory(prefix="rs-repro-commissions-")
    db_path = str(Path(temp_dir.name) / "commissions.db")
    harness = ServerHarness(admin_token=ADMIN_TOKEN, db_path=db_path)
    try:
        c = harness.client
        check(must_body(harness, "GET", "/health")["status"] == "ok", "HTTP server is healthy")

        basis = seed_board(harness)
        board_id = basis["board_id"]
        baseline = basis["baseline_predictions"]
        tokens = seed_identity(harness)

        print("== 1. Shared budget and organizer-visible accounting ==")
        must_body(harness, "PUT", "/api/admin/reproduction/budget",
             {"total_minutes": 100}, status=200)
        budget = must_body(harness, "GET", "/api/admin/reproduction/budget")
        check(budget["configured"] is True and budget["total_minutes"] == 100,
              "organizer sets the shared machine-minute budget", budget)
        check(budget["spent_minutes"] == 0 and budget["reserved_minutes"] == 0
              and budget["available_minutes"] == 100,
              "fresh budget is fully available", budget)
        bad_budget = c.request(
            "PUT", "/api/admin/reproduction/budget", {"total_minutes": -1},
            expect_error=True,
        )
        check(bad_budget[0] == 400, "minute budget must be an integer >= 0", bad_budget)

        print("== 2. Mandate creation and retry safety ==")
        mandate_body = {
            "board_id": board_id,
            "team_id": "team-remote",
            "materials_version": "v1",
            "per_dispatch_cap_minutes": 20,
            "request_id": "req-mandate-main",
        }
        first = post_body(harness, "/api/admin/reproduction/mandates", mandate_body)
        mandate = first["mandate"]
        check(mandate["status"] == "pending", "mandate starts pending", mandate)
        check(mandate["comparison_submission_id"] ==
              next(x["submission_id"] for x in must_body(
                  harness, "GET", f"/api/admin/boards/{board_id}")["board"]["ranking"]
                  if x["team_id"] == "team-remote"),
              "mandate is pinned to the board's saved team submission", mandate)
        check(mandate["comparison_basis"] == baseline,
              "mandate snapshot equals the board's prediction", mandate)
        check(mandate["target_sample_ids"] == list(baseline),
              "mandate carries the public target list", mandate)
        check(mandate["per_dispatch_cap_minutes"] == 20,
              "mandate fixes a per-dispatch cap", mandate)

        replay = post_body(harness, "/api/admin/reproduction/mandates", mandate_body)
        check(replay["mandate"]["mandate_id"] == mandate["mandate_id"],
              "same identity + request_id + content returns the original result", replay)
        conflict = c.request(
            "POST", "/api/admin/reproduction/mandates",
            {**mandate_body, "materials_version": "v1-changed"},
            expect_error=True,
        )
        check(conflict[0] == 409 and conflict[1]["error"]["code"] == "IDEMPOTENCY_KEY_REUSED",
              "reusing a request_id with different content is rejected", conflict)
        dupe = c.request(
            "POST", "/api/admin/reproduction/mandates",
            {"board_id": board_id, "team_id": "team-remote",
             "materials_version": "v1", "per_dispatch_cap_minutes": 20},
            expect_error=True,
        )
        check(dupe[0] == 409 and dupe[1]["error"]["code"] == "MANDATE_ALREADY_EXISTS",
              "a duplicate board/team/materials mandate is refused", dupe)
        missing_team = c.request(
            "POST", "/api/admin/reproduction/mandates",
            {"board_id": board_id, "team_id": "team-absent",
             "materials_version": "v9", "per_dispatch_cap_minutes": 5},
            expect_error=True,
        )
        check(missing_team[0] == 404
              and missing_team[1]["error"]["code"] == "TEAM_NOT_ON_BOARD",
              "mandates only target teams saved on the board", missing_team)
        check(must_body(harness, "GET", f"/api/admin/reproduction/mandates?board_id={board_id}")
              ["mandates"][0]["mandate_id"] == mandate["mandate_id"],
              "organizer can list mandates for a board")

        print("== 3. One live dispatch, reserved cap, lab-only material visibility ==")
        deadline_late = iso_in(600)
        dispatch_body = {"lab_id": "lab-alpha", "deadline": deadline_late,
                         "request_id": "req-dispatch-main-1"}
        dispatched = post_body(harness, 
            f"/api/admin/reproduction/mandates/{mandate['mandate_id']}/dispatches",
            dispatch_body,
        )
        dispatch1 = dispatched["dispatch"]
        check(dispatch1["reserved_minutes"] == 20,
              "dispatch reserves the mandate's full per-dispatch cap", dispatch1)
        check(dispatch1["status"] == "open", "dispatch starts open", dispatch1)
        budget = must_body(harness, "GET", "/api/admin/reproduction/budget")
        check(budget["reserved_minutes"] == 20 and budget["available_minutes"] == 80,
              "organizer sees the reservation against the shared budget", budget)
        check(any(r["dispatch_id"] == dispatch1["dispatch_id"]
                  for r in budget["reservations"]),
              "budget view traces the reservation to the dispatch", budget)

        active = c.request(
            "POST",
            f"/api/admin/reproduction/mandates/{mandate['mandate_id']}/dispatches",
            {"lab_id": "lab-beta", "deadline_minutes": 5},
            expect_error=True,
        )
        check(active[0] == 409 and active[1]["error"]["code"] == "ACTIVE_DISPATCH_EXISTS",
              "a mandate cannot have a second live dispatch", active)
        replay_dispatch = post_body(harness, 
            f"/api/admin/reproduction/mandates/{mandate['mandate_id']}/dispatches",
            dispatch_body,
        )
        check(replay_dispatch["dispatch"]["dispatch_id"] == dispatch1["dispatch_id"],
              "dispatch retry returns the original dispatch", replay_dispatch)

        lab_view = must_body(harness, "GET", f"/api/lab/dispatches/{dispatch1['dispatch_id']}",
                        token=tokens["lab-alpha"])
        check(lab_view["target_sample_ids"] == list(baseline),
              "receiving lab gets the public target list", lab_view)
        check(lab_view["materials"]["round_id"] == "round-repro-basis",
              "receiving lab gets the material version's public materials", lab_view)
        for forbidden in ("comparison_basis", "predictions", "true_label"):
            check(forbidden not in lab_view,
                  f"receiving lab does not receive {forbidden}", lab_view)
        check(lab_view["my_report"] is None, "lab sees no prior reports before reporting")

        denied = c.request(
            "GET", f"/api/lab/dispatches/{dispatch1['dispatch_id']}",
            token=tokens["lab-beta"], expect_error=True,
        )
        check(denied[0] == 403
              and denied[1]["error"]["code"] == "DISPATCH_NOT_ASSIGNED_TO_LAB",
              "another lab cannot read this dispatch", denied)
        check(must_body(harness, "GET", "/api/lab/reports", token=tokens["lab-alpha"])
              ["reports"] == [], "a lab starts with no reports of its own")

        print("== 4. Invalid settlement does not consume the dispatch ==")
        invalid = c.request(
            "POST", f"/api/lab/dispatches/{dispatch1['dispatch_id']}/report",
            {"elapsed_minutes": 1, "predictions": {"T1": 0}},
            token=tokens["lab-alpha"], expect_error=True,
        )
        check(invalid[0] == 400
              and invalid[1]["error"]["code"] == "PREDICTION_MANIFEST_MISMATCH",
              "incomplete predictions are rejected whole", invalid)
        too_long = c.request(
            "POST", f"/api/lab/dispatches/{dispatch1['dispatch_id']}/report",
            {"elapsed_minutes": 21, "predictions": baseline},
            token=tokens["lab-alpha"], expect_error=True,
        )
        check(too_long[0] == 400
              and too_long[1]["error"]["code"] == "MINUTES_EXCEED_DISPATCH_CAP",
              "elapsed minutes cannot exceed the dispatch cap", too_long)
        still_open = must_body(harness, "GET", f"/api/lab/dispatches/{dispatch1['dispatch_id']}",
                          token=tokens["lab-alpha"])
        check(still_open["status"] == "open", "rejected report leaves dispatch open", still_open)
        budget = must_body(harness, "GET", "/api/admin/reproduction/budget")
        check(budget["spent_minutes"] == 0 and budget["reserved_minutes"] == 20,
              "rejected report changes no accounting", budget)

        print("== 5. Successful settlement charges actual minutes and releases the rest ==")
        report_body = {"elapsed_minutes": 12, "predictions": baseline,
                       "request_id": "req-report-main-alpha"}
        settled = post_body(harness, f"/api/lab/dispatches/{dispatch1['dispatch_id']}/report",
                         report_body, token=tokens["lab-alpha"])
        check(settled["settlement"]["charged_minutes"] == 12,
              "actual elapsed minutes are charged", settled)
        check(settled["settlement"]["released_minutes"] == 8,
              "unused reservation is released", settled)
        check(settled["report"]["matches_baseline"] is True,
              "matching report is noted", settled)
        budget = must_body(harness, "GET", "/api/admin/reproduction/budget")
        check(budget["spent_minutes"] == 12 and budget["reserved_minutes"] == 0
              and budget["available_minutes"] == 88,
              "budget reflects the charge and released reservation", budget)
        check(any(x["dispatch_id"] == dispatch1["dispatch_id"]
                  and x["elapsed_minutes"] == 12 for x in budget["consumptions"]),
              "organizer can trace the consumed minutes to the dispatch", budget)
        check(must_body(harness, "GET", f"/api/admin/reproduction/mandates/{mandate['mandate_id']}")
              ["mandate"]["status"] == "pending",
              "one matching report from one school is not yet reproduced")

        replay_report = post_body(harness, "/api/lab/dispatches/{}/report".format(dispatch1["dispatch_id"]),
                               report_body, token=tokens["lab-alpha"])
        check(replay_report["report"]["report_id"] == settled["report"]["report_id"],
              "report retry returns the original settlement", replay_report)
        budget = must_body(harness, "GET", "/api/admin/reproduction/budget")
        check(budget["spent_minutes"] == 12, "retry does not double-charge", budget)
        dispatch_retry = post_body(
            harness,
            f"/api/admin/reproduction/mandates/{mandate['mandate_id']}/dispatches",
            dispatch_body,
        )
        check(dispatch_retry["dispatch"]["dispatch_id"] == dispatch1["dispatch_id"],
              "dispatch retry after settlement still returns the original dispatch",
              dispatch_retry)
        changed_report = c.request(
            "POST", f"/api/lab/dispatches/{dispatch1['dispatch_id']}/report",
            {"elapsed_minutes": 11, "predictions": baseline,
             "request_id": "req-report-main-alpha"},
            token=tokens["lab-alpha"], expect_error=True,
        )
        check(changed_report[0] == 409
              and changed_report[1]["error"]["code"] == "IDEMPOTENCY_KEY_REUSED",
              "reusing a report request_id with new content is rejected", changed_report)
        second_report = c.request(
            "POST", f"/api/lab/dispatches/{dispatch1['dispatch_id']}/report",
            {"elapsed_minutes": 1, "predictions": baseline},
            token=tokens["lab-alpha"], expect_error=True,
        )
        check(second_report[0] == 409
              and second_report[1]["error"]["code"] == "DISPATCH_ALREADY_REPORTED",
              "a dispatch has exactly one valid settlement", second_report)
        check(must_body(harness, "GET", "/api/lab/reports", token=tokens["lab-alpha"])
              ["reports"][0]["report_id"] == settled["report"]["report_id"],
              "lab sees only its own report")

        print("== 6. A second distinct school with an identical prediction concludes reproduced ==")
        dispatched2 = post_body(harness, 
            f"/api/admin/reproduction/mandates/{mandate['mandate_id']}/dispatches",
            {"lab_id": "lab-gamma", "deadline_minutes": 10},
        )["dispatch"]
        budget = must_body(harness, "GET", "/api/admin/reproduction/budget")
        check(budget["reserved_minutes"] == 20 and budget["available_minutes"] == 68,
              "second dispatch reserves the cap against remaining budget", budget)
        settled2 = post_body(harness, 
            f"/api/lab/dispatches/{dispatched2['dispatch_id']}/report",
            {"elapsed_minutes": 5, "predictions": baseline,
             "request_id": "req-report-main-gamma"},
            token=tokens["lab-gamma"],
        )
        check(settled2["mandate_status"] == "reproduced",
              "two schools matching exactly conclude reproduced", settled2)
        mandate_after = must_body(
            harness, "GET", f"/api/admin/reproduction/mandates/{mandate['mandate_id']}"
        )["mandate"]
        check(mandate_after["conclusion"]["status"] == "reproduced",
              "mandate stores the reproduced conclusion", mandate_after)
        check(set(mandate_after["conclusion"]["basis"]["school_ids"]) ==
              {"school-north", "school-south"},
              "conclusion records two distinct schools", mandate_after)
        check(len(mandate_after["conclusion"]["basis"]["counted_reports"]) == 2,
              "conclusion retains the reports it rests on", mandate_after)
        budget = must_body(harness, "GET", "/api/admin/reproduction/budget")
        check(budget["spent_minutes"] == 17 and budget["available_minutes"] == 83,
              "both settlements are charged by actual elapsed minutes", budget)
        concluded_dispatch = c.request(
            "POST",
            f"/api/admin/reproduction/mandates/{mandate['mandate_id']}/dispatches",
            {"lab_id": "lab-delta", "deadline_minutes": 5},
            expect_error=True,
        )
        check(concluded_dispatch[0] == 409
              and concluded_dispatch[1]["error"]["code"] == "MANDATE_ALREADY_CONCLUDED",
              "a concluded mandate cannot be dispatched again", concluded_dispatch)
        trace = must_body(
            harness, "GET", f"/api/admin/reproduction/mandates/{mandate['mandate_id']}/trace"
        )
        checks = trace["checks"]["checks"]
        for name in (
            # The first lab lost contact: its server deadline expired before
            # the replacement dispatch was issued.
            "at_most_one_active_dispatch",
            "at_most_one_unreported_open_dispatch",
            "every_dispatch_reserved_the_cap",
            "every_settled_dispatch_charged_actual_minutes",
            "no_charge_without_settlement",
            "charged_minutes_within_cap",
            "charges_sum_to_mandate_reports",
            "reproduced_has_two_distinct_schools",
            "all_counted_reports_matched_baseline",
            "completed_mandate_retains_conclusion_and_basis",
        ):
            check(checks[name] is True, f"trace invariant {name} holds", checks)
        check(trace["checks"]["all_passed"] is True, "mandate trace all_passed", trace["checks"])
        check(any(e["event_type"] == "concluded" for e in trace["events"]),
              "trace records the conclusion event")
        check(trace["mandate"]["board_invalidated"] is False,
              "conclusion is tied to a still-valid board at this point")

        print("== 7. Each school contributes at most one effective prediction result ==")
        same_school = post_body(harness, 
            "/api/admin/reproduction/mandates",
            {"board_id": board_id, "team_id": "team-remote", "materials_version": "v-dup-school",
             "per_dispatch_cap_minutes": 10, "request_id": "req-mandate-dup-school"},
        )["mandate"]
        d1 = post_body(harness, 
            f"/api/admin/reproduction/mandates/{same_school['mandate_id']}/dispatches",
            {"lab_id": "lab-alpha", "deadline_minutes": 10},
        )["dispatch"]
        r1 = post_body(harness, f"/api/lab/dispatches/{d1['dispatch_id']}/report",
                    {"elapsed_minutes": 3, "predictions": baseline},
                    token=tokens["lab-alpha"])
        check(any(x["counted_for_conclusion"] for x in
                  must_body(harness, "GET",
                       f"/api/admin/reproduction/mandates/{same_school['mandate_id']}")["mandate"]
                  ["reports"]),
              "first school report is counted", r1)
        d2 = post_body(harness, 
            f"/api/admin/reproduction/mandates/{same_school['mandate_id']}/dispatches",
            {"lab_id": "lab-beta", "deadline_minutes": 10},
        )["dispatch"]
        r2 = post_body(harness, f"/api/lab/dispatches/{d2['dispatch_id']}/report",
                    {"elapsed_minutes": 4, "predictions": baseline},
                    token=tokens["lab-beta"])
        dup = must_body(harness, "GET",
                   f"/api/admin/reproduction/mandates/{same_school['mandate_id']}")["mandate"]
        check(dup["status"] == "pending",
              "a second matching report from the same school does not conclude reproduced", dup)
        by_id = {x["report_id"]: x for x in dup["reports"]}
        check(by_id[r2["report"]["report_id"]]["counted_for_conclusion"] is False,
              "same-school duplicate is accepted and charged but not counted", by_id)
        d3 = post_body(harness, 
            f"/api/admin/reproduction/mandates/{same_school['mandate_id']}/dispatches",
            {"lab_id": "lab-gamma", "deadline_minutes": 10},
        )["dispatch"]
        post_body(harness, f"/api/lab/dispatches/{d3['dispatch_id']}/report",
               {"elapsed_minutes": 2, "predictions": baseline},
               token=tokens["lab-gamma"])
        dup = must_body(harness, "GET",
                   f"/api/admin/reproduction/mandates/{same_school['mandate_id']}")["mandate"]
        check(dup["status"] == "reproduced",
              "a second distinct school then concludes reproduced", dup)

        print("== 8. Any effective mismatch concludes not reproduced ==")
        mismatch_mandate = post_body(harness, 
            "/api/admin/reproduction/mandates",
            {"board_id": board_id, "team_id": "team-remote", "materials_version": "v-mismatch",
             "per_dispatch_cap_minutes": 10, "request_id": "req-mandate-mismatch"},
        )["mandate"]
        md = post_body(harness, 
            f"/api/admin/reproduction/mandates/{mismatch_mandate['mandate_id']}/dispatches",
            {"lab_id": "lab-delta", "deadline_minutes": 10},
        )["dispatch"]
        wrong = dict(baseline)
        wrong["T3"] = 0
        rep = post_body(harness, f"/api/lab/dispatches/{md['dispatch_id']}/report",
                     {"elapsed_minutes": 7, "predictions": wrong},
                     token=tokens["lab-delta"])
        check(rep["mandate_status"] == "not_reproduced",
              "one differing target concludes not reproduced", rep)
        md_detail = must_body(harness, "GET",
                         f"/api/admin/reproduction/mandates/{mismatch_mandate['mandate_id']}")
        check(md_detail["mandate"]["conclusion"]["status"] == "not_reproduced",
              "not-reproduced conclusion retained", md_detail)
        check(md_detail["mandate"]["conclusion"]["basis"]["mismatch_sample_ids"] == ["T3"],
              "conclusion records the differing target IDs", md_detail)
        check(md_detail["mandate"]["reports"][0]["matches_baseline"] is False,
              "mismatch is recorded on the report")
        check(must_body(harness, "GET", "/api/admin/reproduction/budget")["spent_minutes"] >= 7,
              "mismatch settlement is charged")

        print("== 9. Lost laboratory: expire, re-dispatch, late report still charged ==")
        budget_before_lost = must_body(harness, "GET", "/api/admin/reproduction/budget")
        spent_before_lost = budget_before_lost["spent_minutes"]
        lost = post_body(harness,
            "/api/admin/reproduction/mandates",
            {"board_id": board_id, "team_id": "team-remote", "materials_version": "v-lost",
             "per_dispatch_cap_minutes": 15, "request_id": "req-mandate-lost"},
        )["mandate"]
        lost_deadline = iso_in(1)
        lost_dispatch = post_body(harness, 
            f"/api/admin/reproduction/mandates/{lost['mandate_id']}/dispatches",
            {"lab_id": "lab-alpha", "deadline": lost_deadline},
        )["dispatch"]
        budget = must_body(harness, "GET", "/api/admin/reproduction/budget")
        check(budget["reserved_minutes"] == 15,
              "lost dispatch holds its reservation past its deadline", budget)
        check(any(r["dispatch_id"] == lost_dispatch["dispatch_id"]
                  and r["expired_unreported"] is True
                  for r in budget["reservations"])
              is False,
              "before expiry the reservation is not yet marked expired", budget)

        time.sleep(1.4)
        budget = must_body(harness, "GET", "/api/admin/reproduction/budget")
        check(any(r["dispatch_id"] == lost_dispatch["dispatch_id"]
                  and r["expired_unreported"] is True
                  for r in budget["reservations"]),
              "expired unreported dispatch is still reserved and flagged", budget)
        redispatched = post_body(harness, 
            f"/api/admin/reproduction/mandates/{lost['mandate_id']}/dispatches",
            {"lab_id": "lab-gamma", "deadline_minutes": 10},
        )["dispatch"]
        budget = must_body(harness, "GET", "/api/admin/reproduction/budget")
        check(budget["reserved_minutes"] == 30,
              "re-dispatch reserves a second cap while the old one remains held", budget)
        check(budget["reserved_minutes"] == 30 and redispatched["lab_id"] == "lab-gamma",
              "re-dispatch goes to another lab after the deadline", redispatched)

        timely = post_body(harness, f"/api/lab/dispatches/{redispatched['dispatch_id']}/report",
                        {"elapsed_minutes": 4, "predictions": baseline},
                        token=tokens["lab-gamma"])
        check(timely["mandate_status"] == "pending",
              "one on-time school match is not enough", timely)
        # The original lab finally reappears after the new dispatch settled.
        late = post_body(harness, f"/api/lab/dispatches/{lost_dispatch['dispatch_id']}/report",
                      {"elapsed_minutes": 9, "predictions": baseline,
                       "request_id": "req-lost-late-report"},
                      token=tokens["lab-alpha"])
        check(late["report"]["on_time"] is False, "late report is flagged late", late)
        check(late["report"]["prediction_usable"] is False,
              "late prediction is not usable for the conclusion", late)
        check(late["report"]["ignored_reason"] == "late", "late report records the reason", late)
        check(late["settlement"]["charged_minutes"] == 9,
              "late report is still charged against the original dispatch", late)
        check(late["settlement"]["released_minutes"] == 6,
              "late report releases the original reservation", late)
        budget = must_body(harness, "GET", "/api/admin/reproduction/budget")
        check(budget["reserved_minutes"] == 0,
              "both lost/replacement dispatches are settled", budget)
        check(budget["spent_minutes"] == spent_before_lost + 4 + 9,
              "both the late and the timely settlement are charged", budget)
        lost_detail = must_body(harness, "GET",
                           f"/api/admin/reproduction/mandates/{lost['mandate_id']}")["mandate"]
        check(lost_detail["status"] == "pending",
              "late prediction does not change the mandate conclusion", lost_detail)
        check([d["dispatch_id"] for d in lost_detail["dispatches"]] ==
              [lost_dispatch["dispatch_id"], redispatched["dispatch_id"]],
              "late report did not replace the new dispatch", lost_detail)
        check(lost_detail["reports"][0]["ignored_reason"] == "late"
              or lost_detail["reports"][1]["ignored_reason"] == "late",
              "late report is retained in history")
        d4 = post_body(harness, 
            f"/api/admin/reproduction/mandates/{lost['mandate_id']}/dispatches",
            {"lab_id": "lab-beta", "deadline_minutes": 10},
        )["dispatch"]
        post_body(harness, f"/api/lab/dispatches/{d4['dispatch_id']}/report",
               {"elapsed_minutes": 2, "predictions": baseline},
               token=tokens["lab-beta"])
        lost_detail = must_body(harness, "GET",
                           f"/api/admin/reproduction/mandates/{lost['mandate_id']}")["mandate"]
        # lab-beta is school-north, lab-gamma is school-south.
        check(lost_detail["status"] == "reproduced",
              "reliable lab redispatch can still conclude reproduced", lost_detail)
        trace = must_body(harness, "GET",
                     f"/api/admin/reproduction/mandates/{lost['mandate_id']}/trace")
        check(trace["checks"]["checks"]["at_most_one_active_dispatch"] is True,
              "trace confirms the expired and replacement dispatches never overlapped live",
              trace["checks"])

        print("== 10. Insufficient budget blocks dispatch ==")
        before = must_body(harness, "GET", "/api/admin/reproduction/budget")
        spent = before["spent_minutes"]
        below = c.request(
            "PUT", "/api/admin/reproduction/budget", {"total_minutes": spent - 1},
            expect_error=True,
        )
        check(below[0] == 409
              and below[1]["error"]["code"] == "BUDGET_BELOW_COMMITTED",
              "budget cannot be set below already spent minutes", below)
        must_body(harness, "PUT", "/api/admin/reproduction/budget",
             {"total_minutes": spent + 10})
        blocked_mandate = post_body(harness, 
            "/api/admin/reproduction/mandates",
            {"board_id": board_id, "team_id": "team-remote", "materials_version": "v-budget",
             "per_dispatch_cap_minutes": 20, "request_id": "req-mandate-budget"},
        )["mandate"]
        insufficient = c.request(
            "POST",
            f"/api/admin/reproduction/mandates/{blocked_mandate['mandate_id']}/dispatches",
            {"lab_id": "lab-alpha", "deadline_minutes": 10},
            expect_error=True,
        )
        check(insufficient[0] == 409
              and insufficient[1]["error"]["code"] == "INSUFFICIENT_REPRODUCTION_BUDGET",
              "insufficient remaining budget blocks dispatch", insufficient)
        details = insufficient[1]["error"]["details"]
        check(details["required_reservation_minutes"] == 20
              and details["available_minutes"] == 10,
              "blocked dispatch reports available and required minutes", details)
        budget = must_body(harness, "GET", "/api/admin/reproduction/budget")
        check(budget["reserved_minutes"] == 0 and budget["spent_minutes"] == spent,
              "a refused dispatch leaves accounting untouched", budget)
        must_body(harness, "PUT", "/api/admin/reproduction/budget",
             {"total_minutes": before["total_minutes"] + 200})
        check(must_body(harness, "GET", f"/api/admin/reproduction/mandates/{blocked_mandate['mandate_id']}")
              ["mandate"]["status"] == "pending",
              "budget refusal does not consume the mandate")

        print("== 11. Concurrent dispatches serialize to one live dispatch ==")
        race = post_body(harness, 
            "/api/admin/reproduction/mandates",
            {"board_id": board_id, "team_id": "team-remote", "materials_version": "v-race",
             "per_dispatch_cap_minutes": 10, "request_id": "req-mandate-race"},
        )["mandate"]
        outcomes: list[tuple[int, Any]] = []
        lock = threading.Lock()

        def attempt(lab: str) -> None:
            result = c.request(
                "POST",
                f"/api/admin/reproduction/mandates/{race['mandate_id']}/dispatches",
                {"lab_id": lab, "deadline_minutes": 10},
                expect_error=True,
            )
            with lock:
                outcomes.append(result)

        threads = [
            threading.Thread(target=attempt, args=(lab,))
            for lab in ("lab-alpha", "lab-beta", "lab-gamma", "lab-delta")
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        successes = [x for x in outcomes if x[0] == 201]
        refusals = [x for x in outcomes if x[0] == 409]
        check(len(successes) == 1,
              "exactly one concurrent dispatch wins", outcomes)
        check(len(refusals) == 3
              and all(x[1]["error"]["code"] == "ACTIVE_DISPATCH_EXISTS" for x in refusals),
              "all other concurrent dispatches see one live dispatch", outcomes)
        race_detail = must_body(harness, "GET",
                           f"/api/admin/reproduction/mandates/{race['mandate_id']}")["mandate"]
        check(sum(1 for d in race_detail["dispatches"] if d["status"] == "open") == 1,
              "database has exactly one open dispatch", race_detail)

        print("== 12. Thin budget with an outstanding reservation still blocks ==")
        race_budget = must_body(harness, "GET", "/api/admin/reproduction/budget")
        # The race winner reserved 10 minutes.  Leave no room for another 10.
        thin_target = race_budget["spent_minutes"] + race_budget["reserved_minutes"] + 5
        must_body(harness, "PUT", "/api/admin/reproduction/budget",
             {"total_minutes": thin_target})
        thin = c.request(
            "POST",
            f"/api/admin/reproduction/mandates/{blocked_mandate['mandate_id']}/dispatches",
            {"lab_id": "lab-alpha", "deadline_minutes": 10},
            expect_error=True,
        )
        check(thin[0] == 409
              and thin[1]["error"]["code"] == "INSUFFICIENT_REPRODUCTION_BUDGET",
              "outstanding reservations reduce available minutes", thin)
        must_body(harness, "PUT", "/api/admin/reproduction/budget",
             {"total_minutes": race_budget["total_minutes"] + 200})
        restored = c.request(
            "POST",
            f"/api/admin/reproduction/mandates/{blocked_mandate['mandate_id']}/dispatches",
            {"lab_id": "lab-alpha", "deadline_minutes": 10},
        )
        check(restored[0] == 201,
              "a budget-refused mandate can be dispatched once head-room returns",
              restored)
        budget = must_body(harness, "GET", "/api/admin/reproduction/budget")
        check(budget["reserved_minutes"] == 10 + 20,
              "recovered dispatch adds exactly its cap to the reservation",
              budget)

        print("== 13. Restart, then settle and query from the persisted state ==")
        restart_mandate = post_body(harness, 
            "/api/admin/reproduction/mandates",
            {"board_id": board_id, "team_id": "team-remote", "materials_version": "v-restart",
             "per_dispatch_cap_minutes": 25, "request_id": "req-mandate-restart"},
        )["mandate"]
        restart_dispatch = post_body(harness, 
            f"/api/admin/reproduction/mandates/{restart_mandate['mandate_id']}/dispatches",
            {"lab_id": "lab-delta", "deadline_minutes": 10},
        )["dispatch"]
        budget_before_restart = must_body(harness, "GET", "/api/admin/reproduction/budget")
        harness.close()

        harness = ServerHarness(admin_token=ADMIN_TOKEN, db_path=db_path)
        c = harness.client
        check(must_body(harness, "GET", "/health")["status"] == "ok",
              "server restarted against the same database")
        budget = must_body(harness, "GET", "/api/admin/reproduction/budget")
        check(budget["spent_minutes"] == budget_before_restart["spent_minutes"]
              and budget["reserved_minutes"] == budget_before_restart["reserved_minutes"]
              and budget["total_minutes"] == budget_before_restart["total_minutes"],
              "budget state survives the restart", budget)
        resumed = must_body(harness, "GET",
                       f"/api/admin/reproduction/mandates/{mandate['mandate_id']}")["mandate"]
        check(resumed["status"] == "reproduced"
              and resumed["conclusion"] is not None,
              "completed conclusion survives the restart", resumed)
        check(must_body(harness, "GET",
                   f"/api/admin/reproduction/mandates/{restart_mandate['mandate_id']}")
              ["mandate"]["dispatches"][0]["status"] == "open",
              "open dispatch survives the restart")
        settled_after = post_body(harness, 
            f"/api/lab/dispatches/{restart_dispatch['dispatch_id']}/report",
            {"elapsed_minutes": 8, "predictions": baseline},
            token=tokens["lab-delta"],
        )
        check(settled_after["settlement"]["charged_minutes"] == 8,
              "an old dispatch can be settled after restart", settled_after)
        budget = must_body(harness, "GET", "/api/admin/reproduction/budget")
        # The race winner and the budget-recovery dispatch are still open.
        check(budget["reserved_minutes"] == 10 + 20,
              "post-restart settlement leaves other reservations intact", budget)
        check(budget["spent_minutes"] == budget_before_restart["spent_minutes"] + 8,
              "post-restart settlement updates persisted accounting", budget)
        # lab-delta is school-west, a third distinct school.
        restart_mandate_detail = must_body(
            harness, "GET", f"/api/admin/reproduction/mandates/{restart_mandate['mandate_id']}"
        )["mandate"]
        check(restart_mandate_detail["status"] == "pending",
              "one matching school report remains pending after restart")
        replay_after = post_body(harness, 
            "/api/admin/reproduction/mandates",
            {"board_id": board_id, "team_id": "team-remote", "materials_version": "v-restart",
             "per_dispatch_cap_minutes": 25, "request_id": "req-mandate-restart"},
        )
        check(replay_after["mandate"]["mandate_id"] == restart_mandate["mandate_id"],
              "idempotent create still resolves after restart", replay_after)

        print("== 14. Board invalidation stops new work but accepts old settlements ==")
        inv_mandate = post_body(harness, 
            "/api/admin/reproduction/mandates",
            {"board_id": board_id, "team_id": "team-remote", "materials_version": "v-invalidated",
             "per_dispatch_cap_minutes": 10, "request_id": "req-mandate-inv"},
        )["mandate"]
        inv_dispatch = post_body(harness, 
            f"/api/admin/reproduction/mandates/{inv_mandate['mandate_id']}/dispatches",
            {"lab_id": "lab-alpha", "deadline_minutes": 10},
        )["dispatch"]
        pending_no_dispatch = post_body(harness, 
            "/api/admin/reproduction/mandates",
            {"board_id": board_id, "team_id": "team-remote", "materials_version": "v-inv-pending",
             "per_dispatch_cap_minutes": 10, "request_id": "req-mandate-inv-pending"},
        )["mandate"]
        board_detail = must_body(harness, "GET", f"/api/admin/boards/{board_id}")["board"]
        ranking_before = board_detail["ranking"]

        post_body(harness, f"/api/admin/boards/{board_id}/invalidate",
               {"reason": "发布后标签泄漏", "leak_sample_ids": ["T1"]})
        board_after = must_body(harness, "GET", f"/api/admin/boards/{board_id}")["board"]
        check(board_after["status"] == "invalidated",
              "basis board is invalidated", board_after["status"])
        check(board_after["ranking"] == ranking_before,
              "invalidation leaves the old ranking unchanged", board_after["ranking"])

        new_mandate = c.request(
            "POST", "/api/admin/reproduction/mandates",
            {"board_id": board_id, "team_id": "team-remote", "materials_version": "v-after-inv",
             "per_dispatch_cap_minutes": 10},
            expect_error=True,
        )
        check(new_mandate[0] == 409
              and new_mandate[1]["error"]["code"] == "BOARD_INVALIDATED",
              "an invalidated board cannot open new mandates", new_mandate)
        new_dispatch = c.request(
            "POST",
            f"/api/admin/reproduction/mandates/{pending_no_dispatch['mandate_id']}/dispatches",
            {"lab_id": "lab-beta", "deadline_minutes": 10},
            expect_error=True,
        )
        check(new_dispatch[0] == 409
              and new_dispatch[1]["error"]["code"] == "BOARD_INVALIDATED",
              "an invalidated board cannot accept a new dispatch", new_dispatch)

        inv_lab_view = must_body(harness, "GET",
                            f"/api/lab/dispatches/{inv_dispatch['dispatch_id']}",
                            token=tokens["lab-alpha"])
        check(inv_lab_view["mandate"]["board_invalidated"] is True,
              "the receiving lab can see that the board is now invalidated", inv_lab_view)
        inv_report = post_body(harness, 
            f"/api/lab/dispatches/{inv_dispatch['dispatch_id']}/report",
            {"elapsed_minutes": 6, "predictions": baseline},
            token=tokens["lab-alpha"],
        )
        check(inv_report["report"]["prediction_usable"] is False,
              "new prediction after invalidation is not adopted", inv_report)
        check(inv_report["report"]["ignored_reason"] == "board_invalidated",
              "post-invalidation prediction records why it is ignored", inv_report)
        check(inv_report["settlement"]["charged_minutes"] == 6,
              "machine-time settlement is still accepted after invalidation", inv_report)
        inv_detail = must_body(
            harness, "GET", f"/api/admin/reproduction/mandates/{inv_mandate['mandate_id']}"
        )["mandate"]
        check(inv_detail["board_invalidated"] is True
              and inv_detail["board_invalidated_at"] is not None,
              "mandate shows the board it used is invalidated", inv_detail)
        check(inv_detail["status"] == "pending",
              "ignored post-invalidation prediction does not conclude the mandate", inv_detail)

        reproduced_after = must_body(
            harness, "GET", f"/api/admin/reproduction/mandates/{mandate['mandate_id']}"
        )["mandate"]
        check(reproduced_after["status"] == "reproduced"
              and reproduced_after["conclusion"]["basis"]["counted_reports"],
              "completed conclusion and its basis are retained after invalidation",
              reproduced_after)
        check(reproduced_after["board_invalidated"] is True,
              "completed mandate visibly references the now-invalidated board",
              reproduced_after)
        trace_after = must_body(
            harness, "GET", f"/api/admin/reproduction/mandates/{mandate['mandate_id']}/trace"
        )
        check(trace_after["checks"]["all_passed"] is True,
              "completed-mandate trace stays coherent after invalidation",
              trace_after["checks"])

        print("== 15. Laboratorians cannot read reference predictions or peers ==")
        lab_view = must_body(harness, "GET", "/api/lab/dispatches", token=tokens["lab-alpha"])
        own = [d for d in lab_view["dispatches"] if d["dispatch_id"] == inv_dispatch["dispatch_id"]]
        check(own and "comparison_basis" not in own[0],
              "lab listing never exposes the reference prediction", lab_view)
        check(all("comparison_basis" not in d for d in lab_view["dispatches"]),
              "no target team reference leaks through any lab dispatch", lab_view)
        admin_mandates = must_body(harness, "GET", "/api/admin/reproduction/mandates")["mandates"]
        check(all("comparison_basis" in m for m in admin_mandates),
              "organizer alone retains the comparison basis")
        check(all(m["conclusion"] is None or "basis" in m["conclusion"]
                  for m in admin_mandates),
              "conclusions retain their basis")
        all_dispatches = must_body(
            harness, "GET", "/api/admin/reproduction/dispatches"
        )["dispatches"]
        check(len(all_dispatches) >= 10,
              "organizer can list every dispatch for budget tracing", all_dispatches)
        one_dispatch = must_body(
            harness, "GET", f"/api/admin/reproduction/dispatches/{inv_dispatch['dispatch_id']}"
        )
        check(one_dispatch["mandate_id"] == inv_mandate["mandate_id"]
              and one_dispatch["machine_minutes"] == 6,
              "organizer can trace one dispatch to its charge", one_dispatch)
        admin_reports = must_body(
            harness, "GET",
            f"/api/admin/reproduction/reports?mandate_id={mandate['mandate_id']}"
        )["reports"]
        check(len(admin_reports) == 2
              and all(r["matches_baseline"] is True for r in admin_reports),
              "organizer reports view is filterable by mandate", admin_reports)

        report: dict[str, Any] = {
            "generated_at": iso_in(0),
            "passed_checks": len(CHECKS),
            "board_id": board_id,
            "mandate_reproduced": mandate["mandate_id"],
            "mandate_not_reproduced": mismatch_mandate["mandate_id"],
            "mandate_lost_lab": lost["mandate_id"],
            "budget": must_body(harness, "GET", "/api/admin/reproduction/budget"),
            "checks": CHECKS,
        }
        report_path = ROOT / "data" / "commission-report.json"
        report_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"\n== ALL COMMISSION CHECKS PASSED: {len(CHECKS)} checks ==")
        print(f"Report written to {report_path}")
        print(f"Board: {board_id}")
        print(f"Reproduced mandate: {mandate['mandate_id']}")
        print(f"Not reproduced mandate: {mismatch_mandate['mandate_id']}")
        return report
    finally:
        harness.close()
        temp_dir.cleanup()


def main() -> int:
    try:
        run()
    except Exception as exc:
        print(f"\nCOMMISSION REPRODUCTION FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
