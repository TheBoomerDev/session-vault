"""Hermes state.db adapter (read-only introspection + canonical turns)."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Any

from ..common import connect_ro, iter_turns, profile_db_path

MB = 1024.0 * 1024.0
ADMISSION_PREFIX = "gateway.admission.result.v1."


def _table_names(conn: sqlite3.Connection) -> set[str]:
    return {
        r[0]
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }


def doctor_data(profile: str, agent: str = "hermes", db_path: str | Path | None = None) -> dict[str, Any]:
    """Collect health/size metrics for one Hermes state.db (read-only)."""
    if agent != "hermes":
        raise ValueError(f"unsupported agent: {agent}")
    db = Path(db_path) if db_path else profile_db_path(profile)
    if not db.exists():
        raise FileNotFoundError(f"state.db not found: {db}")
    size_bytes = db.stat().st_size
    wal = Path(str(db) + "-wal")
    wal_bytes = wal.stat().st_size if wal.exists() else 0

    conn = connect_ro(db)
    try:
        tables = _table_names(conn)
        schema_version = None
        if "schema_version" in tables:
            row = conn.execute("SELECT * FROM schema_version LIMIT 1").fetchone()
            if row is not None:
                schema_version = row[0]
        sessions = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
        messages = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        legacy_fts = bool(
            {"messages_fts_content", "messages_fts_trigram_content"} & tables
        )
        adm_count = 0
        adm_bytes = 0
        if "state_meta" in tables:
            row = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(LENGTH(CAST(value AS BLOB))), 0) "
                "FROM state_meta WHERE key LIKE ?",
                (ADMISSION_PREFIX + "%",),
            ).fetchone()
            adm_count, adm_bytes = int(row[0] or 0), int(row[1] or 0)
    finally:
        conn.close()

    return {
        "agent": agent,
        "profile": profile,
        "db": str(db),
        "schema_version": schema_version,
        "size_mb": round(size_bytes / MB, 3),
        "wal_mb": round(wal_bytes / MB, 3),
        "legacy_fts": legacy_fts,
        "admission_blobs_mb": round(adm_bytes / MB, 3),
        "admission_blobs_count": adm_count,
        "sessions": int(sessions),
        "messages": int(messages),
    }


def list_sessions(db_path: str | Path) -> list[dict[str, Any]]:
    """Return all sessions with the columns needed for tiering/capture."""
    conn = connect_ro(db_path)
    try:
        cur = conn.execute(
            "SELECT id, source, created_source, started_at, ended_at, "
            "last_activity_at, pinned, hidden, archived, project_id, title, "
            "profile_name FROM sessions"
        )
        out: list[dict[str, Any]] = []
        for r in cur:
            d = dict(r)
            d["rows"] = conn.execute(
                "SELECT COUNT(*) FROM messages WHERE session_id = ?", (r["id"],)
            ).fetchone()[0]
            out.append(d)
        return out
    finally:
        conn.close()


def session_turns(conn: sqlite3.Connection, session_id: str) -> list[dict[str, Any]]:
    """Canonical turns for a session (ordered by message id)."""
    from .canonical import normalize_turn

    return [normalize_turn(t) for t in iter_turns(conn, session_id)]
