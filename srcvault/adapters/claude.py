"""Claude Code JSONL adapter (read-only over ~/.claude/projects/<project>/<uuid>.jsonl).

session_id = file stem (uuid). Only top-level entries whose `type` is user/assistant
and that carry a `message` object become canonical turns; queue-operation,
attachment, api-request, system, etc. are ignored.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Iterator, Optional

from .canonical import canonical_turn

MESSAGE_TYPES = ("user", "assistant")


def projects_root(override: str | Path | None = None) -> Path:
    if override:
        return Path(override).expanduser()
    env = os.environ.get("SRVAULT_CLAUDE_PROJECTS")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".claude" / "projects"


def iter_session_files(root: str | Path | None = None) -> list[Path]:
    base = projects_root(root)
    if not base.exists():
        return []
    return sorted(p for p in base.rglob("*.jsonl") if p.is_file())


def session_id_for(path: Path) -> str:
    return path.stem


def parse_messages(path: Path) -> list[dict[str, Any]]:
    """Raw message entries (type user/assistant + dict message) in file order."""
    out: list[dict[str, Any]] = []
    try:
        fh = path.open("r", encoding="utf-8", errors="replace")
    except OSError:
        return out
    with fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            if obj.get("type") not in MESSAGE_TYPES:
                continue
            msg = obj.get("message")
            if not isinstance(msg, dict):
                continue
            if "role" not in msg or "content" not in msg:
                continue
            out.append(obj)
    return out


def iter_turns(path: Path) -> Iterator[dict[str, Any]]:
    """Yield canonical turns for one claude session file (file order)."""
    idx = 0
    for obj in parse_messages(path):
        msg = obj["message"]
        text = msg.get("content")
        turn = canonical_turn(
            turn=idx,
            role=msg.get("role"),
            content=text,
            timestamp=obj.get("timestamp"),
            tool_name=None,
            message_id=idx,
        )
        if not turn["content"].strip():
            continue
        yield turn
        idx += 1


def session_summary(path: Path) -> Optional[dict[str, Any]]:
    """Tiering-friendly summary row for capture (mirrors hermes list_sessions keys)."""
    msgs = parse_messages(path)
    if msgs:
        ts = [obj.get("timestamp") for obj in msgs if obj.get("timestamp")]
        first = ts[0] if ts else None
        last = ts[-1] if ts else None
    else:
        first = last = None
    stat = path.stat()
    started = _epoch(first) or stat.st_mtime
    ended = _epoch(last) or started
    return {
        "session_id": session_id_for(path),
        "source": "claude",
        "created_source": "claude",
        "started_at": started,
        "ended_at": ended,
        "last_activity_at": ended,
        "pinned": 0,
        "hidden": 0,
        "archived": 0,
        "project_id": None,
        "title": None,
        "profile_name": None,
        "rows": len(msgs),
        "path": str(path),
    }


def _epoch(value: Any) -> Optional[float]:
    if not value:
        return None
    from .canonical import parse_timestamp

    return parse_timestamp(value) or None


def list_sessions(root: str | Path | None = None) -> list[dict[str, Any]]:
    """All claude sessions (one per <uuid>.jsonl), read-only."""
    out: list[dict[str, Any]] = []
    for path in iter_session_files(root):
        try:
            out.append(session_summary(path))
        except OSError:
            continue
    out.sort(key=lambda r: (r["session_id"], r["path"]))
    return out


def list_turns(session_id: str, root: str | Path | None = None) -> list[dict[str, Any]]:
    """Canonical turns for a session_id by scanning project files."""
    for path in iter_session_files(root):
        if session_id_for(path) == session_id:
            return list(iter_turns(path))
    raise FileNotFoundError(f"claude session not found: {session_id}")
