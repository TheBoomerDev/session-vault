"""srcvault gc - delete state.db sessions already verified in the vault.

Safety rules:
  * dry-run by default (no writes unless apply=True)
  * every non-protected candidate is verified with verify.verify_row BEFORE any db write;
    if ANY candidate fails, nothing is deleted and no receipt is written
  * protected: sessions.pinned=1, manifest.pinned=1, or sessions with children
  * all deletes happen in ONE transaction; dependent rows are removed before sessions
    (schema 35 trigger sessions_runtime_ledger_delete_guard aborts otherwise)
  * after commit: PRAGMA foreign_key_check empty and PRAGMA integrity_check == 'ok'
  * NO VACUUM: the db file may not shrink
  * one receipt per deleted session is appended to manifest.jsonl
"""

from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Optional

from .common import (
    append_manifest,
    connect_ro,
    connect_rw,
    read_manifest,
    vault_root as default_vault_root,
)
from .verify import verify_row_safe

RECEIPT_SUPERSET_KEYS = (
    "session_id",
    "agent",
    "profile",
    "source",
    "tier",
    "sha256",
    "bytes",
    "rows",
    "blob_path",
    "pinned",
    "captured_at",
)
DEPENDENT_TABLES = (
    ("session_model_usage", "session_id"),
    ("session_admissions", "target_session_id"),
    ("worker_executions", "session_id"),
)


def latest_capture_rows(
    manifest_rows: list[dict], agent: str, profile: str
) -> dict[str, dict]:
    """Map session_id -> most recent capture row (ignores event='gc' receipts)."""
    chosen: dict[str, tuple[tuple[int, int], dict]] = {}
    for idx, row in enumerate(manifest_rows):
        if row.get("event") == "gc":
            continue
        if row.get("agent") != agent or row.get("profile") != profile:
            continue
        sid = row.get("session_id")
        if not isinstance(sid, str) or not sid:
            continue
        stamp = (int(row.get("captured_at") or 0), idx)
        if sid not in chosen or stamp > chosen[sid][0]:
            chosen[sid] = (stamp, row)
    return {sid: pair[1] for sid, pair in chosen.items()}


def _db_sessions(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, pinned, parent_session_id FROM sessions ORDER BY id"
    ).fetchall()
    return [
        {
            "id": r["id"],
            "pinned": int(r["pinned"] or 0),
            "parent_session_id": r["parent_session_id"],
        }
        for r in rows
    ]


def _fts_trigger_names(conn: sqlite3.Connection) -> set[str]:
    return {
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='messages'"
        )
    }


def _fallback_fts_delete(conn: sqlite3.Connection, triggers: set[str], messages: list[sqlite3.Row]) -> None:
    """If the messages FTS triggers are absent, delete their rows manually."""
    if "messages_fts_delete" not in triggers:
        for m in messages:
            content = m["content"] or ""
            if m["role"] == "tool":
                content = content[:8192]
            try:
                conn.execute(
                    "INSERT INTO messages_fts(messages_fts, rowid, content, tool_name, tool_calls) "
                    "VALUES ('delete', ?, ?, ?, ?)",
                    (m["id"], content, m["tool_name"], m["tool_calls"]),
                )
            except sqlite3.Error:
                pass
    if "messages_fts_trigram_delete" not in triggers:
        for m in messages:
            if m["role"] == "tool":
                continue
            try:
                conn.execute(
                    "INSERT INTO messages_fts_trigram(messages_fts_trigram, rowid, content, tool_name) "
                    "VALUES ('delete', ?, ?, ?)",
                    (m["id"], m["content"], m["tool_name"]),
                )
            except sqlite3.Error:
                pass


