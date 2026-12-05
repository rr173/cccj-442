"""On-site defense scheduling service (答辩排程).

This module adds a two-batch notification workflow next to the existing
challenge backend and shares the same SQLite file:

* teaching staff maintain classroom *slots* (room + start/end) and may occupy
  or release them for other teaching activities, queryable as records;
* the organizer registers an event: the early/late preliminary rounds, the
  number of top teams each batch takes, the slots each team may use, and the
  guaranteed roster combinations (one first-batch list plus one possible
  second-batch list per combination);
* activation is accepted only if every possible first-batch list has a
  concrete notification plan under which *every* second-batch list paired
  with it can still be fully scheduled;
* after activation, teaching occupancies are rejected when they touch a sent
  notification or destroy any still-guaranteed combination;
* each batch is confirmed exactly once against a currently valid published
  board of the corresponding preliminary round, taking the top N ranked
  teams.  The first confirmation sends concrete slot notifications while
  preserving every still-possible second list; the second one only accepts a
  roster paired with the confirmed first list and sends its notifications;
* sent notifications are immutable commitments: their slots stay fixed even
  if the board they were based on later becomes invalid;
* teams query their own attendance notifications with their existing token.

All writes run inside the service lock plus ``BEGIN IMMEDIATE`` so that
confirmation and classroom occupancy interleave into a serial order and a
failed operation leaves no partial occupancy or notification behind.
"""

from __future__ import annotations

import hmac
import os
import re
import sqlite3
from typing import Any

from .db import (
    connect,
    hash_token,
    init_db,
    json_dumps,
    json_loads,
    normalize_time,
    uid,
    utc_now,
)
from .defense_solver import bipartite_match, robust_first_assignment
from .errors import ApiError
from .locks import lock_for

EVENT_ID_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,119}$")
SLOT_ID_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.:/@-]{0,119}$")
COMBO_ID_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.:/@-]{0,119}$")

MAX_SLOTS = 24
MAX_COMBOS = 16
MAX_TEAMS_PER_COMBO = 8
MAX_OCCUPANCY_PURPOSE = 200
MAX_REFERENCE = 200


def _text(value: Any, field: str, *, max_length: int = 200) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ApiError(400, "INVALID_REQUEST", f"{field} must be a non-empty string")
    text = value.strip()
    if len(text) > max_length:
        raise ApiError(400, "INVALID_REQUEST", f"{field} is too long")
    return text


def _id_list(value: Any, field: str) -> list[str]:
    if not isinstance(value, list) or not value:
        raise ApiError(400, "INVALID_REQUEST", f"{field} must be a non-empty list")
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
    return result


