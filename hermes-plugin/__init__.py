"""session-vault plugin — thin Hermes adapter over the agnostic ``srcvault`` core.

Surfaces:
  * tool  ``session_vault_search`` — FTS5 search over ``<vault>/index.sqlite`` (read-only).
  * hook  ``on_session_end``       — marks the session as a capture candidate
                                     (``<vault>/candidates/<sid>.json``), idempotent, fail-open.
  * cmd   ``/session-vault``       — ``status`` | ``search <q>`` | ``show <sid>`` | ``restore <sid>``.

The core lives in the ``grupo2/session-vault`` repo (not installed as a package): it is put on
``sys.path`` lazily from ``$SRVAULT_REPO`` or the default checkout path. The vault location is
``$SRVAULT_HOME`` or ``~/.session-vault`` (same contract as the CLI; see srcvault/common.py).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shlex
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

DEFAULT_REPO_CANDIDATES = (
    "~/code/BoomerDev/grupo2/session-vault",
    "~/code/session-vault",
    "~/session-vault",
    "/opt/session-vault",
)


def _default_repo() -> str:
    """First checkout of the srcvault core that exists on this host (else the first candidate)."""
    for cand in DEFAULT_REPO_CANDIDATES:
        path = Path(cand).expanduser()
        if (path / "srcvault").is_dir():
            return str(path)
    return str(Path(DEFAULT_REPO_CANDIDATES[0]).expanduser())
DEFAULT_LIMIT = 10
MAX_LIMIT = 50
# Same toolset vault-gardener uses: "file" is present in every profile's tools.enabled, so the
# tool reaches the model without editing per-profile toolset lists.
TOOLSET = "file"

_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")


# --------------------------------------------------------------------------------------
# Paths / core loading (stdlib only; never touches state.db)
# --------------------------------------------------------------------------------------

def _vault_root() -> Path:
    env = os.environ.get("SRVAULT_HOME")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".session-vault"


def _index_db() -> Path:
    return _vault_root() / "index.sqlite"


def _resolve_sid(session_id: str) -> str:
    """Session ids may be long (local-<64 hex>) but are path-safe; sanitize defensively."""
    sid = _SAFE_RE.sub("_", str(session_id)).strip("._") or "session"
    digest = hashlib.sha256(str(session_id).encode("utf-8")).hexdigest()[:8]
    return f"{sid[:120]}__{digest}"


def candidate_path(session_id: str) -> Path:
    return _vault_root() / "candidates" / f"{_resolve_sid(session_id)}.json"


def _load_core():
    """Import the srcvault core (index module), adding the checkout to sys.path once."""
    try:
        from srcvault import index as core_index  # type: ignore
        return core_index
    except ImportError:
        repo = os.environ.get("SRVAULT_REPO") or _default_repo()
        if repo and repo not in sys.path and (Path(repo) / "srcvault").is_dir():
            sys.path.insert(0, repo)
        from srcvault import index as core_index  # type: ignore
        return core_index


def _core_repo() -> str:
    return os.environ.get("SRVAULT_REPO") or _default_repo()


# --------------------------------------------------------------------------------------
# Tool: session_vault_search
# --------------------------------------------------------------------------------------

_SEARCH_SCHEMA = {
    "name": "session_vault_search",
    "description": (
        "Full-text search over archived Hermes sessions (old conversations kept out of state.db) "
        "using the vault's own FTS5 index (~/.session-vault/index.sqlite). Read-only. Returns "
        "session_id, turn, role, profile, agent, source, timestamp and a snippet per hit. "
        "Use it when the user asks about something from an older/archived conversation that "
        "session_search no longer sees."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Phrase to search (matched as a single FTS5 phrase, never raw SQL)",
            },
            "limit": {"type": "integer", "description": f"Max hits (default {DEFAULT_LIMIT}, max {MAX_LIMIT})"},
            "agent": {"type": "string", "description": "Filter by agent (e.g. hermes)"},
            "profile": {"type": "string", "description": "Filter by Hermes profile name"},
            "source": {"type": "string", "description": "Filter by manifest source (local, oneshot, cron...)"},
            "since": {"type": "string", "description": "Only turns with timestamp >= YYYY-MM-DD or epoch"},
        },
        "required": ["query"],
    },
}


def search(query: str, limit: int = DEFAULT_LIMIT, agent: Optional[str] = None,
           profile: Optional[str] = None, source: Optional[str] = None,
           since: Optional[str] = None) -> Dict[str, Any]:
    """Run a read-only FTS5 search via the srcvault core; raises IndexMissing/ValueError."""
    core_index = _load_core()
    try:
        limit_i = int(limit)
    except (TypeError, ValueError):
        limit_i = DEFAULT_LIMIT
    limit_i = max(1, min(MAX_LIMIT, limit_i))
    return core_index.run_search(
        query=query, agent=agent, profile=profile, source=source, since=since, limit=limit_i
    )


def handle_search(params: Dict[str, Any], **_kwargs: Any) -> str:
    """Tool handler: returns the srcvault search result as JSON (literal, same as CLI)."""
    params = params or {}
    query = params.get("query")
    if not isinstance(query, str) or not query.strip():
        return json.dumps({"error": "query is required"}, ensure_ascii=False)
    try:
        result = search(
            query=query,
            limit=params.get("limit") or DEFAULT_LIMIT,
            agent=params.get("agent"),
            profile=params.get("profile"),
            source=params.get("source"),
            since=params.get("since"),
        )
    except ImportError as exc:
        return json.dumps(
            {"error": f"srcvault core not importable: {exc}", "hint": "set SRVAULT_REPO to the session-vault checkout"},
            ensure_ascii=False,
        )
    except Exception as exc:  # IndexMissing / ValueError / sqlite errors
        return json.dumps({"error": str(exc), "vault": str(_vault_root())}, ensure_ascii=False)
    return json.dumps(result, indent=2, sort_keys=True, ensure_ascii=False)


# --------------------------------------------------------------------------------------
# Hook: on_session_end — mark the session as a capture candidate
# --------------------------------------------------------------------------------------

def handle_session_end(session_id: str = "", platform: str = "", model: str = "",
                       turn_exit_reason: str = "", interrupted: Any = None,
                       completed: Any = None, failed: Any = None, **_kwargs: Any) -> None:
    """Mark ``session_id`` as a capture candidate (idempotent file marker, fail-open).

    ``on_session_end`` fires per turn: the first turn writes the marker, later turns only try to
    ``exists()`` it, so the hook stays O(1) and never writes more than one file per session.
    No state.db access and no capture here — a cron/daily ``srcvault capture`` consumes candidates.
    """
    if not isinstance(session_id, str) or not session_id:
        return None
    try:
        marker = candidate_path(session_id)
        if marker.exists():
            return None
        marker.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "session_id": session_id,
            "marked_at": time.time(),
            "platform": platform or "",
            "model": model or "",
            "turn_exit_reason": turn_exit_reason or "",
            "completed": completed,
            "failed": failed,
            "interrupted": interrupted,
            "hermes_home": os.environ.get("HERMES_HOME", ""),
            "agent": "hermes",
            "origin": "plugin.on_session_end",
        }
        tmp = marker.with_name(marker.name + f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(payload, sort_keys=True, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, marker)
    except Exception as exc:  # noqa: BLE001 - observer hook must never break a turn
        logger.debug("session-vault: could not mark candidate %s: %s", session_id, exc)
    return None


# --------------------------------------------------------------------------------------
# /session-vault slash command
# --------------------------------------------------------------------------------------

_HELP_TEXT = """\
/session-vault — archived-session vault (srcvault)

  status                       Vault/index/candidates summary
  search <query> [--limit N] [--profile P] [--agent A] [--source S] [--since D]
                               FTS5 search over the archive index
  show <session_id> [--turn N] Inspect an indexed session (one turn or the whole session)
  restore <session_id> [--profile P]
                               Print the exact `srcvault restore` command (run it with the
                               target gateway stopped; never run inline)
  help                         This text