def run_gc(
    agent: str,
    profile: str,
    db_path: Path | str,
    apply: bool = False,
    vault: Optional[Path | str] = None,
) -> dict[str, Any]:
    """Plan (and with apply=True execute) GC for one profile state.db."""
    db_path = Path(db_path).expanduser()
    vault_path = Path(vault).expanduser() if vault is not None else default_vault_root()
    if not db_path.exists():
        raise FileNotFoundError(f"state.db not found: {db_path}")

    db_bytes_before = os.path.getsize(db_path)

    manifest_rows = read_manifest()
    captures = latest_capture_rows(manifest_rows, agent, profile)

    conn_ro = connect_ro(db_path)
    try:
        sessions = _db_sessions(conn_ro)
    finally:
        conn_ro.close()

    session_ids = {s["id"] for s in sessions}
    children: dict[str, list[str]] = {}
    for s in sessions:
        parent = s["parent_session_id"]
        if parent:
            children.setdefault(parent, []).append(s["id"])

    protected: list[str] = []
    protected_reasons: dict[str, str] = {}
    candidates: list[str] = []
    for s in sessions:
        sid = s["id"]
        if sid not in captures:
            continue
        cap = captures[sid]
        reason = None
        if s["pinned"] == 1:
            reason = "session_pinned"
        elif int(cap.get("pinned") or 0) == 1:
            reason = "manifest_pinned"
        elif children.get(sid):
            reason = "has_children"
        if reason:
            protected.append(sid)
            protected_reasons[sid] = reason
        else:
            candidates.append(sid)

    candidates.sort()
    protected.sort()

    result: dict[str, Any] = {
        "agent": agent,
        "profile": profile,
        "db": str(db_path),
        "dry_run": not apply,
        "candidates": candidates,
        "protected": protected,
        "protected_reasons": protected_reasons,
        "refused": [],
        "deleted_sessions": [],
        "deleted_messages": 0,
        "bytes_recovered": 0,
        "db_bytes_before": db_bytes_before,
        "db_bytes_after": db_bytes_before,
        "receipts_written": 0,
        "planned": {},
        "errors": [],
    }

    # Verify ALL candidates before touching the db (dry-run verifies too).
    verify_errors: list[dict[str, str]] = []
    for sid in candidates:
        turns, err = verify_row_safe(captures[sid], vault_path)
        if err is not None or turns is None:
            verify_errors.append({"session_id": sid, "error": err or "verification failed"})
            continue
        result["planned"][sid] = {"messages": len(turns), "rows": int(captures[sid].get("rows") or 0)}

    if verify_errors:
        result["refused"] = [e["session_id"] for e in verify_errors]
        result["errors"] = verify_errors
        result["db_bytes_after"] = os.path.getsize(db_path)
        return result

    if not apply or not candidates:
        result["db_bytes_after"] = os.path.getsize(db_path)
        return result

    # Gather per-session stats and delete everything in ONE transaction.
    conn = connect_rw(db_path)
    conn.isolation_level = None
    info: dict[str, dict[str, Any]] = {}
    deleted_sessions: list[str] = []
    try:
        conn.execute("BEGIN IMMEDIATE")
        triggers = _fts_trigger_names(conn)
        for sid in candidates:
            mrows = conn.execute(
                "SELECT id, role, content, tool_name, tool_calls FROM messages WHERE session_id=? ORDER BY id",
                (sid,),
            ).fetchall()
            msg_count = len(mrows)
            msg_bytes = conn.execute(
                "SELECT COALESCE(SUM(length(CAST(COALESCE(content, '') AS BLOB))), 0) "
                "FROM messages WHERE session_id=?",
                (sid,),
            ).fetchone()[0]
            dependents: dict[str, int] = {}
            for table, col in DEPENDENT_TABLES:
                n = conn.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE {col}=?", (sid,)
                ).fetchone()[0]
                dependents[table] = int(n)

            _fallback_fts_delete(conn, triggers, mrows)
            conn.execute("DELETE FROM messages WHERE session_id=?", (sid,))
            for table, col in DEPENDENT_TABLES:
                conn.execute(f"DELETE FROM {table} WHERE {col}=?", (sid,))
            cur = conn.execute("DELETE FROM sessions WHERE id=?", (sid,))
            if cur.rowcount != 1:
                raise RuntimeError(f"expected to delete 1 sessions row for {sid}, got {cur.rowcount}")

            info[sid] = {
                "messages": msg_count,
                "bytes": int(msg_bytes or 0),
                "dependents": dependents,
            }
            deleted_sessions.append(sid)

        fk = conn.execute("PRAGMA foreign_key_check").fetchall()
        if fk:
            raise RuntimeError(f"foreign_key_check failed: {[tuple(r) for r in fk[:5]]}")
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise RuntimeError(f"integrity_check failed: {integrity}")
        conn.execute("COMMIT")
    except Exception as exc:  # noqa: BLE001 - rollback and report
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        conn.close()
        result["errors"] = [{"session_id": "*", "error": str(exc)}]
        result["db_bytes_after"] = os.path.getsize(db_path)
        return result

    # Post-commit verification.
    try:
        fk_post = conn.execute("PRAGMA foreign_key_check").fetchall()
        integrity_post = conn.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        conn.close()
    result["foreign_key_check"] = [tuple(r) for r in fk_post]
    result["integrity_check"] = integrity_post
    if fk_post or integrity_post != "ok":
        result["errors"].append(
            {
                "session_id": "*",
                "error": f"post-commit check failed: fk={result['foreign_key_check']} integrity={integrity_post}",
            }
        )

    result["deleted_sessions"] = deleted_sessions
    result["deleted_messages"] = sum(v["messages"] for v in info.values())
    result["bytes_recovered"] = sum(v["bytes"] for v in info.values())
    result["db_bytes_after"] = os.path.getsize(db_path)

    # Receipts: capture superset + gc fields, one row per deleted session.
    now_epoch = int(time.time())
    for sid in deleted_sessions:
        cap = captures[sid]
        receipt = {k: cap.get(k) for k in RECEIPT_SUPERSET_KEYS}
        receipt["event"] = "gc"
        receipt["gc_deleted_at"] = now_epoch
        receipt["gc_bytes_recovered"] = info[sid]["bytes"]
        receipt["gc_deleted_messages"] = info[sid]["messages"]
        receipt["gc_deleted_dependents"] = info[sid]["dependents"]
        append_manifest(receipt)
        result["receipts_written"] += 1
    return result
