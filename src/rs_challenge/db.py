"""SQLite persistence and small serialization helpers.

The backend uses only the Python standard library.  SQLite gives the
freeze/invalidation workflows transactional snapshots while remaining fully
local and reproducible.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any

from .errors import DuplicateJsonKey

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS teams (
    team_id       TEXT PRIMARY KEY,
    name          TEXT NOT NULL,
    token_hash    TEXT NOT NULL UNIQUE,
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rounds (
    round_id                  TEXT PRIMARY KEY,
    title                     TEXT NOT NULL,
    kind                      TEXT NOT NULL CHECK (kind IN ('original', 'makeup')),
    status                    TEXT NOT NULL CHECK (status IN ('open', 'frozen', 'published')),
    manifest_json             TEXT NOT NULL,
    allowed_labels_json       TEXT NOT NULL,
    feature_fields_json       TEXT NOT NULL,
    training_sample_ids_json  TEXT NOT NULL,
    deadline                  TEXT,
    source_board_id           TEXT,
    eligible_team_ids_json    TEXT,
    created_at                TEXT NOT NULL,
    opened_at                 TEXT NOT NULL,
    frozen_at                 TEXT,
    published_at              TEXT
);

CREATE TABLE IF NOT EXISTS samples (
    sample_id            TEXT PRIMARY KEY,
    attribution          TEXT NOT NULL CHECK (
                             attribution IN ('blind_test', 'training', 'public', 'excluded')
                         ),
    true_label_json      TEXT,
    features_json        TEXT NOT NULL DEFAULT '{}',
    attribution_version  INTEGER NOT NULL DEFAULT 1,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sample_attribution_events (
    event_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    sample_id       TEXT NOT NULL,
    old_attribution TEXT,
    new_attribution TEXT NOT NULL,
    reason          TEXT,
    actor_type      TEXT NOT NULL DEFAULT 'admin',
    actor_id        TEXT,
    batch_id        TEXT,
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_sample_events_sample
    ON sample_attribution_events(sample_id, event_id);

CREATE TABLE IF NOT EXISTS exposure_reports (
    report_id         TEXT PRIMARY KEY,
    round_id          TEXT NOT NULL REFERENCES rounds(round_id),
    team_id           TEXT NOT NULL REFERENCES teams(team_id),
    sample_ids_json   TEXT NOT NULL,
    reason            TEXT,
    status            TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'withdrawn')),
    source_report_id  TEXT,
    created_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_exposure_round_team
    ON exposure_reports(round_id, team_id);

CREATE TABLE IF NOT EXISTS submissions (
    submission_id          TEXT PRIMARY KEY,
    round_id               TEXT NOT NULL REFERENCES rounds(round_id),
    team_id                TEXT NOT NULL REFERENCES teams(team_id),
    version                INTEGER NOT NULL,
    payload_json           TEXT NOT NULL,
    payload_canonical_json TEXT NOT NULL,
    submitted_at           TEXT NOT NULL,
    is_current             INTEGER NOT NULL DEFAULT 1,
    superseded_at          TEXT,
    UNIQUE (round_id, team_id, version)
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_submission_current
    ON submissions(round_id, team_id) WHERE is_current = 1;
CREATE INDEX IF NOT EXISTS ix_submissions_round
    ON submissions(round_id, is_current);

CREATE TABLE IF NOT EXISTS board_versions (
    board_id                   TEXT PRIMARY KEY,
    round_id                   TEXT NOT NULL REFERENCES rounds(round_id),
    version_no                 INTEGER NOT NULL,
    kind                       TEXT NOT NULL CHECK (kind IN ('original', 'makeup')),
    source_board_id           TEXT,
    status                     TEXT NOT NULL CHECK (status IN (
                                     'locked', 'published', 'invalidated',
                                     'blocked_empty', 'blocked_no_submissions',
                                     'superseded'
                                 )),
    common_sample_ids_json     TEXT NOT NULL,
    eligibility_snapshot_json  TEXT NOT NULL,
    note                       TEXT,
    created_at                 TEXT NOT NULL,
    frozen_at                  TEXT NOT NULL,
    published_at               TEXT,
    unsealed_at                TEXT,
    invalidated_at             TEXT,
    invalid_reason             TEXT,
    makeup_round_id            TEXT,
    replacement_board_id       TEXT,
    UNIQUE (round_id, version_no)
);
CREATE INDEX IF NOT EXISTS ix_boards_round ON board_versions(round_id, version_no);
CREATE INDEX IF NOT EXISTS ix_boards_source ON board_versions(source_board_id);

CREATE TABLE IF NOT EXISTS board_scores (
    board_id                 TEXT NOT NULL REFERENCES board_versions(board_id),
    team_id                  TEXT NOT NULL REFERENCES teams(team_id),
    rank                     INTEGER NOT NULL,
    correct_count            INTEGER NOT NULL,
    total_samples            INTEGER NOT NULL,
    submitted_at             TEXT NOT NULL,
    submission_id            TEXT NOT NULL REFERENCES submissions(submission_id),
    eligible_sample_ids_json TEXT NOT NULL,
    excluded_sample_ids_json  TEXT NOT NULL,
    correct_sample_ids_json   TEXT NOT NULL,
    incorrect_sample_ids_json TEXT NOT NULL,
    prediction_snapshot_json TEXT NOT NULL,
    PRIMARY KEY (board_id, team_id)
);
CREATE INDEX IF NOT EXISTS ix_board_scores_board_rank
    ON board_scores(board_id, rank);

CREATE TABLE IF NOT EXISTS board_events (
    event_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    board_id    TEXT NOT NULL REFERENCES board_versions(board_id),
    event_type  TEXT NOT NULL,
    actor_type  TEXT,
    actor_id    TEXT,
    payload_json TEXT,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_board_events_board
    ON board_events(board_id, event_id);

-- --------------------------------------------------------------------------
-- Independent reproduction commissions for external laboratories.
--
-- A laboratory is an identity registered by the organizer and belongs to
-- exactly one school.  A commission (mandate) names a published board, a team
-- on that board, and a materials version.  Machine minutes are reserved per
-- dispatch and only charged when the receiving laboratory closes the
-- dispatch with a report.  All of this is persisted in SQLite so a restarted
-- service can keep accounting and answer queries.
-- --------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS lab_schools (
    school_id   TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS laboratories (
    lab_id      TEXT PRIMARY KEY,
    school_id   TEXT NOT NULL REFERENCES lab_schools(school_id),
    name        TEXT NOT NULL,
    token_hash  TEXT NOT NULL UNIQUE,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_labs_school ON laboratories(school_id);

CREATE TABLE IF NOT EXISTS reproduction_budget (
    budget_id      TEXT PRIMARY KEY,
    total_minutes  INTEGER NOT NULL CHECK (total_minutes >= 0),
    spent_minutes  INTEGER NOT NULL DEFAULT 0 CHECK (spent_minutes >= 0),
    configured_at  TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reproduction_mandates (
    mandate_id                   TEXT PRIMARY KEY,
    board_id                     TEXT NOT NULL REFERENCES board_versions(board_id),
    round_id                     TEXT NOT NULL REFERENCES rounds(round_id),
    team_id                      TEXT NOT NULL REFERENCES teams(team_id),
    materials_version            TEXT NOT NULL,
    board_version_no             INTEGER NOT NULL,
    target_sample_ids_json       TEXT NOT NULL,
    comparison_basis_json        TEXT NOT NULL,
    allowed_labels_json          TEXT NOT NULL,
    manifest_json                TEXT NOT NULL,
    materials_json               TEXT NOT NULL,
    comparison_submission_id     TEXT NOT NULL,
    per_dispatch_cap_minutes     INTEGER NOT NULL CHECK (per_dispatch_cap_minutes > 0),
    status                       TEXT NOT NULL DEFAULT 'pending' CHECK (
                                     status IN ('pending', 'reproduced', 'not_reproduced')
                                 ),
    conclusion_json              TEXT,
    concluded_at                 TEXT,
    created_at                   TEXT NOT NULL,
    UNIQUE (board_id, team_id, materials_version)
);
CREATE INDEX IF NOT EXISTS ix_repro_mandates_board ON reproduction_mandates(board_id);
CREATE INDEX IF NOT EXISTS ix_repro_mandates_status ON reproduction_mandates(status);

CREATE TABLE IF NOT EXISTS reproduction_dispatches (
    dispatch_id              TEXT PRIMARY KEY,
    mandate_id               TEXT NOT NULL REFERENCES reproduction_mandates(mandate_id),
    lab_id                   TEXT NOT NULL REFERENCES laboratories(lab_id),
    issued_at                TEXT NOT NULL,
    deadline                 TEXT NOT NULL,
    reserved_minutes         INTEGER NOT NULL CHECK (reserved_minutes > 0),
    status                   TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'reported')),
    report_id                TEXT,
    reported_at              TEXT,
    on_time                  INTEGER,
    machine_minutes          INTEGER,
    reservation_released_at  TEXT,
    created_at               TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_repro_dispatches_mandate
    ON reproduction_dispatches(mandate_id, issued_at);
CREATE INDEX IF NOT EXISTS ix_repro_dispatches_open
    ON reproduction_dispatches(status, deadline);

CREATE TABLE IF NOT EXISTS reproduction_reports (
    report_id                TEXT PRIMARY KEY,
    dispatch_id              TEXT NOT NULL UNIQUE REFERENCES reproduction_dispatches(dispatch_id),
    mandate_id               TEXT NOT NULL REFERENCES reproduction_mandates(mandate_id),
    lab_id                   TEXT NOT NULL REFERENCES laboratories(lab_id),
    school_id                TEXT NOT NULL REFERENCES lab_schools(school_id),
    elapsed_minutes          INTEGER NOT NULL CHECK (elapsed_minutes >= 0),
    produced                 INTEGER NOT NULL,
    predictions_json         TEXT,
    reported_at              TEXT NOT NULL,
    on_time                  INTEGER NOT NULL,
    prediction_usable        INTEGER NOT NULL,
    ignored_reason           TEXT,
    counted_for_conclusion   INTEGER NOT NULL DEFAULT 0,
    matches_baseline         INTEGER,
    mismatch_sample_ids_json TEXT,
    created_at               TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_repro_reports_mandate
    ON reproduction_reports(mandate_id, reported_at);

CREATE TABLE IF NOT EXISTS reproduction_events (
    event_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    mandate_id  TEXT,
    dispatch_id TEXT,
    event_type  TEXT NOT NULL,
    payload_json TEXT,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_repro_events_mandate
    ON reproduction_events(mandate_id, event_id);

CREATE TABLE IF NOT EXISTS reproduction_idempotency (
    actor_kind      TEXT NOT NULL,
    actor_id        TEXT NOT NULL,
    action          TEXT NOT NULL,
    request_key     TEXT NOT NULL,
    request_hash    TEXT NOT NULL,
    response_status INTEGER NOT NULL,
    response_json   TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    PRIMARY KEY (actor_kind, actor_id, action, request_key)
);

-- --------------------------------------------------------------------------
-- On-site defense scheduling (答辩排程).
--
-- An event names an early and a late preliminary round, how many top teams
-- each batch takes, the classroom slots available that day, the slots each
-- team may use, and the roster combinations (first batch + possible second
-- batch) that must remain schedulable.  Teaching activities occupy slots
-- through defense_occupancies; sent attendance notifications themselves pin
-- slots and are immutable commitments.  Everything is persisted so a
-- restarted service keeps the same schedule and promises.
-- --------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS defense_events (
    event_id             TEXT PRIMARY KEY,
    title                TEXT NOT NULL,
    early_round_id       TEXT NOT NULL REFERENCES rounds(round_id),
    late_round_id        TEXT NOT NULL REFERENCES rounds(round_id),
    first_quota          INTEGER NOT NULL CHECK (first_quota > 0),
    second_quota         INTEGER NOT NULL CHECK (second_quota > 0),
    status               TEXT NOT NULL DEFAULT 'draft' CHECK (
                             status IN ('draft', 'active', 'first_confirmed', 'completed')
                         ),
    first_board_id       TEXT,
    second_board_id      TEXT,
    first_teams_json     TEXT,
    activated_at         TEXT,
    first_confirmed_at   TEXT,
    second_confirmed_at  TEXT,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS defense_slots (
    event_id    TEXT NOT NULL REFERENCES defense_events(event_id),
    slot_id     TEXT NOT NULL,
    room        TEXT NOT NULL,
    start_at    TEXT NOT NULL,
    end_at      TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    PRIMARY KEY (event_id, slot_id),
    CHECK (end_at > start_at)
);
CREATE INDEX IF NOT EXISTS ix_defense_slots_event ON defense_slots(event_id);

CREATE TABLE IF NOT EXISTS defense_team_slots (
    event_id  TEXT NOT NULL REFERENCES defense_events(event_id),
    team_id   TEXT NOT NULL REFERENCES teams(team_id),
    slot_id   TEXT NOT NULL,
    PRIMARY KEY (event_id, team_id, slot_id)
);
CREATE INDEX IF NOT EXISTS ix_defense_team_slots_team
    ON defense_team_slots(event_id, team_id);

CREATE TABLE IF NOT EXISTS defense_combos (
    combo_id          TEXT PRIMARY KEY,
    event_id          TEXT NOT NULL REFERENCES defense_events(event_id),
    combo_index       INTEGER NOT NULL,
    first_teams_json  TEXT NOT NULL,
    second_teams_json TEXT NOT NULL,
    created_at        TEXT NOT NULL,
    UNIQUE (event_id, combo_index)
);
CREATE INDEX IF NOT EXISTS ix_defense_combos_event ON defense_combos(event_id);

CREATE TABLE IF NOT EXISTS defense_occupancies (
    occupancy_id  TEXT PRIMARY KEY,
    event_id      TEXT NOT NULL REFERENCES defense_events(event_id),
    slot_id       TEXT NOT NULL,
    purpose       TEXT NOT NULL,
    reference     TEXT,
    status        TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'released')),
    created_at    TEXT NOT NULL,
    released_at   TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_defense_active_occupancy
    ON defense_occupancies(slot_id) WHERE status = 'active';
CREATE INDEX IF NOT EXISTS ix_defense_occupancies_event
    ON defense_occupancies(event_id, status);

CREATE TABLE IF NOT EXISTS defense_notifications (
    notification_id TEXT PRIMARY KEY,
    event_id        TEXT NOT NULL REFERENCES defense_events(event_id),
    team_id         TEXT NOT NULL REFERENCES teams(team_id),
    slot_id         TEXT NOT NULL UNIQUE,
    batch           INTEGER NOT NULL CHECK (batch IN (1, 2)),
    board_id        TEXT,
    sent_at         TEXT NOT NULL,
    UNIQUE (event_id, team_id)
);
CREATE INDEX IF NOT EXISTS ix_defense_notifications_team
    ON defense_notifications(team_id);

CREATE TABLE IF NOT EXISTS defense_event_log (
    event_id     TEXT NOT NULL,
    event_type   TEXT NOT NULL,
    actor_id     TEXT,
    payload_json TEXT,
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_defense_log_event
    ON defense_event_log(event_id, created_at);

-- --------------------------------------------------------------------------
-- Equipment custody, handover and recall (器材交接与召回).
--
-- Every piece of equipment has a globally unique serial number and starts in
-- the equipment room (custodian = 'room').  Both the room and a team may
-- create numbered boxes/bags (containers), nest them inside their own
-- custody and repack items they hold.  A handover moves exactly one top-level
-- package (a container with no parent) or one loose item (equipment with no
-- container); the receiver confirms against the recorded serial manifest.
-- A room->team confirmation doubles as a loan credential (one open loan row
-- per serial, keyed to the receipt).  Recalls follow individual equipment and
-- only block outbound handovers that would move a recalled item away from the
-- room.  Pending handovers are eagerly invalidated when their objects move or
-- their packing changes, so restoring the original shape never revives them.
-- Everything is persisted in SQLite and survives a restart.
-- --------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS eq_equipment (
    serial_no     TEXT PRIMARY KEY,
    kind          TEXT NOT NULL,
    name          TEXT NOT NULL,
    custodian     TEXT NOT NULL,
    container_id  TEXT,
    created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_eq_equipment_custodian
    ON eq_equipment(custodian);
CREATE INDEX IF NOT EXISTS ix_eq_equipment_container
    ON eq_equipment(container_id);

CREATE TABLE IF NOT EXISTS eq_containers (
    container_id  TEXT PRIMARY KEY,
    name          TEXT NOT NULL,
    custodian     TEXT NOT NULL,
    parent_id     TEXT,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_eq_containers_custodian
    ON eq_containers(custodian);
CREATE INDEX IF NOT EXISTS ix_eq_containers_parent
    ON eq_containers(parent_id);

CREATE TABLE IF NOT EXISTS eq_handovers (
    handover_id            TEXT PRIMARY KEY,
    root_kind              TEXT NOT NULL CHECK (root_kind IN ('equipment', 'container')),
    root_id                TEXT NOT NULL,
    from_custodian         TEXT NOT NULL,
    to_custodian           TEXT NOT NULL,
    status                 TEXT NOT NULL DEFAULT 'pending'
                               CHECK (status IN ('pending', 'confirmed', 'invalid')),
    manifest_serials_json  TEXT NOT NULL,
    container_ids_json     TEXT NOT NULL,
    fingerprint_json       TEXT NOT NULL,
    note                   TEXT,
    created_at             TEXT NOT NULL,
    confirmed_at           TEXT,
    invalidated_reason     TEXT
);
CREATE INDEX IF NOT EXISTS ix_eq_handovers_from ON eq_handovers(from_custodian, created_at);
CREATE INDEX IF NOT EXISTS ix_eq_handovers_to ON eq_handovers(to_custodian, created_at);
CREATE INDEX IF NOT EXISTS ix_eq_handovers_status ON eq_handovers(status);

CREATE TABLE IF NOT EXISTS eq_receipts (
    receipt_id             TEXT PRIMARY KEY,
    handover_id            TEXT NOT NULL UNIQUE,
    root_kind              TEXT NOT NULL,
    root_id                TEXT NOT NULL,
    from_custodian         TEXT NOT NULL,
    to_custodian           TEXT NOT NULL,
    manifest_serials_json  TEXT NOT NULL,
    container_ids_json     TEXT NOT NULL,
    checked_serials_json   TEXT NOT NULL,
    note                   TEXT,
    created_at             TEXT NOT NULL,
    confirmed_at           TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_eq_receipts_from ON eq_receipts(from_custodian, confirmed_at);
CREATE INDEX IF NOT EXISTS ix_eq_receipts_to ON eq_receipts(to_custodian, confirmed_at);

CREATE TABLE IF NOT EXISTS eq_loans (
    loan_id            TEXT PRIMARY KEY,
    serial_no          TEXT NOT NULL,
    receipt_id         TEXT NOT NULL REFERENCES eq_receipts(receipt_id),
    from_custodian     TEXT NOT NULL,
    team_id            TEXT NOT NULL,
    status             TEXT NOT NULL DEFAULT 'out'
                           CHECK (status IN ('out', 'returned')),
    loaned_at          TEXT NOT NULL,
    returned_at        TEXT,
    return_receipt_id  TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_eq_loan_open
    ON eq_loans(serial_no) WHERE status = 'out';
CREATE INDEX IF NOT EXISTS ix_eq_loans_receipt ON eq_loans(receipt_id);
CREATE INDEX IF NOT EXISTS ix_eq_loans_team ON eq_loans(team_id, status);

CREATE TABLE IF NOT EXISTS eq_recalls (
    recall_id     TEXT PRIMARY KEY,
    serial_no     TEXT NOT NULL,
    reason        TEXT,
    status        TEXT NOT NULL DEFAULT 'active'
                     CHECK (status IN ('active', 'released')),
    created_by    TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    released_at   TEXT,
    released_by   TEXT
);
CREATE INDEX IF NOT EXISTS ix_eq_recalls_equipment
    ON eq_recalls(serial_no, status);
CREATE INDEX IF NOT EXISTS ix_eq_recalls_active
    ON eq_recalls(status, created_at);

CREATE TABLE IF NOT EXISTS eq_events (
    event_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type   TEXT NOT NULL,
    actor_id     TEXT,
    payload_json TEXT,
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_eq_events_created ON eq_events(created_at, event_id);
"""


