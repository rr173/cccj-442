"""Core challenge domain service.

The service owns all state transitions: round publication, strict prediction
acceptance, exposure reports, sample attribution history, atomic freeze
snapshots, publication/unsealing, and leak-driven makeup rounds.
"""

from __future__ import annotations

import hmac
import json
import os
import re
from collections import defaultdict
from typing import Any, Iterable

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

ATTRIBUTIONS = ("blind_test", "training", "public", "excluded")
TEAM_ID_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,79}$")
ROUND_ID_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,119}$")

_UNSET = object()


def json_equal(left: Any, right: Any) -> bool:
    """Strict JSON-value equality (so ``true`` is not equal to ``1``)."""

    try:
        return canonical_json(left) == canonical_json(right)
    except (TypeError, ValueError):
        return left == right


def _id_list(value: Any, field: str, *, allow_empty: bool = False) -> list[str]:
    if not isinstance(value, list):
        raise ApiError(400, "INVALID_REQUEST", f"{field} must be a list")
    result: list[str] = []
    seen: set[str] = set()
    for item in value:
        if isinstance(item, bool) or not isinstance(item, (str, int)):
            raise ApiError(400, "INVALID_REQUEST", f"{field} contains a non-identifier")
        sid = str(item)
        if not sid or len(sid) > 160:
            raise ApiError(400, "INVALID_REQUEST", f"{field} contains an invalid identifier")
        if sid in seen:
            raise ApiError(400, "DUPLICATE_IDENTIFIER", f"{field} contains duplicate {sid}")
        seen.add(sid)
        result.append(sid)
    if not allow_empty and not result:
        raise ApiError(400, "INVALID_REQUEST", f"{field} must not be empty")
    return result


def validate_prediction_payload(
    body: Any, manifest: list[str], allowed_labels: list[Any]
) -> dict[str, Any]:
    """Validate one complete prediction set against the published manifest.

    Missing, extra, duplicate, or illegal values cause the whole submission to
    be rejected.  The caller records no current submission on rejection.
    """

    if not isinstance(body, dict) or "predictions" not in body:
        raise ApiError(
            400,
            "INVALID_PREDICTION_REQUEST",
            "Request JSON must contain a 'predictions' field",
        )

    raw = body["predictions"]
    predictions: dict[str, Any] = {}
    duplicates: list[str] = []

    if isinstance(raw, dict):
        for key, value in raw.items():
            predictions[str(key)] = value
    elif isinstance(raw, list):
        seen: set[str] = set()
        for index, item in enumerate(raw):
            if not isinstance(item, dict):
                raise ApiError(
                    400,
                    "INVALID_PREDICTION_REQUEST",
                    f"predictions[{index}] must be an object",
                )
            if "sample_id" not in item or "prediction" not in item:
                raise ApiError(
                    400,
                    "INVALID_PREDICTION_REQUEST",
                    f"predictions[{index}] requires sample_id and prediction",
                )
            sample_id = item["sample_id"]
            if isinstance(sample_id, bool) or not isinstance(sample_id, (str, int)):
                raise ApiError(
                    400,
                    "INVALID_PREDICTION_REQUEST",
                    f"predictions[{index}].sample_id is invalid",
                )
            sid = str(sample_id)
            if sid in seen:
                duplicates.append(sid)
            seen.add(sid)
            predictions[sid] = item["prediction"]
    else:
        raise ApiError(
            400,
            "INVALID_PREDICTION_REQUEST",
            "predictions must be an object mapping sample IDs to labels or a list",
        )

    manifest_set = set(manifest)
    missing = [sid for sid in manifest if sid not in predictions]
    extra = [sid for sid in predictions if sid not in manifest_set]

    if duplicates or missing or extra:
        raise ApiError(
            400,
            "PREDICTION_MANIFEST_MISMATCH",
            "Prediction set must contain exactly one legal prediction for every "
            "published target ID; the entire submission was rejected",
            {
                "missing": missing,
                "extra": extra,
                "duplicates": sorted(set(duplicates)),
                "manifest_count": len(manifest),
                "received_count": len(predictions),
            },
        )

    if allowed_labels:
        allowed_canonical = {canonical_json(label) for label in allowed_labels}
        illegal: list[dict[str, Any]] = []
        for sid in manifest:
            value = predictions[sid]
            try:
                legal = canonical_json(value) in allowed_canonical
            except (TypeError, ValueError):
                legal = False
            if not legal:
                illegal.append({"sample_id": sid, "prediction": value})
        if illegal:
            raise ApiError(
                400,
                "PREDICTION_LABEL_ILLEGAL",
                "One or more predictions are not in the round's legal label set",
                {"illegal": illegal, "allowed_labels": allowed_labels},
            )

    # Return in published manifest order.
    return {sid: predictions[sid] for sid in manifest}


