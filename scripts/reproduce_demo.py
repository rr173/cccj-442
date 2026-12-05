#!/usr/bin/env python3
"""End-to-end, locally reproducible verification of the challenge backend.

This script starts the real Python HTTP server on an ephemeral port with a
temporary SQLite database and exercises:

* identical published target manifests and whole-submission validation;
* rejected missing/extra/duplicate/illegal predictions without consuming a
  submission;
* pre-freeze prediction replacement and timestamp tie-breaking;
* team exposure reports, non-submitter reports being ignored, and admin sample
  attribution corrections;
* atomic freeze, hidden pre-public scores, publication, own-result visibility,
  sealed labels and explicit unseal;
* post-public leak invalidation, traceable makeup eligibility, one new valid
  makeup submission per old-board team, independent rescoring;
* preservation of the invalidated old board and traceable old/new links;
* empty-common-sample and no-submission publication guards.

Run with:

    python3 scripts/reproduce_demo.py

It only uses the Python standard library plus the package under ``src/``.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rs_challenge.http_harness import HttpError, ServerHarness  # noqa: E402
from rs_challenge.db import utc_now  # noqa: E402

ADMIN_TOKEN = "repro-admin-token"
ROUND_ID = "round-2026-remote-sensing"
MAKEUP_EXPECTED_COMMON = ["S2", "S3", "S4"]
OLD_EXPECTED_COMMON = ["S1", "S2", "S3", "S4"]

TEAMS = [
    ("team-alpha", "Alpha 队", "alpha-demo-token-2026"),
    ("team-bravo", "Bravo 队", "bravo-demo-token-2026"),
    ("team-charlie", "Charlie 队", "charlie-demo-token-2026"),
    ("team-delta", "Delta 队（本轮不交初榜）", "delta-demo-token-2026"),
]
TOKENS = {team_id: token for team_id, _, token in TEAMS}

TRUTH = {
    "S1": 0,
    "S2": 1,
    "S3": 1,
    "S4": 0,
    "S5": 1,
    "S6": 0,
    "S7": 1,
    "S8": 0,
}
MANIFEST = list(TRUTH.keys())

# Old-board final predictions.  On OLD_EXPECTED_COMMON:
# Alpha has 3 correct (only S3 wrong); Bravo has 3 (only S2 wrong);
# Charlie has 2 (S1 and S4 wrong).  Alpha/Bravo tie on count and are ordered
# by earlier effective submission time.
ALPHA_OLD = {
    "S1": 0, "S2": 1, "S3": 0, "S4": 0,
    "S5": 1, "S6": 0, "S7": 1, "S8": 0,
}
BRAVO_OLD = {
    "S1": 0, "S2": 0, "S3": 1, "S4": 0,
    "S5": 1, "S6": 1, "S7": 1, "S8": 0,
}
CHARLIE_INITIAL = {sid: 0 for sid in MANIFEST}
CHARLIE_OLD = {
    "S1": 1, "S2": 1, "S3": 1, "S4": 1,
    "S5": 1, "S6": 0, "S7": 1, "S8": 0,
}

# Brand-new makeup predictions.  They are posted as fresh HTTP submissions and
# are never copied from the old submission rows.
ALPHA_MAKEUP = dict(TRUTH)
BRAVO_MAKEUP = {
    "S1": 0, "S2": 0, "S3": 1, "S4": 0,
    "S5": 1, "S6": 1, "S7": 0, "S8": 0,
}
CHARLIE_MAKEUP = {
    "S1": 0, "S2": 1, "S3": 1, "S4": 1,
    "S5": 1, "S6": 0, "S7": 1, "S8": 0,
}

CHECKS: list[dict[str, Any]] = []


def check(condition: bool, message: str, details: Any = None) -> None:
    if not condition:
        raise AssertionError(f"CHECK FAILED: {message} | details={details}")
    CHECKS.append({"ok": True, "message": message})
    print(f"  PASS  {message}")


def expect_error(
    harness: ServerHarness,
    method: str,
    path: str,
    *,
    expected_status: int,
    expected_code: str | None = None,
    token: str | None = None,
    body: Any = None,
    raw: str | bytes | None = None,
) -> dict[str, Any]:
    status, payload = harness.client.request(
        method, path, body=body, token=token, raw=raw, expect_error=True
    )
    if status != expected_status:
        raise AssertionError(
            f"Expected HTTP {expected_status} for {method} {path}, got {status}: {payload}"
        )
    error = payload.get("error", {}) if isinstance(payload, dict) else {}
    if expected_code and error.get("code") != expected_code:
        raise AssertionError(
            f"Expected error code {expected_code}, got {error.get('code')}: {payload}"
        )
    CHECKS.append(
        {
            "ok": True,
            "message": f"{method} {path} rejected with {status}/{error.get('code')}",
        }
    )
    print(f"  PASS  rejection {status} {error.get('code')}: {path}")
    return payload


def sleep_short() -> None:
    # Separate timestamp samples enough for deterministic microsecond ordering.
    time.sleep(0.012)


def run_reproduction() -> dict[str, Any]:
    print("== 1. Start server and health check ==")
    with ServerHarness(admin_token=ADMIN_TOKEN) as harness:
        client = harness.client
        status, health = client.get("/health")
        check(status == 200 and health["status"] == "ok", "GET /health returns ok", health)
        check(health["time"].endswith("Z"), "server uses UTC ISO timestamps", health)

        print("== 2. Create fixed team identities ==")
        for team_id, name, token in TEAMS:
            status, payload = client.post(
                "/api/admin/teams",
                {"team_id": team_id, "name": name, "token": token},
            )
            check(status == 201, f"created fixed team {team_id}", payload)
            check(payload["team"]["token"] == token, f"team {team_id} token is usable")

        expect_error(
            harness, "GET", "/api/admin/teams", expected_status=401,
            expected_code="ADMIN_AUTH_REQUIRED", token="not-an-admin-token",
        )

        print("== 3. Publish the same target manifest and public materials ==")
        target_samples = [
            {
                "sample_id": sid,
                "true_label": TRUTH[sid],
                "features": {"ndvi": round(0.2 + 0.07 * index, 3), "band_index": index},
            }
            for index, sid in enumerate(MANIFEST)
        ]
        round_body = {
            "round_id": ROUND_ID,
            "title": "遥感教学联盟可复现实验挑战 · 2026 第一轮",
            "manifest": MANIFEST,
            "allowed_labels": [0, 1],
            "feature_fields": ["blue", "green", "red", "nir", "ndvi"],
            "training_samples": [
                {
                    "sample_id": "TR-TREE-1",
                    "features": {"ndvi": 0.82, "red": 0.12},
                    "label": 1,
                },
                {
                    "sample_id": "TR-WATER-1",
                    "features": {"ndvi": -0.18, "red": 0.55},
                    "label": 0,
                },
            ],
            "target_samples": target_samples,
        }
        status, created = client.post("/api/admin/rounds", round_body)
        check(status == 201, "admin created and published the round", created)
        round_data = created["round"]
        check(round_data["manifest"] == MANIFEST, "all teams receive the identical ordered manifest")
        check(round_data["status"] == "open", "round starts open for predictions")

        status, manifest_view = client.get(f"/api/rounds/{ROUND_ID}/manifest")
        check(status == 200 and manifest_view["manifest"] == MANIFEST, "manifest endpoint matches")
        status, materials = client.get(f"/api/rounds/{ROUND_ID}/public-materials")
        check(status == 200, "public materials endpoint works")
        check(
            [s["sample_id"] for s in materials["training_samples"]]
            == ["TR-TREE-1", "TR-WATER-1"],
            "training samples and public feature fields are available",
            materials,
        )
        check(
            materials["training_samples"][0]["label"] == 1
            and materials["training_samples"][1]["label"] == 0,
            "training labels are public while target test labels are not included",
        )
        serialized_materials = json.dumps(materials, ensure_ascii=False)
        check(
            all(target_id not in serialized_materials for target_id in MANIFEST),
            "public materials response contains none of the published target sample IDs",
        )

        print("== 4. Whole-submission validation and no opportunity consumption ==")
        alpha = TOKENS["team-alpha"]
        missing_body = {"predictions": {sid: TRUTH[sid] for sid in MANIFEST[1:]}}
        err = expect_error(
            harness, "POST", f"/api/rounds/{ROUND_ID}/predictions",
            expected_status=400, expected_code="PREDICTION_MANIFEST_MISMATCH",
            token=alpha, body=missing_body,
        )
        check(err["error"]["details"]["missing"] == ["S1"], "missing ID is reported exactly")

        extra_body = {"predictions": {**{sid: TRUTH[sid] for sid in MANIFEST}, "S9": 0}}
        err = expect_error(
            harness, "POST", f"/api/rounds/{ROUND_ID}/predictions",
            expected_status=400, expected_code="PREDICTION_MANIFEST_MISMATCH",
            token=alpha, body=extra_body,
        )
        check(err["error"]["details"]["extra"] == ["S9"], "extra ID is rejected")

        duplicate_list = {
            "predictions": [
                {"sample_id": "S1", "prediction": 0},
                {"sample_id": "S1", "prediction": 0},
                *[{"sample_id": sid, "prediction": TRUTH[sid]} for sid in MANIFEST[1:]],
            ]
        }
        err = expect_error(
            harness, "POST", f"/api/rounds/{ROUND_ID}/predictions",
            expected_status=400, expected_code="PREDICTION_MANIFEST_MISMATCH",
            token=alpha, body=duplicate_list,
        )
        check("S1" in err["error"]["details"]["duplicates"], "duplicate list ID is rejected")

        illegal_body = {"predictions": {**{sid: TRUTH[sid] for sid in MANIFEST}, "S1": 2}}
        expect_error(
            harness, "POST", f"/api/rounds/{ROUND_ID}/predictions",
            expected_status=400, expected_code="PREDICTION_LABEL_ILLEGAL",
            token=alpha, body=illegal_body,
        )
        expect_error(
            harness, "POST", f"/api/rounds/{ROUND_ID}/predictions",
            expected_status=401, expected_code="INVALID_TEAM_TOKEN",
            token="bad-team-token", body={"predictions": {}},
        )
        status, no_current = client.get(
            f"/api/rounds/{ROUND_ID}/predictions/me", token=alpha, expect_error=True
        )
        check(status == 404 and no_current["error"]["code"] == "NO_CURRENT_PREDICTION",
              "rejected submissions created no current prediction/opportunity")

        print("== 5. Accept valid submissions and test pre-freeze changes ==")
        status, accepted_a = client.post(
            f"/api/rounds/{ROUND_ID}/predictions",
            body={"predictions": ALPHA_OLD}, token=alpha,
        )
        check(status == 201 and accepted_a["version"] == 1, "Alpha's first valid prediction accepted", accepted_a)
        alpha_submission_id = accepted_a["submission_id"]
        sleep_short()

        status, accepted_b = client.post(
            f"/api/rounds/{ROUND_ID}/predictions",
            body={"predictions": BRAVO_OLD}, token=TOKENS["team-bravo"],
        )
        check(status == 201 and accepted_b["version"] == 1, "Bravo's valid prediction accepted")
        bravo_submission_id = accepted_b["submission_id"]
        sleep_short()

        status, accepted_c0 = client.post(
            f"/api/rounds/{ROUND_ID}/predictions",
            body={"predictions": CHARLIE_INITIAL}, token=TOKENS["team-charlie"],
        )
        check(status == 201, "Charlie's initial prediction accepted")
        charlie_initial_id = accepted_c0["submission_id"]

        # An invalid change must leave the previous accepted prediction intact.
        expect_error(
            harness, "POST", f"/api/rounds/{ROUND_ID}/predictions",
            expected_status=400, expected_code="PREDICTION_MANIFEST_MISMATCH",
            token=TOKENS["team-charlie"],
            body={"predictions": {sid: 0 for sid in MANIFEST[:-1]}},
        )
        status, current_c = client.get(
            f"/api/rounds/{ROUND_ID}/predictions/me", token=TOKENS["team-charlie"]
        )
        check(current_c["version"] == 1 and current_c["submission_id"] == charlie_initial_id,
              "invalid update does not replace the last valid prediction")
        check(current_c["predictions"] == CHARLIE_INITIAL, "Charlie's intact prediction is retrievable")

        sleep_short()
        status, accepted_c = client.post(
            f"/api/rounds/{ROUND_ID}/predictions",
            body={"predictions": CHARLIE_OLD}, token=TOKENS["team-charlie"],
        )
        check(status == 201 and accepted_c["version"] == 2 and accepted_c["replaced"] is True,
              "Charlie may change prediction before freeze; new version is current", accepted_c)
        charlie_submission_id = accepted_c["submission_id"]

        # An invalid Alpha update also leaves Alpha's valid version untouched.
        expect_error(
            harness, "POST", f"/api/rounds/{ROUND_ID}/predictions",
            expected_status=400, expected_code="PREDICTION_LABEL_ILLEGAL",
            token=alpha,
            body={"predictions": {**ALPHA_OLD, "S2": "yes"}},
        )
        status, current_a = client.get(
            f"/api/rounds/{ROUND_ID}/predictions/me", token=alpha
        )
        check(current_a["submission_id"] == alpha_submission_id and current_a["version"] == 1,
              "Alpha's rejected later change did not mutate the current submission")

        print("== 6. Reports and sample attribution corrections before freeze ==")
        # Delta has no submission; its report must be excluded from intersection.
        status, delta_report = client.post(
            f"/api/rounds/{ROUND_ID}/exposure-reports",
            body={"sample_ids": ["S1"], "reason": "Delta 模型曾接触 S1 真值批次"},
            token=TOKENS["team-delta"],
        )
        check(status == 201 and delta_report["sample_ids"] == ["S1"], "non-submitting Delta files report")

        status, alpha_report = client.post(
            f"/api/rounds/{ROUND_ID}/exposure-reports",
            body={"sample_ids": ["S7", "S8"], "reason": "Alpha 此前接触 S7/S8 标签"},
            token=alpha,
        )
        check(status == 201, "Alpha reports exposure to S7/S8")
        status, bravo_report = client.post(
            f"/api/rounds/{ROUND_ID}/exposure-reports",
            body={"sample_ids": ["S6"], "reason": "Bravo 此前接触 S6 标签"},
            token=TOKENS["team-bravo"],
        )
        check(status == 201, "Bravo reports exposure to S6")

        status, attr_result = client.post(
            "/api/admin/sample-attributions",
            body={
                "reason": "样本管理员纠正归属：S5 实际为训练样本，不应参与盲测计分",
                "changes": [
                    {"sample_id": "S5", "attribution": "training", "reason": "归属纠正 test -> training"}
                ],
            },
        )
        check(status == 200 and attr_result["changed_count"] == 1,
              "admin corrects S5 attribution to training", attr_result)
        check(attr_result["events"][0]["old_attribution"] == "blind_test",
              "attribution history records old and new ownership")

        print("== 7. Freeze the original board atomically ==")
        status, freeze_payload = client.post(
            f"/api/admin/rounds/{ROUND_ID}/freeze",
            body={"note": "Reproduction freeze v1"},
        )
        check(status == 201, "freeze creates an immutable board version", freeze_payload)
        old_board = freeze_payload["board"]
        old_board_id = old_board["board_id"]
        check(old_board["status"] == "locked", "frozen board is locked but not yet public", old_board["status"])
        check(old_board["common_sample_ids"] == OLD_EXPECTED_COMMON,
              "common blind intersection ignores non-submitter report and applies reports/correction",
              old_board["common_sample_ids"])
        old_ranking = old_board["ranking"]
        check(
            [(x["team_id"], x["rank"], x["correct_count"]) for x in old_ranking]
            == [("team-alpha", 1, 3), ("team-bravo", 2, 3), ("team-charlie", 3, 2)],
            "ranking uses correct count then submission time then team ID",
            old_ranking,
        )
        check(old_ranking[0]["submitted_at"] < old_ranking[1]["submitted_at"],
              "Alpha's earlier effective submission wins the 3-correct tie",
              [x["submitted_at"] for x in old_ranking])
        check(old_ranking[1]["submitted_at"] < old_ranking[2]["submitted_at"] or
              old_ranking[2]["correct_count"] == 2,
              "Charlie is after Bravo and has fewer correct")
        snapshot = old_board["eligibility_snapshot"]
        check(snapshot["entering_team_ids"] == ["team-alpha", "team-bravo", "team-charlie"],
              "only on-time valid submitters enter the intersection", snapshot["entering_team_ids"])
        check("team-delta" not in snapshot["team_eligible_sample_ids"],
              "non-submitting Delta does not participate in sample intersection")
        check(snapshot["team_eligible_sample_ids"]["team-alpha"] == ["S1", "S2", "S3", "S4", "S6"],
              "Alpha's personal eligible set excludes corrected S5 and its own reported S7/S8, "
              "but not Bravo-reported S6")
        check(snapshot["team_eligible_sample_ids"]["team-bravo"] == ["S1", "S2", "S3", "S4", "S7", "S8"],
              "Bravo's personal eligible set excludes reported S6 and corrected S5")

        print("== 8. Scores and labels stay hidden before publication/unseal ==")
        status, hidden_board = client.get(
            f"/api/boards/{old_board_id}", token=alpha, expect_error=True
        )
        check(status == 404 and hidden_board["error"]["code"] == "BOARD_NOT_FOUND",
              "unpublished board is not exposed to teams")
        expect_error(
            harness, "GET", f"/api/boards/{old_board_id}/my-result",
            expected_status=403, expected_code="BOARD_NOT_PUBLIC", token=alpha,
        )
        expect_error(
            harness, "GET", f"/api/boards/{old_board_id}/labels",
            expected_status=403, expected_code="LABELS_SEALED", token=alpha,
        )
        status, admin_labels = client.get(f"/api/admin/boards/{old_board_id}/labels")
        check(status == 200 and admin_labels["labels"]["S1"] == 0 and admin_labels["labels"]["S3"] == 1,
              "evaluator can always read true labels through admin API")

        print("== 9. Publish original board and verify team-visible result ==")
        status, publish_payload = client.post(f"/api/admin/boards/{old_board_id}/publish")
        check(status == 200 and publish_payload["board"]["status"] == "published",
              "original board is published")
        status, public_board = client.get(f"/api/boards/{old_board_id}", token="")
        check(status == 200 and public_board["board"]["status"] == "published",
              "public ranking is available without authentication")
        public_ranking = public_board["board"]["ranking"]
        check(
            [(x["team_id"], x["correct_count"]) for x in public_ranking]
            == [("team-alpha", 3), ("team-bravo", 3), ("team-charlie", 2)],
            "public ranking matches frozen calculation",
            public_ranking,
        )
        check("prediction" not in public_ranking[0], "other teams' predictions are not in public ranking")

        status, alpha_result = client.get(f"/api/boards/{old_board_id}/my-result", token=alpha)
        check(status == 200, "Alpha can read own result after publication")
        check(alpha_result["my_result"]["rank"] == 1, "Alpha rank is 1")
        check(alpha_result["my_result"]["correct_count"] == 3, "Alpha correct count is 3")
        check(alpha_result["my_result"]["prediction"] == ALPHA_OLD,
              "team sees its exact locked prediction", alpha_result["my_result"]["prediction"])
        check(
            "correct_sample_ids" not in alpha_result["my_result"]
            and "incorrect_sample_ids" not in alpha_result["my_result"],
            "team result does not expose per-sample correctness before label unseal",
            alpha_result["my_result"],
        )
        check(alpha_result["common_sample_ids"] == OLD_EXPECTED_COMMON,
              "team can see the scored common sample scope")

        # Evaluator/admin views retain the auditable per-sample scoring detail.
        status, admin_old_view = client.get(f"/api/boards/{old_board_id}")
        check(status == 200 and admin_old_view["viewer"] == "admin",
              "admin board view includes evaluator scoring detail")
        admin_old_scores = {item["team_id"]: item for item in admin_old_view["board"]["ranking"]}
        check(admin_old_scores["team-alpha"]["correct_sample_ids"] == ["S1", "S2", "S4"],
              "Alpha evaluator score detail is exact")
        check(admin_old_scores["team-alpha"]["incorrect_sample_ids"] == ["S3"],
              "Alpha evaluator incorrect IDs are exact")
        check(admin_old_scores["team-bravo"]["correct_sample_ids"] == ["S1", "S3", "S4"],
              "Bravo evaluator score detail is exact")
        check(admin_old_scores["team-charlie"]["correct_sample_ids"] == ["S2", "S3"],
              "Charlie evaluator score detail is exact")

        status, bravo_result = client.get(f"/api/boards/{old_board_id}/my-result", token=TOKENS["team-bravo"])
        check(bravo_result["my_result"]["correct_count"] == 3
              and "correct_sample_ids" not in bravo_result["my_result"],
              "Bravo team view shows aggregate count only")
        status, charlie_result = client.get(f"/api/boards/{old_board_id}/my-result", token=TOKENS["team-charlie"])
        check(charlie_result["my_result"]["correct_count"] == 2
              and "correct_sample_ids" not in charlie_result["my_result"],
              "Charlie team view shows aggregate count only")
        expect_error(
            harness, "GET", f"/api/boards/{old_board_id}/my-result",
            expected_status=404, expected_code="TEAM_NOT_ON_BOARD", token=TOKENS["team-delta"],
        )

        expect_error(
            harness, "GET", f"/api/boards/{old_board_id}/labels",
            expected_status=403, expected_code="LABELS_SEALED", token=alpha,
        )
        status, _ = client.post(f"/api/admin/boards/{old_board_id}/unseal")
        check(status == 200, "evaluator explicitly unseals labels")
        status, revealed = client.get(f"/api/boards/{old_board_id}/labels", token=alpha)
        check(status == 200 and revealed["labels"] == TRUTH,
              "teams can read true labels only after explicit unseal", revealed["labels"])

        print("== 10. Discover post-public leak: invalidate old board and create makeup ==")
        leak_body = {
            "reason": "发布后复核发现 S1 真值已被公开渠道泄漏，旧榜依据的盲测集合受污染",
            "leak_sample_ids": ["S1"],
        }
        status, invalidation = client.post(
            f"/api/admin/boards/{old_board_id}/invalidate", leak_body
        )
        check(status == 201, "admin invalidates published board and arranges makeup", invalidation)
        old_after = invalidation["old_board"]
        makeup_round = invalidation["makeup_round"]
        makeup_round_id = makeup_round["round_id"]
        check(old_after["status"] == "invalidated", "old public board is retained with invalidated status")
        check(bool(old_after["invalidated_at"]) and old_after["invalid_reason"], "invalidation timestamp/reason stored")
        check(
            invalidation["eligible_team_ids"] == ["team-alpha", "team-bravo", "team-charlie"],
            "makeup eligibility is exactly old-board submitters in rank order; Delta excluded",
            invalidation["eligible_team_ids"],
        )
        check(makeup_round["kind"] == "makeup" and makeup_round["source_board_id"] == old_board_id,
              "makeup round is explicitly linked to the old board version")
        check(makeup_round["manifest"] == MANIFEST, "makeup uses the same published target numbering list")

        status, old_public_after = client.get(f"/api/boards/{old_board_id}", token="")
        check(old_public_after["board"]["status"] == "invalidated",
              "old board remains publicly retrievable but marked invalid")
        check(
            [(x["team_id"], x["correct_count"]) for x in old_public_after["board"]["ranking"]]
            == [("team-alpha", 3), ("team-bravo", 3), ("team-charlie", 2)],
            "invalidated old ranking is preserved unchanged",
        )

        status, sample_s1 = client.get("/api/admin/samples?round_id=" + ROUND_ID)
        s1_record = next(s for s in sample_s1["samples"] if s["sample_id"] == "S1")
        check(s1_record["attribution"] == "public", "leaked S1 is marked public globally", s1_record)

        status, copied_reports = client.get(f"/api/admin/rounds/{makeup_round_id}/exposure-reports")
        copied_sets = {
            r["team_id"]: set(r["sample_ids"]) for r in copied_reports["reports"]
        }
        check(copied_sets.get("team-alpha") == {"S7", "S8"},
              "Alpha's prior exposure facts are inherited by the makeup round")
        check(copied_sets.get("team-bravo") == {"S6"},
              "Bravo's prior exposure fact is inherited")
        check("team-delta" not in copied_sets,
              "reports from old non-submitters are not copied into makeup eligibility")

        print("== 11. Makeup accepts only one fresh valid prediction per eligible team ==")
        expect_error(
            harness, "POST", f"/api/rounds/{makeup_round_id}/predictions",
            expected_status=403, expected_code="NOT_MAKEUP_ELIGIBLE",
            token=TOKENS["team-delta"], body={"predictions": ALPHA_MAKEUP},
        )

        expect_error(
            harness, "POST", f"/api/rounds/{makeup_round_id}/predictions",
            expected_status=400, expected_code="PREDICTION_MANIFEST_MISMATCH",
            token=alpha, body={"predictions": {k: ALPHA_MAKEUP[k] for k in MANIFEST[:-1]}},
        )
        status, makeup_a = client.post(
            f"/api/rounds/{makeup_round_id}/predictions",
            body={"predictions": ALPHA_MAKEUP}, token=alpha,
        )
        check(status == 201 and makeup_a["version"] == 1, "Alpha's one fresh makeup prediction accepted", makeup_a)
        makeup_a_id = makeup_a["submission_id"]
        sleep_short()

        expect_error(
            harness, "POST", f"/api/rounds/{makeup_round_id}/predictions",
            expected_status=409, expected_code="MAKEUP_SUBMISSION_ALREADY_ACCEPTED",
            token=alpha, body={"predictions": {sid: 0 for sid in MANIFEST}},
        )
        expect_error(
            harness, "POST", f"/api/rounds/{makeup_round_id}/predictions",
            expected_status=400, expected_code="PREDICTION_LABEL_ILLEGAL",
            token=alpha, body={"predictions": {**ALPHA_MAKEUP, "S2": 9}},
        )
        status, makeup_a_current = client.get(
            f"/api/rounds/{makeup_round_id}/predictions/me", token=alpha
        )
        check(makeup_a_current["submission_id"] == makeup_a_id and makeup_a_current["predictions"] == ALPHA_MAKEUP,
              "second/invalid makeup attempts never replace the unique valid makeup prediction")

        status, makeup_b = client.post(
            f"/api/rounds/{makeup_round_id}/predictions",
            body={"predictions": BRAVO_MAKEUP}, token=TOKENS["team-bravo"],
        )
        check(status == 201, "Bravo's fresh makeup prediction accepted")
        makeup_b_id = makeup_b["submission_id"]
        sleep_short()
        status, makeup_c = client.post(
            f"/api/rounds/{makeup_round_id}/predictions",
            body={"predictions": CHARLIE_MAKEUP}, token=TOKENS["team-charlie"],
        )
        check(status == 201, "Charlie's fresh makeup prediction accepted")
        makeup_c_id = makeup_c["submission_id"]

        print("== 12. Freeze and publish the independent makeup board ==")
        status, makeup_freeze = client.post(
            f"/api/admin/rounds/{makeup_round_id}/freeze",
            body={"note": "Makeup freeze after S1 leak correction"},
        )
        check(status == 201, "makeup freeze creates a separate board version")
        makeup_board = makeup_freeze["board"]
        makeup_board_id = makeup_board["board_id"]
        check(makeup_board["kind"] == "makeup", "new board is typed makeup")
        check(makeup_board["source_board_id"] == old_board_id,
              "makeup board points to the exact old board version", makeup_board)
        check(makeup_board["common_sample_ids"] == MAKEUP_EXPECTED_COMMON,
              "makeup uses the new blind intersection after leak correction and inherited reports",
              makeup_board["common_sample_ids"])
        makeup_ranking = makeup_board["ranking"]
        check(
            [(x["team_id"], x["rank"], x["correct_count"]) for x in makeup_ranking]
            == [("team-alpha", 1, 3), ("team-bravo", 2, 2), ("team-charlie", 3, 2)],
            "makeup scores are independently computed on new common samples",
            makeup_ranking,
        )
        check(makeup_ranking[1]["submitted_at"] < makeup_ranking[2]["submitted_at"],
              "Bravo precedes Charlie in the 2-correct tie by earlier makeup submission time")
        check(
            {x["submission_id"] for x in makeup_ranking} == {makeup_a_id, makeup_b_id, makeup_c_id},
            "makeup board scores reference only the three new makeup submissions",
        )
        check(
            {x["submission_id"] for x in makeup_ranking}.isdisjoint(
                {alpha_submission_id, bravo_submission_id, charlie_submission_id}
            ),
            "old submission IDs are never used as makeup submissions",
        )

        expect_error(
            harness, "GET", f"/api/boards/{makeup_board_id}/my-result",
            expected_status=403, expected_code="BOARD_NOT_PUBLIC", token=alpha,
        )
        status, makeup_publish = client.post(f"/api/admin/boards/{makeup_board_id}/publish")
        check(status == 200 and makeup_publish["board"]["status"] == "published",
              "makeup board is published")

        status, makeup_public = client.get(f"/api/boards/{makeup_board_id}", token="")
        check(
            [(x["team_id"], x["correct_count"]) for x in makeup_public["board"]["ranking"]]
            == [("team-alpha", 3), ("team-bravo", 2), ("team-charlie", 2)],
            "public makeup ranking is correct",
        )
        status, makeup_a_result = client.get(
            f"/api/boards/{makeup_board_id}/my-result", token=alpha
        )
        check(makeup_a_result["my_result"]["prediction"] == ALPHA_MAKEUP,
              "Alpha sees its unique makeup prediction")
        check(makeup_a_result["my_result"]["correct_count"] == 3,
              "Alpha aggregate makeup correct count is 3")
        check("correct_sample_ids" not in makeup_a_result["my_result"],
              "makeup team result also withholds per-sample label feedback")

        status, admin_makeup_view = client.get(f"/api/boards/{makeup_board_id}")
        admin_makeup_scores = {
            item["team_id"]: item for item in admin_makeup_view["board"]["ranking"]
        }
        check(admin_makeup_scores["team-alpha"]["correct_sample_ids"] == MAKEUP_EXPECTED_COMMON,
              "Alpha is correct on all three makeup common samples in evaluator detail")
        check(admin_makeup_scores["team-bravo"]["correct_sample_ids"] == ["S3", "S4"],
              "Bravo makeup evaluator score details exact")
        check(admin_makeup_scores["team-bravo"]["incorrect_sample_ids"] == ["S2"],
              "Bravo's S2 makeup error is recorded for evaluators")
        check(admin_makeup_scores["team-charlie"]["correct_sample_ids"] == ["S2", "S3"],
              "Charlie makeup evaluator score details exact")

        status, makeup_b_result = client.get(
            f"/api/boards/{makeup_board_id}/my-result", token=TOKENS["team-bravo"]
        )
        check(makeup_b_result["my_result"]["correct_count"] == 2
              and "incorrect_sample_ids" not in makeup_b_result["my_result"],
              "Bravo team makeup view shows aggregate count only")
        status, makeup_c_result = client.get(
            f"/api/boards/{makeup_board_id}/my-result", token=TOKENS["team-charlie"]
        )
        check(makeup_c_result["my_result"]["correct_count"] == 2
              and "correct_sample_ids" not in makeup_c_result["my_result"],
              "Charlie team makeup view shows aggregate count only")
        expect_error(
            harness, "GET", f"/api/boards/{makeup_board_id}/my-result",
            expected_status=404, expected_code="TEAM_NOT_ON_BOARD", token=TOKENS["team-delta"],
        )
        expect_error(
            harness, "GET", f"/api/boards/{makeup_board_id}/labels",
            expected_status=403, expected_code="LABELS_SEALED", token=alpha,
        )
        client.post(f"/api/admin/boards/{makeup_board_id}/unseal")
        status, makeup_labels = client.get(f"/api/boards/{makeup_board_id}/labels", token=alpha)
        check(status == 200 and set(makeup_labels["labels"]) == set(MANIFEST),
              "makeup labels remain sealed until explicit unseal")

        print("== 13. Verify old-board preservation and bidirectional traceability ==")
        status, old_final = client.get(f"/api/boards/{old_board_id}", token="")
        check(old_final["board"]["status"] == "invalidated", "old board is still marked invalid")
        check(old_final["board"]["replacement_board_id"] == makeup_board_id,
              "old board points to the published replacement makeup board")
        check(
            [(x["team_id"], x["correct_count"]) for x in old_final["board"]["ranking"]]
            == [("team-alpha", 3), ("team-bravo", 3), ("team-charlie", 2)],
            "old public ranking values did not change after later corrections/new grading",
        )
        status, old_alpha_result = client.get(
            f"/api/boards/{old_board_id}/my-result", token=alpha
        )
        check(old_alpha_result["board_status"] == "invalidated",
              "old team result remains available under the invalidated version")
        check(old_alpha_result["my_result"]["prediction"] == ALPHA_OLD,
              "old board still shows Alpha's original locked prediction, not makeup prediction")
        check(old_alpha_result["my_result"]["correct_count"] == 3
              and "correct_sample_ids" not in old_alpha_result["my_result"],
              "old team aggregate result remains available without leaking per-sample labels")
        check(admin_old_scores["team-alpha"]["correct_sample_ids"] == ["S1", "S2", "S4"],
              "old evaluator score snapshot remains traceable")

        status, trace_old = client.get(f"/api/admin/boards/{old_board_id}/trace")
        check(status == 200, "old board trace endpoint works", trace_old)
        trace_checks = trace_old["checks"]["checks"]
        check(trace_checks["all_passed"] is True,
              "automated old-board -> makeup chain checks all pass", trace_checks)
        check(trace_old["makeup_round"]["round_id"] == makeup_round_id, "trace links makeup round")
        check(trace_old["replacement_board"]["board_id"] == makeup_board_id, "trace links replacement board")
        check(trace_old["source_board"] is None or trace_old["board"]["board_id"] == old_board_id,
              "trace root is the invalidated old board")
        check(
            trace_old["checks"]["checks"]["makeup_eligibility_exactly_old_submitters"] is True,
            "trace verifies makeup eligibility equals old board submitters",
        )
        check(
            trace_old["checks"]["checks"]["submission_ids_disjoint"] is True,
            "trace verifies old and makeup submission IDs are disjoint",
        )

        status, trace_new = client.get(f"/api/admin/boards/{makeup_board_id}/trace")
        check(status == 200 and trace_new["checks"]["checks"]["all_passed"] is True,
              "makeup board reverse trace to old board passes", trace_new["checks"])
        check(trace_new["source_board"]["board_id"] == old_board_id,
              "makeup board reverse-links to source old board")

        # The relationship can also be reconstructed directly from immutable rows.
        old_trace_board = trace_old["board"]
        new_trace_board = trace_old["replacement_board"]
        old_ids = {x["submission_id"] for x in old_trace_board["ranking"]}
        new_ids = {x["submission_id"] for x in new_trace_board["ranking"]}
        check(old_ids == {alpha_submission_id, bravo_submission_id, charlie_submission_id},
              "trace old submission IDs match accepted original submissions")
        check(new_ids == {makeup_a_id, makeup_b_id, makeup_c_id},
              "trace new submission IDs match accepted makeup submissions")
        check(old_ids.isdisjoint(new_ids), "no submission identity crosses versions")

        print("== 14. Empty common sample and no-submission guards ==")
        empty_round = "round-empty-intersection"
        client.post(
            "/api/admin/rounds",
            {
                "round_id": empty_round,
                "title": "空交集守卫测试",
                "manifest": ["E1", "E2"],
                "allowed_labels": [0, 1],
                "feature_fields": ["f"],
                "target_samples": [
                    {"sample_id": "E1", "true_label": 0, "features": {"f": 1}},
                    {"sample_id": "E2", "true_label": 1, "features": {"f": 2}},
                ],
            },
        )
        client.post(
            f"/api/rounds/{empty_round}/predictions",
            body={"predictions": {"E1": 0, "E2": 1}}, token=alpha,
        )
        client.post(
            "/api/admin/sample-attributions",
            {"changes": [
                {"sample_id": "E1", "attribution": "public", "reason": "测试：E1 已公开"},
                {"sample_id": "E2", "attribution": "public", "reason": "测试：E2 已公开"},
            ]},
        )
        status, empty_freeze = client.post(f"/api/admin/rounds/{empty_round}/freeze", body={})
        empty_board_id = empty_freeze["board"]["board_id"]
        check(empty_freeze["board"]["status"] == "blocked_empty",
              "freeze records an empty common intersection as blocked", empty_freeze["board"])
        expect_error(
            harness, "POST", f"/api/admin/boards/{empty_board_id}/publish",
            expected_status=409, expected_code="COMMON_SAMPLES_EMPTY",
        )
        status, empty_public = client.get(
            f"/api/boards/{empty_board_id}", token="", expect_error=True
        )
        check(status == 404, "blocked empty board is not public")

        no_sub_round = "round-no-submissions"
        client.post(
            "/api/admin/rounds",
            {
                "round_id": no_sub_round,
                "title": "无提交守卫测试",
                "manifest": ["N1"],
                "allowed_labels": [0, 1],
                "target_samples": [{"sample_id": "N1", "true_label": 1}],
            },
        )
        status, no_freeze = client.post(f"/api/admin/rounds/{no_sub_round}/freeze", body={})
        no_board_id = no_freeze["board"]["board_id"]
        check(no_freeze["board"]["status"] == "blocked_no_submissions",
              "freeze records a round with no valid submissions", no_freeze["board"])
        expect_error(
            harness, "POST", f"/api/admin/boards/{no_board_id}/publish",
            expected_status=409, expected_code="NO_QUALIFYING_SUBMISSIONS",
        )

        report = {
            "generated_at": utc_now(),
            "passed_checks": len(CHECKS),
            "round_id": ROUND_ID,
            "old_board_id": old_board_id,
            "makeup_round_id": makeup_round_id,
            "makeup_board_id": makeup_board_id,
            "old_common_sample_ids": OLD_EXPECTED_COMMON,
            "makeup_common_sample_ids": MAKEUP_EXPECTED_COMMON,
            "trace_checks": trace_old["checks"]["checks"],
            "checks": CHECKS,
        }

    report_path = ROOT / "data" / "reproduction-report.json"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n== ALL REPRODUCTION CHECKS PASSED: {report['passed_checks']} checks ==")
    print(f"Report written to {report_path}")
    print(f"Old board:     {report['old_board_id']}")
    print(f"Makeup round:  {report['makeup_round_id']}")
    print(f"Makeup board:  {report['makeup_board_id']}")
    return report


def main() -> int:
    try:
        run_reproduction()
    except Exception as exc:
        print(f"\nREPRODUCTION FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