def utc_now() -> str:
    """Return a timezone-aware UTC timestamp with microsecond precision."""

    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z")
    )


def normalize_time(value: str | None) -> str | None:
    """Normalize an ISO-8601 timestamp to the storage format ending in Z."""

    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError("timestamp must be a non-empty ISO-8601 string")
    text = value.strip()
    if text.endswith("Z"):
        parsed = datetime.fromisoformat(text[:-1] + "+00:00")
    else:
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat(timespec="microseconds").replace(
        "+00:00", "Z"
    )


def uid(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def canonical_json(value: Any) -> str:
    """Canonical JSON used for strict label equality and payload fingerprints."""

    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def json_loads(value: str | bytes | None) -> Any:
    if value is None:
        return None
    return json.loads(value)


def strict_json_loads(raw: bytes | str) -> Any:
    """Parse JSON while rejecting duplicate object keys at every level."""

    if isinstance(raw, bytes):
        text = raw.decode("utf-8")
    else:
        text = raw

    def reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        seen: set[str] = set()
        for key, _ in pairs:
            if key in seen:
                raise DuplicateJsonKey(key)
            seen.add(key)
        return dict(pairs)

    def reject_constant(constant: str) -> None:
        raise json.JSONDecodeError(f"Invalid JSON constant: {constant}", text, 0)

    return json.loads(
        text,
        object_pairs_hook=reject_duplicates,
        parse_constant=reject_constant,
    )


def hash_token(token: str) -> str:
    return hashlib.sha256(f"rs-challenge-token:{token}".encode("utf-8")).hexdigest()


def init_db(db_path: str | os.PathLike[str]) -> None:
    """Create the database directory and schema if needed."""

    path = os.path.abspath(os.fspath(db_path))
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()


def connect(db_path: str | os.PathLike[str]) -> sqlite3.Connection:
    conn = sqlite3.connect(os.fspath(db_path), timeout=15, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 15000")
    return conn
