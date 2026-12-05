"""Standard-library HTTP server for the reproducible challenge backend."""

from __future__ import annotations

import json
import logging
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from .db import json_dumps, strict_json_loads, utc_now
from .errors import ApiError, DuplicateJsonKey
from .defense_service import DefenseService
from .repro_service import ReproductionService
from .service import ChallengeService

LOGGER = logging.getLogger("rs_challenge.server")
MAX_BODY_BYTES = 10 * 1024 * 1024

API_INDEX = {
    "service": "rs-challenge",
    "time": utc_now(),
    "endpoints": {
        "health": "GET /health",
        "rounds_public": "GET /api/rounds",
        "round_detail": "GET /api/rounds/{round_id}",
        "manifest": "GET /api/rounds/{round_id}/manifest",
        "public_materials": "GET /api/rounds/{round_id}/public-materials",
        "submit_prediction": "POST /api/rounds/{round_id}/predictions (Bearer team token)",
        "my_prediction": "GET /api/rounds/{round_id}/predictions/me (Bearer team token)",
        "exposure_report": "POST /api/rounds/{round_id}/exposure-reports (Bearer team token)",
        "my_exposure_reports": "GET /api/rounds/{round_id}/exposure-reports/me (Bearer team token)",
        "public_board": "GET /api/boards/{board_id}",
        "my_board_result": "GET /api/boards/{board_id}/my-result (Bearer team token)",
        "board_labels_after_unseal": "GET /api/boards/{board_id}/labels (Bearer team token)",
        "admin_create_team": "POST /api/admin/teams (Bearer admin token)",
        "admin_create_round": "POST /api/admin/rounds (Bearer admin token)",
        "admin_freeze": "POST /api/admin/rounds/{round_id}/freeze (Bearer admin token)",
        "admin_release": "POST /api/admin/rounds/{round_id}/publish (Bearer admin token)",
        "admin_publish_board": "POST /api/admin/boards/{board_id}/publish (Bearer admin token)",
        "admin_unseal_labels": "POST /api/admin/boards/{board_id}/unseal (Bearer admin token)",
        "admin_invalidate_makeup": "POST /api/admin/boards/{board_id}/invalidate (Bearer admin token)",
        "admin_trace": "GET /api/admin/boards/{board_id}/trace (Bearer admin token)",
        "admin_labels": "GET /api/admin/boards/{board_id}/labels (Bearer admin token)",
        "admin_attribution": "POST /api/admin/sample-attributions (Bearer admin token)",
        "admin_upsert_sample": "PUT /api/admin/samples/{sample_id} (Bearer admin token)",
        "admin_create_school": "POST /api/admin/reproduction/schools (Bearer admin token)",
        "admin_create_lab": "POST /api/admin/reproduction/labs (Bearer admin token)",
        "admin_set_budget": "PUT /api/admin/reproduction/budget (Bearer admin token)",
        "admin_budget": "GET /api/admin/reproduction/budget (Bearer admin token)",
        "admin_create_mandate": "POST /api/admin/reproduction/mandates (Bearer admin token)",
        "admin_list_mandates": "GET /api/admin/reproduction/mandates?board_id= (Bearer admin token)",
        "admin_mandate": "GET /api/admin/reproduction/mandates/{mandate_id} (Bearer admin token)",
        "admin_dispatch": "POST /api/admin/reproduction/mandates/{mandate_id}/dispatches (Bearer admin token)",
        "admin_dispatches": "GET /api/admin/reproduction/mandates/{mandate_id}/dispatches (Bearer admin token)",
        "admin_all_dispatches": "GET /api/admin/reproduction/dispatches?mandate_id= (Bearer admin token)",
        "admin_dispatch_detail": "GET /api/admin/reproduction/dispatches/{dispatch_id} (Bearer admin token)",
        "admin_mandate_trace": "GET /api/admin/reproduction/mandates/{mandate_id}/trace (Bearer admin token)",
        "lab_dispatches": "GET /api/lab/dispatches (Bearer lab token)",
        "lab_dispatch": "GET /api/lab/dispatches/{dispatch_id} (Bearer lab token)",
        "lab_report": "POST /api/lab/dispatches/{dispatch_id}/report (Bearer lab token)",
        "lab_reports": "GET /api/lab/reports (Bearer lab token)",
        "admin_report": "GET /api/admin/reproduction/reports (Bearer admin token)",
        "admin_defense_event": "POST /api/admin/defense/events (Bearer admin token)",
        "admin_defense_events": "GET /api/admin/defense/events (Bearer admin token)",
        "admin_defense_slots": "PUT /api/admin/defense/events/{event_id}/slots (Bearer admin token)",
        "admin_defense_team_slots": "PUT /api/admin/defense/events/{event_id}/team-slots (Bearer admin token)",
        "admin_defense_combos": "POST /api/admin/defense/events/{event_id}/combinations (Bearer admin token)",
        "admin_defense_activate": "POST /api/admin/defense/events/{event_id}/activate (Bearer admin token)",
        "admin_defense_occupy": "POST /api/admin/defense/occupancies (Bearer admin token)",
        "admin_defense_release": "POST /api/admin/defense/occupancies/release (Bearer admin token)",
        "admin_defense_confirm_first": "POST /api/admin/defense/events/{event_id}/confirm-first (Bearer admin token)",
        "admin_defense_confirm_second": "POST /api/admin/defense/events/{event_id}/confirm-second (Bearer admin token)",
        "admin_defense_notifications": "GET /api/admin/defense/events/{event_id}/notifications (Bearer admin token)",
        "admin_defense_log": "GET /api/admin/defense/events/{event_id}/log (Bearer admin token)",
        "team_defense_notifications": "GET /api/team/defense/notifications (Bearer team token)",
    },
}


