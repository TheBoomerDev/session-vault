"""srcvault restore - re-inject a verified vault blob into a state.db.

Refuses (exit != 0, no changes) when:
  * there is no capture row for session_id + agent + profile
  * the blob fails verification (missing, sha256, bytes, zstd, JSONL, rows)
  * the session already exists in the destination state.db
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Optional

from .common import connect_rw, read_manifest, vault_root as default_vault_root
from .verify import verify_row


def _norm_ts(value: Any) -> float:
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


def run_restore(
    session_id: str,
    agent: str,
    profile: str,
    db_path: Path | str,
    vault: Optional[Path | str] = None,
) -> dict[str, Any]:
    vault_path = Path(vault).expanduser() if vault is not None else default_vault_root()
    db_path = Path(db_path).expanduser()
    if not db_path.exists():
        raise FileNotFoundError(f"state.db not found: {db_path}")

    rows = [
        r
        for r in read_manifest()
        if r.get("event") != "gc"
        and r.get("session_id") == session_id
        and r.get("agent") == agent
        and r.get("profile") == profile
    ]
    if not rows:
        raise LookupError(
            f"no capture row for session {session_id} (agent={agent}, profile={profile})"
        )
    row = max(rows, key=lambda r: int(r.get("captured_at") or 0))

    turns = verify_row(row, vault_path)

    conn = connect_rw(db_path)
    conn.isolation_level = None
    try:
        existing = conn.execute("SELECT 1 FROM sessions WHERE id=?", (session_id,)).fetchone()
        if existing is not None:
            raise ValueError(f"session already exists in {db_path}: {session_id}")

        started_at = _norm_ts(turns[0].get("timestamp")) if turns else 0.0
        ended_at = _norm_ts(turns[-1].get("timestamp")) if turns else 0.0
        source = row.get("source") or "unknown"

        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO sessions (id, source, started_at, ended_at, message_count, pinned, archived, hidden) "
            "VALUES (?, ?, ?, ?, ?, 0, 0, 0)",
            (session_id, source, started_at, ended_at, len(turns)),
        )
        for t in turns:
            content = t.get("content")
            if content is None:
                content = ""
            conn.execute(
                "INSERT INTO messages (session_id, role, content, tool_name, timestamp) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    session_id,
                    t.get("role") or "",
                    content,
                    t.get("tool_name"),
                    _norm_ts(t.get("timestamp")),
                ),
            )

        count = conn.execute(
            "SELECT COUNT(*) FROM messages WHERE session_id=?", (session_id,)
        ).fetchone()[0]
        if int(count) != int(row.get("rows") or 0):
            raise RuntimeError(f"rows mismatch after insert: db={count} manifest={row.get('rows')}")

        back = conn.execute(
            "SELECT role, content, tool_name, timestamp FROM messages WHERE session_id=? ORDER BY id ASC",
            (session_id,),
        ).fetchall()
        if len(back) != len(turns):
            raise RuntimeError(f"turn count mismatch: db={len(back)} blob={len(turns)}")
        for idx, (rb, t) in enumerate(zip(back, turns)):
            exp_content = t.get("content")
            if exp_content is None:
                exp_content = ""
            expected = (
                t.get("role") or "",
                exp_content,
                t.get("tool_name"),
                _norm_ts(t.get("timestamp")),
            )
            got = (
                rb["role"],
                "" if rb["content"] is None else rb["content"],
                rb["tool_name"],
                float(rb["timestamp"]),
            )
            if tuple(got) != tuple(expected):
                raise RuntimeError(f"turn {idx} mismatch: db={got!r} blob={expected!r}")
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()

    return {
        "restored": True,
        "session_id": session_id,
        "agent": agent,
        "profile": profile,
        "source": source,
        "rows": len(turns),
        "started_at": started_at,
        "ended_at": ended_at,
        "db": str(db_path),
    }