"""


def _status() -> Dict[str, Any]:
    vault = _vault_root()
    db = _index_db()
    info: Dict[str, Any] = {
        "vault": str(vault),
        "index": str(db),
        "index_exists": db.exists(),
        "manifest_exists": (vault / "manifest.jsonl").exists(),
        "candidates": len(list((vault / "candidates").glob("*.json"))) if (vault / "candidates").is_dir() else 0,
        "srcvault_repo": _core_repo(),
    }
    if db.exists():
        try:
            conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=5.0)
            conn.row_factory = sqlite3.Row
            try:
                info["index_bytes"] = db.stat().st_size
                info["sessions"] = int(conn.execute("SELECT COUNT(*) FROM vault_sessions").fetchone()[0])
                info["turns"] = int(conn.execute("SELECT COUNT(*) FROM vault_turns").fetchone()[0])
                row = conn.execute("SELECT value FROM meta WHERE key = 'last_index_at'").fetchone()
                info["last_index_at"] = int(row[0]) if row and row[0] and str(row[0]).isdigit() else None
            finally:
                conn.close()
        except sqlite3.Error as exc:
            info["index_error"] = str(exc)
    if info["manifest_exists"]:
        try:
            info["manifest_rows"] = sum(
                1 for line in (vault / "manifest.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()
            )
        except OSError as exc:
            info["manifest_error"] = str(exc)
    return info


def _format_hits(result: Dict[str, Any]) -> str:
    hits = result.get("hits") or []
    lines = [f"query={result.get('query')!r} count={result.get('count')} db={result.get('db')}"]
    for h in hits:
        lines.append(
            f"- {h.get('session_id')}  turn={h.get('turn')}  role={h.get('role')}  "
            f"profile={h.get('profile')}  ts={h.get('timestamp')}\n  {h.get('snippet')}"
        )
    return "\n".join(lines)


def _split_flags(argv: list[str]) -> tuple[list[str], dict[str, str]]:
    flags: dict[str, str] = {}
    words: list[str] = []
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok.startswith("--"):
            key = tok[2:]
            if "=" in key:
                k, v = key.split("=", 1)
                flags[k] = v
            elif i + 1 < len(argv):
                flags[key] = argv[i + 1]
                i += 1
            else:
                flags[key] = ""
        else:
            words.append(tok)
        i += 1
    return words, flags


def _cmd_status() -> str:
    return json.dumps(_status(), indent=2, sort_keys=True, ensure_ascii=False)


def _cmd_search(argv: list[str]) -> str:
    words, flags = _split_flags(argv)
    query = " ".join(words).strip()
    if not query:
        return "Usage: /session-vault search <query> [--limit N] [--profile P] [--agent A] [--source S] [--since D]"
    try:
        result = search(
            query=query,
            limit=int(flags.get("limit") or DEFAULT_LIMIT),
            agent=flags.get("agent"),
            profile=flags.get("profile"),
            source=flags.get("source"),
            since=flags.get("since"),
        )
    except Exception as exc:  # IndexMissing / ValueError
        return f"error: {exc}"
    return _format_hits(result)


def _cmd_show(argv: list[str]) -> str:
    words, flags = _split_flags(argv)
    if not words:
        return "Usage: /session-vault show <session_id> [--turn N]"
    sid = words[0]
    turn = flags.get("turn")
    try:
        core_index = _load_core()
        result = core_index.run_show(sid, turn=int(turn) if turn not in (None, "") else None)
    except Exception as exc:
        return f"error: {exc}"
    if "turn" in result:
        return json.dumps(result, indent=2, sort_keys=True, ensure_ascii=False)[:8000]
    # Whole session: keep the response bounded for the chat line.
    turns = result.get("turns") or []
    head = turns[:3]
    out = {
        "session": result.get("session"),
        "turn_count": result.get("turn_count"),
        "turns_preview": [
            {k: (v[:600] if k == "content" and isinstance(v, str) else v) for k, v in t.items()} for t in head
        ],
        "note": "preview only (first 3 turns, content truncated at 600 chars); full data via `srcvault show <sid>`",
    }
    return json.dumps(out, indent=2, sort_keys=True, ensure_ascii=False)


def _cmd_restore(argv: list[str]) -> str:
    words, flags = _split_flags(argv)
    if not words:
        return "Usage: /session-vault restore <session_id> [--profile P]"
    sid = words[0]
    profile = flags.get("profile") or "<profile>"
    return (
        "restore writes into a profile state.db, so it is NOT run inline (a live gateway would "
        "hold the DB open). Stop the target gateway, then run:\n"
        f"  cd {_core_repo()} && python3 -m srcvault restore {sid} --agent hermes --profile {profile}"
    )


def handle_command(raw_args: str = "") -> Optional[str]:
    """Slash command handler: fn(raw_args: str) -> str."""
    try:
        argv = shlex.split(raw_args or "")
    except ValueError:
        argv = (raw_args or "").split()
    if not argv or argv[0] in {"help", "-h", "--help"}:
        return _HELP_TEXT
    sub, rest = argv[0], argv[1:]
    if sub == "status":
        return _cmd_status()
    if sub == "search":
        return _cmd_search(rest)
    if sub == "show":
        return _cmd_show(rest)
    if sub == "restore":
        return _cmd_restore(rest)
    return f"Unknown subcommand: {sub}\n\n{_HELP_TEXT}"


# --------------------------------------------------------------------------------------
# Registration
# --------------------------------------------------------------------------------------

def register(ctx) -> None:  # noqa: ANN001 — PluginContext
    ctx.register_tool(
        "session_vault_search", TOOLSET, _SEARCH_SCHEMA, handle_search,
        description="Search archived Hermes sessions in the vault FTS index", emoji="🗄️",
    )
    ctx.register_hook("on_session_end", handle_session_end)
    ctx.register_command(
        "session-vault", handler=handle_command,
        description="Archived-session vault: status | search <q> | show <sid> | restore <sid>",
        args_hint="status|search|show|restore",
    )