def public_board_view(board: dict[str, Any]) -> dict[str, Any]:
    """Remove evaluator/internal snapshot data from a public board response."""

    ranking = [
        {
            "rank": item["rank"],
            "team_id": item["team_id"],
            "correct_count": item["correct_count"],
            "total_samples": item["total_samples"],
            "submitted_at": item["submitted_at"],
        }
        for item in board.get("ranking", [])
    ]
    return {
        "board_id": board["board_id"],
        "round_id": board["round_id"],
        "version_no": board["version_no"],
        "kind": board["kind"],
        "source_board_id": board.get("source_board_id"),
        "status": board["status"],
        "common_sample_ids": board.get("common_sample_ids", []),
        "note": board.get("note"),
        "created_at": board.get("created_at"),
        "frozen_at": board.get("frozen_at"),
        "published_at": board.get("published_at"),
        "unsealed_at": board.get("unsealed_at"),
        "invalidated_at": board.get("invalidated_at"),
        "invalid_reason": board.get("invalid_reason"),
        "makeup_round_id": board.get("makeup_round_id"),
        "replacement_board_id": board.get("replacement_board_id"),
        "labels_unsealed": bool(board.get("unsealed_at")),
        "ranking": ranking,
    }


class ChallengeHTTPHandler(BaseHTTPRequestHandler):
    service: ChallengeService
    repro: ReproductionService
    defense: DefenseService

    server_version = "RSChallenge/1.0"
    sys_version = ""

    def log_message(self, fmt: str, *args: Any) -> None:
        LOGGER.info("%s - %s", self.address_string(), fmt % args)

    # ------------------------------------------------------------ response IO

    def _send_json(self, status: int, payload: Any) -> None:
        data = json_dumps(payload).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, OPTIONS")
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _read_json(self) -> Any:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length < 0:
            raise ApiError(400, "INVALID_CONTENT_LENGTH", "Invalid Content-Length")
        if length > MAX_BODY_BYTES:
            raise ApiError(413, "PAYLOAD_TOO_LARGE", "Request body exceeds 10 MiB")
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        try:
            return strict_json_loads(raw)
        except DuplicateJsonKey as exc:
            raise ApiError(
                400,
                "DUPLICATE_JSON_KEY",
                f"Duplicate JSON object key: {exc.key}; predictions must use one ID exactly once",
            ) from exc
        except json.JSONDecodeError as exc:
            raise ApiError(400, "INVALID_JSON", f"Invalid JSON: {exc.msg} at line {exc.lineno}") from exc

    def _bearer_token(self) -> str | None:
        header = self.headers.get("Authorization", "")
        if header.startswith("Bearer "):
            return header[7:].strip() or None
        return None

    def _require_admin(self) -> str:
        token = self._bearer_token()
        if not self.service.verify_admin_token(token):
            raise ApiError(401, "ADMIN_AUTH_REQUIRED", "A valid administrator bearer token is required")
        return "admin"

    def _require_team(self) -> dict[str, Any]:
        return self.service.authenticate_team(self._bearer_token())

    # ----------------------------------------------------------- reproduction

    def _repro_route(
        self, method: str, p: list[str], q: dict[str, list[str]]
    ) -> tuple[int, Any] | None:
        """Organizer/laboratory reproduction-commission endpoints.

        Returns ``None`` when the path is not part of this sub-router.
        """
        if len(p) < 3 or p[0] != "api" or p[1] not in ("admin", "lab"):
            return None

        # ---- laboratory-facing endpoints ----------------------------------
        if p[1] == "lab" and len(p) >= 3 and p[2] == "dispatches":
            lab = self.repro.authenticate_lab(self._bearer_token())
            if len(p) == 3 and method == "GET":
                return 200, {"lab_id": lab["lab_id"], "dispatches": self.repro.lab_dispatches(lab["lab_id"])}
            if len(p) == 4 and method == "GET":
                return 200, self.repro.lab_dispatch(lab["lab_id"], p[3])
            if len(p) == 5 and p[4] == "report" and method == "POST":
                body = self._read_json()
                return self.repro.report_dispatch(lab["lab_id"], p[3], body)
        if p[1] == "lab" and p[2] == "reports" and len(p) == 3 and method == "GET":
            lab = self.repro.authenticate_lab(self._bearer_token())
            return 200, {"lab_id": lab["lab_id"], "reports": self.repro.lab_reports(lab["lab_id"])}

        if len(p) < 4 or p[2] != "reproduction":
            return None

        # ---- organizer endpoints ------------------------------------------
        self._require_admin()

        if p[3] == "schools" and len(p) == 4 and method == "POST":
            body = self._read_json()
            return 201, {"school": self.repro.create_school(body)}
        if p[3] == "schools" and len(p) == 4 and method == "GET":
            return 200, {"schools": self.repro.list_schools()}
        if p[3] == "labs" and len(p) == 4 and method == "POST":
            body = self._read_json()
            return 201, {"lab": self.repro.create_lab(body)}
        if p[3] == "labs" and len(p) == 4 and method == "GET":
            return 200, {"labs": self.repro.list_labs()}
        if p[3] == "budget" and len(p) == 4:
            if method == "PUT":
                return self.repro.set_budget(self._read_json())
            if method == "GET":
                return 200, self.repro.budget_summary()
        if p[3] == "reports" and len(p) == 4 and method == "GET":
            return 200, {
                "reports": self.repro.list_reports(
                    mandate_id=q.get("mandate_id", [None])[0],
                    lab_id=q.get("lab_id", [None])[0],
                )
            }
        if p[3] == "dispatches" and len(p) == 4 and method == "GET":
            return 200, {
                "dispatches": self.repro.list_dispatches(
                    mandate_id=q.get("mandate_id", [None])[0]
                )
            }
        if p[3] == "dispatches" and len(p) == 5 and method == "GET":
            return 200, self.repro.get_dispatch(p[4])
        if p[3] == "mandates":
            if len(p) == 4 and method == "POST":
                return self.repro.create_mandate(self._read_json())
            if len(p) == 4 and method == "GET":
                return 200, {
                    "mandates": self.repro.list_mandates(
                        board_id=q.get("board_id", [None])[0]
                    )
                }
            mandate_id = p[4]
            if len(p) == 5 and method == "GET":
                return 200, {"mandate": self.repro.get_mandate(mandate_id)}
            if len(p) == 6 and p[5] == "dispatches" and method == "POST":
                return self.repro.dispatch_mandate(mandate_id, self._read_json())
            if len(p) == 6 and p[5] == "dispatches" and method == "GET":
                return 200, {
                    "mandate_id": mandate_id,
                    "dispatches": self.repro.list_dispatches(mandate_id=mandate_id),
                }
            if len(p) == 6 and p[5] == "trace" and method == "GET":
                return 200, self.repro.get_mandate_trace(mandate_id)
            if len(p) == 6 and p[5] == "events" and method == "GET":
                return 200, {
                    "mandate_id": mandate_id,
                    "events": self.repro.mandate_events(mandate_id),
                }
        return None

    # -------------------------------------------------------------- defense

    def _defense_route(
        self, method: str, p: list[str], q: dict[str, list[str]]
    ) -> tuple[int, Any] | None:
        """On-site defense scheduling endpoints.

        Returns ``None`` when the path is not part of this sub-router.
        """
        # Team-facing: query one's own attendance notifications.
        if p == ["api", "team", "defense", "notifications"] and method == "GET":
            return 200, self.defense.team_notifications(self._bearer_token())

        if len(p) < 4 or p[0] != "api" or p[1] != "admin" or p[2] != "defense":
            return None
        self._require_admin()

        # Collection-level endpoints.
        if p[3] == "events" and len(p) == 4:
            if method == "POST":
                return 201, {"event": self.defense.create_event(self._read_json())}
            if method == "GET":
                return 200, {"events": self.defense.list_events()}
        if p[3] == "occupancies":
            if len(p) == 4 and method == "POST":
                return 201, self.defense.occupy_slots(self._read_json())
            if len(p) == 5 and p[4] == "release" and method == "POST":
                return 200, self.defense.release_slots(self._read_json())

        # Event-scoped endpoints: /api/admin/defense/events/{event_id}/...
        if p[3] == "events" and len(p) >= 5:
            event_id = p[4]
            if len(p) == 5 and method == "GET":
                return 200, {"event": self.defense.get_event(event_id)}
            if len(p) == 6:
                action = p[5]
                if action == "slots" and method == "PUT":
                    return 200, self.defense.replace_slots(event_id, self._read_json())
                if action == "team-slots" and method == "PUT":
                    return 200, self.defense.replace_team_slots(event_id, self._read_json())
                if action == "team-slots" and method == "GET":
                    return 200, self.defense.list_team_slots(event_id)
                if action == "combinations" and method == "POST":
                    return 201, self.defense.add_combo(event_id, self._read_json())
                if action == "occupancies" and method == "GET":
                    active_only = q.get("active_only", ["false"])[0] == "true"
                    return 200, {
                        "event_id": event_id,
                        "occupancies": self.defense.list_occupancies(
                            event_id, active_only=active_only
                        ),
                    }
                if action == "activate" and method == "POST":
                    return 200, {"event": self.defense.activate(event_id)}
                if action == "confirm-first" and method == "POST":
                    return 201, self.defense.confirm_first_batch(event_id, self._read_json())
                if action == "confirm-second" and method == "POST":
                    return 201, self.defense.confirm_second_batch(event_id, self._read_json())
                if action == "notifications" and method == "GET":
                    return 200, self.defense.list_notifications(event_id)
                if action == "log" and method == "GET":
                    return 200, self.defense.event_log(event_id)
        return None

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._send_json(204, {})

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def do_PUT(self) -> None:  # noqa: N802
        self._dispatch("PUT")

    # --------------------------------------------------------------- routing

    def _dispatch(self, method: str) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        if len(path) > 1:
            path = path.rstrip("/")
        parts = [segment for segment in path.split("/") if segment]
        query = parse_qs(parsed.query, keep_blank_values=True)
        try:
            status, payload = self._route(method, parts, query)
            self._send_json(status, payload)
        except ApiError as exc:
            self._send_json(exc.status, exc.to_dict())
        except Exception as exc:  # pragma: no cover - defensive server boundary
            LOGGER.exception("Unhandled request error")
            self._send_json(
                500,
                {
                    "error": {
                        "code": "internal_error",
                        "message": "Internal server error",
                        "details": {"exception": type(exc).__name__},
                    }
                },
            )

    def _route(self, method: str, p: list[str], q: dict[str, list[str]]) -> tuple[int, Any]:
        # Independent reproduction commissions (admin organizer + lab clients).
        repro = self._repro_route(method, p, q)
        if repro is not None:
            return repro

        # On-site defense scheduling (admin organizer + team notifications).
        defense = self._defense_route(method, p, q)
        if defense is not None:
            return defense

        # Health and API index.
        if method == "GET" and p == ["health"]:
            return 200, {"status": "ok", "service": "rs-challenge", "time": utc_now()}
        if method == "GET" and p == ["api"]:
            return 200, API_INDEX

        # Public round reads.
        if method == "GET" and p == ["api", "rounds"]:
            return 200, {"rounds": self.service.list_rounds()}

        if len(p) >= 3 and p[0] == "api" and p[1] == "rounds":
            round_id = p[2]
            if len(p) == 3 and method == "GET":
                return 200, self.service.get_round(round_id)
            if len(p) == 4 and p[3] == "manifest" and method == "GET":
                rnd = self.service.get_round(round_id)
                return 200, {
                    "round_id": rnd["round_id"],
                    "title": rnd["title"],
                    "kind": rnd["kind"],
                    "status": rnd["status"],
                    "manifest": rnd["manifest"],
                    "allowed_labels": rnd["allowed_labels"],
                    "feature_fields": rnd["feature_fields"],
                    "deadline": rnd["deadline"],
                    "source_board_id": rnd["source_board_id"],
                    "eligible_team_ids": rnd["eligible_team_ids"],
                }
            if len(p) == 4 and p[3] == "public-materials" and method == "GET":
                return 200, self.service.public_materials(round_id)
            if len(p) == 4 and p[3] == "predictions" and method == "POST":
                team = self._require_team()
                body = self._read_json()
                result = self.service.submit_prediction(round_id, team["team_id"], body)
                return 201, result
            if len(p) == 5 and p[3] == "predictions" and p[4] == "me" and method == "GET":
                team = self._require_team()
                current = self.service.current_prediction(round_id, team["team_id"])
                if current is None:
                    raise ApiError(404, "NO_CURRENT_PREDICTION", "This team has no accepted prediction in the round")
                return 200, current
            if len(p) == 4 and p[3] == "exposure-reports" and method == "POST":
                team = self._require_team()
                body = self._read_json()
                return 201, self.service.add_exposure_report(round_id, team["team_id"], body)
            if len(p) == 5 and p[3] == "exposure-reports" and p[4] == "me" and method == "GET":
                team = self._require_team()
                return 200, {
                    "round_id": round_id,
                    "reports": self.service.list_exposure_reports(round_id, team["team_id"]),
                }
            if len(p) == 5 and p[3] == "freeze" and method == "POST":
                self._require_admin()
                body = self._read_json()
                board = self.service.freeze_board(
                    round_id,
                    actor_id="admin",
                    note=body.get("note") if isinstance(body, dict) else None,
                )
                return 201, {"board": board}
            if len(p) == 5 and p[3] == "publish" and method == "POST":
                self._require_admin()
                body = self._read_json()
                board = self.service.freeze_board(
                    round_id,
                    actor_id="admin",
                    note=body.get("note") if isinstance(body, dict) else None,
                )
                published = self.service.publish_board(board["board_id"], actor_id="admin")
                return 200, {"freeze_version": board, "board": published}
            if len(p) == 5 and p[3] == "boards" and method == "GET":
                self._require_admin()
                return 200, {"round_id": round_id, "boards": self.service.list_boards_for_round(round_id)}

        # Admin round creation.
        if method == "POST" and p == ["api", "admin", "rounds"]:
            self._require_admin()
            body = self._read_json()
            return 201, {"round": self.service.create_round(body)}

        # Admin round lifecycle and version listing.
        if len(p) == 5 and p[0:3] == ["api", "admin", "rounds"]:
            admin_round_id = p[3]
            admin_action = p[4]
            if admin_action == "freeze" and method == "POST":
                self._require_admin()
                body = self._read_json()
                board = self.service.freeze_board(
                    admin_round_id,
                    actor_id="admin",
                    note=body.get("note") if isinstance(body, dict) else None,
                )
                return 201, {"board": board}
            if admin_action == "publish" and method == "POST":
                self._require_admin()
                body = self._read_json()
                board = self.service.freeze_board(
                    admin_round_id,
                    actor_id="admin",
                    note=body.get("note") if isinstance(body, dict) else None,
                )
                published = self.service.publish_board(board["board_id"], actor_id="admin")
                return 200, {"freeze_version": board, "board": published}
            if admin_action == "boards" and method == "GET":
                self._require_admin()
                return 200, {
                    "round_id": admin_round_id,
                    "boards": self.service.list_boards_for_round(admin_round_id),
                }

        # Admin teams.
        if method == "POST" and p == ["api", "admin", "teams"]:
            self._require_admin()
            body = self._read_json()
            if not isinstance(body, dict):
                raise ApiError(400, "INVALID_REQUEST", "Team creation payload must be an object")
            team = self.service.create_team(
                str(body.get("team_id", "")),
                str(body.get("name", "")),
                body.get("token") if isinstance(body.get("token"), str) else None,
            )
            return 201, {"team": team}
        if method == "GET" and p == ["api", "admin", "teams"]:
            self._require_admin()
            return 200, {"teams": self.service.list_teams()}

        # Sample attribution administration.
        if method == "GET" and p == ["api", "admin", "samples"]:
            self._require_admin()
            round_id = q.get("round_id", [None])[0]
            return 200, {"samples": self.service.list_samples(round_id)}
        if method == "POST" and p == ["api", "admin", "sample-attributions"]:
            self._require_admin()
            body = self._read_json()
            if not isinstance(body, dict):
                raise ApiError(400, "INVALID_REQUEST", "Attribution payload must be an object")
            result = self.service.apply_attribution_changes(
                body.get("changes", []),
                reason=body.get("reason"),
                actor_id=str(body.get("actor_id", "admin")),
                batch_id=body.get("batch_id") if isinstance(body.get("batch_id"), str) else None,
            )
            return 200, result
        if len(p) == 5 and p[0:3] == ["api", "admin", "samples"] and p[4] == "events" and method == "GET":
            self._require_admin()
            return 200, {"sample_id": p[3], "events": self.service.sample_events(p[3])}
        if len(p) == 4 and p[0:3] == ["api", "admin", "samples"] and method == "PUT":
            self._require_admin()
            body = self._read_json()
            return 200, self.service.upsert_sample(p[3], body, actor_id="admin")

        # Admin exposure reports listing.
        if len(p) == 5 and p[0:3] == ["api", "admin", "rounds"] and p[4] == "exposure-reports" and method == "GET":
            self._require_admin()
            return 200, {"reports": self.service.list_exposure_reports(p[3])}

        # Administrator-prefixed board reads/actions (the same actions are also
        # available under /api/boards/{id}/... with an admin bearer token).
        if len(p) == 4 and p[0:3] == ["api", "admin", "boards"] and method == "GET":
            self._require_admin()
            return 200, {
                "viewer": "admin",
                "board": self.service.get_board(p[3], include_predictions=True),
            }
        if len(p) == 5 and p[0:3] == ["api", "admin", "boards"]:
            admin_board_id = p[3]
            admin_board_action = p[4]
            if admin_board_action == "publish" and method == "POST":
                self._require_admin()
                return 200, {"board": self.service.publish_board(admin_board_id)}
            if admin_board_action == "unseal" and method == "POST":
                self._require_admin()
                return 200, {"board": self.service.unseal_board(admin_board_id)}
            if admin_board_action == "invalidate" and method == "POST":
                self._require_admin()
                body = self._read_json()
                return 201, self.service.invalidate_board_and_create_makeup(
                    admin_board_id, body
                )
            if admin_board_action == "trace" and method == "GET":
                self._require_admin()
                return 200, self.service.get_trace(admin_board_id)
            if admin_board_action == "labels" and method == "GET":
                self._require_admin()
                return 200, self.service.get_board_labels(admin_board_id)

        # Board-level routes.
        if len(p) >= 3 and p[0] == "api" and p[1] == "boards":
            board_id = p[2]
            if len(p) == 3 and method == "GET":
                admin_token = self._bearer_token()
                if self.service.verify_admin_token(admin_token):
                    board = self.service.get_board(board_id, include_predictions=True)
                    return 200, {"viewer": "admin", "board": board}
                board = self.service.get_board(board_id, include_predictions=False)
                if board["status"] not in ("published", "invalidated"):
                    # Do not reveal unpublished score existence to ordinary callers.
                    raise ApiError(404, "BOARD_NOT_FOUND", f"board {board_id} was not found")
                return 200, {"viewer": "public", "board": public_board_view(board)}

            if len(p) == 4 and p[3] == "my-result" and method == "GET":
                team = self._require_team()
                return 200, self.service.get_my_board_result(board_id, team["team_id"])

            if len(p) == 4 and p[3] == "labels" and method == "GET":
                team = self._require_team()  # noqa: F841 - authentication required
                labels = self.service.get_board_labels(board_id)
                if not labels.get("labels_unsealed_at"):
                    raise ApiError(
                        403,
                        "LABELS_SEALED",
                        "True labels are sealed until an evaluator explicitly unseals this board",
                    )
                return 200, labels

            if len(p) == 4 and p[3] == "publish" and method == "POST":
                self._require_admin()
                return 200, {"board": self.service.publish_board(board_id)}

            if len(p) == 4 and p[3] == "unseal" and method == "POST":
                self._require_admin()
                return 200, {"board": self.service.unseal_board(board_id)}

            if len(p) == 4 and p[3] == "invalidate" and method == "POST":
                self._require_admin()
                body = self._read_json()
                result = self.service.invalidate_board_and_create_makeup(board_id, body)
                return 201, result

            if len(p) == 4 and p[3] == "trace" and method == "GET":
                self._require_admin()
                return 200, self.service.get_trace(board_id)

            if len(p) == 4 and p[3] == "labels" and method == "GET":
                self._require_admin()
                return 200, self.service.get_board_labels(board_id)

        # Admin board labels route is under /api/admin/boards, handled below.
        if len(p) == 5 and p[0:3] == ["api", "admin", "boards"] and p[4] == "labels" and method == "GET":
            self._require_admin()
            return 200, self.service.get_board_labels(p[3])
        if len(p) == 5 and p[0:3] == ["api", "admin", "boards"] and p[4] == "trace" and method == "GET":
            self._require_admin()
            return 200, self.service.get_trace(p[3])

        raise ApiError(404, "ROUTE_NOT_FOUND", f"No API route for {method} {self.path}")


