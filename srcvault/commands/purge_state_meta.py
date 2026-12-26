"""srcvault purge-state-meta - delete old gateway.admission.result.v1.* state_meta keys.

Only keys that literally start with 'gateway.admission.result.v1.' are considered.
Keys whose age cannot be derived (undated) are NEVER deleted. Dry-run by default.
Never touches sessions/messages and never VACUUMs.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import time
from pathlib import Path
from typing import Any, Optional

from ..common import connect_ro, connect_rw, profile_db_path

PREFIX = "gateway.admission.result.v1."
EPOCH_MIN = 1_000_000_000.0


def add_parser(subparsers):
    p = subparsers.add_parser(
        "purge-state-meta",
        help="Delete old state_meta keys starting with 'gateway.admission.result.v1.' (dry-run by default).",
    )
    p.add_argument("--older-than", required=True, help="age threshold, e.g. 30d")
    p.add_argument("--agent", default="hermes", help="agent adapter (default: hermes)")
    p.add_argument("--profile", default="root", help="Hermes profile name (default: root)")
    p.add_argument("--dry-run", action="store_true", help="list keys, write nothing (default)")
    p.add_argument("--apply", action="store_true", help="delete eligible keys in one transaction")
    p.add_argument("--now", type=float, default=None, help=argparse.SUPPRESS)
    p.set_defaults(func=run)
    return p


def run(args: argparse.Namespace) -> int:
    if args.apply and args.dry_run:
        print(json.dumps({"error": "--dry-run and --apply are mutually exclusive"}))
        return 2
    try:
        parse_older_than(args.older_than)
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 2
    db = profile_db_path(args.profile)
    try:
        result = run_purge(
            older_than=args.older_than,
            agent=args.agent,
            profile=args.profile,
            db_path=db,
            apply=bool(args.apply),
            now=args.now,
        )
    except FileNotFoundError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 1
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps(result, indent=2, sort_keys=True, ensure_ascii=False))
    return 1 if result.get("errors") else 0


def parse_older_than(value: str) -> int:
    if not isinstance(value, str):
        raise ValueError("--older-than must be a string like '30d'")
    m = re.fullmatch(r"\s*(\d+)\s*d\s*", value)
    if not m:
        raise ValueError(f"invalid --older-than {value!r}; expected '<N>d' (e.g. 30d)")
    return int(m.group(1))


def _collect_epoch_numbers(obj: Any, out: list[float]) -> None:
    if isinstance(obj, bool):
        return
    if isinstance(obj, (int, float)):
        if float(obj) >= EPOCH_MIN:
            out.append(float(obj))
        return
    if isinstance(obj, dict):
        for v in obj.values():
            _collect_epoch_numbers(v, out)
        return
    if isinstance(obj, list):
        for v in obj:
            _collect_epoch_numbers(v, out)


def _key_timestamps(
    conn: sqlite3.Connection, key: str, value: Optional[str]
) -> tuple[Optional[float], str]:
    """Return (max_ts, status) where status in ('dated','undated') for one state_meta key."""
    suffix = key[len(PREFIX):]
    invalid = False
    ts: list[float] = []

    # (b) sessions referenced by value JSON $.result.session_id
    try:
        parsed = json.loads(value) if value is not None else None
    except (TypeError, ValueError):
        parsed = None
        invalid = True

    if not invalid:
        sid: Any = None
        if isinstance(parsed, dict):
            res = parsed.get("result")
            if isinstance(res, dict):
                sid = res.get("session_id")
        if isinstance(sid, str) and sid:
            srow = conn.execute(
                "SELECT started_at, ended_at, last_activity_at FROM sessions WHERE id=?",
                (sid,),
            ).fetchone()
            if srow is None:
                invalid = True
            else:
                chosen = None
                for col in (srow["ended_at"], srow["last_activity_at"], srow["started_at"]):
                    if col is not None:
                        chosen = col
                        break
                if chosen is not None:
                    ts.append(float(chosen))
        elif sid is not None:
            invalid = True

    # (a) epoch-like numbers in lineage_json/payload_json of matching session_admissions
    adm_rows = conn.execute(
        "SELECT lineage_json, payload_json FROM session_admissions WHERE admission_id=?",
        (suffix,),
    ).fetchall()
    for ar in adm_rows:
        for blob in (ar["lineage_json"], ar["payload_json"]):
            if not blob:
                continue
            try:
                _collect_epoch_numbers(json.loads(blob), ts)
            except (TypeError, ValueError):
                invalid = True

    if invalid or not ts:
        return None, "undated"
    return max(ts), "dated"


def run_purge(
    older_than: str,
    agent: str,
    profile: str,
    db_path: Path | str,
    apply: bool = False,
    now: Optional[float] = None,
) -> dict[str, Any]:
    days = parse_older_than(older_than)
    now_epoch = time.time() if now is None else float(now)
    cutoff = now_epoch - days * 86400.0
    db_path = Path(db_path).expanduser()
    if not db_path.exists():
        raise FileNotFoundError(f"state.db not found: {db_path}")

    conn_ro = connect_ro(db_path)
    try:
        matched = conn_ro.execute(
            "SELECT key, value FROM state_meta WHERE substr(key, 1, ?) = ? ORDER BY key",
            (len(PREFIX), PREFIX),
        ).fetchall()
        decisions: list[dict[str, Any]] = []
        eligible: list[str] = []
        undated: list[str] = []
        skipped_recent: list[str] = []
        for r in matched:
            key = r["key"]
            if not isinstance(key, str):
                continue
            max_ts, status = _key_timestamps(conn_ro, key, r["value"])
            if status == "undated":
                verdict = "undated"
                undated.append(key)
            elif max_ts is not None and max_ts < cutoff:
                verdict = "eligible"
                eligible.append(key)
            else:
                verdict = "skipped_recent"
                skipped_recent.append(key)
            decisions.append({"key": key, "status": verdict, "max_ts": max_ts})
    finally:
        conn_ro.close()

    result: dict[str, Any] = {
        "dry_run": not apply,
        "older_than": older_than,
        "days": days,
        "cutoff": cutoff,
        "matched_prefix": PREFIX,
        "matched_count": len(decisions),
        "eligible": eligible,
        "deleted": [],
        "undated": undated,
        "skipped_recent": skipped_recent,
        "bytes_deleted": 0,
        "agent": agent,
        "profile": profile,
        "db": str(db_path),
        "details": decisions,
        "errors": [],
    }
    if not apply:
        return result

    conn = connect_rw(db_path)
    conn.isolation_level = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        deleted: list[str] = []
        bytes_deleted = 0
        for key in eligible:
            row = conn.execute(
                "SELECT COALESCE(length(value), 0) FROM state_meta WHERE key=?", (key,)
            ).fetchone()
            bytes_deleted += int(row[0] or 0)
            conn.execute("DELETE FROM state_meta WHERE key=?", (key,))
            deleted.append(key)
        conn.execute("COMMIT")
    except Exception as exc:  # noqa: BLE001 - rollback and report
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        conn.close()
        result["errors"] = [{"key": "*", "error": str(exc)}]
        return result
    conn.close()

    result["deleted"] = deleted
    result["bytes_deleted"] = bytes_deleted
    return result
