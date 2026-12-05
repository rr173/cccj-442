"""Independent reproduction commissions for external laboratories.

This module implements the organizer-facing commission workflow that sits
beside the original challenge backend:

* laboratories are independent identities, each registered to one school;
* one shared machine-minute budget covers every commission;
* a mandate (委托) pins a published board, a ranked team on that board and a
  materials version; the board's saved submission is the comparison baseline;
* each mandate may have exactly one *live* dispatch at a time, and every
  dispatch reserves the mandate's full per-dispatch machine-minute cap;
* the receiving lab can settle a dispatch exactly once, charging the actual
  elapsed minutes and releasing the unused reservation;
* a usable on-time complete prediction is compared with the baseline over the
  publicly listed target IDs.  One mismatch concludes ``not_reproduced``;
  two matching reports from two distinct schools conclude ``reproduced``;
* a late report is still charged but its prediction is ignored, and an
  invalidated board stops new mandates/dispatches and new predictions while
  still accepting machine-time settlements for old dispatches.

All state is in SQLite, so accounting and queries survive a restart.  Write
endpoints are serialized with a service lock plus ``BEGIN IMMEDIATE`` and
support retry-safe idempotency keys.
"""

from __future__ import annotations

import hmac
import os
import re
from typing import Any

from .db import (
    canonical_json,
    connect,
    hash_token,
    init_db,
    json_dumps,
    json_loads,
    normalize_time,
    uid,
    utc_now,
)
from .errors import ApiError
from .locks import lock_for
from .service import json_equal, validate_prediction_payload

ID_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,119}$")
REQUEST_KEY_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.:/@-]{0,199}$")


