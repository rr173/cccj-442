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
