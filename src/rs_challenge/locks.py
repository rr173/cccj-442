"""Process-wide lock registry shared by all service modules.

Each service (challenge boards, reproduction commissions, defense scheduling)
creates its own facade instance, but endpoints that touch the same SQLite
database must serialize against each other regardless of which facade handles
the request.  Locks are keyed by the absolute database path so every service
bound to the same file shares one re-entrant lock; combined with
``BEGIN IMMEDIATE`` this makes concurrent writes correspond to some complete
ordering with no partial state.
"""

from __future__ import annotations

import os
import threading

_LOCKS: dict[str, threading.RLock] = {}
_REGISTRY_LOCK = threading.Lock()


def lock_for(db_path: str) -> threading.RLock:
    """Return the shared re-entrant lock for a database path.

    The key is the absolute, normalized file path so facades constructed with
    equivalent but textually different paths still share one lock.
    """

    key = os.path.abspath(os.fspath(db_path))
    existing = _LOCKS.get(key)
    if existing is not None:
        return existing
    with _REGISTRY_LOCK:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _LOCKS[key] = lock
        return lock


def known_lock_paths() -> list[str]:
    """Diagnostic helper listing databases currently holding a lock."""

    return sorted(_LOCKS)