def _minutes(value: Any, field: str, *, allow_zero: bool, maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ApiError(400, "INVALID_MINUTES", f"{field} must be an integer number of minutes")
    if value < 0 or (value == 0 and not allow_zero):
        raise ApiError(400, "INVALID_MINUTES", f"{field} must be a positive integer")
    if maximum is not None and value > maximum:
        raise ApiError(
            400,
            "MINUTES_EXCEED_DISPATCH_CAP",
            f"{field} may not exceed the dispatch's reserved cap",
            {"value": value, "maximum": maximum},
        )
    return value


def _text(value: Any, field: str, *, max_length: int = 200) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ApiError(400, "INVALID_REQUEST", f"{field} must be a non-empty string")
    text = value.strip()
    if len(text) > max_length:
        raise ApiError(400, "INVALID_REQUEST", f"{field} is too long")
    return text


class ReproductionService:
    """Thread-safe façade for labs, budget, mandates, dispatches and reports."""

    def __init__(self, db_path: str, admin_token: str | None = None) -> None:
        self.db_path = os.path.abspath(db_path)
        self.admin_token = admin_token or os.environ.get(
            "RS_ADMIN_TOKEN", "rs-admin-dev-token"
        )
        self.lock = lock_for(self.db_path)
        init_db(self.db_path)

    # ------------------------------------------------------------------ auth

    def verify_admin_token(self, token: str | None) -> bool:
        return bool(token) and hmac.compare_digest(token, self.admin_token)

    def authenticate_lab(self, token: str | None) -> dict[str, Any]:
        if not token:
            raise ApiError(401, "AUTHENTICATION_REQUIRED", "Laboratory bearer token is required")
        conn = connect(self.db_path)
        try:
            row = conn.execute(
                """
                SELECT l.lab_id, l.name, l.school_id, s.name AS school_name, l.created_at
                FROM laboratories l
                JOIN lab_schools s ON s.school_id = l.school_id
                WHERE l.token_hash = ?
                """,
                (hash_token(token),),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            raise ApiError(401, "INVALID_LAB_TOKEN", "Laboratory token is unknown")
        return dict(row)

    # ----------------------------------------------------- schools / labs

    def create_school(self, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ApiError(400, "INVALID_REQUEST", "Request body must be a JSON object")
        school_id = payload.get("school_id")
        if not isinstance(school_id, str) or not ID_RE.match(school_id):
            raise ApiError(400, "INVALID_SCHOOL_ID", "school_id must be 1-120 URL-safe characters")
        name = _text(payload.get("name"), "school name", max_length=200)
        now = utc_now()
        with self.lock:
            conn = connect(self.db_path)
            try:
                conn.execute("BEGIN IMMEDIATE")
                if conn.execute(
                    "SELECT 1 FROM lab_schools WHERE school_id = ?", (school_id,)
                ).fetchone():
                    raise ApiError(
                        409, "SCHOOL_ALREADY_EXISTS", "school_id is already registered"
                    )
                conn.execute(
                    "INSERT INTO lab_schools(school_id, name, created_at) VALUES (?, ?, ?)",
                    (school_id, name, now),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return {"school_id": school_id, "name": name, "created_at": now}

    def list_schools(self) -> list[dict[str, Any]]:
        conn = connect(self.db_path)
        try:
            rows = conn.execute(
                "SELECT school_id, name, created_at FROM lab_schools ORDER BY school_id"
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def create_lab(self, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ApiError(400, "INVALID_REQUEST", "Request body must be a JSON object")
        lab_id = payload.get("lab_id")
        if not isinstance(lab_id, str) or not ID_RE.match(lab_id):
            raise ApiError(400, "INVALID_LAB_ID", "lab_id must be 1-120 URL-safe characters")
        school_id = _text(payload.get("school_id"), "school_id", max_length=120)
        name = _text(payload.get("name"), "laboratory name", max_length=200)
        token = payload.get("token")
        if token is not None and (not isinstance(token, str) or not token.strip()):
            raise ApiError(400, "INVALID_REQUEST", "token must be a non-empty string")
        token = token.strip() if isinstance(token, str) else f"lab-{lab_id}-{uid('tok')[-12:]}"
        now = utc_now()
        with self.lock:
            conn = connect(self.db_path)
            try:
                conn.execute("BEGIN IMMEDIATE")
                if conn.execute(
                    "SELECT 1 FROM lab_schools WHERE school_id = ?", (school_id,)
                ).fetchone() is None:
                    raise ApiError(
                        404, "SCHOOL_NOT_FOUND", f"school {school_id} is not registered"
                    )
                if conn.execute(
                    "SELECT 1 FROM laboratories WHERE lab_id = ?", (lab_id,)
                ).fetchone():
                    raise ApiError(
                        409, "LAB_ALREADY_EXISTS", "lab_id is already registered"
                    )
                if conn.execute(
                    "SELECT 1 FROM laboratories WHERE token_hash = ?", (hash_token(token),)
                ).fetchone():
                    raise ApiError(
                        409, "LAB_TOKEN_ALREADY_EXISTS", "That laboratory token is already used"
                    )
                conn.execute(
                    """
                    INSERT INTO laboratories(lab_id, school_id, name, token_hash, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (lab_id, school_id, name, hash_token(token), now),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return {
            "lab_id": lab_id,
            "school_id": school_id,
            "name": name,
            "token": token,
            "created_at": now,
        }

    def list_labs(self) -> list[dict[str, Any]]:
        conn = connect(self.db_path)
        try:
            rows = conn.execute(
                """
                SELECT l.lab_id, l.name, l.school_id, s.name AS school_name, l.created_at
                FROM laboratories l
                JOIN lab_schools s ON s.school_id = l.school_id
                ORDER BY l.lab_id
                """
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    # --------------------------------------------------------------- budget

    def set_budget(self, payload: Any) -> tuple[int, dict[str, Any]]:
        if not isinstance(payload, dict):
            raise ApiError(400, "INVALID_REQUEST", "Request body must be a JSON object")
        total = _minutes(
            payload.get("total_minutes"), "total_minutes", allow_zero=True
        )
        now = utc_now()
        with self.lock:
            conn = connect(self.db_path)
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM reproduction_budget WHERE budget_id = 'default'"
                ).fetchone()
                if row is None:
                    conn.execute(
                        """
                        INSERT INTO reproduction_budget(
                            budget_id, total_minutes, spent_minutes, configured_at, updated_at
                        ) VALUES ('default', ?, 0, ?, ?)
                        """,
                        (total, now, now),
                    )
                else:
                    reserved = self._reserved_conn(conn)
                    if total < row["spent_minutes"] + reserved:
                        raise ApiError(
                            409,
                            "BUDGET_BELOW_COMMITTED",
                            "The new total cannot cover already spent minutes plus outstanding reservations",
                            {
                                "requested_total_minutes": total,
                                "spent_minutes": row["spent_minutes"],
                                "reserved_minutes": reserved,
                            },
                        )
                    conn.execute(
                        "UPDATE reproduction_budget SET total_minutes = ?, updated_at = ? "
                        "WHERE budget_id = 'default'",
                        (total, now),
                    )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return 200, self.budget_summary()

    @staticmethod
    def _reserved_conn(conn: Any) -> int:
        row = conn.execute(
            "SELECT COALESCE(SUM(reserved_minutes), 0) FROM reproduction_dispatches "
            "WHERE status = 'open'"
        ).fetchone()
        return int(row[0])

    def budget_summary(self) -> dict[str, Any]:
        conn = connect(self.db_path)
        try:
            budget = conn.execute(
                "SELECT * FROM reproduction_budget WHERE budget_id = 'default'"
            ).fetchone()
            reserved_rows = conn.execute(
                """
                SELECT d.*, m.team_id, m.board_id, l.school_id
                FROM reproduction_dispatches d
                JOIN reproduction_mandates m ON m.mandate_id = d.mandate_id
                JOIN laboratories l ON l.lab_id = d.lab_id
                WHERE d.status = 'open'
                ORDER BY d.issued_at, d.dispatch_id
                """
            ).fetchall()
            consumed_rows = conn.execute(
                """
                SELECT r.report_id, r.dispatch_id, r.mandate_id, r.lab_id, r.school_id,
                       r.elapsed_minutes, r.reported_at, r.on_time, r.prediction_usable
                FROM reproduction_reports r
                ORDER BY r.reported_at, r.report_id
                """
            ).fetchall()
        finally:
            conn.close()

        reservations = [
            {
                "dispatch_id": row["dispatch_id"],
                "mandate_id": row["mandate_id"],
                "board_id": row["board_id"],
                "team_id": row["team_id"],
                "lab_id": row["lab_id"],
                "school_id": row["school_id"],
                "reserved_minutes": row["reserved_minutes"],
                "issued_at": row["issued_at"],
                "deadline": row["deadline"],
                "expired_unreported": row["deadline"] < utc_now(),
            }
            for row in reserved_rows
        ]
        consumptions = [dict(row) for row in consumed_rows]
        if budget is None:
            return {
                "configured": False,
                "total_minutes": None,
                "spent_minutes": 0,
                "reserved_minutes": sum(x["reserved_minutes"] for x in reservations),
                "available_minutes": None,
                "reservations": reservations,
                "consumptions": consumptions,
            }
        spent = int(budget["spent_minutes"])
        reserved = sum(x["reserved_minutes"] for x in reservations)
        return {
            "configured": True,
            "total_minutes": budget["total_minutes"],
            "spent_minutes": spent,
            "reserved_minutes": reserved,
            "available_minutes": int(budget["total_minutes"]) - spent - reserved,
            "configured_at": budget["configured_at"],
            "updated_at": budget["updated_at"],
            "reservations": reservations,
            "consumptions": consumptions,
        }

    # -------------------------------------------------------- idempotency

    @staticmethod
    def _idempotency_digest(payload: Any) -> str:
        clean = dict(payload) if isinstance(payload, dict) else payload
        if isinstance(clean, dict):
            clean.pop("request_id", None)
        return canonical_json(clean)

    @staticmethod
    def _idempotency_lookup(
        conn: Any,
        actor_kind: str,
        actor_id: str,
        action: str,
        request_key: str,
        digest: str,
    ) -> tuple[int, Any] | None:
        row = conn.execute(
            """
            SELECT * FROM reproduction_idempotency
            WHERE actor_kind = ? AND actor_id = ? AND action = ? AND request_key = ?
            """,
            (actor_kind, actor_id, action, request_key),
        ).fetchone()
        if row is None:
            return None
        if row["request_hash"] != digest:
            raise ApiError(
                409,
                "IDEMPOTENCY_KEY_REUSED",
                "This request key was already used with different request content",
                {"request_key": request_key},
            )
        return row["response_status"], json_loads(row["response_json"])

    @staticmethod
    def _idempotency_store(
        conn: Any,
        actor_kind: str,
        actor_id: str,
        action: str,
        request_key: str,
        digest: str,
        status: int,
        response: Any,
        now: str,
    ) -> None:
        conn.execute(
            """
            INSERT INTO reproduction_idempotency(
                actor_kind, actor_id, action, request_key, request_hash,
                response_status, response_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                actor_kind,
                actor_id,
                action,
                request_key,
                digest,
                status,
                json_dumps(response),
                now,
            ),
        )

    @staticmethod
    def _request_key_of(payload: dict[str, Any]) -> str | None:
        key = payload.get("request_id")
        if key is None:
            return None
        if not isinstance(key, str) or not REQUEST_KEY_RE.match(key.strip()):
            raise ApiError(
                400,
                "INVALID_REQUEST_ID",
                "request_id must be 1-200 URL-safe characters",
            )
        return key.strip()

    # --------------------------------------------------------- event helper

    @staticmethod
    def _event(
        conn: Any,
        event_type: str,
        *,
        mandate_id: str | None,
        dispatch_id: str | None,
        payload: Any,
        now: str,
    ) -> None:
        conn.execute(
            """
            INSERT INTO reproduction_events(
                mandate_id, dispatch_id, event_type, payload_json, created_at
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (
                mandate_id,
                dispatch_id,
                event_type,
                json_dumps(payload) if payload is not None else None,
                now,
            ),
        )

    # ---------------------------------------------------------- board state

    @staticmethod
    def _board_row_conn(conn: Any, board_id: str) -> Any:
        row = conn.execute(
            "SELECT * FROM board_versions WHERE board_id = ?", (board_id,)
        ).fetchone()
        if row is None:
            raise ApiError(404, "BOARD_NOT_FOUND", f"board {board_id} was not found")
        return row

    @staticmethod
    def _require_published_board(board_row: Any, *, action: str) -> None:
        if board_row["status"] == "invalidated":
            raise ApiError(
                409,
                "BOARD_INVALIDATED",
                f"The board is invalidated; {action} against it is no longer allowed",
                {"board_id": board_row["board_id"], "invalidated_at": board_row["invalidated_at"]},
            )
        if board_row["status"] != "published":
            raise ApiError(
                409,
                "BOARD_NOT_PUBLISHED",
                "Only a published, valid board can be used for reproduction mandates",
                {"board_id": board_row["board_id"], "board_status": board_row["status"]},
            )

    @staticmethod
    def _public_materials_conn(conn: Any, round_row: Any) -> dict[str, Any]:
        training_ids = json_loads(round_row["training_sample_ids_json"]) or []
        training_samples: list[dict[str, Any]] = []
        if training_ids:
            placeholders = ",".join("?" for _ in training_ids)
            rows = conn.execute(
                f"SELECT * FROM samples WHERE sample_id IN ({placeholders})", training_ids
            ).fetchall()
            by_id = {row["sample_id"]: row for row in rows}
            for sid in training_ids:
                sample = by_id.get(sid)
                if sample is None:
                    continue
                training_samples.append(
                    {
                        "sample_id": sid,
                        "features": json_loads(sample["features_json"]) or {},
                        "label": json_loads(sample["true_label_json"]),
                        "attribution": sample["attribution"],
                    }
                )
        return {
            "round_id": round_row["round_id"],
            "title": round_row["title"],
            "feature_fields": json_loads(round_row["feature_fields_json"]),
            "training_samples": training_samples,
        }

    # -------------------------------------------------------------- mandates

    def create_mandate(self, payload: Any) -> tuple[int, dict[str, Any]]:
        if not isinstance(payload, dict):
            raise ApiError(400, "INVALID_REQUEST", "Request body must be a JSON object")
        request_key = self._request_key_of(payload)
        digest = self._idempotency_digest(payload)
        board_id = _text(payload.get("board_id"), "board_id", max_length=120)
        team_id = _text(payload.get("team_id"), "team_id", max_length=120)
        materials_version = _text(
            payload.get("materials_version"), "materials_version", max_length=200
        )
        cap = _minutes(
            payload.get("per_dispatch_cap_minutes"), "per_dispatch_cap_minutes",
            allow_zero=False,
        )
        materials = payload.get("materials")
        if materials is not None and not isinstance(materials, dict):
            raise ApiError(400, "INVALID_MATERIALS", "materials must be a JSON object")

        now = utc_now()
        with self.lock:
            conn = connect(self.db_path)
            try:
                conn.execute("BEGIN IMMEDIATE")
                # Capture the effective server processing time inside the
                # write transaction so concurrent outcomes have a total order.
                now = utc_now()
                if request_key:
                    cached = self._idempotency_lookup(
                        conn, "admin", "admin", "create_mandate", request_key, digest
                    )
                    if cached is not None:
                        conn.commit()
                        return cached

                board = self._board_row_conn(conn, board_id)
                self._require_published_board(board, action="opening a mandate")
                if self._budget_row_conn(conn) is None:
                    raise ApiError(
                        409,
                        "BUDGET_NOT_CONFIGURED",
                        "Set the shared reproduction machine-minute budget before opening mandates",
                    )
                score = conn.execute(
                    "SELECT * FROM board_scores WHERE board_id = ? AND team_id = ?",
                    (board_id, team_id),
                ).fetchone()
                if score is None:
                    raise ApiError(
                        404,
                        "TEAM_NOT_ON_BOARD",
                        "The requested team has no saved submission on this board",
                        {"board_id": board_id, "team_id": team_id},
                    )
                duplicate = conn.execute(
                    """
                    SELECT mandate_id FROM reproduction_mandates
                    WHERE board_id = ? AND team_id = ? AND materials_version = ?
                    """,
                    (board_id, team_id, materials_version),
                ).fetchone()
                if duplicate:
                    raise ApiError(
                        409,
                        "MANDATE_ALREADY_EXISTS",
                        "A mandate already exists for this board, team and materials version",
                        {"mandate_id": duplicate["mandate_id"]},
                    )

                target_ids = json_loads(board["common_sample_ids_json"])
                if not target_ids:
                    raise ApiError(
                        409,
                        "BOARD_NOT_USABLE",
                        "The board has no public target list to reproduce against",
                    )
                snapshot = json_loads(score["prediction_snapshot_json"])
                missing = [sid for sid in target_ids if sid not in snapshot]
                if missing:
                    raise ApiError(
                        500,
                        "BOARD_SNAPSHOT_INCOMPLETE",
                        "The saved board submission lacks one or more target IDs",
                        {"missing": missing},
                    )
                comparison_basis = {sid: snapshot[sid] for sid in target_ids}

                round_row = conn.execute(
                    "SELECT * FROM rounds WHERE round_id = ?", (board["round_id"],)
                ).fetchone()
                if round_row is None:
                    raise ApiError(500, "ROUND_MISSING", "The board round is missing")
                materials_snapshot = (
                    materials
                    if materials is not None
                    else self._public_materials_conn(conn, round_row)
                )

                mandate_id = uid("mandate")
                conn.execute(
                    """
                    INSERT INTO reproduction_mandates(
                        mandate_id, board_id, round_id, team_id, materials_version,
                        board_version_no, target_sample_ids_json, comparison_basis_json,
                        allowed_labels_json, manifest_json, materials_json,
                        comparison_submission_id, per_dispatch_cap_minutes, status,
                        created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                    """,
                    (
                        mandate_id,
                        board_id,
                        board["round_id"],
                        team_id,
                        materials_version,
                        board["version_no"],
                        json_dumps(target_ids),
                        json_dumps(comparison_basis),
                        round_row["allowed_labels_json"],
                        round_row["manifest_json"],
                        json_dumps(materials_snapshot),
                        score["submission_id"],
                        cap,
                        now,
                    ),
                )
                self._event(
                    conn,
                    "mandate_created",
                    mandate_id=mandate_id,
                    dispatch_id=None,
                    payload={
                        "board_id": board_id,
                        "team_id": team_id,
                        "materials_version": materials_version,
                        "per_dispatch_cap_minutes": cap,
                        "comparison_submission_id": score["submission_id"],
                        "target_sample_ids": target_ids,
                    },
                    now=now,
                )
                result = {"mandate": self._mandate_detail_conn(conn, mandate_id)}
                if request_key:
                    self._idempotency_store(
                        conn, "admin", "admin", "create_mandate", request_key, digest,
                        201, result, now,
                    )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return 201, result

    @staticmethod
    def _budget_row_conn(conn: Any) -> Any:
        return conn.execute(
            "SELECT * FROM reproduction_budget WHERE budget_id = 'default'"
        ).fetchone()

    def _mandate_detail_conn(self, conn: Any, mandate_id: str) -> dict[str, Any]:
        row = conn.execute(
            "SELECT * FROM reproduction_mandates WHERE mandate_id = ?", (mandate_id,)
        ).fetchone()
        if row is None:
            raise ApiError(404, "MANDATE_NOT_FOUND", f"mandate {mandate_id} was not found")
        board = conn.execute(
            "SELECT board_id, status, published_at, invalidated_at, invalid_reason "
            "FROM board_versions WHERE board_id = ?",
            (row["board_id"],),
        ).fetchone()
        dispatches = conn.execute(
            """
            SELECT d.*, l.school_id, l.name AS lab_name
            FROM reproduction_dispatches d
            JOIN laboratories l ON l.lab_id = d.lab_id
            WHERE d.mandate_id = ?
            ORDER BY d.issued_at, d.dispatch_id
            """,
            (mandate_id,),
        ).fetchall()
        reports = conn.execute(
            """
            SELECT r.* FROM reproduction_reports r
            WHERE r.mandate_id = ?
            ORDER BY r.reported_at, r.report_id
            """,
            (mandate_id,),
        ).fetchall()
        return {
            "mandate_id": row["mandate_id"],
            "board_id": row["board_id"],
            "board_status": board["status"] if board else "missing",
            "board_invalidated": bool(
                board and board["status"] == "invalidated"
            ),
            "board_invalidated_at": board["invalidated_at"] if board else None,
            "board_invalid_reason": board["invalid_reason"] if board else None,
            "round_id": row["round_id"],
            "team_id": row["team_id"],
            "materials_version": row["materials_version"],
            "board_version_no": row["board_version_no"],
            "target_sample_ids": json_loads(row["target_sample_ids_json"]),
            "comparison_basis": json_loads(row["comparison_basis_json"]),
            "comparison_submission_id": row["comparison_submission_id"],
            "per_dispatch_cap_minutes": row["per_dispatch_cap_minutes"],
            "status": row["status"],
            "conclusion": json_loads(row["conclusion_json"]) if row["conclusion_json"] else None,
            "concluded_at": row["concluded_at"],
            "created_at": row["created_at"],
            "dispatches": [self._dispatch_dict(d) for d in dispatches],
            "reports": [self._report_dict(r) for r in reports],
        }

    def get_mandate(self, mandate_id: str) -> dict[str, Any]:
        conn = connect(self.db_path)
        try:
            return self._mandate_detail_conn(conn, mandate_id)
        finally:
            conn.close()

    def list_mandates(self, *, board_id: str | None = None) -> list[dict[str, Any]]:
        conn = connect(self.db_path)
        try:
            if board_id:
                rows = conn.execute(
                    "SELECT mandate_id FROM reproduction_mandates WHERE board_id = ? "
                    "ORDER BY created_at, mandate_id",
                    (board_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT mandate_id FROM reproduction_mandates "
                    "ORDER BY created_at, mandate_id"
                ).fetchall()
            return [self._mandate_detail_conn(conn, row["mandate_id"]) for row in rows]
        finally:
            conn.close()

    # ------------------------------------------------------------ dispatches

    @staticmethod
    def _dispatch_dict(row: Any) -> dict[str, Any]:
        return {
            "dispatch_id": row["dispatch_id"],
            "mandate_id": row["mandate_id"],
            "lab_id": row["lab_id"],
            "school_id": row["school_id"] if "school_id" in row.keys() else None,
            "lab_name": row["lab_name"] if "lab_name" in row.keys() else None,
            "issued_at": row["issued_at"],
            "deadline": row["deadline"],
            "reserved_minutes": row["reserved_minutes"],
            "status": row["status"],
            "report_id": row["report_id"],
            "reported_at": row["reported_at"],
            "on_time": None if row["on_time"] is None else bool(row["on_time"]),
            "machine_minutes": row["machine_minutes"],
            "reservation_released_at": row["reservation_released_at"],
            "created_at": row["created_at"],
        }

    @staticmethod
    def _report_dict(row: Any, *, include_predictions: bool = True) -> dict[str, Any]:
        item = {
            "report_id": row["report_id"],
            "dispatch_id": row["dispatch_id"],
            "mandate_id": row["mandate_id"],
            "lab_id": row["lab_id"],
            "school_id": row["school_id"],
            "elapsed_minutes": row["elapsed_minutes"],
            "produced": bool(row["produced"]),
            "reported_at": row["reported_at"],
            "on_time": bool(row["on_time"]),
            "prediction_usable": bool(row["prediction_usable"]),
            "ignored_reason": row["ignored_reason"],
            "counted_for_conclusion": bool(row["counted_for_conclusion"]),
            "matches_baseline": None
            if row["matches_baseline"] is None
            else bool(row["matches_baseline"]),
            "mismatch_sample_ids": json_loads(row["mismatch_sample_ids_json"])
            if row["mismatch_sample_ids_json"]
            else [],
        }
        if include_predictions:
            item["predictions"] = (
                json_loads(row["predictions_json"]) if row["predictions_json"] else None
            )
        return item

    def _parse_dispatch_deadline(self, payload: dict[str, Any]) -> str:
        raw_deadline = payload.get("deadline")
        raw_minutes = payload.get("deadline_minutes")
        if raw_deadline is not None and raw_minutes is not None:
            raise ApiError(
                400,
                "INVALID_DISPATCH_DEADLINE",
                "Provide either deadline or deadline_minutes, not both",
            )
        if raw_minutes is not None:
            minutes = _minutes(raw_minutes, "deadline_minutes", allow_zero=False)
            from datetime import datetime, timedelta, timezone

            deadline = (
                datetime.now(timezone.utc) + timedelta(minutes=minutes)
            ).isoformat(timespec="microseconds").replace("+00:00", "Z")
            return deadline
        if raw_deadline is None:
            raise ApiError(
                400, "INVALID_DISPATCH_DEADLINE", "A dispatch deadline is required"
            )
        try:
            deadline = normalize_time(raw_deadline)
        except (TypeError, ValueError) as exc:
            raise ApiError(
                400, "INVALID_DISPATCH_DEADLINE", f"Invalid ISO-8601 deadline: {exc}"
            ) from exc
        if deadline is None:
            raise ApiError(400, "INVALID_DISPATCH_DEADLINE", "A dispatch deadline is required")
        return deadline

    def dispatch_mandate(self, mandate_id: str, payload: Any) -> tuple[int, dict[str, Any]]:
        if not isinstance(payload, dict):
            raise ApiError(400, "INVALID_REQUEST", "Request body must be a JSON object")
        request_key = self._request_key_of(payload)
        digest = self._idempotency_digest(payload)
        lab_id = _text(payload.get("lab_id"), "lab_id", max_length=120)

        now = utc_now()
        deadline = self._parse_dispatch_deadline(payload)

        with self.lock:
            conn = connect(self.db_path)
            try:
                conn.execute("BEGIN IMMEDIATE")
                now = utc_now()
                # Retry lookup precedes deadline/board/guards: a retried request
                # must return its original result even if time has moved on.
                if request_key:
                    cached = self._idempotency_lookup(
                        conn, "admin", "admin", "dispatch", request_key, digest
                    )
                    if cached is not None:
                        conn.commit()
                        return cached
                if deadline <= now:
                    raise ApiError(
                        400,
                        "DISPATCH_DEADLINE_NOT_FUTURE",
                        "The dispatch deadline must be later than the server processing time",
                        {"deadline": deadline, "server_time": now},
                    )

                mandate = conn.execute(
                    "SELECT * FROM reproduction_mandates WHERE mandate_id = ?",
                    (mandate_id,),
                ).fetchone()
                if mandate is None:
                    raise ApiError(
                        404, "MANDATE_NOT_FOUND", f"mandate {mandate_id} was not found"
                    )
                if mandate["status"] != "pending":
                    raise ApiError(
                        409,
                        "MANDATE_ALREADY_CONCLUDED",
                        "The mandate already has a final reproduction conclusion",
                        {"status": mandate["status"], "conclusion": json_loads(mandate["conclusion_json"])},
                    )
                board = self._board_row_conn(conn, mandate["board_id"])
                self._require_published_board(board, action="dispatching a mandate")

                lab = conn.execute(
                    "SELECT * FROM laboratories WHERE lab_id = ?", (lab_id,)
                ).fetchone()
                if lab is None:
                    raise ApiError(
                        404, "LAB_NOT_FOUND", f"laboratory {lab_id} is not registered"
                    )
                active = conn.execute(
                    """
                    SELECT * FROM reproduction_dispatches
                    WHERE mandate_id = ? AND status = 'open' AND deadline > ?
                    ORDER BY issued_at DESC LIMIT 1
                    """,
                    (mandate_id, now),
                ).fetchone()
                if active is not None:
                    raise ApiError(
                        409,
                        "ACTIVE_DISPATCH_EXISTS",
                        "This mandate already has a live dispatch that may still deliver a result",
                        {
                            "dispatch_id": active["dispatch_id"],
                            "lab_id": active["lab_id"],
                            "deadline": active["deadline"],
                        },
                    )

                budget = self._budget_row_conn(conn)
                if budget is None:
                    raise ApiError(
                        409,
                        "BUDGET_NOT_CONFIGURED",
                        "Set the shared reproduction machine-minute budget before dispatching",
                    )
                reserved = self._reserved_conn(conn)
                available = int(budget["total_minutes"]) - int(budget["spent_minutes"]) - reserved
                cap = mandate["per_dispatch_cap_minutes"]
                if available < cap:
                    raise ApiError(
                        409,
                        "INSUFFICIENT_REPRODUCTION_BUDGET",
                        "The remaining shared budget cannot cover the dispatch reservation",
                        {
                            "available_minutes": available,
                            "required_reservation_minutes": cap,
                            "total_minutes": budget["total_minutes"],
                            "spent_minutes": budget["spent_minutes"],
                            "reserved_minutes": reserved,
                        },
                    )

                dispatch_id = uid("dispatch")
                conn.execute(
                    """
                    INSERT INTO reproduction_dispatches(
                        dispatch_id, mandate_id, lab_id, issued_at, deadline,
                        reserved_minutes, status, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'open', ?)
                    """,
                    (dispatch_id, mandate_id, lab_id, now, deadline, cap, now),
                )
                self._event(
                    conn,
                    "dispatched",
                    mandate_id=mandate_id,
                    dispatch_id=dispatch_id,
                    payload={
                        "lab_id": lab_id,
                        "school_id": lab["school_id"],
                        "deadline": deadline,
                        "reserved_minutes": cap,
                        "available_minutes_after": available - cap,
                    },
                    now=now,
                )
                result = {"dispatch": self._dispatch_detail_conn(conn, dispatch_id)}
                if request_key:
                    self._idempotency_store(
                        conn, "admin", "admin", "dispatch", request_key, digest,
                        201, result, now,
                    )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return 201, result

    def _dispatch_detail_conn(self, conn: Any, dispatch_id: str) -> dict[str, Any]:
        row = conn.execute(
            """
            SELECT d.*, l.school_id, l.name AS lab_name
            FROM reproduction_dispatches d
            JOIN laboratories l ON l.lab_id = d.lab_id
            WHERE d.dispatch_id = ?
            """,
            (dispatch_id,),
        ).fetchone()
        if row is None:
            raise ApiError(404, "DISPATCH_NOT_FOUND", f"dispatch {dispatch_id} was not found")
        item = self._dispatch_dict(row)
        report = conn.execute(
            "SELECT * FROM reproduction_reports WHERE dispatch_id = ?", (dispatch_id,)
        ).fetchone()
        item["report"] = self._report_dict(report) if report else None
        return item

    def list_dispatches(self, *, mandate_id: str | None = None) -> list[dict[str, Any]]:
        conn = connect(self.db_path)
        try:
            if mandate_id:
                rows = conn.execute(
                    """
                    SELECT d.*, l.school_id, l.name AS lab_name
                    FROM reproduction_dispatches d
                    JOIN laboratories l ON l.lab_id = d.lab_id
                    WHERE d.mandate_id = ?
                    ORDER BY d.issued_at, d.dispatch_id
                    """,
                    (mandate_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT d.*, l.school_id, l.name AS lab_name
                    FROM reproduction_dispatches d
                    JOIN laboratories l ON l.lab_id = d.lab_id
                    ORDER BY d.issued_at, d.dispatch_id
                    """
                ).fetchall()
            return [self._dispatch_dict(row) for row in rows]
        finally:
            conn.close()

    def get_dispatch(self, dispatch_id: str) -> dict[str, Any]:
        conn = connect(self.db_path)
        try:
            return self._dispatch_detail_conn(conn, dispatch_id)
        finally:
            conn.close()

    # ----------------------------------------------------------------- lab

    def lab_dispatches(self, lab_id: str) -> list[dict[str, Any]]:
        """Return only the materials and public target list assigned to this lab."""

        conn = connect(self.db_path)
        try:
            rows = conn.execute(
                """
                SELECT d.* FROM reproduction_dispatches d
                WHERE d.lab_id = ?
                ORDER BY d.issued_at, d.dispatch_id
                """,
                (lab_id,),
            ).fetchall()
            return [self._lab_dispatch_view_conn(conn, row) for row in rows]
        finally:
            conn.close()

    def lab_dispatch(self, lab_id: str, dispatch_id: str) -> dict[str, Any]:
        conn = connect(self.db_path)
        try:
            row = conn.execute(
                "SELECT * FROM reproduction_dispatches WHERE dispatch_id = ?",
                (dispatch_id,),
            ).fetchone()
            if row is None:
                raise ApiError(404, "DISPATCH_NOT_FOUND", f"dispatch {dispatch_id} was not found")
            if row["lab_id"] != lab_id:
                raise ApiError(
                    403,
                    "DISPATCH_NOT_ASSIGNED_TO_LAB",
                    "A laboratory may only read the dispatch assigned to it",
                )
            return self._lab_dispatch_view_conn(conn, row)
        finally:
            conn.close()

    def _lab_dispatch_view_conn(self, conn: Any, dispatch: Any) -> dict[str, Any]:
        mandate = conn.execute(
            "SELECT * FROM reproduction_mandates WHERE mandate_id = ?",
            (dispatch["mandate_id"],),
        ).fetchone()
        if mandate is None:
            raise ApiError(404, "MANDATE_NOT_FOUND", "The dispatch mandate is missing")
        board = conn.execute(
            "SELECT status, invalidated_at FROM board_versions WHERE board_id = ?",
            (mandate["board_id"],),
        ).fetchone()
        own_report = conn.execute(
            "SELECT * FROM reproduction_reports WHERE dispatch_id = ?",
            (dispatch["dispatch_id"],),
        ).fetchone()
        # Deliberately no comparison_basis, no true labels, no other labs'
        # reports and no other mandates' materials.
        return {
            "dispatch_id": dispatch["dispatch_id"],
            "status": dispatch["status"],
            "issued_at": dispatch["issued_at"],
            "deadline": dispatch["deadline"],
            "reserved_minutes": dispatch["reserved_minutes"],
            "mandate": {
                "mandate_id": mandate["mandate_id"],
                "materials_version": mandate["materials_version"],
                "per_dispatch_cap_minutes": mandate["per_dispatch_cap_minutes"],
                "status": mandate["status"],
                "board_invalidated": bool(board and board["status"] == "invalidated"),
                "board_invalidated_at": board["invalidated_at"] if board else None,
            },
            "materials": json_loads(mandate["materials_json"]),
            "target_sample_ids": json_loads(mandate["target_sample_ids_json"]),
            "allowed_labels": json_loads(mandate["allowed_labels_json"]),
            "my_report": self._report_dict(own_report) if own_report else None,
        }

    def lab_reports(self, lab_id: str) -> list[dict[str, Any]]:
        conn = connect(self.db_path)
        try:
            rows = conn.execute(
                """
                SELECT * FROM reproduction_reports WHERE lab_id = ?
                ORDER BY reported_at, report_id
                """,
                (lab_id,),
            ).fetchall()
            return [self._report_dict(row) for row in rows]
        finally:
            conn.close()

    def report_dispatch(
        self, lab_id: str, dispatch_id: str, payload: Any
    ) -> tuple[int, dict[str, Any]]:
        if not isinstance(payload, dict):
            raise ApiError(400, "INVALID_REQUEST", "Request body must be a JSON object")
        request_key = self._request_key_of(payload)
        digest = self._idempotency_digest(payload)

        if "elapsed_minutes" not in payload:
            raise ApiError(
                400,
                "ELAPSED_MINUTES_REQUIRED",
                "A settlement report must state integer elapsed machine minutes",
            )
        now = utc_now()

        with self.lock:
            conn = connect(self.db_path)
            try:
                conn.execute("BEGIN IMMEDIATE")
                now = utc_now()
                if request_key:
                    cached = self._idempotency_lookup(
                        conn, "lab", lab_id, "report", request_key, digest
                    )
                    if cached is not None:
                        conn.commit()
                        return cached

                dispatch = conn.execute(
                    "SELECT * FROM reproduction_dispatches WHERE dispatch_id = ?",
                    (dispatch_id,),
                ).fetchone()
                if dispatch is None:
                    raise ApiError(
                        404, "DISPATCH_NOT_FOUND", f"dispatch {dispatch_id} was not found"
                    )
                if dispatch["lab_id"] != lab_id:
                    raise ApiError(
                        403,
                        "DISPATCH_NOT_ASSIGNED_TO_LAB",
                        "Only the laboratory that received this dispatch may report it",
                    )
                if dispatch["status"] == "reported":
                    raise ApiError(
                        409,
                        "DISPATCH_ALREADY_REPORTED",
                        "Each dispatch accepts exactly one valid settlement report",
                        {"report_id": dispatch["report_id"]},
                    )

                elapsed = _minutes(
                    payload.get("elapsed_minutes"),
                    "elapsed_minutes",
                    allow_zero=True,
                    maximum=dispatch["reserved_minutes"],
                )

                produced_raw = payload.get("produced", "auto")
                if produced_raw == "auto":
                    produced = payload.get("predictions") is not None
                elif isinstance(produced_raw, bool):
                    produced = produced_raw
                else:
                    raise ApiError(
                        400, "INVALID_REPORT", "produced must be a boolean"
                    )
                has_predictions = payload.get("predictions") is not None
                if produced and not has_predictions:
                    raise ApiError(
                        400,
                        "REPORT_PREDICTIONS_REQUIRED",
                        "A produced settlement must include a complete prediction set",
                    )
                if not produced and has_predictions:
                    raise ApiError(
                        400,
                        "CONTRADICTORY_REPORT",
                        "produced=false cannot be combined with a prediction set",
                    )

                mandate = conn.execute(
                    "SELECT * FROM reproduction_mandates WHERE mandate_id = ?",
                    (dispatch["mandate_id"],),
                ).fetchone()
                if mandate is None:
                    raise ApiError(404, "MANDATE_NOT_FOUND", "The dispatch mandate is missing")
                lab = conn.execute(
                    "SELECT * FROM laboratories WHERE lab_id = ?", (lab_id,)
                ).fetchone()
                if lab is None:
                    raise ApiError(401, "INVALID_LAB_TOKEN", "The authenticated laboratory is missing")
                board = conn.execute(
                    "SELECT * FROM board_versions WHERE board_id = ?",
                    (mandate["board_id"],),
                ).fetchone()

                target_ids = json_loads(mandate["target_sample_ids_json"])
                allowed_labels = json_loads(mandate["allowed_labels_json"])
                predictions: dict[str, Any] | None = None
                if produced:
                    try:
                        predictions = validate_prediction_payload(
                            {"predictions": payload.get("predictions")},
                            target_ids,
                            allowed_labels,
                        )
                    except ApiError as exc:
                        exc.details = {**exc.details, "report_rejected_without_settlement": True}
                        raise

                on_time = now <= dispatch["deadline"]
                mandate_already_concluded = mandate["status"] != "pending"
                board_available = board is not None and board["status"] == "published"

                mismatch_ids: list[str] = []
                matches_baseline: bool | None = None
                ignored_reason: str | None = None
                prediction_usable = False
                if not produced:
                    ignored_reason = "not_produced"
                elif not on_time:
                    ignored_reason = "late"
                elif not board_available:
                    ignored_reason = "board_invalidated"
                elif mandate_already_concluded:
                    ignored_reason = "mandate_already_concluded"
                else:
                    prediction_usable = True
                    baseline = json_loads(mandate["comparison_basis_json"])
                    for sid in target_ids:
                        if not json_equal(predictions[sid], baseline[sid]):
                            mismatch_ids.append(sid)
                    matches_baseline = not mismatch_ids

                report_id = uid("report")
                counted_for_conclusion = False
                conclusion: dict[str, Any] | None = None

                if prediction_usable and mandate["status"] == "pending":
                    school_id = lab["school_id"]
                    prior = conn.execute(
                        """
                        SELECT * FROM reproduction_reports
                        WHERE mandate_id = ? AND counted_for_conclusion = 1
                        """,
                        (mandate["mandate_id"],),
                    ).fetchall()
                    schools_counted = {row["school_id"] for row in prior}
                    if school_id not in schools_counted:
                        counted_for_conclusion = True
                        if matches_baseline is False:
                            conclusion = {
                                "status": "not_reproduced",
                                "concluded_at": now,
                                "basis": {
                                    "rule": "any effective return differing from the board baseline",
                                    "report_id": report_id,
                                    "dispatch_id": dispatch_id,
                                    "lab_id": lab_id,
                                    "school_id": school_id,
                                    "mismatch_sample_ids": mismatch_ids,
                                },
                            }
                        else:
                            school_ids = sorted(schools_counted | {school_id})
                            if len(school_ids) >= 2:
                                prior_basis = [
                                    {
                                        "report_id": row["report_id"],
                                        "dispatch_id": row["dispatch_id"],
                                        "lab_id": row["lab_id"],
                                        "school_id": row["school_id"],
                                    }
                                    for row in prior
                                ]
                                prior_basis.append(
                                    {
                                        "report_id": report_id,
                                        "dispatch_id": dispatch_id,
                                        "lab_id": lab_id,
                                        "school_id": school_id,
                                    }
                                )
                                conclusion = {
                                    "status": "reproduced",
                                    "concluded_at": now,
                                    "basis": {
                                        "rule": "two distinct schools each returned a complete valid prediction identical to the board baseline",
                                        "counted_reports": prior_basis,
                                        "school_ids": school_ids,
                                        "mismatch_sample_ids": [],
                                    },
                                }

                # Charge actual elapsed minutes and release whatever was
                # reserved beyond them, regardless of lateness or invalidation.
                conn.execute(
                    "UPDATE reproduction_budget SET spent_minutes = spent_minutes + ?, "
                    "updated_at = ? WHERE budget_id = 'default'",
                    (elapsed, now),
                )
                conn.execute(
                    """
                    UPDATE reproduction_dispatches
                    SET status = 'reported', report_id = ?, reported_at = ?,
                        on_time = ?, machine_minutes = ?, reservation_released_at = ?
                    WHERE dispatch_id = ?
                    """,
                    (
                        report_id,
                        now,
                        1 if on_time else 0,
                        elapsed,
                        now,
                        dispatch_id,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO reproduction_reports(
                        report_id, dispatch_id, mandate_id, lab_id, school_id,
                        elapsed_minutes, produced, predictions_json, reported_at,
                        on_time, prediction_usable, ignored_reason,
                        counted_for_conclusion, matches_baseline,
                        mismatch_sample_ids_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        report_id,
                        dispatch_id,
                        mandate["mandate_id"],
                        lab_id,
                        lab["school_id"],
                        elapsed,
                        1 if produced else 0,
                        json_dumps(predictions) if predictions is not None else None,
                        now,
                        1 if on_time else 0,
                        1 if prediction_usable else 0,
                        ignored_reason,
                        1 if counted_for_conclusion else 0,
                        None
                        if matches_baseline is None
                        else (1 if matches_baseline else 0),
                        json_dumps(mismatch_ids) if mismatch_ids else None,
                        now,
                    ),
                )
                if conclusion is not None:
                    conn.execute(
                        """
                        UPDATE reproduction_mandates
                        SET status = ?, conclusion_json = ?, concluded_at = ?
                        WHERE mandate_id = ? AND status = 'pending'
                        """,
                        (
                            conclusion["status"],
                            json_dumps(conclusion),
                            now,
                            mandate["mandate_id"],
                        ),
                    )
                self._event(
                    conn,
                    "reported",
                    mandate_id=mandate["mandate_id"],
                    dispatch_id=dispatch_id,
                    payload={
                        "report_id": report_id,
                        "lab_id": lab_id,
                        "school_id": lab["school_id"],
                        "elapsed_minutes": elapsed,
                        "on_time": on_time,
                        "produced": produced,
                        "prediction_usable": prediction_usable,
                        "ignored_reason": ignored_reason,
                        "matches_baseline": matches_baseline,
                        "mismatch_sample_ids": mismatch_ids,
                        "counted_for_conclusion": counted_for_conclusion,
                        "mandate_status": conclusion["status"]
                        if conclusion
                        else mandate["status"],
                    },
                    now=now,
                )
                if conclusion is not None:
                    self._event(
                        conn,
                        "concluded",
                        mandate_id=mandate["mandate_id"],
                        dispatch_id=dispatch_id,
                        payload=conclusion,
                        now=now,
                    )

                report_row = conn.execute(
                    "SELECT * FROM reproduction_reports WHERE report_id = ?",
                    (report_id,),
                ).fetchone()
                result = {
                    "report": self._report_dict(report_row),
                    "settlement": {
                        "charged_minutes": elapsed,
                        "released_minutes": dispatch["reserved_minutes"] - elapsed,
                    },
                    "mandate_status": conclusion["status"]
                    if conclusion
                    else mandate["status"],
                }
                if request_key:
                    self._idempotency_store(
                        conn, "lab", lab_id, "report", request_key, digest,
                        201, result, now,
                    )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return 201, result

    def list_reports(
        self, *, mandate_id: str | None = None, lab_id: str | None = None
    ) -> list[dict[str, Any]]:
        conn = connect(self.db_path)
        try:
            clauses: list[str] = []
            params: list[Any] = []
            if mandate_id:
                clauses.append("mandate_id = ?")
                params.append(mandate_id)
            if lab_id:
                clauses.append("lab_id = ?")
                params.append(lab_id)
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            rows = conn.execute(
                f"SELECT * FROM reproduction_reports {where} ORDER BY reported_at, report_id",
                params,
            ).fetchall()
            return [self._report_dict(row) for row in rows]
        finally:
            conn.close()

    def mandate_events(self, mandate_id: str) -> list[dict[str, Any]]:
        conn = connect(self.db_path)
        try:
            rows = conn.execute(
                "SELECT * FROM reproduction_events WHERE mandate_id = ? ORDER BY event_id",
                (mandate_id,),
            ).fetchall()
        finally:
            conn.close()
        result = []
        for row in rows:
            item = dict(row)
            item["payload"] = json_loads(item.pop("payload_json"))
            result.append(item)
        return result

    def get_mandate_trace(self, mandate_id: str) -> dict[str, Any]:
        """Full organizer trace: dispatches, settlements, budget and conclusion."""

        conn = connect(self.db_path)
        try:
            mandate = self._mandate_detail_conn(conn, mandate_id)
            events = conn.execute(
                "SELECT * FROM reproduction_events WHERE mandate_id = ? ORDER BY event_id",
                (mandate_id,),
            ).fetchall()
        finally:
            conn.close()
        parsed_events = []
        for row in events:
            item = dict(row)
            item["payload"] = json_loads(item.pop("payload_json"))
            parsed_events.append(item)

        dispatches = mandate["dispatches"]
        reports = mandate["reports"]
        dispatch_schools = {d["dispatch_id"]: d["school_id"] for d in dispatches}
        schools_per_mandate = {s for s in dispatch_schools.values() if s}
        checks = {
            "at_most_one_active_dispatch": _single_live(dispatches),
            "at_most_one_unreported_open_dispatch": sum(
                1 for d in dispatches if d["status"] == "open"
            ) <= 1,
            "every_dispatch_reserved_the_cap": all(
                d["reserved_minutes"] == mandate["per_dispatch_cap_minutes"]
                for d in dispatches
            ),
            "every_settled_dispatch_charged_actual_minutes": all(
                d["machine_minutes"] == r["elapsed_minutes"]
                for d in dispatches
                for r in reports
                if r["dispatch_id"] == d["dispatch_id"]
            ),
            "no_charge_without_settlement": all(
                d["status"] != "reported" or d["machine_minutes"] is not None
                for d in dispatches
            ),
            "charged_minutes_within_cap": all(
                r["elapsed_minutes"] <= mandate["per_dispatch_cap_minutes"]
                for r in reports
            ),
            "charges_sum_to_mandate_reports": sum(
                d["machine_minutes"] or 0 for d in dispatches
            )
            == sum(r["elapsed_minutes"] for r in reports),
            "completed_mandate_retains_conclusion_and_basis": mandate["status"]
            == "pending"
            or (mandate["conclusion"] is not None and "basis" in mandate["conclusion"]),
            "completed_mandate_reports_board_availability": (
                mandate["status"] == "pending"
                or mandate["board_invalidated"] is False
                or mandate["board_invalidated_at"] is not None
            ),
        }
        if mandate["status"] == "reproduced":
            counted = [r for r in reports if r["counted_for_conclusion"]]
            schools = {r["school_id"] for r in counted}
            checks["reproduced_has_two_distinct_schools"] = len(schools) >= 2
            checks["all_counted_reports_matched_baseline"] = all(
                r["matches_baseline"] is True for r in counted
            )
        elif mandate["status"] == "not_reproduced":
            checks["mismatch_report_is_usable_and_counted"] = any(
                r["matches_baseline"] is False
                and r["prediction_usable"]
                and r["counted_for_conclusion"]
                for r in reports
            )
        checks["all_passed"] = all(bool(v) for v in checks.values())
        return {
            "mandate": mandate,
            "dispatch_schools": dispatch_schools,
            "dispatched_school_count": len(schools_per_mandate),
            "events": parsed_events,
            "checks": {"checks": checks, "all_passed": checks["all_passed"]},
        }


def _single_live(dispatches: list[dict[str, Any]]) -> bool:
    """No two dispatches for one mandate could deliver results at the same time.

    A dispatch can only deliver a *usable* result during ``[issued_at, deadline]``.
    The reserved minutes may stay held past the deadline until the lab reports,
    but that settlement window is not a concurrent delivery window.  The
    dispatch guard rejects issuing a new dispatch while any unreported
    dispatch's deadline is still in the future, so these deliverability
    intervals must be disjoint.
    """

    intervals = []
    for d in dispatches:
        # Deliverability ends when the lab reports (if it reported in time) or
        # at the deadline (after which any prediction is ignored).  Holding a
        # reservation past the deadline does not extend the delivery window.
        if d["reported_at"]:
            end = min(d["reported_at"], d["deadline"])
        else:
            end = d["deadline"]
        intervals.append((d["issued_at"], end))
    intervals.sort()
    for previous, current in zip(intervals, intervals[1:]):
        if current[0] < previous[1]:
            return False
    return True


def _single_live_report_window(dispatches: list[dict[str, Any]]) -> bool:
    """A dispatch's reservation is held until its report or its deadline."""

    intervals = []
    for d in dispatches:
        end = d["reported_at"] or d["deadline"]
        intervals.append((d["issued_at"], end))
    intervals.sort()
    for previous, current in zip(intervals, intervals[1:]):
        if current[0] < previous[1]:
            return False
    return True