def create_server(
    db_path: str,
    host: str = "127.0.0.1",
    port: int = 8000,
    *,
    admin_token: str | None = None,
    service: ChallengeService | None = None,
    repro: ReproductionService | None = None,
    defense: DefenseService | None = None,
) -> ThreadingHTTPServer:
    """Create a configured HTTP server without starting it."""

    svc = service or ChallengeService(db_path, admin_token=admin_token)
    repro_svc = repro or ReproductionService(
        db_path, admin_token=admin_token or svc.admin_token
    )
    defense_svc = defense or DefenseService(
        db_path, admin_token=admin_token or svc.admin_token
    )

    class ConfiguredHandler(ChallengeHTTPHandler):
        pass

    ConfiguredHandler.service = svc  # type: ignore[attr-defined]
    ConfiguredHandler.repro = repro_svc  # type: ignore[attr-defined]
    ConfiguredHandler.defense = defense_svc  # type: ignore[attr-defined]
    httpd = ThreadingHTTPServer((host, port), ConfiguredHandler)
    httpd.daemon_threads = True
    return httpd


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Run the RS challenge HTTP backend")
    parser.add_argument("--db", default=os.environ.get("RS_DB", "data/challenge.db"))
    parser.add_argument("--host", default=os.environ.get("RS_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("RS_PORT", "8000")))
    parser.add_argument(
        "--admin-token",
        default=os.environ.get("RS_ADMIN_TOKEN", "rs-admin-dev-token"),
        help="Administrator bearer token (override for anything beyond local reproduction)",
    )
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    httpd = create_server(args.db, args.host, args.port, admin_token=args.admin_token)
    LOGGER.info("RS challenge backend listening on http://%s:%s (db=%s)", args.host, args.port, args.db)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        LOGGER.info("Shutting down")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
