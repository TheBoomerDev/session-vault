"""Shared helpers for srcvault (frozen interface)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
from pathlib import Path
from typing import Any, Iterator, Optional

ZSTD_BIN = shutil.which("zstd") or "/usr/bin/zstd"


def vault_root() -> Path:
    """Vault directory: $SRVAULT_HOME or ~/.session-vault."""
    env = os.environ.get("SRVAULT_HOME")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".session-vault"


def hermes_home() -> Path:
    """Hermes home: $SRVAULT_HERMES_HOME or ~/.hermes."""
    env = os.environ.get("SRVAULT_HERMES_HOME")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".hermes"


def profile_db_path(profile: Optional[str]) -> Path:
    """state.db path for a Hermes profile.

    profile in (None, "", "root", "@root", "__root__") -> <hermes_home>/state.db
    otherwise -> <hermes_home>/profiles/<profile>/state.db
    An existing absolute path or a path containing os.sep is used as-is.
    """
    if profile:
        p = Path(profile).expanduser()
        if p.is_absolute() or os.sep in str(profile):
            return p
    if profile in (None, "", "root", "@root", "__root__"):
        return hermes_home() / "state.db"
    return hermes_home() / "profiles" / str(profile) / "state.db"


def connect_ro(path: Path | str) -> sqlite3.Connection:
    """Open a state.db strictly read-only (file: URI, mode=ro)."""
    p = Path(path).expanduser().resolve()
    uri = p.as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=10.0)
    conn.row_factory = sqlite3.Row
    return conn


def connect_rw(path: Path | str) -> sqlite3.Connection:
    """Open a state.db read-write."""
    p = Path(path).expanduser().resolve()
    conn = sqlite3.connect(str(p), timeout=10.0)
    conn.row_factory = sqlite3.Row
    return conn


def zstd_compress(data: bytes, level: int = 3) -> bytes:
    """Compress bytes with the zstd binary (no python zstandard module)."""
    proc = subprocess.run(
        [ZSTD_BIN, "-q", "-c", f"-{int(level)}"],
        input=data,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"zstd compress failed rc={proc.returncode}: {proc.stderr.decode('utf-8', 'replace')}"
        )
    return proc.stdout


def zstd_decompress(data: bytes) -> bytes:
    """Decompress bytes with the zstd binary."""
    proc = subprocess.run(
        [ZSTD_BIN, "-q", "-d", "-c"],
        input=data,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"zstd decompress failed rc={proc.returncode}: {proc.stderr.decode('utf-8', 'replace')}"
        )
    return proc.stdout


def sha256_bytes(data: bytes) -> str:
    """Hex SHA-256 of bytes."""
    return hashlib.sha256(data).hexdigest()


def canonical_json(obj: Any) -> str:
    """Canonical JSON: sorted keys, compact separators, UTF-8 kept."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _manifest_path() -> Path:
    return vault_root() / "manifest.jsonl"


def read_manifest() -> list[dict]:
    """Read manifest rows from <vault>/manifest.jsonl (empty if missing)."""
    path = _manifest_path()
    if not path.exists():
        return []
    rows: list[dict] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            rows.append(json.loads(line))
    return rows


def append_manifest(row: dict) -> None:
    """Append one canonical JSON row to <vault>/manifest.jsonl."""
    path = _manifest_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(canonical_json(row) + "\n")


def iter_turns(conn: sqlite3.Connection, session_id: str) -> Iterator[dict]:
    """Yield canonical turn dicts for a session, deterministic order (message id ASC).

    Turn shape: {turn, role, content, tool_name, timestamp, message_id}
    """
    cur = conn.execute(
        "SELECT id, role, content, tool_name, timestamp FROM messages "
        "WHERE session_id = ? ORDER BY id ASC",
        (session_id,),
    )
    for idx, r in enumerate(cur):
        yield {
            "turn": idx,
            "role": r["role"] if r["role"] is not None else "",
            "content": r["content"] if r["content"] is not None else "",
            "tool_name": r["tool_name"] if r["tool_name"] is not None else None,
            "timestamp": float(r["timestamp"]) if r["timestamp"] is not None else 0.0,
            "message_id": int(r["id"]),
        }
