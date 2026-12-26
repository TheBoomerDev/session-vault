"""Codex CLI/desktop JSONL rollout adapter (read-only over ~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl).

session_id comes from the first `type=session_meta` line (payload.session_id).
Turns are `response_item` entries with payload.type=message and role user|assistant;
ordered by `ordinal` when present, else by timestamp.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Iterator, Optional

from .canonical import canonical_turn, parse_timestamp

ROLES = ("user", "assistant")


def sessions_root(override: str | Path | None = None) -> Path:
    if override:
        return Path(override).expanduser()
    env = os.environ.get("SRVAULT_CODEX_SESSIONS")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".codex" / "sessions"


def iter_session_files(root: str | Path | None = None) -> list[Path]:
    base = sessions_root(root)
    if not base.exists():
        return []
    return sorted(p for p in base.rglob("rollout-*.jsonl") if p.is_file())


def read_session_meta(path: Path) -> tuple[Optional[str], float]:
    """Return (session_id, timestamp) from the leading session_meta line."""
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if obj.get("type") == "session_meta":
                    payload = obj.get("payload") or {}
                    sid = payload.get("session_id")
                    ts = parse_timestamp(obj.get("timestamp") or payload.get("timestamp"))
                    return (str(sid) if sid else None), ts
                break
    except OSError:
        return None, 0.0
    return None, 0.0


def _message_entries(path: Path) -> list[tuple[float, float, int, dict[str, Any]]]:
    """(ordinal_key, timestamp, line_no, entry) for message entries."""
    entries: list[tuple[float, float, int, dict[str, Any]]] = []
    try:
        fh = path.open("r", encoding="utf-8", errors="replace")
    except OSError:
        return entries
    with fh:
        for line_no, line in enumerate(fh):
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            if obj.get("type") != "response_item":
                continue
            payload = obj.get("payload")
            if not isinstance(payload, dict) or payload.get("type") != "message":
                continue
            if payload.get("role") not in ROLES:
                continue
            ordinal = obj.get("ordinal")
            ordinal_key = float(ordinal) if isinstance(ordinal, (int, float)) else float("inf")
            ts = parse_timestamp(obj.get("timestamp"))
            entries.append((ordinal_key, ts, line_no, obj))
    entries.sort(key=lambda e: (e[0], e[1], e[2]))
    return entries


def parse_messages(path: Path) -> list[dict[str, Any]]:
    return [e[3] for e in _message_entries(path)]


def iter_turns(path: Path) -> Iterator[dict[str, Any]]:
    """Yield canonical turns ordered by ordinal (fallback timestamp)."""
    idx = 0
    for _ok, _ts, _ln, obj in _message_entries(path):
        payload = obj["payload"]
        turn = canonical_turn(
            turn=idx,
            role=payload.get("role"),
            content=payload.get("content"),
            timestamp=obj.get("timestamp"),
            tool_name=None,
            message_id=obj.get("ordinal") if isinstance(obj.get("ordinal"), int) else idx,
        )
        if not turn["content"].strip():
            continue
        yield turn
        idx += 1


def session_summary(path: Path) -> Optional[dict[str, Any]]:
    sid, meta_ts = read_session_meta(path)
    entries = _message_entries(path)
    if not entries and not sid:
        return None
    stat = path.stat()
    ts_list = [e[1] for e in entries if e[1]]
    started = meta_ts or (min(ts_list) if ts_list else stat.st_mtime)
    ended = max(ts_list) if ts_list else started
    return {
        "session_id": sid or path.stem,
        "source": "codex",
        "created_source": "codex",
        "started_at": started,
        "ended_at": ended,
        "last_activity_at": ended,
        "pinned": 0,
        "hidden": 0,
        "archived": 0,
        "project_id": None,
        "title": None,
        "profile_name": None,
        "rows": len(entries),
        "path": str(path),
    }


def list_sessions(root: str | Path | None = None) -> list[dict[str, Any]]:
    """All codex sessions, one per distinct session_id (largest file wins on collision)."""
    by_sid: dict[str, dict[str, Any]] = {}
    for path in iter_session_files(root):
        try:
            row = session_summary(path)
        except OSError:
            continue
        if row is None:
            continue
        prev = by_sid.get(row["session_id"])
        if prev is None or row["rows"] > prev["rows"]:
            by_sid[row["session_id"]] = row
    return sorted(by_sid.values(), key=lambda r: (r["session_id"], r["path"]))


def list_turns(session_id: str, root: str | Path | None = None) -> list[dict[str, Any]]:
    for path in iter_session_files(root):
        sid, _ts = read_session_meta(path)
        if (sid or path.stem) == session_id:
            return list(iter_turns(path))
    raise FileNotFoundError(f"codex session not found: {session_id}")