def _positive_int(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ApiError(400, "INVALID_REQUEST", f"{field} must be a positive integer")
    return value


def _overlaps(start_a: str, end_a: str, start_b: str, end_b: str) -> bool:
    return start_a < end_b and start_b < end_a


class DefenseService:
    """Thread-safe façade for defense events, slots, occupancies and notices."""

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

    # ------------------------------------------------------------- helpers

    def _log(self, conn: Any, event_id: str, event_type: str, payload: Any) -> None:
        conn.execute(
            """
            INSERT INTO defense_event_log(event_id, event_type, actor_id, payload_json, created_at)
            VALUES (?, ?, 'admin', ?, ?)
            """,
            (event_id, event_type, json_dumps(payload), utc_now()),
        )

    def _get_event_conn(self, conn: Any, event_id: str) -> Any:
        row = conn.execute(
            "SELECT * FROM defense_events WHERE event_id = ?", (event_id,)
        ).fetchone()
        if row is None:
            raise ApiError(404, "DEFENSE_EVENT_NOT_FOUND", f"defense event {event_id} was not found")
        return row

    def _load_slots(self, conn: Any, event_id: str) -> dict[str, dict[str, Any]]:
        rows = conn.execute(
            "SELECT event_id, slot_id, room, start_at, end_at, created_at "
            "FROM defense_slots WHERE event_id = ? ORDER BY slot_id",
            (event_id,),
        ).fetchall()
        return {row["slot_id"]: dict(row) for row in rows}

    def _load_allowed(self, conn: Any, event_id: str) -> dict[str, set[str]]:
        rows = conn.execute(
            "SELECT team_id, slot_id FROM defense_team_slots WHERE event_id = ?",
            (event_id,),
        ).fetchall()
        allowed: dict[str, set[str]] = {}
        for row in rows:
            allowed.setdefault(row["team_id"], set()).add(row["slot_id"])
        return allowed

    def _load_combos(self, conn: Any, event_id: str) -> list[dict[str, Any]]:
        rows = conn.execute(
            "SELECT * FROM defense_combos WHERE event_id = ? ORDER BY combo_index",
            (event_id,),
        ).fetchall()
        combos = []
        for row in rows:
            combos.append(
                {
                    "combo_id": row["combo_id"],
                    "combo_index": row["combo_index"],
                    "first_teams": json_loads(row["first_teams_json"]),
                    "second_teams": json_loads(row["second_teams_json"]),
                }
            )
        return combos

    def _active_occupancy_slots(self, conn: Any, event_id: str) -> set[str]:
        rows = conn.execute(
            "SELECT slot_id FROM defense_occupancies WHERE event_id = ? AND status = 'active'",
            (event_id,),
        ).fetchall()
        return {row["slot_id"] for row in rows}

    def _notification_slots(self, conn: Any, event_id: str) -> set[str]:
        rows = conn.execute(
            "SELECT slot_id FROM defense_notifications WHERE event_id = ?", (event_id,)
        ).fetchall()
        return {row["slot_id"] for row in rows}

    def _free_slots(self, conn: Any, event_id: str) -> set[str]:
        return (
            set(self._load_slots(conn, event_id))
            - self._active_occupancy_slots(conn, event_id)
            - self._notification_slots(conn, event_id)
        )

    def _board_round_family(self, conn: Any, board_id: str, expected_round_id: str) -> bool:
        """True when the board's round is the configured one or its makeup line.

        A leak-driven makeup round keeps the same preliminary-round lineage via
        ``rounds.source_board_id``; boards of those rounds are still boards of
        the configured early/late preliminary round family.
        """

        row = conn.execute(
            "SELECT round_id FROM board_versions WHERE board_id = ?", (board_id,)
        ).fetchone()
        if row is None:
            raise ApiError(404, "BOARD_NOT_FOUND", f"board {board_id} was not found")
        seen: set[str] = set()
        round_id = row["round_id"]
        while round_id and round_id not in seen:
            if round_id == expected_round_id:
                return True
            seen.add(round_id)
            round_row = conn.execute(
                "SELECT source_board_id FROM rounds WHERE round_id = ?", (round_id,)
            ).fetchone()
            if round_row is None or not round_row["source_board_id"]:
                return False
            source_board = conn.execute(
                "SELECT round_id FROM board_versions WHERE board_id = ?",
                (round_row["source_board_id"],),
            ).fetchone()
            round_id = source_board["round_id"] if source_board else None
        return False

    def _board_top_teams(self, conn: Any, board_id: str, quota: int) -> list[str]:
        """Validate a referenced board and return its top ``quota`` ranked teams."""

        row = conn.execute(
            "SELECT board_id, round_id, status FROM board_versions WHERE board_id = ?",
            (board_id,),
        ).fetchone()
        if row is None:
            raise ApiError(404, "BOARD_NOT_FOUND", f"board {board_id} was not found")
        if row["status"] != "published":
            raise ApiError(
                409,
                "BOARD_NOT_VALID_PUBLIC",
                "The referenced board is not a currently valid public board",
                {"board_id": board_id, "board_status": row["status"]},
            )
        score_rows = conn.execute(
            "SELECT team_id FROM board_scores WHERE board_id = ? ORDER BY rank",
            (board_id,),
        ).fetchall()
        if len(score_rows) < quota:
            raise ApiError(
                409,
                "BOARD_QUOTA_INSUFFICIENT",
                "The board does not rank enough teams for the configured batch size",
                {"board_id": board_id, "ranked_teams": len(score_rows), "required": quota},
            )
        return [row["team_id"] for row in score_rows[:quota]]

    # ------------------------------------------------------------- events

    def create_event(self, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ApiError(400, "INVALID_REQUEST", "Request body must be a JSON object")
        event_id = payload.get("event_id") or uid("defense")
        if not isinstance(event_id, str) or not EVENT_ID_RE.match(event_id):
            raise ApiError(400, "INVALID_EVENT_ID", "event_id must be 1-120 URL-safe characters")
        title = _text(payload.get("title"), "title", max_length=200)
        early_round_id = _text(payload.get("early_round_id"), "early_round_id", max_length=120)
        late_round_id = _text(payload.get("late_round_id"), "late_round_id", max_length=120)
        first_quota = _positive_int(payload.get("first_quota"), "first_quota")
        second_quota = _positive_int(payload.get("second_quota"), "second_quota")
        if first_quota + second_quota > MAX_TEAMS_PER_COMBO:
            raise ApiError(
                400,
                "INVALID_REQUEST",
                f"first_quota + second_quota must not exceed {MAX_TEAMS_PER_COMBO}",
            )
        now = utc_now()
        with self.lock:
            conn = connect(self.db_path)
            try:
                conn.execute("BEGIN IMMEDIATE")
                if conn.execute(
                    "SELECT 1 FROM defense_events WHERE event_id = ?", (event_id,)
                ).fetchone():
                    raise ApiError(409, "DEFENSE_EVENT_EXISTS", f"event {event_id} already exists")
                for round_id in (early_round_id, late_round_id):
                    if conn.execute(
                        "SELECT 1 FROM rounds WHERE round_id = ?", (round_id,)
                    ).fetchone() is None:
                        raise ApiError(
                            404, "ROUND_NOT_FOUND", f"round {round_id} was not found"
                        )
                conn.execute(
                    """
                    INSERT INTO defense_events(
                        event_id, title, early_round_id, late_round_id,
                        first_quota, second_quota, status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'draft', ?, ?)
                    """,
                    (event_id, title, early_round_id, late_round_id,
                     first_quota, second_quota, now, now),
                )
                self._log(conn, event_id, "event_created",
                          {"early_round_id": early_round_id, "late_round_id": late_round_id,
                           "first_quota": first_quota, "second_quota": second_quota})
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return self.get_event(event_id)

    def get_event(self, event_id: str) -> dict[str, Any]:
        conn = connect(self.db_path)
        try:
            row = conn.execute(
                "SELECT * FROM defense_events WHERE event_id = ?", (event_id,)
            ).fetchone()
            if row is None:
                raise ApiError(404, "DEFENSE_EVENT_NOT_FOUND", f"defense event {event_id} was not found")
            data = dict(row)
            data["first_teams"] = json_loads(data["first_teams_json"]) if data["first_teams_json"] else None
            data.pop("first_teams_json", None)
            data["slots"] = list(self._load_slots(conn, event_id).values())
            data["combinations"] = self._load_combos(conn, event_id)
            data["active_occupancies"] = self.list_occupancies(event_id, active_only=True, conn=conn)
            data["notifications"] = self._notifications_for_event(conn, event_id)
            data["free_slot_ids"] = sorted(self._free_slots(conn, event_id))
            return data
        finally:
            conn.close()

    def list_events(self) -> list[dict[str, Any]]:
        conn = connect(self.db_path)
        try:
            rows = conn.execute(
                "SELECT event_id, title, status, early_round_id, late_round_id, "
                "first_quota, second_quota, created_at FROM defense_events ORDER BY created_at, event_id"
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    # -------------------------------------------------------------- slots

    def replace_slots(self, event_id: str, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict) or not isinstance(payload.get("slots"), list):
            raise ApiError(400, "INVALID_REQUEST", "payload needs a 'slots' list")
        raw_slots = payload["slots"]
        if not raw_slots:
            raise ApiError(400, "INVALID_REQUEST", "slots must not be empty")
        if len(raw_slots) > MAX_SLOTS:
            raise ApiError(
                400, "TOO_MANY_SLOTS", f"an event supports at most {MAX_SLOTS} slots",
                {"received": len(raw_slots), "maximum": MAX_SLOTS},
            )
        parsed: list[dict[str, str]] = []
        seen_ids: set[str] = set()
        for index, item in enumerate(raw_slots):
            if not isinstance(item, dict):
                raise ApiError(400, "INVALID_SLOT", f"slots[{index}] must be an object")
            slot_id = item.get("slot_id") or f"slot-{index + 1}"
            if not isinstance(slot_id, str) or not SLOT_ID_RE.match(slot_id):
                raise ApiError(400, "INVALID_SLOT_ID", f"slots[{index}].slot_id is invalid")
            if slot_id in seen_ids:
                raise ApiError(400, "DUPLICATE_SLOT", f"duplicate slot_id {slot_id}")
            seen_ids.add(slot_id)
            room = _text(item.get("room"), f"slots[{index}].room", max_length=120)
            try:
                start_at = normalize_time(item.get("start_at"))
                end_at = normalize_time(item.get("end_at"))
            except ValueError as exc:
                raise ApiError(400, "INVALID_SLOT_TIME", str(exc)) from exc
            if not start_at or not end_at or end_at <= start_at:
                raise ApiError(400, "INVALID_SLOT_TIME", "end_at must be after start_at")
            parsed.append(
                {"slot_id": slot_id, "room": room, "start_at": start_at, "end_at": end_at}
            )

        # Same-room slots must not overlap.
        by_room: dict[str, list[dict[str, str]]] = {}
        for slot in parsed:
            by_room.setdefault(slot["room"], []).append(slot)
        for room, room_slots in by_room.items():
            ordered = sorted(room_slots, key=lambda s: s["start_at"])
            for earlier, later in zip(ordered, ordered[1:]):
                if _overlaps(earlier["start_at"], earlier["end_at"],
                             later["start_at"], later["end_at"]):
                    raise ApiError(
                        409,
                        "SLOT_OVERLAP",
                        f"slots in room {room} must not overlap",
                        {"room": room, "slots": [earlier["slot_id"], later["slot_id"]]},
                    )

        now = utc_now()
        with self.lock:
            conn = connect(self.db_path)
            try:
                conn.execute("BEGIN IMMEDIATE")
                event = self._get_event_conn(conn, event_id)
                if event["status"] != "draft":
                    raise ApiError(
                        409, "EVENT_NOT_EDITABLE",
                        "slots can only be replaced while the event is in draft",
                    )
                conn.execute("DELETE FROM defense_slots WHERE event_id = ?", (event_id,))
                for slot in parsed:
                    conn.execute(
                        """
                        INSERT INTO defense_slots(event_id, slot_id, room, start_at, end_at, created_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (event_id, slot["slot_id"], slot["room"],
                         slot["start_at"], slot["end_at"], now),
                    )
                conn.execute(
                    "UPDATE defense_events SET updated_at = ? WHERE event_id = ?", (now, event_id)
                )
                self._log(conn, event_id, "slots_replaced", {"slot_count": len(parsed)})
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return {"event_id": event_id, "slots": parsed}

    # ----------------------------------------------------- team eligibility

    def replace_team_slots(self, event_id: str, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict) or not isinstance(payload.get("entries"), list):
            raise ApiError(400, "INVALID_REQUEST", "payload needs an 'entries' list")
        entries = payload["entries"]
        if not entries:
            raise ApiError(400, "INVALID_REQUEST", "entries must not be empty")
        parsed: list[tuple[str, list[str]]] = []
        for index, item in enumerate(entries):
            if not isinstance(item, dict) or "team_id" not in item:
                raise ApiError(400, "INVALID_REQUEST", f"entries[{index}] needs team_id")
            team_id = str(item["team_id"])
            slot_ids = _id_list(item.get("slot_ids"), f"entries[{index}].slot_ids")
            parsed.append((team_id, slot_ids))
        with self.lock:
            conn = connect(self.db_path)
            try:
                conn.execute("BEGIN IMMEDIATE")
                event = self._get_event_conn(conn, event_id)
                if event["status"] != "draft":
                    raise ApiError(
                        409, "EVENT_NOT_EDITABLE",
                        "team slot eligibility can only be changed while the event is in draft",
                    )
                slot_rows = self._load_slots(conn, event_id)
                for team_id, slot_ids in parsed:
                    if conn.execute(
                        "SELECT 1 FROM teams WHERE team_id = ?", (team_id,)
                    ).fetchone() is None:
                        raise ApiError(404, "TEAM_NOT_FOUND", f"team {team_id} was not found")
                    unknown = [sid for sid in slot_ids if sid not in slot_rows]
                    if unknown:
                        raise ApiError(
                            400, "SLOT_NOT_FOUND",
                            "one or more slots are not defined for this event",
                            {"unknown_slot_ids": unknown},
                        )
                conn.execute("DELETE FROM defense_team_slots WHERE event_id = ?", (event_id,))
                for team_id, slot_ids in parsed:
                    for slot_id in slot_ids:
                        conn.execute(
                            """
                            INSERT INTO defense_team_slots(event_id, team_id, slot_id)
                            VALUES (?, ?, ?)
                            """,
                            (event_id, team_id, slot_id),
                        )
                conn.execute(
                    "UPDATE defense_events SET updated_at = ? WHERE event_id = ?",
                    (utc_now(), event_id),
                )
                self._log(conn, event_id, "team_slots_replaced",
                          {"team_count": len(parsed)})
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return {
            "event_id": event_id,
            "entries": [{"team_id": team_id, "slot_ids": slot_ids}
                        for team_id, slot_ids in parsed],
        }

    def list_team_slots(self, event_id: str) -> dict[str, Any]:
        conn = connect(self.db_path)
        try:
            self._get_event_conn(conn, event_id)
            allowed = self._load_allowed(conn, event_id)
            return {
                "event_id": event_id,
                "entries": [
                    {"team_id": team_id, "slot_ids": sorted(slot_ids)}
                    for team_id, slot_ids in sorted(allowed.items())
                ],
            }
        finally:
            conn.close()

    # ------------------------------------------------------------- combos

    def add_combo(self, event_id: str, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ApiError(400, "INVALID_REQUEST", "Request body must be a JSON object")
        first_teams = _id_list(payload.get("first_teams"), "first_teams")
        second_teams = _id_list(payload.get("second_teams"), "second_teams")
        combo_id = payload.get("combo_id") or uid("combo")
        if not isinstance(combo_id, str) or not COMBO_ID_RE.match(combo_id):
            raise ApiError(400, "INVALID_COMBO_ID", "combo_id must be 1-120 URL-safe characters")
        now = utc_now()
        with self.lock:
            conn = connect(self.db_path)
            try:
                conn.execute("BEGIN IMMEDIATE")
                event = self._get_event_conn(conn, event_id)
                if event["status"] != "draft":
                    raise ApiError(
                        409, "EVENT_NOT_EDITABLE",
                        "combinations can only be added while the event is in draft",
                    )
                quota_first = event["first_quota"]
                quota_second = event["second_quota"]
                if len(first_teams) != quota_first:
                    raise ApiError(
                        400, "COMBO_QUOTA_MISMATCH",
                        "first_teams length must equal the event first_quota",
                        {"received": len(first_teams), "required": quota_first},
                    )
                if len(second_teams) != quota_second:
                    raise ApiError(
                        400, "COMBO_QUOTA_MISMATCH",
                        "second_teams length must equal the event second_quota",
                        {"received": len(second_teams), "required": quota_second},
                    )
                if set(first_teams) & set(second_teams):
                    raise ApiError(
                        400, "COMBO_TEAM_OVERLAP",
                        "the two batches of one combination must not share teams",
                    )
                combo_count = conn.execute(
                    "SELECT COUNT(*) FROM defense_combos WHERE event_id = ?", (event_id,)
                ).fetchone()[0]
                if combo_count >= MAX_COMBOS:
                    raise ApiError(
                        400, "TOO_MANY_COMBOS",
                        f"an event supports at most {MAX_COMBOS} combinations",
                    )
                if conn.execute(
                    "SELECT 1 FROM defense_combos WHERE combo_id = ?", (combo_id,)
                ).fetchone():
                    raise ApiError(409, "COMBO_ALREADY_EXISTS", f"combo {combo_id} exists")

                slot_rows = self._load_slots(conn, event_id)
                if not slot_rows:
                    raise ApiError(400, "SLOTS_REQUIRED", "define slots before adding combinations")
                allowed = self._load_allowed(conn, event_id)
                for team_id in first_teams + second_teams:
                    if conn.execute(
                        "SELECT 1 FROM teams WHERE team_id = ?", (team_id,)
                    ).fetchone() is None:
                        raise ApiError(404, "TEAM_NOT_FOUND", f"team {team_id} was not found")
                    team_slots = allowed.get(team_id, set())
                    if not team_slots or not team_slots <= set(slot_rows):
                        raise ApiError(
                            400, "TEAM_SLOTS_REQUIRED",
                            f"team {team_id} needs usable slots configured for the event",
                        )
                # The same roster pair must not be registered twice.
                duplicate = conn.execute(
                    """
                    SELECT combo_id FROM defense_combos
                    WHERE event_id = ? AND first_teams_json = ? AND second_teams_json = ?
                    """,
                    (event_id, json_dumps(first_teams), json_dumps(second_teams)),
                ).fetchone()
                if duplicate is not None:
                    raise ApiError(
                        409, "DUPLICATE_COMBINATION",
                        "this first/second roster pair is already registered",
                    )
                next_index = conn.execute(
                    "SELECT COALESCE(MAX(combo_index) + 1, 0) FROM defense_combos WHERE event_id = ?",
                    (event_id,),
                ).fetchone()[0]
                conn.execute(
                    """
                    INSERT INTO defense_combos(
                        combo_id, event_id, combo_index, first_teams_json, second_teams_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (combo_id, event_id, next_index,
                     json_dumps(first_teams), json_dumps(second_teams), now),
                )
                conn.execute(
                    "UPDATE defense_events SET updated_at = ? WHERE event_id = ?", (now, event_id)
                )
                self._log(conn, event_id, "combo_added",
                          {"combo_id": combo_id, "first_teams": first_teams,
                           "second_teams": second_teams})
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return {"event_id": event_id, "combo": self._get_combo(combo_id)}

    def _get_combo(self, combo_id: str) -> dict[str, Any]:
        conn = connect(self.db_path)
        try:
            row = conn.execute(
                "SELECT * FROM defense_combos WHERE combo_id = ?", (combo_id,)
            ).fetchone()
            if row is None:
                raise ApiError(404, "COMBO_NOT_FOUND", f"combo {combo_id} was not found")
            return {
                "combo_id": row["combo_id"],
                "event_id": row["event_id"],
                "combo_index": row["combo_index"],
                "first_teams": json_loads(row["first_teams_json"]),
                "second_teams": json_loads(row["second_teams_json"]),
            }
        finally:
            conn.close()

    # --------------------------------------------------------- feasibility

    def _guarantee_check(
        self,
        conn: Any,
        event_id: str,
        *,
        extra_blocked: set[str] | None = None,
    ) -> dict[str, Any]:
        """Check every still-guaranteed combination under the current state.

        The meaning depends on the event lifecycle:

        * ``draft`` / ``active``: each distinct first-batch roster needs a
          robust assignment that keeps *all* its paired second rosters
          schedulable (full two-stage guarantee);
        * ``first_confirmed``: the first batch is fixed, so only the still
          possible second rosters need a perfect matching in the slots left
          after teaching occupancies and sent notifications.
        """

        event = self._get_event_conn(conn, event_id)
        slots = self._load_slots(conn, event_id)
        allowed = self._load_allowed(conn, event_id)
        combos = self._load_combos(conn, event_id)
        if not combos:
            raise ApiError(
                400, "COMBINATIONS_REQUIRED",
                "at least one guaranteed combination is required",
            )
        blocked = self._active_occupancy_slots(conn, event_id) | self._notification_slots(conn, event_id)
        if extra_blocked:
            blocked |= extra_blocked
        unknown_blocked = blocked - set(slots)
        if unknown_blocked:  # defensive; should never happen
            raise ApiError(500, "INTERNAL_STATE", f"unknown slots {sorted(unknown_blocked)}")

        if event["status"] in ("draft", "active"):
            grouped: dict[tuple[str, ...], list[list[str]]] = {}
            for combo in combos:
                grouped.setdefault(tuple(combo["first_teams"]), []).append(combo["second_teams"])
            failures = []
            plans: dict[str, dict[str, str]] = {}
            for first_tuple, second_lists in grouped.items():
                first_teams = list(first_tuple)
                assignment = robust_first_assignment(
                    first_teams, second_lists, allowed, set(blocked)
                )
                if assignment is None:
                    failures.append({"first_teams": first_teams,
                                     "second_rosters": second_lists})
                else:
                    plans[",".join(first_tuple)] = assignment
            return {"feasible": not failures, "failures": failures,
                    "example_plans": plans, "blocked_slot_ids": sorted(blocked)}

        # First batch confirmed: only the second rosters still paired with the
        # confirmed first list remain guaranteed; the other first rosters can
        # no longer occur and are dropped from the guarantee set.
        confirmed_first = (
            set(json_loads(event["first_teams_json"]))
            if event["first_teams_json"] else None
        )
        failures = []
        for combo in combos:
            if confirmed_first is not None and set(combo["first_teams"]) != confirmed_first:
                continue
            if bipartite_match(combo["second_teams"], allowed, set(blocked)) is None:
                failures.append({"combo_id": combo["combo_id"],
                                 "second_teams": combo["second_teams"]})
        return {"feasible": not failures, "failures": failures,
                "example_plans": {}, "blocked_slot_ids": sorted(blocked)}

    def activate(self, event_id: str) -> dict[str, Any]:
        with self.lock:
            conn = connect(self.db_path)
            try:
                conn.execute("BEGIN IMMEDIATE")
                event = self._get_event_conn(conn, event_id)
                if event["status"] != "draft":
                    raise ApiError(
                        409, "EVENT_NOT_DRAFT",
                        "only a draft event can be activated",
                        {"status": event["status"]},
                    )
                check = self._guarantee_check(conn, event_id)
                if not check["feasible"]:
                    raise ApiError(
                        409, "DEFENSE_INFEASIBLE",
                        "no schedule can guarantee every registered combination; "
                        "activation was rejected and nothing was changed",
                        {"failures": check["failures"]},
                    )
                now = utc_now()
                conn.execute(
                    "UPDATE defense_events SET status = 'active', activated_at = ?, updated_at = ? "
                    "WHERE event_id = ?",
                    (now, now, event_id),
                )
                self._log(conn, event_id, "event_activated",
                          {"blocked_slot_ids": check["blocked_slot_ids"]})
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return self.get_event(event_id)

    # --------------------------------------------------------- occupancies

    def occupy_slots(self, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ApiError(400, "INVALID_REQUEST", "Request body must be a JSON object")
        event_id = _text(payload.get("event_id"), "event_id", max_length=120)
        slot_ids = _id_list(payload.get("slot_ids"), "slot_ids")
        purpose = _text(payload.get("purpose"), "purpose", max_length=MAX_OCCUPANCY_PURPOSE)
        reference = payload.get("reference")
        if reference is not None:
            if not isinstance(reference, str) or not reference.strip():
                raise ApiError(400, "INVALID_REQUEST", "reference must be a non-empty string")
            reference = reference.strip()[:MAX_REFERENCE]
        now = utc_now()
        with self.lock:
            conn = connect(self.db_path)
            try:
                conn.execute("BEGIN IMMEDIATE")
                event = self._get_event_conn(conn, event_id)
                slots = self._load_slots(conn, event_id)
                unknown = [sid for sid in slot_ids if sid not in slots]
                if unknown:
                    raise ApiError(
                        400, "SLOT_NOT_FOUND",
                        "one or more slots are not defined for this event",
                        {"unknown_slot_ids": unknown},
                    )
                committed = self._notification_slots(conn, event_id)
                touched_committed = sorted(set(slot_ids) & committed)
                if touched_committed:
                    raise ApiError(
                        409, "SLOT_COMMITTED_NOTIFICATION",
                        "these slots already carry sent attendance notifications and are fixed",
                        {"slot_ids": touched_committed},
                    )
                active = self._active_occupancy_slots(conn, event_id)
                already = sorted(set(slot_ids) & active)
                if already:
                    raise ApiError(
                        409, "SLOT_ALREADY_OCCUPIED",
                        "one or more slots are already occupied by another teaching activity",
                        {"slot_ids": already},
                    )
                # Guarantee guard: tentatively block the requested slots.
                if event["status"] in ("active", "first_confirmed"):
                    check = self._guarantee_check(
                        conn, event_id, extra_blocked=set(slot_ids)
                    )
                    if not check["feasible"]:
                        raise ApiError(
                            409, "OCCUPANCY_BREAKS_GUARANTEE",
                            "the occupancy would make a still-guaranteed combination unschedulable; "
                            "no occupancy was recorded",
                            {"failures": check["failures"]},
                        )
                records = []
                for slot_id in slot_ids:
                    occupancy_id = uid("occ")
                    conn.execute(
                        """
                        INSERT INTO defense_occupancies(
                            occupancy_id, event_id, slot_id, purpose, reference,
                            status, created_at
                        ) VALUES (?, ?, ?, ?, ?, 'active', ?)
                        """,
                        (occupancy_id, event_id, slot_id, purpose, reference, now),
                    )
                    records.append(
                        {"occupancy_id": occupancy_id, "event_id": event_id,
                         "slot_id": slot_id, "purpose": purpose, "reference": reference,
                         "status": "active", "created_at": now}
                    )
                conn.execute(
                    "UPDATE defense_events SET updated_at = ? WHERE event_id = ?", (now, event_id)
                )
                self._log(conn, event_id, "slots_occupied",
                          {"slot_ids": slot_ids, "purpose": purpose, "reference": reference})
                conn.commit()
            except Exception as exc:
                self._rollback_and_translate(conn, exc)
            finally:
                conn.close()
        return {"occupancies": records}

    def release_slots(self, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ApiError(400, "INVALID_REQUEST", "Request body must be a JSON object")
        slot_ids = _id_list(payload.get("slot_ids"), "slot_ids")
        now = utc_now()
        with self.lock:
            conn = connect(self.db_path)
            try:
                conn.execute("BEGIN IMMEDIATE")
                released = []
                missing: list[str] = []
                for slot_id in slot_ids:
                    row = conn.execute(
                        "SELECT * FROM defense_occupancies WHERE slot_id = ? AND status = 'active'",
                        (slot_id,),
                    ).fetchone()
                    if row is None:
                        missing.append(slot_id)
                        continue
                    conn.execute(
                        "UPDATE defense_occupancies SET status = 'released', released_at = ? "
                        "WHERE occupancy_id = ?",
                        (now, row["occupancy_id"]),
                    )
                    released.append(
                        {"occupancy_id": row["occupancy_id"], "event_id": row["event_id"],
                         "slot_id": slot_id, "released_at": now}
                    )
                if missing:
                    raise ApiError(
                        404, "OCCUPANCY_NOT_FOUND",
                        "no active teaching occupancy exists for one or more slots",
                        {"slot_ids": missing},
                    )
                event_ids = {item["event_id"] for item in released}
                for event_id in event_ids:
                    conn.execute(
                        "UPDATE defense_events SET updated_at = ? WHERE event_id = ?",
                        (now, event_id),
                    )
                    self._log(conn, event_id, "slots_released",
                              {"slot_ids": [item["slot_id"] for item in released
                                            if item["event_id"] == event_id]})
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return {"released": released}

    def list_occupancies(
        self,
        event_id: str,
        *,
        active_only: bool = False,
        conn: Any = None,
    ) -> list[dict[str, Any]]:
        own_conn = conn is None
        if own_conn:
            conn = connect(self.db_path)
        try:
            sql = (
                "SELECT occupancy_id, event_id, slot_id, purpose, reference, status, "
                "created_at, released_at FROM defense_occupancies WHERE event_id = ?"
            )
            params: list[Any] = [event_id]
            if active_only:
                sql += " AND status = 'active'"
            sql += " ORDER BY created_at, occupancy_id"
            rows = conn.execute(sql, params).fetchall()
            return [dict(row) for row in rows]
        finally:
            if own_conn:
                conn.close()

    # --------------------------------------------------------- confirmation

    def confirm_first_batch(self, event_id: str, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ApiError(400, "INVALID_REQUEST", "Request body must be a JSON object")
        board_id = _text(payload.get("board_id"), "board_id", max_length=120)
        now = utc_now()
        with self.lock:
            conn = connect(self.db_path)
            try:
                conn.execute("BEGIN IMMEDIATE")
                event = self._get_event_conn(conn, event_id)
                if event["status"] != "active":
                    raise ApiError(
                        409, "EVENT_STATE_CONFLICT",
                        "the first batch can only be confirmed once on an active event",
                        {"status": event["status"]},
                    )
                # Validate the board itself (existence + currently public) first.
                roster = self._board_top_teams(conn, board_id, event["first_quota"])
                if not self._board_round_family(
                    conn, board_id, event["early_round_id"]
                ):
                    raise ApiError(
                        409, "BOARD_WRONG_ROUND",
                        "the first batch board must belong to the configured early round",
                        {"expected_round": event["early_round_id"],
                         "board_id": board_id},
                    )

                combos = self._load_combos(conn, event_id)
                paired = [c for c in combos if set(c["first_teams"]) == set(roster)]
                if not paired:
                    raise ApiError(
                        409, "ROSTER_NOT_IN_COMBINATIONS",
                        "the board's top teams do not match any registered first-batch list",
                        {"roster": roster},
                    )

                allowed = self._load_allowed(conn, event_id)
                blocked = self._active_occupancy_slots(conn, event_id) | self._notification_slots(conn, event_id)
                second_lists = [c["second_teams"] for c in paired]
                assignment = robust_first_assignment(roster, second_lists, allowed, set(blocked))
                if assignment is None:
                    raise ApiError(
                        409, "FIRST_BATCH_UNSCHEDULABLE",
                        "current occupancies leave no robust assignment that keeps every "
                        "possible second batch schedulable; nothing was changed",
                        {"roster": roster},
                    )
                self._assert_slots_still_free(conn, event_id, set(assignment.values()))

                notifications = self._insert_notifications(
                    conn, event_id, roster, assignment, batch=1, board_id=board_id, now=now
                )
                conn.execute(
                    """
                    UPDATE defense_events
                    SET status = 'first_confirmed', first_board_id = ?,
                        first_teams_json = ?, first_confirmed_at = ?, updated_at = ?
                    WHERE event_id = ?
                    """,
                    (board_id, json_dumps(roster), now, now, event_id),
                )
                self._log(conn, event_id, "first_batch_confirmed",
                          {"board_id": board_id, "roster": roster, "assignment": assignment})
                conn.commit()
            except Exception as exc:
                self._rollback_and_translate(conn, exc)
            finally:
                conn.close()
        return {"event_id": event_id, "board_id": board_id, "batch": 1,
                "teams": roster, "notifications": notifications}

    def confirm_second_batch(self, event_id: str, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ApiError(400, "INVALID_REQUEST", "Request body must be a JSON object")
        board_id = _text(payload.get("board_id"), "board_id", max_length=120)
        now = utc_now()
        with self.lock:
            conn = connect(self.db_path)
            try:
                conn.execute("BEGIN IMMEDIATE")
                event = self._get_event_conn(conn, event_id)
                if event["status"] != "first_confirmed":
                    raise ApiError(
                        409, "EVENT_STATE_CONFLICT",
                        "the second batch can only be confirmed once after the first batch",
                        {"status": event["status"]},
                    )
                # Validate the board itself (existence + currently public) first.
                roster = self._board_top_teams(conn, board_id, event["second_quota"])
                if not self._board_round_family(
                    conn, board_id, event["late_round_id"]
                ):
                    raise ApiError(
                        409, "BOARD_WRONG_ROUND",
                        "the second batch board must belong to the configured late round",
                        {"expected_round": event["late_round_id"], "board_id": board_id},
                    )
                first_teams = json_loads(event["first_teams_json"])

                combos = self._load_combos(conn, event_id)
                match = next(
                    (c for c in combos
                     if set(c["first_teams"]) == set(first_teams)
                     and set(c["second_teams"]) == set(roster)),
                    None,
                )
                if match is None:
                    raise ApiError(
                        409, "ROSTER_NOT_IN_COMBINATIONS",
                        "the board's top teams do not form a second-batch list paired with "
                        "the confirmed first batch",
                        {"first_teams": first_teams, "roster": roster},
                    )
                if set(roster) & set(first_teams):
                    raise ApiError(
                        409, "ROSTER_NOT_IN_COMBINATIONS",
                        "second-batch teams must not overlap the confirmed first batch",
                    )

                allowed = self._load_allowed(conn, event_id)
                blocked = self._active_occupancy_slots(conn, event_id) | self._notification_slots(conn, event_id)
                assignment = bipartite_match(roster, allowed, set(blocked))
                if assignment is None:
                    raise ApiError(
                        409, "SECOND_BATCH_UNSCHEDULABLE",
                        "no free usable slots remain for the second batch; nothing was changed",
                        {"roster": roster},
                    )

                notifications = self._insert_notifications(
                    conn, event_id, roster, assignment, batch=2, board_id=board_id, now=now
                )
                conn.execute(
                    """
                    UPDATE defense_events
                    SET status = 'completed', second_board_id = ?,
                        second_confirmed_at = ?, updated_at = ?
                    WHERE event_id = ?
                    """,
                    (board_id, now, now, event_id),
                )
                self._log(conn, event_id, "second_batch_confirmed",
                          {"board_id": board_id, "roster": roster, "assignment": assignment})
                conn.commit()
            except Exception as exc:
                self._rollback_and_translate(conn, exc)
            finally:
                conn.close()
        return {"event_id": event_id, "board_id": board_id, "batch": 2,
                "teams": roster, "notifications": notifications}

    def _assert_slots_still_free(
        self, conn: Any, event_id: str, wanted: set[str]
    ) -> None:
        """Turn a slot unique-constraint collision into a clean business error."""

        taken = (
            self._active_occupancy_slots(conn, event_id)
            | self._notification_slots(conn, event_id)
        )
        collision = sorted(wanted & taken)
        if collision:
            raise ApiError(
                409,
                "SLOT_NO_LONGER_FREE",
                "a chosen slot was committed by a concurrent operation; "
                "the confirmation was rejected and nothing was changed",
                {"slot_ids": collision},
            )

    def _rollback_and_translate(self, conn: Any, exc: Exception) -> None:
        """Roll back and surface a unique-constraint race as a clean 409."""

        conn.rollback()
        if isinstance(exc, sqlite3.IntegrityError):
            raise ApiError(
                409,
                "SLOT_NO_LONGER_FREE",
                "a slot was committed by a concurrent operation; "
                "the request was rejected and nothing was changed",
                {"constraint": str(exc)},
            ) from exc
        raise exc

    def _insert_notifications(
        self,
        conn: Any,
        event_id: str,
        roster: list[str],
        assignment: dict[str, str],
        *,
        batch: int,
        board_id: str,
        now: str,
    ) -> list[dict[str, Any]]:
        slots = self._load_slots(conn, event_id)
        notifications = []
        for team_id in roster:
            slot_id = assignment[team_id]
            notification_id = uid("notice")
            conn.execute(
                """
                INSERT INTO defense_notifications(
                    notification_id, event_id, team_id, slot_id, batch, board_id, sent_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (notification_id, event_id, team_id, slot_id, batch, board_id, now),
            )
            slot = slots[slot_id]
            notifications.append(
                {
                    "notification_id": notification_id,
                    "event_id": event_id,
                    "team_id": team_id,
                    "slot_id": slot_id,
                    "room": slot["room"],
                    "start_at": slot["start_at"],
                    "end_at": slot["end_at"],
                    "batch": batch,
                    "board_id": board_id,
                    "sent_at": now,
                }
            )
        return notifications

    # ------------------------------------------------------------- queries

    def _notifications_for_event(self, conn: Any, event_id: str) -> list[dict[str, Any]]:
        rows = conn.execute(
            """
            SELECT n.notification_id, n.event_id, n.team_id, n.slot_id, s.room,
                   s.start_at, s.end_at, n.batch, n.board_id, n.sent_at
            FROM defense_notifications n
            JOIN defense_slots s ON s.event_id = n.event_id AND s.slot_id = n.slot_id
            WHERE n.event_id = ?
            ORDER BY n.batch, n.sent_at, n.team_id
            """,
            (event_id,),
        ).fetchall()
        return [dict(row) for row in rows]

    def list_notifications(self, event_id: str) -> dict[str, Any]:
        conn = connect(self.db_path)
        try:
            self._get_event_conn(conn, event_id)
            return {
                "event_id": event_id,
                "notifications": self._notifications_for_event(conn, event_id),
            }
        finally:
            conn.close()

    def team_notifications(self, token: str | None) -> dict[str, Any]:
        team = self.authenticate_team(token)
        conn = connect(self.db_path)
        try:
            rows = conn.execute(
                """
                SELECT n.notification_id, n.event_id, e.title AS event_title,
                       n.team_id, n.slot_id, s.room, s.start_at, s.end_at,
                       n.batch, n.board_id, n.sent_at
                FROM defense_notifications n
                JOIN defense_events e ON e.event_id = n.event_id
                JOIN defense_slots s ON s.event_id = n.event_id AND s.slot_id = n.slot_id
                WHERE n.team_id = ?
                ORDER BY n.sent_at, n.event_id, n.batch
                """,
                (team["team_id"],),
            ).fetchall()
            return {"team_id": team["team_id"], "notifications": [dict(row) for row in rows]}
        finally:
            conn.close()

    def event_log(self, event_id: str) -> dict[str, Any]:
        conn = connect(self.db_path)
        try:
            self._get_event_conn(conn, event_id)
            rows = conn.execute(
                "SELECT event_id, event_type, actor_id, payload_json, created_at "
                "FROM defense_event_log WHERE event_id = ? ORDER BY rowid",
                (event_id,),
            ).fetchall()
            events = []
            for row in rows:
                item = dict(row)
                item["payload"] = json_loads(item.pop("payload_json"))
                events.append(item)
            return {"event_id": event_id, "events": events}
        finally:
            conn.close()