class ChallengeService:
    """Thread-safe service facade over SQLite."""

    def __init__(self, db_path: str, admin_token: str | None = None) -> None:
        self.db_path = os.path.abspath(db_path)
        self.admin_token = admin_token or os.environ.get(
            "RS_ADMIN_TOKEN", "rs-admin-dev-token"
        )
        from .locks import lock_for

        self.lock = lock_for(self.db_path)
        init_db(self.db_path)

    # ------------------------------------------------------------------ auth

    def verify_admin_token(self, token: str | None) -> bool:
        return bool(token) and hmac.compare_digest(token, self.admin_token)

    def authenticate_team(self, token: str | None) -> dict[str, Any]:
        if not token:
            raise ApiError(401, "AUTHENTICATION_REQUIRED", "Team bearer token is required")
        conn = connect(self.db_path)
        try:
            row = conn.execute(
                "SELECT team_id, name, created_at FROM teams WHERE token_hash = ?",
                (hash_token(token),),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            raise ApiError(401, "INVALID_TEAM_TOKEN", "Team token is unknown")
        return dict(row)

    # -------------------------------------------------------------- teams API

    def create_team(
        self, team_id: str, name: str, token: str | None = None
    ) -> dict[str, Any]:
        if not TEAM_ID_RE.match(team_id or ""):
            raise ApiError(400, "INVALID_TEAM_ID", "team_id must be 1-80 URL-safe characters")
        if not isinstance(name, str) or not name.strip():
            raise ApiError(400, "INVALID_TEAM_NAME", "team name is required")
        token = token or f"team-{team_id}-{uid('tok')[-12:]}"
        created_at = utc_now()
        with self.lock:
            conn = connect(self.db_path)
            try:
                conn.execute("BEGIN IMMEDIATE")
                exists = conn.execute(
                    "SELECT 1 FROM teams WHERE team_id = ? OR token_hash = ?",
                    (team_id, hash_token(token)),
                ).fetchone()
                if exists:
                    raise ApiError(409, "TEAM_ALREADY_EXISTS", "team_id or token is already used")
                conn.execute(
                    "INSERT INTO teams(team_id, name, token_hash, created_at) VALUES (?, ?, ?, ?)",
                    (team_id, name.strip(), hash_token(token), created_at),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return {
            "team_id": team_id,
            "name": name.strip(),
            "token": token,
            "created_at": created_at,
        }

    def list_teams(self) -> list[dict[str, Any]]:
        conn = connect(self.db_path)
        try:
            rows = conn.execute(
                "SELECT team_id, name, created_at FROM teams ORDER BY team_id"
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    # --------------------------------------------------------------- rounds

    def create_round(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ApiError(400, "INVALID_REQUEST", "Request body must be a JSON object")

        round_id = payload.get("round_id") or uid("round")
        if not isinstance(round_id, str) or not ROUND_ID_RE.match(round_id):
            raise ApiError(400, "INVALID_ROUND_ID", "round_id must be 1-120 URL-safe characters")
        title = payload.get("title")
        if not isinstance(title, str) or not title.strip():
            raise ApiError(400, "INVALID_ROUND_TITLE", "title is required")

        manifest = _id_list(payload.get("manifest"), "manifest")
        allowed_labels = payload.get("allowed_labels", [0, 1])
        if not isinstance(allowed_labels, list):
            raise ApiError(400, "INVALID_REQUEST", "allowed_labels must be a list")
        feature_fields = payload.get("feature_fields", [])
        if not isinstance(feature_fields, list) or not all(
            isinstance(x, str) and x for x in feature_fields
        ):
            raise ApiError(400, "INVALID_REQUEST", "feature_fields must be a list of strings")

        training_samples = payload.get("training_samples", [])
        if not isinstance(training_samples, list):
            raise ApiError(400, "INVALID_REQUEST", "training_samples must be a list")
        training_ids: list[str] = []
        for index, item in enumerate(training_samples):
            if not isinstance(item, dict) or "sample_id" not in item:
                raise ApiError(400, "INVALID_TRAINING_SAMPLE", f"training_samples[{index}] invalid")
            sid = str(item["sample_id"])
            if sid in training_ids:
                raise ApiError(400, "DUPLICATE_SAMPLE", f"duplicate training sample {sid}")
            training_ids.append(sid)

        target_samples = payload.get("target_samples", payload.get("samples", []))
        if not isinstance(target_samples, list):
            raise ApiError(400, "INVALID_REQUEST", "target_samples must be a list")

        deadline = normalize_time(payload.get("deadline"))
        now = utc_now()

        with self.lock:
            conn = connect(self.db_path)
            try:
                conn.execute("BEGIN IMMEDIATE")
                if conn.execute(
                    "SELECT 1 FROM rounds WHERE round_id = ?", (round_id,)
                ).fetchone():
                    raise ApiError(409, "ROUND_ALREADY_EXISTS", f"round {round_id} exists")

                conn.execute(
                    """
                    INSERT INTO rounds(
                        round_id, title, kind, status, manifest_json, allowed_labels_json,
                        feature_fields_json, training_sample_ids_json, deadline,
                        source_board_id, eligible_team_ids_json, created_at, opened_at
                    ) VALUES (?, ?, 'original', 'open', ?, ?, ?, ?, ?, NULL, NULL, ?, ?)
                    """,
                    (
                        round_id,
                        title.strip(),
                        json_dumps(manifest),
                        json_dumps(allowed_labels),
                        json_dumps(feature_fields),
                        json_dumps(training_ids),
                        deadline,
                        now,
                        now,
                    ),
                )

                # Every published target ID has a sample attribution record.
                for sid in manifest:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO samples(
                            sample_id, attribution, true_label_json, features_json,
                            attribution_version, created_at, updated_at
                        ) VALUES (?, 'blind_test', NULL, '{}', 1, ?, ?)
                        """,
                        (sid, now, now),
                    )

                for item in training_samples:
                    label = item.get("label", item.get("true_label"))
                    if label is None and "label" not in item and "true_label" not in item:
                        raise ApiError(
                            400,
                            "TRAINING_LABEL_REQUIRED",
                            f"training sample {item.get('sample_id')} needs a label",
                        )
                    self._upsert_sample_conn(
                        conn,
                        str(item["sample_id"]),
                        attribution="training",
                        true_label=label,
                        features=item.get("features", {}),
                        reason="Training sample published with round",
                        actor_type="admin",
                        actor_id="round-create",
                        now=now,
                    )

                for item in target_samples:
                    if not isinstance(item, dict) or "sample_id" not in item:
                        raise ApiError(400, "INVALID_TARGET_SAMPLE", "target sample is invalid")
                    attribution = item.get("attribution", "blind_test")
                    if attribution not in ATTRIBUTIONS:
                        raise ApiError(400, "INVALID_ATTRIBUTION", f"bad attribution {attribution}")
                    label = item.get("true_label", item.get("label", _UNSET))
                    self._upsert_sample_conn(
                        conn,
                        str(item["sample_id"]),
                        attribution=attribution,
                        true_label=label,
                        features=item.get("features", {}),
                        reason=item.get("reason", "Target sample seeded with round"),
                        actor_type="admin",
                        actor_id="round-create",
                        now=now,
                    )

                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return self.get_round(round_id)

    def get_round(self, round_id: str) -> dict[str, Any]:
        conn = connect(self.db_path)
        try:
            row = conn.execute("SELECT * FROM rounds WHERE round_id = ?", (round_id,)).fetchone()
        finally:
            conn.close()
        if row is None:
            raise ApiError(404, "ROUND_NOT_FOUND", f"round {round_id} was not found")
        return self._serialize_round(row)

    def list_rounds(self) -> list[dict[str, Any]]:
        conn = connect(self.db_path)
        try:
            rows = conn.execute("SELECT * FROM rounds ORDER BY created_at, round_id").fetchall()
            return [self._serialize_round(row) for row in rows]
        finally:
            conn.close()

    @staticmethod
    def _serialize_round(row: Any) -> dict[str, Any]:
        data = dict(row)
        data["manifest"] = json_loads(data.pop("manifest_json"))
        data["allowed_labels"] = json_loads(data.pop("allowed_labels_json"))
        data["feature_fields"] = json_loads(data.pop("feature_fields_json"))
        data["training_sample_ids"] = json_loads(data.pop("training_sample_ids_json"))
        eligible = data.pop("eligible_team_ids_json", None)
        data["eligible_team_ids"] = json_loads(eligible) if eligible else None
        return data

    def public_materials(self, round_id: str) -> dict[str, Any]:
        round_data = self.get_round(round_id)
        ids = round_data["training_sample_ids"]
        if not ids:
            return {
                "round_id": round_id,
                "title": round_data["title"],
                "feature_fields": round_data["feature_fields"],
                "training_samples": [],
            }
        placeholders = ",".join("?" for _ in ids)
        conn = connect(self.db_path)
        try:
            rows = conn.execute(
                f"SELECT * FROM samples WHERE sample_id IN ({placeholders})", ids
            ).fetchall()
        finally:
            conn.close()
        by_id = {row["sample_id"]: row for row in rows}
        training_samples: list[dict[str, Any]] = []
        for sid in ids:
            row = by_id.get(sid)
            if row is None:
                continue
            training_samples.append(
                {
                    "sample_id": sid,
                    "features": json_loads(row["features_json"]) or {},
                    "label": json_loads(row["true_label_json"]),
                    "attribution": row["attribution"],
                }
            )
        return {
            "round_id": round_id,
            "title": round_data["title"],
            "feature_fields": round_data["feature_fields"],
            "training_samples": training_samples,
        }

    # ------------------------------------------------------------- samples

    def _upsert_sample_conn(
        self,
        conn: Any,
        sample_id: str,
        *,
        attribution: Any = _UNSET,
        true_label: Any = _UNSET,
        features: Any = _UNSET,
        reason: str | None = None,
        actor_type: str = "admin",
        actor_id: str | None = None,
        batch_id: str | None = None,
        now: str | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        now = now or utc_now()
        row = conn.execute(
            "SELECT * FROM samples WHERE sample_id = ?", (sample_id,)
        ).fetchone()

        if features is not _UNSET and features is not None and not isinstance(features, dict):
            raise ApiError(400, "INVALID_FEATURES", "sample features must be a JSON object")

        if row is None:
            new_attribution = "blind_test" if attribution is _UNSET else attribution
            if new_attribution not in ATTRIBUTIONS:
                raise ApiError(400, "INVALID_ATTRIBUTION", f"bad attribution {new_attribution}")
            label_json = None if true_label is _UNSET else json_dumps(true_label)
            features_json = "{}" if features is _UNSET or features is None else json_dumps(features)
            conn.execute(
                """
                INSERT INTO samples(
                    sample_id, attribution, true_label_json, features_json,
                    attribution_version, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 1, ?, ?)
                """,
                (sample_id, new_attribution, label_json, features_json, now, now),
            )
            old_attribution = None
            version = 1
        else:
            old_attribution = row["attribution"]
            new_attribution = old_attribution if attribution is _UNSET else attribution
            if new_attribution not in ATTRIBUTIONS:
                raise ApiError(400, "INVALID_ATTRIBUTION", f"bad attribution {new_attribution}")
            label_json = (
                row["true_label_json"] if true_label is _UNSET else json_dumps(true_label)
            )
            features_json = (
                row["features_json"]
                if features is _UNSET
                else json_dumps(features or {})
            )
            version = row["attribution_version"] + (
                1 if new_attribution != old_attribution else 0
            )
            conn.execute(
                """
                UPDATE samples SET attribution = ?, true_label_json = ?, features_json = ?,
                       attribution_version = ?, updated_at = ?
                WHERE sample_id = ?
                """,
                (new_attribution, label_json, features_json, version, now, sample_id),
            )

        event = None
        if new_attribution != old_attribution:
            cursor = conn.execute(
                """
                INSERT INTO sample_attribution_events(
                    sample_id, old_attribution, new_attribution, reason,
                    actor_type, actor_id, batch_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sample_id,
                    old_attribution,
                    new_attribution,
                    reason,
                    actor_type,
                    actor_id,
                    batch_id,
                    now,
                ),
            )
            event = {
                "event_id": cursor.lastrowid,
                "sample_id": sample_id,
                "old_attribution": old_attribution,
                "new_attribution": new_attribution,
                "reason": reason,
                "actor_type": actor_type,
                "actor_id": actor_id,
                "batch_id": batch_id,
                "created_at": now,
            }

        sample = {
            "sample_id": sample_id,
            "attribution": new_attribution,
            "true_label": json_loads(label_json) if label_json is not None else None,
            "has_true_label": label_json is not None,
            "features": json_loads(features_json) or {},
            "attribution_version": version,
            "updated_at": now,
        }
        return sample, event

    def upsert_sample(self, sample_id: str, payload: dict[str, Any], actor_id: str) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ApiError(400, "INVALID_REQUEST", "sample payload must be an object")
        with self.lock:
            conn = connect(self.db_path)
            try:
                conn.execute("BEGIN IMMEDIATE")
                sample, event = self._upsert_sample_conn(
                    conn,
                    sample_id,
                    attribution=payload.get("attribution", _UNSET),
                    true_label=payload.get("true_label", payload.get("label", _UNSET)),
                    features=payload.get("features", _UNSET),
                    reason=payload.get("reason"),
                    actor_id=actor_id,
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return {"sample": sample, "attribution_event": event}

    def apply_attribution_changes(
        self,
        changes: list[dict[str, Any]],
        *,
        reason: str | None = None,
        actor_id: str = "admin",
        batch_id: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(changes, list) or not changes:
            raise ApiError(400, "INVALID_REQUEST", "changes must be a non-empty list")
        with self.lock:
            conn = connect(self.db_path)
            try:
                conn.execute("BEGIN IMMEDIATE")
                events = self._apply_changes_conn(
                    conn,
                    changes,
                    reason=reason,
                    actor_id=actor_id,
                    batch_id=batch_id or uid("attrbatch"),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return {"events": events, "changed_count": len(events)}

    def _apply_changes_conn(
        self,
        conn: Any,
        changes: Iterable[dict[str, Any]],
        *,
        reason: str | None,
        actor_id: str,
        batch_id: str,
        now: str | None = None,
    ) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        for change in changes:
            if not isinstance(change, dict) or "sample_id" not in change or "attribution" not in change:
                raise ApiError(400, "INVALID_ATTRIBUTION_CHANGE", "each change needs sample_id and attribution")
            _, event = self._upsert_sample_conn(
                conn,
                str(change["sample_id"]),
                attribution=change["attribution"],
                reason=change.get("reason") or reason,
                actor_type="admin",
                actor_id=actor_id,
                batch_id=batch_id,
                now=now,
            )
            if event is not None:
                events.append(event)
        return events

    def list_samples(self, round_id: str | None = None) -> list[dict[str, Any]]:
        conn = connect(self.db_path)
        try:
            if round_id:
                round_data = self.get_round(round_id)
                ids = list(round_data["manifest"]) + list(round_data["training_sample_ids"])
                if not ids:
                    return []
                placeholders = ",".join("?" for _ in ids)
                rows = conn.execute(
                    f"SELECT * FROM samples WHERE sample_id IN ({placeholders}) ORDER BY sample_id",
                    ids,
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM samples ORDER BY sample_id").fetchall()
            result = []
            for row in rows:
                result.append(
                    {
                        "sample_id": row["sample_id"],
                        "attribution": row["attribution"],
                        "true_label": json_loads(row["true_label_json"])
                        if row["true_label_json"] is not None
                        else None,
                        "has_true_label": row["true_label_json"] is not None,
                        "features": json_loads(row["features_json"]) or {},
                        "attribution_version": row["attribution_version"],
                        "updated_at": row["updated_at"],
                    }
                )
            return result
        finally:
            conn.close()

    def sample_events(self, sample_id: str) -> list[dict[str, Any]]:
        conn = connect(self.db_path)
        try:
            rows = conn.execute(
                "SELECT * FROM sample_attribution_events WHERE sample_id = ? ORDER BY event_id",
                (sample_id,),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    # ---------------------------------------------------------- exposure reports

    def add_exposure_report(
        self, round_id: str, team_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ApiError(400, "INVALID_REQUEST", "Exposure report payload must be a JSON object")
        sample_ids = _id_list(payload.get("sample_ids"), "sample_ids")
        reason = payload.get("reason")
        if reason is not None and not isinstance(reason, str):
            raise ApiError(400, "INVALID_REQUEST", "reason must be a string")

        with self.lock:
            conn = connect(self.db_path)
            try:
                conn.execute("BEGIN IMMEDIATE")
                round_row = conn.execute(
                    "SELECT * FROM rounds WHERE round_id = ?", (round_id,)
                ).fetchone()
                if round_row is None:
                    raise ApiError(404, "ROUND_NOT_FOUND", f"round {round_id} was not found")
                if round_row["status"] != "open":
                    raise ApiError(
                        409,
                        "REPORTS_CLOSED",
                        "Exposure reports are accepted before the round is frozen",
                    )
                manifest = json_loads(round_row["manifest_json"])
                unknown = [sid for sid in sample_ids if sid not in set(manifest)]
                if unknown:
                    raise ApiError(
                        400,
                        "REPORT_SAMPLE_NOT_IN_MANIFEST",
                        "Reported samples must belong to the published target list",
                        {"unknown": unknown},
                    )
                report_id = uid("rpt")
                now = utc_now()
                ordered_ids = sorted(set(sample_ids))
                conn.execute(
                    """
                    INSERT INTO exposure_reports(
                        report_id, round_id, team_id, sample_ids_json, reason,
                        status, source_report_id, created_at
                    ) VALUES (?, ?, ?, ?, ?, 'active', NULL, ?)
                    """,
                    (
                        report_id,
                        round_id,
                        team_id,
                        json_dumps(ordered_ids),
                        reason,
                        now,
                    ),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return {
            "report_id": report_id,
            "round_id": round_id,
            "team_id": team_id,
            "sample_ids": ordered_ids,
            "reason": reason,
            "status": "active",
            "created_at": now,
        }

    def list_exposure_reports(
        self, round_id: str, team_id: str | None = None
    ) -> list[dict[str, Any]]:
        conn = connect(self.db_path)
        try:
            if team_id:
                rows = conn.execute(
                    """
                    SELECT * FROM exposure_reports
                    WHERE round_id = ? AND team_id = ? ORDER BY created_at, report_id
                    """,
                    (round_id, team_id),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM exposure_reports WHERE round_id = ? ORDER BY created_at, report_id",
                    (round_id,),
                ).fetchall()
            result = []
            for row in rows:
                item = dict(row)
                item["sample_ids"] = json_loads(item.pop("sample_ids_json"))
                result.append(item)
            return result
        finally:
            conn.close()

    # ------------------------------------------------------------- predictions

    def submit_prediction(
        self,
        round_id: str,
        team_id: str,
        body: dict[str, Any],
        *,
        now: str | None = None,
    ) -> dict[str, Any]:
        current_time = normalize_time(now) if now is not None else utc_now()
        with self.lock:
            conn = connect(self.db_path)
            try:
                conn.execute("BEGIN IMMEDIATE")
                round_row = conn.execute(
                    "SELECT * FROM rounds WHERE round_id = ?", (round_id,)
                ).fetchone()
                if round_row is None:
                    raise ApiError(404, "ROUND_NOT_FOUND", f"round {round_id} was not found")
                if round_row["status"] != "open":
                    raise ApiError(
                        409,
                        "ROUND_NOT_ACCEPTING",
                        "The round is frozen or published; predictions can no longer change",
                    )

                team = conn.execute(
                    "SELECT team_id FROM teams WHERE team_id = ?", (team_id,)
                ).fetchone()
                if team is None:
                    raise ApiError(401, "INVALID_TEAM_TOKEN", "Authenticated team does not exist")

                deadline = round_row["deadline"]
                if deadline and current_time > deadline:
                    raise ApiError(
                        409,
                        "SUBMISSION_DEADLINE_PASSED",
                        "The submission deadline has passed",
                        {"deadline": deadline, "current_time": current_time},
                    )

                manifest = json_loads(round_row["manifest_json"])
                allowed = json_loads(round_row["allowed_labels_json"])
                predictions = validate_prediction_payload(body, manifest, allowed)

                existing = conn.execute(
                    """
                    SELECT * FROM submissions
                    WHERE round_id = ? AND team_id = ? AND is_current = 1
                    """,
                    (round_id, team_id),
                ).fetchone()

                if round_row["kind"] == "makeup":
                    eligible = json_loads(round_row["eligible_team_ids_json"]) or []
                    if team_id not in eligible:
                        raise ApiError(
                            403,
                            "NOT_MAKEUP_ELIGIBLE",
                            "Only teams that had a valid submission on the source board may enter this makeup",
                            {"eligible_team_ids": eligible},
                        )
                    if existing is not None:
                        raise ApiError(
                            409,
                            "MAKEUP_SUBMISSION_ALREADY_ACCEPTED",
                            "Each makeup team may have exactly one valid new prediction submission",
                            {"submission_id": existing["submission_id"]},
                        )
                    version = 1
                    previous_id = None
                    replaced = False
                else:
                    if existing is not None:
                        version = existing["version"] + 1
                        previous_id = existing["submission_id"]
                        replaced = True
                        conn.execute(
                            "UPDATE submissions SET is_current = 0, superseded_at = ? WHERE submission_id = ?",
                            (current_time, previous_id),
                        )
                    else:
                        version = 1
                        previous_id = None
                        replaced = False

                submission_id = uid("sub")
                conn.execute(
                    """
                    INSERT INTO submissions(
                        submission_id, round_id, team_id, version, payload_json,
                        payload_canonical_json, submitted_at, is_current
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 1)
                    """,
                    (
                        submission_id,
                        round_id,
                        team_id,
                        version,
                        json_dumps(predictions),
                        canonical_json(predictions),
                        current_time,
                    ),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

        return {
            "ok": True,
            "submission_id": submission_id,
            "round_id": round_id,
            "team_id": team_id,
            "version": version,
            "submitted_at": current_time,
            "prediction_count": len(predictions),
            "replaced": replaced,
            "previous_submission_id": previous_id,
            "predictions": predictions,
        }

    def current_prediction(self, round_id: str, team_id: str) -> dict[str, Any] | None:
        conn = connect(self.db_path)
        try:
            row = conn.execute(
                """
                SELECT * FROM submissions
                WHERE round_id = ? AND team_id = ? AND is_current = 1
                """,
                (round_id, team_id),
            ).fetchone()
            if row is None:
                return None
            return {
                "submission_id": row["submission_id"],
                "round_id": row["round_id"],
                "team_id": row["team_id"],
                "version": row["version"],
                "submitted_at": row["submitted_at"],
                "predictions": json_loads(row["payload_json"]),
            }
        finally:
            conn.close()

    # --------------------------------------------------------------- freezing

    def freeze_board(
        self,
        round_id: str,
        *,
        actor_id: str = "admin",
        note: str | None = None,
        now: str | None = None,
    ) -> dict[str, Any]:
        freeze_time = normalize_time(now) if now is not None else utc_now()
        with self.lock:
            conn = connect(self.db_path)
            try:
                conn.execute("BEGIN IMMEDIATE")
                round_row = conn.execute(
                    "SELECT * FROM rounds WHERE round_id = ?", (round_id,)
                ).fetchone()
                if round_row is None:
                    raise ApiError(404, "ROUND_NOT_FOUND", f"round {round_id} was not found")
                if round_row["status"] == "published":
                    raise ApiError(
                        409,
                        "ROUND_ALREADY_PUBLISHED",
                        "A published board is immutable; use the leak/makeup workflow for changes",
                    )

                manifest = json_loads(round_row["manifest_json"])
                deadline = round_row["deadline"]

                submission_rows = conn.execute(
                    """
                    SELECT s.*, t.name AS team_name
                    FROM submissions s
                    JOIN teams t ON t.team_id = s.team_id
                    WHERE s.round_id = ? AND s.is_current = 1
                    ORDER BY s.team_id
                    """,
                    (round_id,),
                ).fetchall()

                on_time: list[Any] = []
                late_team_ids: list[str] = []
                for row in submission_rows:
                    if deadline and row["submitted_at"] > deadline:
                        late_team_ids.append(row["team_id"])
                        continue
                    on_time.append(row)
                on_time.sort(key=lambda row: row["team_id"])

                sample_rows = conn.execute("SELECT * FROM samples").fetchall()
                samples_by_id = {row["sample_id"]: row for row in sample_rows}
                attribution_by_id = {
                    sid: (samples_by_id[sid]["attribution"] if sid in samples_by_id else "missing")
                    for sid in manifest
                }
                global_eligible = [
                    sid for sid in manifest if attribution_by_id.get(sid) == "blind_test"
                ]

                report_rows = conn.execute(
                    "SELECT * FROM exposure_reports WHERE round_id = ? AND status = 'active'",
                    (round_id,),
                ).fetchall()
                reports_by_team: dict[str, set[str]] = defaultdict(set)
                report_snapshot: list[dict[str, Any]] = []
                for row in report_rows:
                    ids = json_loads(row["sample_ids_json"])
                    reports_by_team[row["team_id"]].update(ids)
                    report_snapshot.append(
                        {
                            "report_id": row["report_id"],
                            "team_id": row["team_id"],
                            "sample_ids": ids,
                            "reason": row["reason"],
                            "source_report_id": row["source_report_id"],
                            "created_at": row["created_at"],
                        }
                    )

                entering_team_ids = [row["team_id"] for row in on_time]
                team_eligible: dict[str, list[str]] = {}
                team_excluded: dict[str, list[str]] = {}
                exclusion_reasons: dict[str, dict[str, list[str]]] = {}
                common_set: set[str] = set(global_eligible)

                for team_id in entering_team_ids:
                    reported = reports_by_team.get(team_id, set())
                    eligible: list[str] = []
                    excluded: list[str] = []
                    reasons: dict[str, list[str]] = {}
                    for sid in manifest:
                        reasons_for_sample: list[str] = []
                        if attribution_by_id.get(sid) != "blind_test":
                            reasons_for_sample.append(
                                f"sample_attribution:{attribution_by_id.get(sid)}"
                            )
                        if sid in reported:
                            reasons_for_sample.append("team_exposure_report")
                        if reasons_for_sample:
                            excluded.append(sid)
                            reasons[sid] = reasons_for_sample
                        else:
                            eligible.append(sid)
                    team_eligible[team_id] = eligible
                    team_excluded[team_id] = excluded
                    exclusion_reasons[team_id] = reasons
                    common_set &= set(eligible)

                common_ids = [sid for sid in manifest if sid in common_set]

                if not on_time:
                    board_status = "blocked_no_submissions"
                    common_ids_for_board: list[str] = []
                elif not common_ids:
                    board_status = "blocked_empty"
                    common_ids_for_board = common_ids
                else:
                    board_status = "locked"
                    common_ids_for_board = common_ids

                version_no = conn.execute(
                    "SELECT COALESCE(MAX(version_no), 0) + 1 FROM board_versions WHERE round_id = ?",
                    (round_id,),
                ).fetchone()[0]
                board_id = uid("board")
                kind = round_row["kind"]
                snapshot = {
                    "freeze_at": freeze_time,
                    "round_kind": kind,
                    "manifest": manifest,
                    "deadline": deadline,
                    "late_team_ids": late_team_ids,
                    "entering_team_ids": entering_team_ids,
                    "global_attribution": attribution_by_id,
                    "global_eligible_sample_ids": global_eligible,
                    "active_reports": report_snapshot,
                    "team_eligible_sample_ids": team_eligible,
                    "team_excluded_sample_ids": team_excluded,
                    "exclusion_reasons": exclusion_reasons,
                    "common_sample_ids": common_ids_for_board,
                    "tie_break_order": ["correct_count_desc", "submitted_at_asc", "team_id_asc"],
                }

                conn.execute(
                    """
                    INSERT INTO board_versions(
                        board_id, round_id, version_no, kind, source_board_id, status,
                        common_sample_ids_json, eligibility_snapshot_json, note,
                        created_at, frozen_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        board_id,
                        round_id,
                        version_no,
                        kind,
                        round_row["source_board_id"],
                        board_status,
                        json_dumps(common_ids_for_board),
                        json_dumps(snapshot),
                        note,
                        freeze_time,
                        freeze_time,
                    ),
                )

                # An unpublished retry supersedes the previous draft snapshot.
                conn.execute(
                    """
                    UPDATE board_versions SET status = 'superseded'
                    WHERE round_id = ? AND board_id <> ?
                      AND status IN ('locked', 'blocked_empty', 'blocked_no_submissions')
                    """,
                    (round_id, board_id),
                )

                if board_status == "locked":
                    label_json_by_sample = {
                        sid: samples_by_id[sid]["true_label_json"]
                        for sid in common_ids_for_board
                    }
                    for sid, label_json in label_json_by_sample.items():
                        if label_json is None:
                            raise ApiError(
                                500,
                                "TRUE_LABEL_MISSING",
                                f"Evaluator true label is missing for scored sample {sid}",
                                {"sample_id": sid},
                            )

                    ranked: list[dict[str, Any]] = []
                    for submission in on_time:
                        predictions = json_loads(submission["payload_json"])
                        correct_ids: list[str] = []
                        incorrect_ids: list[str] = []
                        for sid in common_ids_for_board:
                            if sid not in predictions:
                                raise ApiError(
                                    500,
                                    "PREDICTION_SNAPSHOT_INCOMPLETE",
                                    "A current submission lacks a manifest sample",
                                    {"submission_id": submission["submission_id"], "sample_id": sid},
                                )
                            true_label = json_loads(label_json_by_sample[sid])
                            if json_equal(predictions[sid], true_label):
                                correct_ids.append(sid)
                            else:
                                incorrect_ids.append(sid)
                        ranked.append(
                            {
                                "team_id": submission["team_id"],
                                "team_name": submission["team_name"],
                                "submission_id": submission["submission_id"],
                                "submitted_at": submission["submitted_at"],
                                "correct_count": len(correct_ids),
                                "total_samples": len(common_ids_for_board),
                                "eligible_sample_ids": team_eligible[submission["team_id"]],
                                "excluded_sample_ids": team_excluded[submission["team_id"]],
                                "correct_sample_ids": correct_ids,
                                "incorrect_sample_ids": incorrect_ids,
                                "prediction_snapshot": {
                                    sid: predictions[sid] for sid in manifest
                                },
                            }
                        )

                    ranked.sort(
                        key=lambda item: (
                            -item["correct_count"],
                            item["submitted_at"],
                            item["team_id"],
                        )
                    )
                    for rank, item in enumerate(ranked, start=1):
                        conn.execute(
                            """
                            INSERT INTO board_scores(
                                board_id, team_id, rank, correct_count, total_samples,
                                submitted_at, submission_id, eligible_sample_ids_json,
                                excluded_sample_ids_json, correct_sample_ids_json,
                                incorrect_sample_ids_json, prediction_snapshot_json
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                board_id,
                                item["team_id"],
                                rank,
                                item["correct_count"],
                                item["total_samples"],
                                item["submitted_at"],
                                item["submission_id"],
                                json_dumps(item["eligible_sample_ids"]),
                                json_dumps(item["excluded_sample_ids"]),
                                json_dumps(item["correct_sample_ids"]),
                                json_dumps(item["incorrect_sample_ids"]),
                                json_dumps(item["prediction_snapshot"]),
                            ),
                        )

                conn.execute(
                    "UPDATE rounds SET status = 'frozen', frozen_at = COALESCE(frozen_at, ?) "
                    "WHERE round_id = ? AND status = 'open'",
                    (freeze_time, round_id),
                )
                conn.execute(
                    """
                    INSERT INTO board_events(board_id, event_type, actor_type, actor_id, payload_json, created_at)
                    VALUES (?, 'frozen', 'admin', ?, ?, ?)
                    """,
                    (
                        board_id,
                        actor_id,
                        json_dumps(
                            {
                                "status": board_status,
                                "entering_team_ids": entering_team_ids,
                                "late_team_ids": late_team_ids,
                                "common_sample_ids": common_ids_for_board,
                                "version_no": version_no,
                            }
                        ),
                        freeze_time,
                    ),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

        return self.get_board(board_id, include_predictions=True)

    # -------------------------------------------------------------- board read

    @staticmethod
    def _score_dict(row: Any, *, include_prediction: bool = False) -> dict[str, Any]:
        item = {
            "rank": row["rank"],
            "team_id": row["team_id"],
            "correct_count": row["correct_count"],
            "total_samples": row["total_samples"],
            "submitted_at": row["submitted_at"],
            "submission_id": row["submission_id"],
            "eligible_sample_ids": json_loads(row["eligible_sample_ids_json"]),
            "excluded_sample_ids": json_loads(row["excluded_sample_ids_json"]),
            "correct_sample_ids": json_loads(row["correct_sample_ids_json"]),
            "incorrect_sample_ids": json_loads(row["incorrect_sample_ids_json"]),
        }
        if include_prediction:
            item["prediction"] = json_loads(row["prediction_snapshot_json"])
        return item

    def get_board(self, board_id: str, *, include_predictions: bool = False) -> dict[str, Any]:
        conn = connect(self.db_path)
        try:
            row = conn.execute(
                "SELECT * FROM board_versions WHERE board_id = ?", (board_id,)
            ).fetchone()
            if row is None:
                raise ApiError(404, "BOARD_NOT_FOUND", f"board {board_id} was not found")
            score_rows = conn.execute(
                "SELECT * FROM board_scores WHERE board_id = ? ORDER BY rank", (board_id,)
            ).fetchall()
            events = conn.execute(
                "SELECT * FROM board_events WHERE board_id = ? ORDER BY event_id", (board_id,)
            ).fetchall()
        finally:
            conn.close()

        board = dict(row)
        board["common_sample_ids"] = json_loads(board.pop("common_sample_ids_json"))
        board["eligibility_snapshot"] = json_loads(board.pop("eligibility_snapshot_json"))
        board["ranking"] = [
            self._score_dict(score, include_prediction=include_predictions)
            for score in score_rows
        ]
        board["events"] = [dict(event) for event in events]
        return board

    def list_boards_for_round(self, round_id: str) -> list[dict[str, Any]]:
        conn = connect(self.db_path)
        try:
            rows = conn.execute(
                """
                SELECT b.*, COUNT(s.team_id) AS scored_team_count
                FROM board_versions b
                LEFT JOIN board_scores s ON s.board_id = b.board_id
                WHERE b.round_id = ?
                GROUP BY b.board_id
                ORDER BY b.version_no
                """,
                (round_id,),
            ).fetchall()
            result = []
            for row in rows:
                item = dict(row)
                item["common_sample_ids"] = json_loads(item.pop("common_sample_ids_json"))
                item["eligibility_snapshot"] = json_loads(item.pop("eligibility_snapshot_json"))
                item.pop("common_sample_ids_json", None)
                item.pop("eligibility_snapshot_json", None)
                result.append(item)
            return result
        finally:
            conn.close()

    def get_my_board_result(self, board_id: str, team_id: str) -> dict[str, Any]:
        board = self.get_board(board_id, include_predictions=True)
        if board["status"] not in ("published", "invalidated"):
            raise ApiError(
                403,
                "BOARD_NOT_PUBLIC",
                "Scores and predictions are not visible until the board is published",
                {"board_status": board["status"]},
            )
        score = next((item for item in board["ranking"] if item["team_id"] == team_id), None)
        if score is None:
            raise ApiError(
                404,
                "TEAM_NOT_ON_BOARD",
                "This team has no valid submission on the requested board",
            )
        public_ranking = [
            {
                "rank": item["rank"],
                "team_id": item["team_id"],
                "correct_count": item["correct_count"],
                "total_samples": item["total_samples"],
                "submitted_at": item["submitted_at"],
            }
            for item in board["ranking"]
        ]
        # Team-facing result intentionally contains the locked own prediction
        # and aggregate correct count only.  Per-sample correctness would reveal
        # sealed labels; those details remain evaluator-only and labels are
        # available through the separate explicit-unseal flow.
        my_result = {
            "rank": score["rank"],
            "team_id": score["team_id"],
            "correct_count": score["correct_count"],
            "total_samples": score["total_samples"],
            "submitted_at": score["submitted_at"],
            "submission_id": score["submission_id"],
            "prediction": score["prediction"],
        }
        return {
            "board_id": board_id,
            "round_id": board["round_id"],
            "board_version_no": board["version_no"],
            "board_kind": board["kind"],
            "board_status": board["status"],
            "published_at": board["published_at"],
            "invalid_reason": board["invalid_reason"],
            "source_board_id": board["source_board_id"],
            "common_sample_ids": board["common_sample_ids"],
            "labels_unsealed_at": board["unsealed_at"],
            "sample_level_feedback_visible": False,
            "my_result": my_result,
            "public_ranking": public_ranking,
        }

    def get_board_labels(self, board_id: str) -> dict[str, Any]:
        board = self.get_board(board_id, include_predictions=False)
        round_data = self.get_round(board["round_id"])
        manifest = round_data["manifest"]
        conn = connect(self.db_path)
        try:
            placeholders = ",".join("?" for _ in manifest)
            rows = conn.execute(
                f"SELECT sample_id, attribution, true_label_json FROM samples WHERE sample_id IN ({placeholders})",
                manifest,
            ).fetchall()
        finally:
            conn.close()
        labels: dict[str, Any] = {}
        attributions: dict[str, str] = {}
        for row in rows:
            attributions[row["sample_id"]] = row["attribution"]
            labels[row["sample_id"]] = (
                json_loads(row["true_label_json"])
                if row["true_label_json"] is not None
                else None
            )
        return {
            "board_id": board_id,
            "round_id": board["round_id"],
            "labels_unsealed_at": board["unsealed_at"],
            "labels": labels,
            "attributions": attributions,
            "common_sample_ids": board["common_sample_ids"],
        }

    # ---------------------------------------------------------- publish/unseal

    def publish_board(self, board_id: str, *, actor_id: str = "admin", now: str | None = None) -> dict[str, Any]:
        publish_time = normalize_time(now) if now is not None else utc_now()
        with self.lock:
            conn = connect(self.db_path)
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM board_versions WHERE board_id = ?", (board_id,)
                ).fetchone()
                if row is None:
                    raise ApiError(404, "BOARD_NOT_FOUND", f"board {board_id} was not found")
                if row["status"] == "published":
                    conn.commit()
                    return self.get_board(board_id, include_predictions=True)
                if row["status"] == "invalidated":
                    raise ApiError(409, "BOARD_INVALIDATED", "An invalidated board cannot be published")
                if row["status"] == "superseded":
                    raise ApiError(409, "BOARD_SUPERSEDED", "This unpublished freeze version was replaced by a newer freeze")
                if row["status"] == "blocked_empty":
                    raise ApiError(
                        409,
                        "COMMON_SAMPLES_EMPTY",
                        "The intersection of blind-eligible samples is empty; this board cannot be published",
                    )
                if row["status"] == "blocked_no_submissions":
                    raise ApiError(
                        409,
                        "NO_QUALIFYING_SUBMISSIONS",
                        "No team has an on-time valid submission; this board cannot be published",
                    )
                if row["status"] != "locked":
                    raise ApiError(409, "BOARD_NOT_PUBLISHABLE", f"board status {row['status']} is not publishable")

                common = json_loads(row["common_sample_ids_json"])
                score_count = conn.execute(
                    "SELECT COUNT(*) FROM board_scores WHERE board_id = ?", (board_id,)
                ).fetchone()[0]
                if not common or score_count == 0:
                    raise ApiError(
                        409,
                        "BOARD_NOT_PUBLISHABLE",
                        "A publishable board needs a non-empty common sample set and ranked teams",
                    )

                conn.execute(
                    "UPDATE board_versions SET status = 'published', published_at = ? WHERE board_id = ?",
                    (publish_time, board_id),
                )
                conn.execute(
                    "UPDATE rounds SET status = 'published', published_at = ? WHERE round_id = ?",
                    (publish_time, row["round_id"]),
                )
                conn.execute(
                    """
                    INSERT INTO board_events(board_id, event_type, actor_type, actor_id, payload_json, created_at)
                    VALUES (?, 'published', 'admin', ?, ?, ?)
                    """,
                    (board_id, actor_id, json_dumps({"published_at": publish_time}), publish_time),
                )

                if row["source_board_id"]:
                    conn.execute(
                        "UPDATE board_versions SET replacement_board_id = ? WHERE board_id = ?",
                        (board_id, row["source_board_id"]),
                    )
                    conn.execute(
                        """
                        INSERT INTO board_events(board_id, event_type, actor_type, actor_id, payload_json, created_at)
                        VALUES (?, 'replacement_published', 'admin', ?, ?, ?)
                        """,
                        (
                            row["source_board_id"],
                            actor_id,
                            json_dumps({"replacement_board_id": board_id}),
                            publish_time,
                        ),
                    )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return self.get_board(board_id, include_predictions=True)

    def unseal_board(self, board_id: str, *, actor_id: str = "admin", now: str | None = None) -> dict[str, Any]:
        unseal_time = normalize_time(now) if now is not None else utc_now()
        with self.lock:
            conn = connect(self.db_path)
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM board_versions WHERE board_id = ?", (board_id,)
                ).fetchone()
                if row is None:
                    raise ApiError(404, "BOARD_NOT_FOUND", f"board {board_id} was not found")
                if row["status"] not in ("published", "invalidated"):
                    raise ApiError(
                        409,
                        "LABELS_STILL_SEALED",
                        "Labels can only be explicitly unsealed after a board is public",
                    )
                if row["unsealed_at"] is None:
                    conn.execute(
                        "UPDATE board_versions SET unsealed_at = ? WHERE board_id = ?",
                        (unseal_time, board_id),
                    )
                    conn.execute(
                        """
                        INSERT INTO board_events(board_id, event_type, actor_type, actor_id, payload_json, created_at)
                        VALUES (?, 'labels_unsealed', 'admin', ?, '{}', ?)
                        """,
                        (board_id, actor_id, unseal_time),
                    )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return self.get_board(board_id)

    # ------------------------------------------------------------- leak makeup

    def invalidate_board_and_create_makeup(
        self,
        board_id: str,
        payload: dict[str, Any],
        *,
        actor_id: str = "admin",
        now: str | None = None,
    ) -> dict[str, Any]:
        event_time = normalize_time(now) if now is not None else utc_now()
        reason = payload.get("reason") if isinstance(payload, dict) else None
        if not isinstance(reason, str) or not reason.strip():
            raise ApiError(400, "INVALID_LEAK_REASON", "A non-empty leak/invalidation reason is required")

        corrections = payload.get("corrections", []) if isinstance(payload, dict) else []
        leak_sample_ids = payload.get("leak_sample_ids", []) if isinstance(payload, dict) else []
        if not isinstance(corrections, list) or not isinstance(leak_sample_ids, list):
            raise ApiError(400, "INVALID_LEAK_PAYLOAD", "corrections and leak_sample_ids must be lists")
        leak_ids = _id_list(leak_sample_ids, "leak_sample_ids", allow_empty=True)

        changes: list[dict[str, Any]] = list(corrections)
        for sid in leak_ids:
            changes.append(
                {
                    "sample_id": sid,
                    "attribution": "public",
                    "reason": f"发布后泄漏/公开：{reason.strip()}",
                }
            )

        makeup_deadline = None
        if isinstance(payload, dict) and payload.get("deadline") is not None:
            makeup_deadline = normalize_time(payload.get("deadline"))

        with self.lock:
            conn = connect(self.db_path)
            try:
                conn.execute("BEGIN IMMEDIATE")
                board = conn.execute(
                    "SELECT * FROM board_versions WHERE board_id = ?", (board_id,)
                ).fetchone()
                if board is None:
                    raise ApiError(404, "BOARD_NOT_FOUND", f"board {board_id} was not found")
                if board["status"] != "published":
                    if board["status"] == "invalidated":
                        raise ApiError(
                            409,
                            "BOARD_ALREADY_INVALIDATED",
                            "This board already has an invalidation/makeup workflow",
                            {"makeup_round_id": board["makeup_round_id"]},
                        )
                    raise ApiError(
                        409,
                        "BOARD_NOT_PUBLIC",
                        "Only a published public board can be invalidated after a leak",
                        {"board_status": board["status"]},
                    )

                correction_events = self._apply_changes_conn(
                    conn,
                    changes,
                    reason=reason.strip(),
                    actor_id=actor_id,
                    batch_id=uid("leakbatch"),
                    now=event_time,
                )

                old_round = conn.execute(
                    "SELECT * FROM rounds WHERE round_id = ?", (board["round_id"],)
                ).fetchone()
                if old_round is None:
                    raise ApiError(500, "ROUND_MISSING", "Source board round is missing")

                old_scores = conn.execute(
                    "SELECT team_id FROM board_scores WHERE board_id = ? ORDER BY rank",
                    (board_id,),
                ).fetchall()
                eligible_team_ids = [row["team_id"] for row in old_scores]
                if not eligible_team_ids:
                    raise ApiError(
                        409,
                        "NO_TEAMS_ON_SOURCE_BOARD",
                        "A makeup requires at least one team that submitted to the source board",
                    )

                makeup_round_id = uid("round")
                conn.execute(
                    """
                    INSERT INTO rounds(
                        round_id, title, kind, status, manifest_json, allowed_labels_json,
                        feature_fields_json, training_sample_ids_json, deadline,
                        source_board_id, eligible_team_ids_json, created_at, opened_at
                    ) VALUES (?, ?, 'makeup', 'open', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        makeup_round_id,
                        f"{old_round['title']} · 补赛（依据 {board_id}）",
                        old_round["manifest_json"],
                        old_round["allowed_labels_json"],
                        old_round["feature_fields_json"],
                        old_round["training_sample_ids_json"],
                        makeup_deadline,
                        board_id,
                        json_dumps(eligible_team_ids),
                        event_time,
                        event_time,
                    ),
                )

                # Carry forward known prior exposure facts for the same fixed
                # teams/models.  The makeup itself starts with no submissions;
                # only brand-new predictions are accepted.
                source_reports = conn.execute(
                    "SELECT * FROM exposure_reports WHERE round_id = ? AND status = 'active'",
                    (old_round["round_id"],),
                ).fetchall()
                copied_reports: list[dict[str, Any]] = []
                eligible_set = set(eligible_team_ids)
                for report in source_reports:
                    if report["team_id"] not in eligible_set:
                        continue
                    new_report_id = uid("rpt")
                    conn.execute(
                        """
                        INSERT INTO exposure_reports(
                            report_id, round_id, team_id, sample_ids_json, reason,
                            status, source_report_id, created_at
                        ) VALUES (?, ?, ?, ?, ?, 'active', ?, ?)
                        """,
                        (
                            new_report_id,
                            makeup_round_id,
                            report["team_id"],
                            report["sample_ids_json"],
                            f"继承自旧榜 {board_id}：{report['reason'] or 'team exposure report'}",
                            report["report_id"],
                            event_time,
                        ),
                    )
                    copied_reports.append(
                        {
                            "report_id": new_report_id,
                            "source_report_id": report["report_id"],
                            "team_id": report["team_id"],
                            "sample_ids": json_loads(report["sample_ids_json"]),
                        }
                    )

                conn.execute(
                    """
                    UPDATE board_versions
                    SET status = 'invalidated', invalidated_at = ?, invalid_reason = ?,
                        makeup_round_id = ?
                    WHERE board_id = ?
                    """,
                    (event_time, reason.strip(), makeup_round_id, board_id),
                )
                conn.execute(
                    """
                    INSERT INTO board_events(board_id, event_type, actor_type, actor_id, payload_json, created_at)
                    VALUES (?, 'invalidated', 'admin', ?, ?, ?)
                    """,
                    (
                        board_id,
                        actor_id,
                        json_dumps(
                            {
                                "reason": reason.strip(),
                                "correction_events": correction_events,
                                "leak_sample_ids": leak_ids,
                                "makeup_round_id": makeup_round_id,
                                "eligible_team_ids": eligible_team_ids,
                                "copied_reports": copied_reports,
                            }
                        ),
                        event_time,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO board_events(board_id, event_type, actor_type, actor_id, payload_json, created_at)
                    VALUES (?, 'makeup_created', 'admin', ?, ?, ?)
                    """,
                    (
                        board_id,
                        actor_id,
                        json_dumps(
                            {
                                "makeup_round_id": makeup_round_id,
                                "eligible_team_ids": eligible_team_ids,
                                "copied_report_count": len(copied_reports),
                            }
                        ),
                        event_time,
                    ),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

        return {
            "old_board": self.get_board(board_id),
            "makeup_round": self.get_round(makeup_round_id),
            "eligible_team_ids": eligible_team_ids,
            "correction_events": correction_events,
        }

    # ------------------------------------------------------------- traceability

    def get_trace(self, board_id: str) -> dict[str, Any]:
        board = self.get_board(board_id, include_predictions=False)
        round_data = self.get_round(board["round_id"])

        source_board = None
        if board.get("source_board_id"):
            source_board = self.get_board(board["source_board_id"], include_predictions=False)

        # If the requested board is the old public board, its makeup round is
        # linked by board.makeup_round_id.  If it is the makeup board, its round
        # carries source_board_id.
        makeup_round_id = board.get("makeup_round_id")
        if not makeup_round_id and round_data.get("kind") == "makeup":
            makeup_round_id = round_data["round_id"]

        makeup_round = self.get_round(makeup_round_id) if makeup_round_id else None
        replacement_board = None
        replacement_id = board.get("replacement_board_id")
        if not replacement_id and makeup_round:
            boards = self.list_boards_for_round(makeup_round["round_id"])
            published = [item for item in boards if item["status"] == "published"]
            if published:
                replacement_id = published[-1]["board_id"]
        if replacement_id:
            replacement_board = self.get_board(replacement_id, include_predictions=False)

        checks = self.verify_chain(
            old_board=source_board if board.get("kind") == "makeup" else board,
            makeup_round=makeup_round,
            makeup_board=replacement_board
            if board.get("kind") == "original"
            else board,
        )

        return {
            "requested_board_id": board_id,
            "board": board,
            "round": round_data,
            "source_board": source_board,
            "makeup_round": makeup_round,
            "replacement_board": replacement_board,
            "events": board["events"],
            "checks": checks,
        }

    def verify_chain(
        self,
        *,
        old_board: dict[str, Any] | None,
        makeup_round: dict[str, Any] | None,
        makeup_board: dict[str, Any] | None,
    ) -> dict[str, Any]:
        checks: dict[str, Any] = {}
        if old_board is None:
            return {"applicable": False, "checks": {}}

        old_score_teams = [item["team_id"] for item in old_board.get("ranking", [])]
        checks["old_board_retained_and_invalidated"] = (
            old_board.get("status") == "invalidated"
            and old_board.get("invalidated_at") is not None
            and len(old_score_teams) > 0
        )
        checks["old_scores_remain_snapshot"] = all(
            item.get("correct_count") is not None and item.get("prediction") is None
            for item in old_board.get("ranking", [])
        )

        makeup_eligible = (makeup_round or {}).get("eligible_team_ids") or []
        checks["makeup_round_linked_to_old_board"] = bool(
            makeup_round
            and makeup_round.get("kind") == "makeup"
            and makeup_round.get("source_board_id") == old_board["board_id"]
            and old_board.get("makeup_round_id") == makeup_round["round_id"]
        )
        checks["makeup_eligibility_exactly_old_submitters"] = set(makeup_eligible) == set(
            old_score_teams
        ) and len(makeup_eligible) == len(old_score_teams)

        if makeup_board is not None:
            new_score_teams = [item["team_id"] for item in makeup_board.get("ranking", [])]
            old_submission_ids = {
                item["submission_id"] for item in old_board.get("ranking", [])
            }
            new_submission_ids = {
                item["submission_id"] for item in makeup_board.get("ranking", [])
            }
            checks["makeup_board_linked_to_old_board"] = (
                makeup_board.get("kind") == "makeup"
                and makeup_board.get("source_board_id") == old_board["board_id"]
                and makeup_board.get("status") == "published"
            )
            checks["makeup_teams_match_eligibility"] = set(new_score_teams) == set(
                makeup_eligible
            )
            checks["submission_ids_disjoint"] = old_submission_ids.isdisjoint(new_submission_ids)
            checks["old_board_points_to_replacement"] = (
                old_board.get("replacement_board_id") == makeup_board["board_id"]
            )
        else:
            checks["makeup_board_linked_to_old_board"] = False
            checks["makeup_teams_match_eligibility"] = False
            checks["submission_ids_disjoint"] = False
            checks["old_board_points_to_replacement"] = False

        checks["all_passed"] = all(bool(value) for value in checks.values())
        return {"applicable": True, "checks": checks}
