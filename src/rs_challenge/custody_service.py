"""Equipment custody, handover and recall service (器材交接与召回).

This module sits next to the challenge, commission and defense services and
shares the same SQLite file and process lock.  It models the physical world
of the equipment room (器材室):

* the administrator registers equipment with unique serial numbers; every
  item starts in the room (custodian ``room``);
* the room and the teams may create numbered boxes/bags (containers), nest
  them and repack only items they currently keep.  Packing never changes who
  keeps an item, nothing can be packed into itself or its descendants, and an
  item/container always has at most one direct parent;
* a handover moves exactly one top-level package (a parentless container) or
  one loose item.  The releasing party initiates it; only the designated
  receiver can confirm, and only after verifying the serial-number manifest.
  Until confirmation the items stay with the releasing party;
* moving the object, changing its packing, or re-selling the items eagerly
  invalidates a pending handover, and restoring the original shape never
  revives it.  Packing an unrelated package leaves it untouched;
* confirmation transfers the whole physical list together with its nested
  boxes/bags atomically and stores a queryable inspection receipt.  Repeating a
  successful confirmation as the same receiver returns the same receipt;
* a room -> team confirmation is the loan credential: one open loan row per
  serial, keyed to the receipt.  Team-to-team transfers and mixed packing never
  change an item's original loan credential.  The room returning an item only
  closes that item's open loan.  Re-lending a returned item creates a new open
  loan;
* recalls follow individual equipment.  A package containing any recalled item
  cannot be confirmed out of the room or handed to another team, but it may
  still be packed/unpacked, recalled-free packages may still move, and recalled
  items may always be returned to the room.  Releasing one recall leaves the
  others active;
* teams use their existing tokens and see only their own handovers, holdings
  and the recalled items they must return.

All writes run inside the shared process lock plus ``BEGIN IMMEDIATE`` so
recall vs. confirmation and packing vs. confirmation resolve into one complete
ordering; reads observe either the pre- or the post-handover state.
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
    uid,
    utc_now,
)
from .errors import ApiError
from .locks import lock_for

ROOM = "room"
ID_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.:/@-]{0,119}$")
MAX_NAME = 200
MAX_NOTE = 500
MAX_REASON = 500
MAX_PACK_DEPTH = 32


def _text(value: Any, field: str, *, max_length: int = MAX_NAME) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ApiError(400, "INVALID_REQUEST", f"{field} must be a non-empty string")
    text = value.strip()
    if len(text) > max_length:
        raise ApiError(400, "INVALID_REQUEST", f"{field} is too long")
    return text


def _id(value: Any, field: str) -> str:
    if not isinstance(value, str) or not ID_RE.match(value):
        raise ApiError(
            400, "INVALID_ID", f"{field} must be 1-120 URL-safe characters"
        )
    return value


class CustodyService:
    """Thread-safe façade over equipment, containers, handovers and recalls."""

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

    def _resolve_actor(self, token: str | None) -> str:
        """Resolve a bearer token to a custodian id (``room`` or a team)."""

        if self.verify_admin_token(token):
            return ROOM
        if not token:
            raise ApiError(
                401, "AUTHENTICATION_REQUIRED",
                "An administrator or team bearer token is required",
            )
        return self.authenticate_team(token)["team_id"]

    def _team_exists(self, conn: Any, team_id: str) -> bool:
        return conn.execute(
            "SELECT 1 FROM teams WHERE team_id = ?", (team_id,)
        ).fetchone() is not None

    def _validate_custodian(self, conn: Any, custodian: str) -> None:
        if custodian == ROOM:
            return
        if not self._team_exists(conn, custodian):
            raise ApiError(
                404, "TEAM_NOT_FOUND", f"team {custodian} was not found"
            )

    # ------------------------------------------------------------- event log

    def _log(self, conn: Any, event_type: str, actor: str, payload: Any) -> None:
        conn.execute(
            """
            INSERT INTO eq_events(event_type, actor_id, payload_json, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (event_type, actor, json_dumps(payload), utc_now()),
        )

    # ------------------------------------------------------------- tree core

    def _get_equipment(self, conn: Any, serial_no: str) -> Any:
        row = conn.execute(
            "SELECT * FROM eq_equipment WHERE serial_no = ?", (serial_no,)
        ).fetchone()
        if row is None:
            raise ApiError(
                404, "EQUIPMENT_NOT_FOUND",
                f"equipment {serial_no} was not found",
            )
        return row

    def _get_container(self, conn: Any, container_id: str) -> Any:
        row = conn.execute(
            "SELECT * FROM eq_containers WHERE container_id = ?", (container_id,)
        ).fetchone()
        if row is None:
            raise ApiError(
                404, "CONTAINER_NOT_FOUND",
                f"container {container_id} was not found",
            )
        return row

    def _node(self, conn: Any, kind: str, node_id: str) -> dict[str, Any]:
        if kind == "equipment":
            return dict(self._get_equipment(conn, node_id))
        if kind == "container":
            return dict(self._get_container(conn, node_id))
        raise ApiError(400, "INVALID_REQUEST", "kind must be 'equipment' or 'container'")

    def _is_ancestor(self, conn: Any, ancestor_id: str, node_id: str) -> bool:
        """True when ``ancestor_id`` is ``node_id`` itself or one of its parents."""

        current = node_id
        seen: set[str] = set()
        while current and current not in seen:
            if current == ancestor_id:
                return True
            seen.add(current)
            row = conn.execute(
                "SELECT parent_id FROM eq_containers WHERE container_id = ?",
                (current,),
            ).fetchone()
            if row is None:
                return False
            current = row["parent_id"]
        return False

    def _subtree(self, conn: Any, kind: str, root_id: str) -> dict[str, list[dict[str, Any]]]:
        """Collect the whole package rooted at a container or loose item.

        Returns the containers (root first) and equipment inside, in
        deterministic order, and guards against a cyclic container graph.
        """

        containers: list[dict[str, Any]] = []
        equipment: list[dict[str, Any]] = []
        if kind == "equipment":
            equipment.append(dict(self._get_equipment(conn, root_id)))
            return {"containers": containers, "equipment": equipment}

        root = self._get_container(conn, root_id)
        queue = [dict(root)]
        seen: set[str] = set()
        while queue:
            container = queue.pop(0)
            cid = container["container_id"]
            if cid in seen:
                raise ApiError(500, "CONTAINER_CYCLE", "container cycle detected")
            seen.add(cid)
            containers.append(container)
            child_rows = conn.execute(
                "SELECT * FROM eq_containers WHERE parent_id = ? ORDER BY container_id",
                (cid,),
            ).fetchall()
            queue.extend(dict(r) for r in child_rows)
            item_rows = conn.execute(
                "SELECT * FROM eq_equipment WHERE container_id = ? ORDER BY serial_no",
                (cid,),
            ).fetchall()
            equipment.extend(dict(r) for r in item_rows)
        return {"containers": containers, "equipment": equipment}

    @staticmethod
    def _fingerprint(tree: dict[str, list[dict[str, Any]]]) -> str:
        """Structure-only fingerprint of a package.

        Only node identities and the containment edges participate, so the
        fingerprint changes exactly when the object itself moves or its
        packing changes; custody flips happen only after a successful
        confirmation and are checked separately.
        """

        container_edges = sorted(
            (c["container_id"], c["parent_id"]) for c in tree["containers"]
        )
        equipment_edges = sorted(
            (e["serial_no"], e["container_id"]) for e in tree["equipment"]
        )
        return canonical_json(
            {
                "containers": container_edges,
                "equipment": equipment_edges,
            }
        )

    @staticmethod
    def _manifest(tree: dict[str, list[dict[str, Any]]]) -> list[str]:
        return sorted(e["serial_no"] for e in tree["equipment"])

    def _invalidate_pending(
        self, conn: Any, touched_serials: set[str], touched_containers: set[str],
        reason: str,
    ) -> int:
        """Mark pending handovers whose package intersects the touched nodes.

        Eager invalidation guarantees that a handover can never be confirmed
        once its object has moved or its packing changed, even if the shape is
        later restored byte-for-byte.
        """

        rows = conn.execute(
            "SELECT handover_id, manifest_serials_json, container_ids_json "
            "FROM eq_handovers WHERE status = 'pending'"
        ).fetchall()
        count = 0
        now = utc_now()
        for row in rows:
            serials = set(json_loads(row["manifest_serials_json"]))
            containers = set(json_loads(row["container_ids_json"]))
            if serials & touched_serials or containers & touched_containers:
                conn.execute(
                    "UPDATE eq_handovers SET status = 'invalid', invalidated_reason = ? "
                    "WHERE handover_id = ? AND status = 'pending'",
                    (reason, row["handover_id"]),
                )
                count += 1
                self._log(conn, "handover_invalidated", "system", {
                    "handover_id": row["handover_id"], "reason": reason,
                    "at": now,
                })
        return count

    def _active_recall_rows(self, conn: Any, serials: list[str]) -> list[dict[str, Any]]:
        if not serials:
            return []
        placeholders = ",".join("?" for _ in serials)
        return [
            dict(r) for r in conn.execute(
                f"SELECT recall_id, serial_no, reason, created_at FROM eq_recalls "
                f"WHERE status = 'active' AND serial_no IN ({placeholders}) "
                f"ORDER BY created_at, recall_id",
                serials,
            ).fetchall()
        ]

    def _active_recall_ids(self, conn: Any, serials: list[str]) -> list[str]:
        return sorted(r["recall_id"] for r in self._active_recall_rows(conn, serials))

    def _active_recalls(self, conn: Any, serials: list[str]) -> set[str]:
        """Serial numbers that currently have at least one active recall."""

        return {r["serial_no"] for r in self._active_recall_rows(conn, serials)}

    # ----------------------------------------------------------- equipment

    def register_equipment(self, token: str | None, payload: Any) -> dict[str, Any]:
        if not self.verify_admin_token(token):
            raise ApiError(401, "ADMIN_AUTH_REQUIRED",
                            "A valid administrator bearer token is required")
        if not isinstance(payload, dict):
            raise ApiError(400, "INVALID_REQUEST", "Request body must be a JSON object")
        serial_no = _id(payload.get("serial_no"), "serial_no")
        kind = _text(payload.get("kind"), "kind", max_length=120)
        name = _text(payload.get("name"), "name")
        now = utc_now()
        with self.lock:
            conn = connect(self.db_path)
            try:
                conn.execute("BEGIN IMMEDIATE")
                if conn.execute(
                    "SELECT 1 FROM eq_equipment WHERE serial_no = ?", (serial_no,)
                ).fetchone():
                    raise ApiError(
                        409, "EQUIPMENT_ALREADY_EXISTS",
                        f"equipment {serial_no} is already registered",
                    )
                conn.execute(
                    """
                    INSERT INTO eq_equipment(serial_no, kind, name, custodian, container_id, created_at)
                    VALUES (?, ?, ?, ?, NULL, ?)
                    """,
                    (serial_no, kind, name, ROOM, now),
                )
                self._log(conn, "equipment_registered", ROOM,
                          {"serial_no": serial_no, "kind": kind, "name": name})
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return self.equipment_detail(serial_no)

    def equipment_detail(self, serial_no: str) -> dict[str, Any]:
        conn = connect(self.db_path)
        try:
            row = self._get_equipment(conn, serial_no)
            data = dict(row)
            data["active_recalls"] = self._active_recall_ids(conn, [serial_no])
            open_loan = conn.execute(
                "SELECT loan_id, receipt_id, team_id, loaned_at FROM eq_loans "
                "WHERE serial_no = ? AND status = 'out'",
                (serial_no,),
            ).fetchone()
            data["open_loan"] = dict(open_loan) if open_loan else None
            return data
        finally:
            conn.close()

    def list_equipment(self, custodian: str | None = None) -> list[dict[str, Any]]:
        conn = connect(self.db_path)
        try:
            if custodian is not None:
                rows = conn.execute(
                    "SELECT serial_no, kind, name, custodian, container_id, created_at "
                    "FROM eq_equipment WHERE custodian = ? ORDER BY serial_no",
                    (custodian,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT serial_no, kind, name, custodian, container_id, created_at "
                    "FROM eq_equipment ORDER BY serial_no"
                ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    # ----------------------------------------------------------- containers

    def create_container(self, token: str | None, payload: Any) -> dict[str, Any]:
        actor = self._resolve_actor(token)
        if not isinstance(payload, dict):
            raise ApiError(400, "INVALID_REQUEST", "Request body must be a JSON object")
        container_id = _id(payload.get("container_id") or uid("box"), "container_id")
        name = _text(payload.get("name"), "name")
        now = utc_now()
        with self.lock:
            conn = connect(self.db_path)
            try:
                conn.execute("BEGIN IMMEDIATE")
                if conn.execute(
                    "SELECT 1 FROM eq_containers WHERE container_id = ?", (container_id,)
                ).fetchone():
                    raise ApiError(
                        409, "CONTAINER_ALREADY_EXISTS",
                        f"container {container_id} already exists",
                    )
                conn.execute(
                    """
                    INSERT INTO eq_containers(container_id, name, custodian, parent_id, created_at, updated_at)
                    VALUES (?, ?, ?, NULL, ?, ?)
                    """,
                    (container_id, name, actor, now, now),
                )
                self._log(conn, "container_created", actor,
                          {"container_id": container_id, "name": name})
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return self.get_container(container_id)

    def get_container(self, container_id: str) -> dict[str, Any]:
        conn = connect(self.db_path)
        try:
            row = self._get_container(conn, container_id)
            data = dict(row)
            data["children"] = [
                dict(r) for r in conn.execute(
                    "SELECT container_id, name, custodian, parent_id FROM eq_containers "
                    "WHERE parent_id = ? ORDER BY container_id", (container_id,)
                ).fetchall()
            ]
            data["equipment"] = [
                dict(r) for r in conn.execute(
                    "SELECT serial_no, kind, name, custodian FROM eq_equipment "
                    "WHERE container_id = ? ORDER BY serial_no", (container_id,)
                ).fetchall()
            ]
            return data
        finally:
            conn.close()

    def list_containers(self, custodian: str | None = None) -> list[dict[str, Any]]:
        conn = connect(self.db_path)
        try:
            if custodian is not None:
                rows = conn.execute(
                    "SELECT container_id, name, custodian, parent_id, created_at, updated_at "
                    "FROM eq_containers WHERE custodian = ? ORDER BY container_id",
                    (custodian,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT container_id, name, custodian, parent_id, created_at, updated_at "
                    "FROM eq_containers ORDER BY container_id"
                ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    # ------------------------------------------------------------ packing

    def pack(self, token: str | None, payload: Any) -> dict[str, Any]:
        """Place a loose item or child container into a parent container."""

        actor = self._resolve_actor(token)
        if not isinstance(payload, dict):
            raise ApiError(400, "INVALID_REQUEST", "Request body must be a JSON object")
        item_kind = _text(payload.get("item_kind"), "item_kind", max_length=20)
        if item_kind not in ("equipment", "container"):
            raise ApiError(400, "INVALID_REQUEST",
                           "item_kind must be 'equipment' or 'container'")
        item_id = _id(payload.get("item_id"), "item_id")
        parent_id = _id(payload.get("container_id"), "container_id")
        note = payload.get("note")
        if note is not None:
            note = _text(note, "note", max_length=MAX_NOTE)
        with self.lock:
            conn = connect(self.db_path)
            try:
                conn.execute("BEGIN IMMEDIATE")
                item = self._node(conn, item_kind, item_id)
                parent = self._get_container(conn, parent_id)
                if item["custodian"] != actor or parent["custodian"] != actor:
                    raise ApiError(
                        403, "NOT_YOUR_CUSTODY",
                        "you can only repack items and containers you currently keep",
                    )
                if item_kind == "container" and self._is_ancestor(conn, item_id, parent_id):
                    raise ApiError(
                        409, "CONTAINER_CYCLE",
                        "a container cannot be packed into itself or its descendants",
                    )
                if item_kind == "equipment" and item["container_id"] == parent_id:
                    raise ApiError(409, "ALREADY_PACKED",
                                   "the equipment is already in that container")
                if item_kind == "container" and item["parent_id"] == parent_id:
                    raise ApiError(409, "ALREADY_PACKED",
                                   "the container is already inside that container")
                if self._container_depth(conn, parent_id) + 1 > MAX_PACK_DEPTH:
                    raise ApiError(
                        409, "PACK_DEPTH_EXCEEDED",
                        f"container nesting must not exceed {MAX_PACK_DEPTH} levels",
                    )
                old_parent = item["container_id"] if item_kind == "equipment" else item["parent_id"]
                touched_serials: set[str] = set()
                touched_containers = {parent_id}
                if item_kind == "equipment":
                    touched_serials.add(item_id)
                    conn.execute(
                        "UPDATE eq_equipment SET container_id = ? WHERE serial_no = ?",
                        (parent_id, item_id),
                    )
                else:
                    tree = self._subtree(conn, "container", item_id)
                    touched_containers |= {c["container_id"] for c in tree["containers"]}
                    touched_serials |= {e["serial_no"] for e in tree["equipment"]}
                    conn.execute(
                        "UPDATE eq_containers SET parent_id = ?, updated_at = ? "
                        "WHERE container_id = ?",
                        (parent_id, utc_now(), item_id),
                    )
                if old_parent:
                    touched_containers.add(old_parent)
                conn.execute(
                    "UPDATE eq_containers SET updated_at = ? WHERE container_id = ?",
                    (utc_now(), parent_id),
                )
                invalidated = self._invalidate_pending(
                    conn, touched_serials, touched_containers,
                    "packing changed while handover was pending",
                )
                self._log(conn, "item_packed", actor, {
                    "item_kind": item_kind, "item_id": item_id,
                    "container_id": parent_id, "old_parent_id": old_parent,
                    "invalidated_handovers": invalidated,
                })
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return {
            "item_kind": item_kind, "item_id": item_id,
            "container_id": parent_id, "custodian": actor,
        }

    def unpack(self, token: str | None, payload: Any) -> dict[str, Any]:
        """Take an item or child container out of its direct parent container."""

        actor = self._resolve_actor(token)
        if not isinstance(payload, dict):
            raise ApiError(400, "INVALID_REQUEST", "Request body must be a JSON object")
        item_kind = _text(payload.get("item_kind"), "item_kind", max_length=20)
        if item_kind not in ("equipment", "container"):
            raise ApiError(400, "INVALID_REQUEST",
                           "item_kind must be 'equipment' or 'container'")
        item_id = _id(payload.get("item_id"), "item_id")
        with self.lock:
            conn = connect(self.db_path)
            try:
                conn.execute("BEGIN IMMEDIATE")
                item = self._node(conn, item_kind, item_id)
                if item["custodian"] != actor:
                    raise ApiError(
                        403, "NOT_YOUR_CUSTODY",
                        "you can only repack items you currently keep",
                    )
                current_parent = (
                    item["container_id"] if item_kind == "equipment" else item["parent_id"]
                )
                if not current_parent:
                    raise ApiError(
                        409, "NOT_PACKED",
                        "the item is already a top-level package or loose item",
                    )
                touched_serials: set[str] = set()
                touched_containers = {current_parent}
                if item_kind == "equipment":
                    touched_serials.add(item_id)
                    conn.execute(
                        "UPDATE eq_equipment SET container_id = NULL WHERE serial_no = ?",
                        (item_id,),
                    )
                else:
                    tree = self._subtree(conn, "container", item_id)
                    touched_containers |= {c["container_id"] for c in tree["containers"]}
                    touched_serials |= {e["serial_no"] for e in tree["equipment"]}
                    conn.execute(
                        "UPDATE eq_containers SET parent_id = NULL, updated_at = ? "
                        "WHERE container_id = ?",
                        (utc_now(), item_id),
                    )
                conn.execute(
                    "UPDATE eq_containers SET updated_at = ? WHERE container_id = ?",
                    (utc_now(), current_parent),
                )
                invalidated = self._invalidate_pending(
                    conn, touched_serials, touched_containers,
                    "package unpacked while handover was pending",
                )
                self._log(conn, "item_unpacked", actor, {
                    "item_kind": item_kind, "item_id": item_id,
                    "from_container_id": current_parent,
                    "invalidated_handovers": invalidated,
                })
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return {"item_kind": item_kind, "item_id": item_id, "container_id": None,
                "custodian": actor}

    def _container_depth(self, conn: Any, container_id: str) -> int:
        depth = 0
        current = container_id
        seen: set[str] = set()
        while current:
            if current in seen:
                raise ApiError(500, "CONTAINER_CYCLE", "container cycle detected")
            seen.add(current)
            row = conn.execute(
                "SELECT parent_id FROM eq_containers WHERE container_id = ?",
                (current,),
            ).fetchone()
            if row is None:
                break
            if row["parent_id"] is None:
                break
            depth += 1
            current = row["parent_id"]
        return depth

    # ------------------------------------------------------------ handovers

    def create_handover(self, token: str | None, payload: Any) -> dict[str, Any]:
        actor = self._resolve_actor(token)
        if not isinstance(payload, dict):
            raise ApiError(400, "INVALID_REQUEST", "Request body must be a JSON object")
        item_kind = _text(payload.get("item_kind"), "item_kind", max_length=20)
        if item_kind not in ("equipment", "container"):
            raise ApiError(400, "INVALID_REQUEST",
                           "item_kind must be 'equipment' or 'container'")
        item_id = _id(payload.get("item_id"), "item_id")
        to_custodian = _id(payload.get("to_custodian"), "to_custodian")
        note = payload.get("note")
        if note is not None:
            note = _text(note, "note", max_length=MAX_NOTE)
        handover_id = _id(payload.get("handover_id") or uid("handover"), "handover_id")
        now = utc_now()
        with self.lock:
            conn = connect(self.db_path)
            try:
                conn.execute("BEGIN IMMEDIATE")
                if to_custodian == actor:
                    raise ApiError(
                        400, "SAME_CUSTODIAN",
                        "a handover must name a different receiver",
                    )
                self._validate_custodian(conn, to_custodian)
                if conn.execute(
                    "SELECT 1 FROM eq_handovers WHERE handover_id = ?", (handover_id,)
                ).fetchone():
                    raise ApiError(
                        409, "HANDOVER_ALREADY_EXISTS",
                        f"handover {handover_id} already exists",
                    )
                item = self._node(conn, item_kind, item_id)
                if item["custodian"] != actor:
                    raise ApiError(
                        403, "NOT_YOUR_CUSTODY",
                        "you can only hand over items you currently keep",
                    )
                parent = item["container_id"] if item_kind == "equipment" else item["parent_id"]
                if parent is not None:
                    raise ApiError(
                        409, "NOT_TOP_LEVEL",
                        "a handover unit must be a top-level package or a loose item; "
                        "unpack it first",
                        {"parent_container_id": parent},
                    )
                tree = self._subtree(conn, item_kind, item_id)
                manifest = self._manifest(tree)
                container_ids = sorted(c["container_id"] for c in tree["containers"])
                fingerprint = self._fingerprint(tree)
                conn.execute(
                    """
                    INSERT INTO eq_handovers(
                        handover_id, root_kind, root_id, from_custodian, to_custodian,
                        status, manifest_serials_json, container_ids_json,
                        fingerprint_json, note, created_at
                    ) VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?)
                    """,
                    (handover_id, item_kind, item_id, actor, to_custodian,
                     json_dumps(manifest), json_dumps(container_ids),
                     fingerprint, note, now),
                )
                self._log(conn, "handover_created", actor, {
                    "handover_id": handover_id, "root_kind": item_kind,
                    "root_id": item_id, "to_custodian": to_custodian,
                    "manifest": manifest,
                })
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return self.get_handover(handover_id)

    def _revalidate_handover(self, conn: Any, handover: Any) -> dict[str, list[dict[str, Any]]]:
        """Recompute the root package and compare it with the recorded snapshot."""

        reason = None
        if handover["status"] == "invalid":
            reason = handover["invalidated_reason"] or "handover already invalid"
        else:
            item = conn.execute(
                "SELECT 1 FROM eq_equipment WHERE serial_no = ? AND custodian = ?",
                (handover["root_id"], handover["from_custodian"]),
            ).fetchone() if handover["root_kind"] == "equipment" else conn.execute(
                "SELECT 1 FROM eq_containers WHERE container_id = ? AND custodian = ?",
                (handover["root_id"], handover["from_custodian"]),
            ).fetchone()
            if item is None:
                reason = "the handover object changed custody"
            else:
                tree = self._subtree(
                    conn, handover["root_kind"], handover["root_id"]
                )
                root_parent = (
                    tree["equipment"][0]["container_id"]
                    if handover["root_kind"] == "equipment"
                    else tree["containers"][0]["parent_id"]
                )
                if root_parent is not None:
                    reason = "the handover object is no longer a top-level package"
                elif self._fingerprint(tree) != handover["fingerprint_json"]:
                    reason = "the packing of the handover object changed"
        if reason is not None:
            if handover["status"] != "invalid":
                conn.execute(
                    "UPDATE eq_handovers SET status = 'invalid', invalidated_reason = ? "
                    "WHERE handover_id = ?",
                    (reason, handover["handover_id"]),
                )
                self._log(conn, "handover_invalidated", "system", {
                    "handover_id": handover["handover_id"], "reason": reason,
                })
            raise ApiError(
                409, "HANDOVER_STALE",
                "the handover can no longer be confirmed because its object moved, "
                "its packing changed or its items changed hands; creating a new "
                "handover is required even if the original shape was restored",
                {"handover_id": handover["handover_id"], "reason": reason},
            )
        return self._subtree(conn, handover["root_kind"], handover["root_id"])

    def confirm_handover(
        self, token: str | None, handover_id: str, payload: Any
    ) -> tuple[int, dict[str, Any]]:
        actor = self._resolve_actor(token)
        checked: list[str] | None = None
        if isinstance(payload, dict) and payload.get("checked_serials") is not None:
            raw = payload["checked_serials"]
            if not isinstance(raw, list) or any(
                isinstance(x, bool) or not isinstance(x, (str, int)) for x in raw
            ):
                raise ApiError(
                    400, "INVALID_REQUEST",
                    "checked_serials must be a list of serial numbers",
                )
            checked = sorted(str(x) for x in raw)
            if len(checked) != len(set(checked)):
                raise ApiError(
                    400, "DUPLICATE_SERIAL",
                    "checked_serials must not repeat a serial number",
                )
        with self.lock:
            conn = connect(self.db_path)
            try:
                conn.execute("BEGIN IMMEDIATE")
                handover = conn.execute(
                    "SELECT * FROM eq_handovers WHERE handover_id = ?", (handover_id,)
                ).fetchone()
                if handover is None:
                    raise ApiError(
                        404, "HANDOVER_NOT_FOUND",
                        f"handover {handover_id} was not found",
                    )
                if actor != handover["to_custodian"]:
                    raise ApiError(
                        403, "NOT_DESIGNATED_RECEIVER",
                        "only the designated receiver can confirm this handover",
                        {"designated_receiver": handover["to_custodian"]},
                    )

                existing = conn.execute(
                    "SELECT receipt_id FROM eq_receipts WHERE handover_id = ?",
                    (handover_id,),
                ).fetchone()
                if existing is not None:
                    # Idempotent retry: the same receiver gets the same receipt.
                    receipt = self._receipt_dict(
                        conn, existing["receipt_id"], handover
                    )
                    return 200, {"receipt": receipt, "idempotent_retry": True}

                if handover["status"] != "pending":
                    if handover["status"] == "invalid":
                        raise ApiError(
                            409, "HANDOVER_STALE",
                            "the handover can no longer be confirmed because its object "
                            "moved, its packing changed or its items changed hands; "
                            "creating a new handover is required even if the original "
                            "shape was restored",
                            {"handover_id": handover_id,
                             "reason": handover["invalidated_reason"]},
                        )
                    raise ApiError(
                        409, "HANDOVER_NOT_PENDING",
                        "only a pending handover can be confirmed",
                        {"status": handover["status"],
                         "reason": handover["invalidated_reason"]},
                    )
                tree = self._revalidate_handover(conn, handover)
                manifest = self._manifest(tree)
                if checked is not None and checked != manifest:
                    raise ApiError(
                        409, "CHECK_MANIFEST_MISMATCH",
                        "the inspected serial numbers must equal the handover manifest",
                        {"expected": manifest, "received": checked},
                    )
                checked_serials = checked if checked is not None else manifest

                from_custodian = handover["from_custodian"]
                to_custodian = handover["to_custodian"]
                recalled = self._active_recalls(conn, manifest)
                # A recalled item only blocks movement *away from* the room:
                # returning it to the room always remains possible.
                if recalled and to_custodian != ROOM:
                    raise ApiError(
                        409, "RECALL_BLOCKS_HANDOVER",
                        "the package contains equipment under active recall and "
                        "cannot leave the room or be transferred to another team",
                        {"recalled_serials": sorted(recalled)},
                    )

                now = utc_now()
                receipt_id = uid("receipt")
                container_ids = sorted(c["container_id"] for c in tree["containers"])
                conn.execute(
                    """
                    INSERT INTO eq_receipts(
                        receipt_id, handover_id, root_kind, root_id,
                        from_custodian, to_custodian, manifest_serials_json,
                        container_ids_json, checked_serials_json, note,
                        created_at, confirmed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (receipt_id, handover_id, handover["root_kind"], handover["root_id"],
                     from_custodian, to_custodian, json_dumps(manifest),
                     json_dumps(container_ids), json_dumps(checked_serials),
                     handover["note"], now, now),
                )
                # Atomic custody flip of the whole physical package.
                for equipment in tree["equipment"]:
                    conn.execute(
                        "UPDATE eq_equipment SET custodian = ? WHERE serial_no = ?",
                        (to_custodian, equipment["serial_no"]),
                    )
                for container in tree["containers"]:
                    conn.execute(
                        "UPDATE eq_containers SET custodian = ?, updated_at = ? "
                        "WHERE container_id = ?",
                        (to_custodian, now, container["container_id"]),
                    )
                conn.execute(
                    "UPDATE eq_handovers SET status = 'confirmed', confirmed_at = ? "
                    "WHERE handover_id = ?",
                    (now, handover_id),
                )
                # Any other pending handover over the same root can never
                # complete: the root has just changed hands.
                rivals = conn.execute(
                    "SELECT handover_id FROM eq_handovers "
                    "WHERE status = 'pending' AND root_kind = ? AND root_id = ? "
                    "AND handover_id != ?",
                    (handover["root_kind"], handover["root_id"], handover_id),
                ).fetchall()
                for rival in rivals:
                    conn.execute(
                        "UPDATE eq_handovers SET status = 'invalid', "
                        "invalidated_reason = ? WHERE handover_id = ?",
                        ("the handover object changed custody", rival["handover_id"]),
                    )
                    self._log(conn, "handover_invalidated", "system", {
                        "handover_id": rival["handover_id"],
                        "reason": "the handover object changed custody",
                    })

                loan_ids: list[str] = []
                if from_custodian == ROOM:
                    # The receipt is the loan credential: one open loan per serial.
                    for serial in manifest:
                        loan_id = uid("loan")
                        conn.execute(
                            """
                            INSERT INTO eq_loans(
                                loan_id, serial_no, receipt_id, from_custodian,
                                team_id, status, loaned_at
                            ) VALUES (?, ?, ?, ?, ?, 'out', ?)
                            """,
                            (loan_id, serial, receipt_id, ROOM, to_custodian, now),
                        )
                        loan_ids.append(loan_id)
                elif to_custodian == ROOM:
                    # Returning items closes only those items' open loans.
                    for serial in manifest:
                        self._close_loan(conn, serial, receipt_id, now)

                self._log(conn, "handover_confirmed", actor, {
                    "handover_id": handover_id, "receipt_id": receipt_id,
                    "from_custodian": from_custodian,
                    "to_custodian": to_custodian,
                    "manifest": manifest, "new_loans": loan_ids,
                })
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        refreshed = self.get_handover(handover_id)
        return 201, {
            "receipt": self.get_receipt(refreshed["receipt_id"]),
            "idempotent_retry": False,
        }

    def _close_loan(
        self, conn: Any, serial_no: str, return_receipt_id: str, now: str
    ) -> None:
        conn.execute(
            """
            UPDATE eq_loans
            SET status = 'returned', returned_at = ?, return_receipt_id = ?
            WHERE serial_no = ? AND status = 'out'
            """,
            (now, return_receipt_id, serial_no),
        )

    def get_handover(self, handover_id: str) -> dict[str, Any]:
        conn = connect(self.db_path)
        try:
            row = conn.execute(
                "SELECT * FROM eq_handovers WHERE handover_id = ?", (handover_id,)
            ).fetchone()
            if row is None:
                raise ApiError(
                    404, "HANDOVER_NOT_FOUND",
                    f"handover {handover_id} was not found",
                )
            data = dict(row)
            data["manifest_serials"] = json_loads(data.pop("manifest_serials_json"))
            data["container_ids"] = json_loads(data.pop("container_ids_json"))
            data["fingerprint"] = data.pop("fingerprint_json")
            receipt = conn.execute(
                "SELECT receipt_id FROM eq_receipts WHERE handover_id = ?",
                (handover_id,),
            ).fetchone()
            data["receipt_id"] = receipt["receipt_id"] if receipt else None
            return data
        finally:
            conn.close()

    def list_handovers(self, actor: str | None = None) -> list[dict[str, Any]]:
        conn = connect(self.db_path)
        try:
            if actor is None:
                rows = conn.execute(
                    "SELECT handover_id FROM eq_handovers ORDER BY created_at, handover_id"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT handover_id FROM eq_handovers "
                    "WHERE from_custodian = ? OR to_custodian = ? "
                    "ORDER BY created_at, handover_id",
                    (actor, actor),
                ).fetchall()
            handover_ids = [r["handover_id"] for r in rows]
        finally:
            conn.close()
        return [self.get_handover(hid) for hid in handover_ids]

    def _receipt_dict(self, conn: Any, receipt_id: str, handover: Any) -> dict[str, Any]:
        row = conn.execute(
            "SELECT * FROM eq_receipts WHERE receipt_id = ?", (receipt_id,)
        ).fetchone()
        if row is None:
            raise ApiError(404, "RECEIPT_NOT_FOUND", f"receipt {receipt_id} was not found")
        data = dict(row)
        data["manifest_serials"] = json_loads(data.pop("manifest_serials_json"))
        data["container_ids"] = json_loads(data.pop("container_ids_json"))
        data["checked_serials"] = json_loads(data.pop("checked_serials_json"))
        return data

    def get_receipt(self, receipt_id: str) -> dict[str, Any]:
        conn = connect(self.db_path)
        try:
            row = conn.execute(
                "SELECT * FROM eq_receipts WHERE receipt_id = ?", (receipt_id,)
            ).fetchone()
            if row is None:
                raise ApiError(
                    404, "RECEIPT_NOT_FOUND", f"receipt {receipt_id} was not found"
                )
            data = dict(row)
            data["manifest_serials"] = json_loads(data.pop("manifest_serials_json"))
            data["container_ids"] = json_loads(data.pop("container_ids_json"))
            data["checked_serials"] = json_loads(data.pop("checked_serials_json"))
            return data
        finally:
            conn.close()

    # --------------------------------------------------------------- recalls

    def register_recall(self, token: str | None, payload: Any) -> dict[str, Any]:
        if not self.verify_admin_token(token):
            raise ApiError(401, "ADMIN_AUTH_REQUIRED",
                            "A valid administrator bearer token is required")
        if not isinstance(payload, dict):
            raise ApiError(400, "INVALID_REQUEST", "Request body must be a JSON object")
        serial_no = _id(payload.get("serial_no"), "serial_no")
        reason = payload.get("reason")
        if reason is not None:
            reason = _text(reason, "reason", max_length=MAX_REASON)
        recall_id = _id(payload.get("recall_id") or uid("recall"), "recall_id")
        now = utc_now()
        with self.lock:
            conn = connect(self.db_path)
            try:
                conn.execute("BEGIN IMMEDIATE")
                self._get_equipment(conn, serial_no)
                if conn.execute(
                    "SELECT 1 FROM eq_recalls WHERE recall_id = ?", (recall_id,)
                ).fetchone():
                    raise ApiError(
                        409, "RECALL_ALREADY_EXISTS",
                        f"recall {recall_id} already exists",
                    )
                conn.execute(
                    """
                    INSERT INTO eq_recalls(recall_id, serial_no, reason, status, created_by, created_at)
                    VALUES (?, ?, ?, 'active', ?, ?)
                    """,
                    (recall_id, serial_no, reason, ROOM, now),
                )
                self._log(conn, "recall_registered", ROOM, {
                    "recall_id": recall_id, "serial_no": serial_no, "reason": reason,
                })
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return self.get_recall(recall_id)

    def release_recall(self, token: str | None, recall_id: str) -> dict[str, Any]:
        if not self.verify_admin_token(token):
            raise ApiError(401, "ADMIN_AUTH_REQUIRED",
                            "A valid administrator bearer token is required")
        now = utc_now()
        with self.lock:
            conn = connect(self.db_path)
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM eq_recalls WHERE recall_id = ?", (recall_id,)
                ).fetchone()
                if row is None:
                    raise ApiError(
                        404, "RECALL_NOT_FOUND", f"recall {recall_id} was not found"
                    )
                if row["status"] != "active":
                    raise ApiError(
                        409, "RECALL_NOT_ACTIVE",
                        "the recall is already released",
                        {"recall_id": recall_id, "status": row["status"]},
                    )
                conn.execute(
                    "UPDATE eq_recalls SET status = 'released', released_at = ?, "
                    "released_by = ? WHERE recall_id = ?",
                    (now, ROOM, recall_id),
                )
                self._log(conn, "recall_released", ROOM, {
                    "recall_id": recall_id, "serial_no": row["serial_no"],
                })
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return self.get_recall(recall_id)

    def get_recall(self, recall_id: str) -> dict[str, Any]:
        conn = connect(self.db_path)
        try:
            row = conn.execute(
                "SELECT * FROM eq_recalls WHERE recall_id = ?", (recall_id,)
            ).fetchone()
            if row is None:
                raise ApiError(
                    404, "RECALL_NOT_FOUND", f"recall {recall_id} was not found"
                )
            return dict(row)
        finally:
            conn.close()

    def list_recalls(
        self, serial_no: str | None = None, *, active_only: bool = False
    ) -> list[dict[str, Any]]:
        conn = connect(self.db_path)
        try:
            sql = "SELECT * FROM eq_recalls"
            conditions: list[str] = []
            params: list[Any] = []
            if serial_no is not None:
                conditions.append("serial_no = ?")
                params.append(serial_no)
            if active_only:
                conditions.append("status = 'active'")
            if conditions:
                sql += " WHERE " + " AND ".join(conditions)
            sql += " ORDER BY created_at, recall_id"
            return [dict(r) for r in conn.execute(sql, params).fetchall()]
        finally:
            conn.close()

    # ----------------------------------------------------------------- loans

    def list_loans(self, *, receipt_id: str | None = None) -> list[dict[str, Any]]:
        conn = connect(self.db_path)
        try:
            if receipt_id is not None:
                rows = conn.execute(
                    "SELECT * FROM eq_loans WHERE receipt_id = ? "
                    "ORDER BY serial_no", (receipt_id,)
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM eq_loans ORDER BY loaned_at, loan_id"
                ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def loan_status_for_receipt(self, receipt_id: str) -> dict[str, Any]:
        """Return which serials of an original loan receipt are still out."""

        conn = connect(self.db_path)
        try:
            receipt = conn.execute(
                "SELECT * FROM eq_receipts WHERE receipt_id = ?", (receipt_id,)
            ).fetchone()
            if receipt is None:
                raise ApiError(
                    404, "RECEIPT_NOT_FOUND", f"receipt {receipt_id} was not found"
                )
            manifest = json_loads(receipt["manifest_serials_json"])
            rows = conn.execute(
                "SELECT serial_no, status, team_id, returned_at, return_receipt_id, loan_id "
                "FROM eq_loans WHERE receipt_id = ? ORDER BY serial_no",
                (receipt_id,),
            ).fetchall()
            loans = {r["serial_no"]: dict(r) for r in rows}
            returned = sorted(
                s for s in manifest if loans.get(s, {}).get("status") == "returned"
            )
            still_out = sorted(s for s in manifest if loans.get(s, {}).get("status") == "out")
            current_holders: dict[str, str] = {}
            for serial in still_out:
                holder = conn.execute(
                    "SELECT custodian FROM eq_equipment WHERE serial_no = ?", (serial,)
                ).fetchone()
                current_holders[serial] = holder["custodian"] if holder else None
            return {
                "receipt_id": receipt_id,
                "loan_receipt": True,
                "from_custodian": receipt["from_custodian"],
                "to_custodian": receipt["to_custodian"],
                "manifest_serials": manifest,
                "returned_serials": returned,
                "outstanding_serials": still_out,
                "current_holders": current_holders,
                "loans": [loans[s] for s in manifest if s in loans],
            }
        finally:
            conn.close()

    def register_return(self, token: str | None, payload: Any) -> dict[str, Any]:
        """Admin counter return of equipment already physically in the room."""

        if not self.verify_admin_token(token):
            raise ApiError(401, "ADMIN_AUTH_REQUIRED",
                            "A valid administrator bearer token is required")
        if not isinstance(payload, dict):
            raise ApiError(400, "INVALID_REQUEST", "Request body must be a JSON object")
        serials = payload.get("serial_nos")
        if not isinstance(serials, list) or not serials:
            raise ApiError(400, "INVALID_REQUEST",
                           "serial_nos must be a non-empty list")
        serial_list = sorted({_id(s, "serial_nos[]") for s in serials})
        note = payload.get("note")
        if note is not None:
            note = _text(note, "note", max_length=MAX_NOTE)
        now = utc_now()
        with self.lock:
            conn = connect(self.db_path)
            try:
                conn.execute("BEGIN IMMEDIATE")
                for serial in serial_list:
                    item = self._get_equipment(conn, serial)
                    if item["custodian"] != ROOM:
                        raise ApiError(
                            409, "EQUIPMENT_NOT_IN_ROOM",
                            "the equipment is not currently kept by the room; a handover "
                            "confirmation is required to change custody",
                            {"serial_no": serial, "custodian": item["custodian"]},
                        )
                receipt_id = uid("receipt")
                handover_id = uid("handover")
                # A bookkeeping receipt keeps every return traceable.
                conn.execute(
                    """
                    INSERT INTO eq_handovers(
                        handover_id, root_kind, root_id, from_custodian, to_custodian,
                        status, manifest_serials_json, container_ids_json,
                        fingerprint_json, note, created_at, confirmed_at
                    ) VALUES (?, 'equipment', ?, 'room-counter', ?, 'confirmed',
                              ?, '[]', ?, ?, ?, ?)
                    """,
                    (handover_id, serial_list[0], ROOM, json_dumps(serial_list),
                     canonical_json({"counter_return": True}),
                     note, now, now),
                )
                conn.execute(
                    """
                    INSERT INTO eq_receipts(
                        receipt_id, handover_id, root_kind, root_id,
                        from_custodian, to_custodian, manifest_serials_json,
                        container_ids_json, checked_serials_json, note,
                        created_at, confirmed_at
                    ) VALUES (?, ?, 'equipment', ?, 'room-counter', ?, ?, '[]', ?, ?, ?, ?)
                    """,
                    (receipt_id, handover_id, serial_list[0], ROOM,
                     json_dumps(serial_list), json_dumps(serial_list),
                     note, now, now),
                )
                for serial in serial_list:
                    self._close_loan(conn, serial, receipt_id, now)
                self._log(conn, "return_registered", ROOM, {
                    "receipt_id": receipt_id, "serials": serial_list,
                })
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return {"receipt": self.get_receipt(receipt_id), "returned_serials": serial_list}

    # -------------------------------------------------------------- holdings

    def holdings(self, actor: str) -> dict[str, Any]:
        conn = connect(self.db_path)
        try:
            containers = [
                dict(r) for r in conn.execute(
                    "SELECT container_id, name, custodian, parent_id, created_at, updated_at "
                    "FROM eq_containers WHERE custodian = ? ORDER BY container_id",
                    (actor,),
                ).fetchall()
            ]
            equipment = [
                dict(r) for r in conn.execute(
                    "SELECT serial_no, kind, name, custodian, container_id, created_at "
                    "FROM eq_equipment WHERE custodian = ? ORDER BY serial_no",
                    (actor,),
                ).fetchall()
            ]
            by_parent: dict[str | None, list[dict[str, Any]]] = {}
            for c in containers:
                by_parent.setdefault(c["parent_id"], []).append(
                    {"node_type": "container", **c}
                )
            for e in equipment:
                by_parent.setdefault(e["container_id"], []).append(
                    {"node_type": "equipment", **e}
                )
            for nodes in by_parent.values():
                nodes.sort(key=lambda n: (n["node_type"], n.get("container_id") or n.get("serial_no")))

            def build(container_id: str, seen: set[str]) -> dict[str, Any]:
                if container_id in seen:
                    raise ApiError(500, "CONTAINER_CYCLE", "container cycle detected")
                seen.add(container_id)
                container = next(c for c in containers if c["container_id"] == container_id)
                return {
                    "node_type": "container",
                    **container,
                    "contents": [
                        build(n["container_id"], seen)
                        if n["node_type"] == "container" else n
                        for n in by_parent.get(container_id, [])
                    ],
                }

            forest = [
                build(n["container_id"], set())
                for n in by_parent.get(None, [])
                if n["node_type"] == "container"
            ]
            loose = [n for n in by_parent.get(None, []) if n["node_type"] == "equipment"]
            recalled = sorted(
                self._active_recalls(conn, [e["serial_no"] for e in equipment])
            )
            return {
                "custodian": actor,
                "top_level_packages": forest,
                "loose_equipment": loose,
                "equipment": equipment,
                "containers": containers,
                "recalled_serials": recalled,
                "equipment_count": len(equipment),
                "container_count": len(containers),
            }
        finally:
            conn.close()

    def event_log(self, limit: int = 200) -> dict[str, Any]:
        conn = connect(self.db_path)
        try:
            rows = conn.execute(
                "SELECT event_id, event_type, actor_id, payload_json, created_at "
                "FROM eq_events ORDER BY event_id DESC LIMIT ?",
                (max(1, min(int(limit), 1000)),),
            ).fetchall()
            events = []
            for row in rows:
                item = dict(row)
                item["payload"] = json_loads(item.pop("payload_json"))
                events.append(item)
            return {"events": events}
        finally:
            conn.close()
