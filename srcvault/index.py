"""Own FTS5 index over vault blobs (never touches state.db).

Frozen schema of <vault_root>/index.sqlite (schema_version='2'):

  meta(key TEXT PRIMARY KEY, value TEXT)                  schema_version='2'
  vault_sessions(session_id, agent, profile, source, tier, sha256, bytes, rows,
                 blob_path, pinned, captured_at, indexed_at)
  vault_turns(rowid INTEGER PRIMARY KEY, session_id, turn, role, tool_name,
              timestamp, message_id, UNIQUE(session_id, turn))
  vault_fts USING fts5(content, content='', contentless_delete=1)

v2 keeps NO plaintext in the index: vault_turns stores metadata only and the
text lives exclusively inside the contentless FTS5 inverted index.  show and
search rebuild the text from the session's zstd blob (verified against
vault_sessions.sha256/bytes/rows) and search builds the snippet in Python,
because snippet() needs column content a contentless table does not keep.

v1 (migrated automatically by any `srcvault index` run) kept
vault_turns.content TEXT in clear (546 MB real) with an external-content
vault_fts(content='vault_turns') plus AI/AD/AU triggers; that copy of the text
was the bulk of the 705 MB file.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from .common import (
    connect_rw,
    read_manifest,
    sha256_bytes,
    vault_root,
    zstd_decompress,
)

SCHEMA_VERSION = "2"
DEFAULT_LIMIT = 20
SNIPPET_WINDOW = 12

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS vault_sessions (
    session_id TEXT PRIMARY KEY,
    agent TEXT,
    profile TEXT,
    source TEXT,
    tier TEXT,
    sha256 TEXT,
    bytes INTEGER,
    rows INTEGER,
    blob_path TEXT,
    pinned INTEGER,
    captured_at INTEGER,
    indexed_at INTEGER
);

CREATE TABLE IF NOT EXISTS vault_turns (
    rowid INTEGER PRIMARY KEY,
    session_id TEXT NOT NULL,
    turn INTEGER NOT NULL,
    role TEXT,
    tool_name TEXT,
    timestamp REAL,
    message_id INTEGER,
    UNIQUE(session_id, turn)
);

CREATE INDEX IF NOT EXISTS idx_vault_turns_session ON vault_turns(session_id);

CREATE VIRTUAL TABLE IF NOT EXISTS vault_fts USING fts5(
    content,
    content='',
    contentless_delete=1
);
"""

SESSION_COLUMNS = (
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
    "indexed_at",
)

TURN_COLUMNS = ("turn", "role", "tool_name", "timestamp", "message_id")

_TOKEN_RE = re.compile(r"\w+", re.UNICODE)


class IndexError_(Exception):
    """Base error for index usage (missing manifest / index)."""


class ManifestMissing(IndexError_):
    pass


class IndexMissing(IndexError_):
    pass


class BlobInvalid(Exception):
    """A blob could not be verified/indexed (per-session error, non fatal)."""


def index_db_path() -> Path:
    """<vault_root>/index.sqlite."""
    return vault_root() / "index.sqlite"


def init_schema(conn: sqlite3.Connection) -> None:
    """Create the frozen v2 schema if missing and stamp schema_version."""
    conn.executescript(SCHEMA_SQL)
    conn.execute(
        "INSERT INTO meta(key, value) VALUES ('schema_version', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (SCHEMA_VERSION,),
    )
    conn.commit()


def manifest_available() -> bool:
    return (vault_root() / "manifest.jsonl").exists()


def select_manifest_rows(
    agent: Optional[str] = None, profile: Optional[str] = None
) -> dict[str, dict[str, Any]]:
    """Manifest rows keyed by session_id (last row wins), optionally filtered."""
    rows = read_manifest()
    if not manifest_available():
        raise ManifestMissing(
            f"manifest not found: {vault_root() / 'manifest.jsonl'} (run: srcvault capture --apply)"
        )
    selected: dict[str, dict[str, Any]] = {}
    for row in rows:
        if agent and row.get("agent") != agent:
            continue
        if profile and row.get("profile") != profile:
            continue
        sid = row.get("session_id")
        if not sid:
            continue
        selected[sid] = row  # manifest is append-only: last capture wins
    return selected


def load_blob_turns(row: dict[str, Any]) -> list[dict[str, Any]]:
    """Verify a blob against its manifest row and return its turns.

    Raises BlobInvalid when missing, unreadable, sha256/bytes mismatch,
    bad zstd, bad JSONL or malformed turns.
    """
    rel = row.get("blob_path") or ""
    blob_file = vault_root() / rel
    if not rel or not blob_file.exists():
        raise BlobInvalid(f"blob missing: {rel or '(no blob_path)'}")
    try:
        data = blob_file.read_bytes()
    except OSError as exc:
        raise BlobInvalid(f"blob unreadable: {exc}") from exc
    expected_sha = row.get("sha256")
    digest = sha256_bytes(data)
    if not expected_sha or digest != expected_sha:
        raise BlobInvalid(f"sha256 mismatch: disk={digest} manifest={expected_sha}")
    expected_bytes = row.get("bytes")
    if expected_bytes is not None and int(expected_bytes) != len(data):
        raise BlobInvalid(f"bytes mismatch: disk={len(data)} manifest={expected_bytes}")
    try:
        plain = zstd_decompress(data)
    except Exception as exc:  # noqa: BLE001 - zstd binary failure
        raise BlobInvalid(f"zstd decompress failed: {exc}") from exc
    try:
        text = plain.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BlobInvalid(f"blob not utf-8: {exc}") from exc
    turns: list[dict[str, Any]] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as exc:
            raise BlobInvalid(f"invalid JSONL line {lineno}: {exc}") from exc
        if not isinstance(obj, dict) or "turn" not in obj:
            raise BlobInvalid(f"malformed turn at line {lineno}")
        turns.append(
            {
                "turn": int(obj["turn"]),
                "role": obj.get("role") or "",
                "content": obj.get("content") if isinstance(obj.get("content"), str) else "",
                "tool_name": obj.get("tool_name"),
                "timestamp": float(obj.get("timestamp") or 0.0),
                "message_id": int(obj["message_id"]) if obj.get("message_id") is not None else None,
            }
        )
    expected_rows = row.get("rows")
    if expected_rows is not None and int(expected_rows) != len(turns):
        raise BlobInvalid(f"rows mismatch: blob={len(turns)} manifest={expected_rows}")
    return turns


def _schema_version(db: Path) -> Optional[str]:
    """schema_version stamped in an existing index db (None if missing/unreadable)."""
    if not db.exists():
        return None
    try:
        conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=10.0)
    except sqlite3.Error:
        return None
    try:
        try:
            row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        except sqlite3.Error:
            return None
        return str(row[0]) if row else None
    finally:
        conn.close()


def _current_index_state(db: Path) -> dict[str, dict[str, Any]]:
    """Read indexed session state without creating the db (empty on v1/foreign schema)."""
    if _schema_version(db) != SCHEMA_VERSION:
        return {}
    conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=10.0)
    conn.row_factory = sqlite3.Row
    try:
        try:
            rows = conn.execute("SELECT session_id, sha256 FROM vault_sessions").fetchall()
        except sqlite3.OperationalError:
            return {}
        return {r["session_id"]: dict(r) for r in rows}
    finally:
        conn.close()


def _index_session_rows(
    conn: sqlite3.Connection,
    sid: str,
    row: dict[str, Any],
    turns: list[dict[str, Any]],
    now: float,
) -> None:
    """Write one session (metadata + contentless FTS rows) inside the open txn."""
    old = [int(r[0]) for r in conn.execute("SELECT rowid FROM vault_turns WHERE session_id = ?", (sid,))]
    if old:
        conn.executemany("DELETE FROM vault_fts WHERE rowid = ?", [(r,) for r in old])
        conn.execute("DELETE FROM vault_turns WHERE session_id = ?", (sid,))
    conn.execute(
        "INSERT OR REPLACE INTO vault_sessions("
        + ", ".join(SESSION_COLUMNS)
        + ") VALUES ("
        + ", ".join("?" for _ in SESSION_COLUMNS)
        + ")",
        (
            sid,
            row.get("agent"),
            row.get("profile"),
            row.get("source"),
            row.get("tier"),
            row.get("sha256"),
            int(row.get("bytes") or 0),
            int(row.get("rows") or 0),
            row.get("blob_path"),
            int(row.get("pinned") or 0),
            int(row.get("captured_at") or 0),
            int(now),
        ),
    )
    for t in turns:
        cur = conn.execute(
            "INSERT INTO vault_turns(session_id, turn, role, tool_name, timestamp, message_id) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (sid, t["turn"], t["role"], t["tool_name"], t["timestamp"], t["message_id"]),
        )
        conn.execute(
            "INSERT INTO vault_fts(rowid, content) VALUES (?, ?)",
            (int(cur.lastrowid), t["content"]),
        )


def _stamp_meta(conn: sqlite3.Connection, now: float) -> None:
    conn.execute(
        "INSERT INTO meta(key, value) VALUES ('schema_version', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (SCHEMA_VERSION,),
    )
    conn.execute(
        "INSERT INTO meta(key, value) VALUES ('last_index_at', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (str(int(now)),),
    )
    conn.commit()


def _build_fresh(db: Path, selected: dict[str, dict[str, Any]], now: float) -> dict[str, Any]:
    """Build a brand-new v2 index in a sibling file and atomically replace `db`.

    Used for first build, `--rebuild` and v1 -> v2 migration: the old file is
    never edited in place, so stale pages (and the v1 plaintext columns) cannot
    survive, and the result is physically smaller without a manual VACUUM.
    """
    tmp = db.with_name(f"{db.name}.tmp.{os.getpid()}")
    if tmp.exists():
        tmp.unlink()
    sessions_indexed = 0
    turns_indexed = 0
    errors: list[dict[str, str]] = []
    indexed_sids: list[str] = []
    try:
        conn = connect_rw(tmp)
        try:
            init_schema(conn)
            for sid in sorted(selected):
                row = selected[sid]
                try:
                    turns = load_blob_turns(row)
                except BlobInvalid as exc:
                    errors.append({"session_id": sid, "error": str(exc)})
                    continue
                try:
                    _index_session_rows(conn, sid, row, turns, now)
                    conn.commit()
                except Exception as exc:  # noqa: BLE001 - per-session receipt
                    conn.rollback()
                    errors.append({"session_id": sid, "error": f"index failed: {exc}"})
                    continue
                sessions_indexed += 1
                turns_indexed += len(turns)
                indexed_sids.append(sid)
            _stamp_meta(conn, now)
        finally:
            conn.close()
        os.replace(tmp, db)
        for suffix in ("-journal", "-wal", "-shm"):
            stale = db.with_name(db.name + suffix)
            if stale.exists():
                stale.unlink()
    finally:
        if tmp.exists():
            tmp.unlink()
    return {
        "sessions_indexed": sessions_indexed,
        "sessions_skipped": 0,
        "turns_indexed": turns_indexed,
        "indexed": indexed_sids,
        "errors": errors,
    }


def _index_incremental(db: Path, selected: dict[str, dict[str, Any]], now: float) -> dict[str, Any]:
    """Index only manifest sessions whose sha256 changed (v2 index in place)."""
    conn = connect_rw(db)
    sessions_indexed = 0
    sessions_skipped = 0
    turns_indexed = 0
    errors: list[dict[str, str]] = []
    indexed_sids: list[str] = []
    try:
        state = {
            r["session_id"]: dict(r)
            for r in conn.execute("SELECT session_id, sha256 FROM vault_sessions")
        }
        for sid in sorted(selected):
            row = selected[sid]
            prev = state.get(sid)
            if prev and prev.get("sha256") == row.get("sha256"):
                sessions_skipped += 1
                continue
            try:
                turns = load_blob_turns(row)
            except BlobInvalid as exc:
                errors.append({"session_id": sid, "error": str(exc)})
                continue
            try:
                _index_session_rows(conn, sid, row, turns, now)
                conn.commit()
            except Exception as exc:  # noqa: BLE001 - per-session receipt
                conn.rollback()
                errors.append({"session_id": sid, "error": f"index failed: {exc}"})
                continue
            sessions_indexed += 1
            turns_indexed += len(turns)
            indexed_sids.append(sid)
        _stamp_meta(conn, now)
    finally:
        conn.close()
    return {
        "sessions_indexed": sessions_indexed,
        "sessions_skipped": sessions_skipped,
        "turns_indexed": turns_indexed,
        "indexed": indexed_sids,
        "errors": errors,
    }


def run_index(
    agent: Optional[str] = None,
    profile: Optional[str] = None,
    rebuild: bool = False,
    dry: bool = False,
    now: Optional[float] = None,
) -> dict[str, Any]:
    """Index vault blobs into <vault_root>/index.sqlite."""
    now = time.time() if now is None else now
    selected = select_manifest_rows(agent=agent, profile=profile)
    db = index_db_path()

    if dry:
        state = {} if rebuild else _current_index_state(db)
        would_index: list[str] = []
        skipped: list[str] = []
        errors: list[dict[str, str]] = []
        turns_total = 0
        for sid in sorted(selected):
            row = selected[sid]
            prev = state.get(sid)
            if prev and prev.get("sha256") == row.get("sha256"):
                skipped.append(sid)
                continue
            try:
                turns = load_blob_turns(row)
            except BlobInvalid as exc:
                errors.append({"session_id": sid, "error": str(exc)})
                continue
            would_index.append(sid)
            turns_total += len(turns)
        return {
            "agent": agent,
            "profile": profile,
            "db": str(db),
            "dry": True,
            "rebuild": bool(rebuild),
            "sessions_indexed": 0,
            "sessions_would_index": len(would_index),
            "sessions_to_index": would_index,
            "sessions_skipped": len(skipped),
            "turns_would_index": turns_total,
            "turns_indexed": 0,
            "errors": errors,
        }

    db.parent.mkdir(parents=True, exist_ok=True)
    version = _schema_version(db)
    migrated = bool(db.exists() and version is not None and version != SCHEMA_VERSION)
    if rebuild or not db.exists() or version != SCHEMA_VERSION:
        result = _build_fresh(db, selected, now)
    else:
        result = _index_incremental(db, selected, now)

    return {
        "agent": agent,
        "profile": profile,
        "db": str(db),
        "dry": False,
        "rebuild": bool(rebuild),
        "migrated": migrated,
        "schema_version": SCHEMA_VERSION,
        "sessions_indexed": result["sessions_indexed"],
        "sessions_skipped": result["sessions_skipped"],
        "turns_indexed": result["turns_indexed"],
        "indexed": result["indexed"],
        "errors": result["errors"],
    }


def fts_phrase(query: str) -> str:
    """Turn arbitrary user text into a single FTS5 phrase (quotes doubled)."""
    return '"' + query.replace('"', '""') + '"'


def parse_since(value: str | float | int) -> float:
    """Parse --since as epoch seconds or YYYY-MM-DD (UTC midnight)."""
    s = str(value).strip()
    if re.fullmatch(r"-?\d+(\.\d+)?", s):
        return float(s)
    try:
        dt = datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise ValueError(f"invalid --since: {value!r} (use YYYY-MM-DD or epoch)") from exc
    return dt.timestamp()


def _open_index_ro(db: Path) -> sqlite3.Connection:
    if not db.exists():
        raise IndexMissing(
            f"index not found: {db} (run: srcvault index)"
        )
    conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=10.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("SELECT 1 FROM vault_fts LIMIT 1")
    except sqlite3.OperationalError as exc:
        conn.close()
        raise IndexMissing(f"index not usable: {db}: {exc} (run: srcvault index)") from exc
    return conn


def _norm_token(token: str) -> str:
    """Lowercase and strip combining marks (unicode61 tokenizer equivalence)."""
    folded = unicodedata.normalize("NFKD", token.lower())
    return "".join(c for c in folded if not unicodedata.combining(c))


def build_snippet(content: str, query: str, window: int = SNIPPET_WINDOW) -> str:
    """FTS5-style snippet built in Python from the reconstructed content.

    vault_fts is contentless (no stored text), so snippet() returns NULL; this
    brackets the matched token run with '[' ']' and pads with '...'.
    """
    if not content:
        return ""
    tokens = [(m.group(0), m.start(), m.end()) for m in _TOKEN_RE.finditer(content)]
    if not tokens:
        return content[:160]
    norm = [_norm_token(t[0]) for t in tokens]
    qtoks = [_norm_token(m.group(0)) for m in _TOKEN_RE.finditer(query or "")]
    hit: Optional[tuple[int, int]] = None
    if qtoks:
        span = len(qtoks)
        for i in range(0, len(norm) - span + 1):
            if norm[i : i + span] == qtoks:
                hit = (i, i + span - 1)
                break
        if hit is None:
            for i, tok in enumerate(norm):
                if tok in qtoks:
                    hit = (i, i)
                    break
    if hit is None:
        start_i, end_i = 0, min(len(tokens) - 1, window)
    else:
        start_i = max(0, hit[0] - window // 3)
        end_i = min(len(tokens) - 1, hit[1] + window)
    parts: list[str] = []
    for i in range(start_i, end_i + 1):
        txt = tokens[i][0]
        if hit is not None and i == hit[0]:
            txt = "[" + txt
        if hit is not None and i == hit[1]:
            txt = txt + "]"
        parts.append(txt)
    prefix = "..." if start_i > 0 else ""
    suffix = "..." if end_i < len(tokens) - 1 else ""
    return prefix + " ".join(parts) + suffix


def _agent_diverse_rows(
    conn: sqlite3.Connection,
    rows: list[sqlite3.Row],
    base_sql: list[str],
    params: list[Any],
    limit: int,
) -> list[sqlite3.Row]:
    """Keep >=2 agents represented in an unfiltered search when several match.

    bm25 ranks globally, so a verbose agent can fill the whole top-N. With no
    --agent filter, keep the best hit of every agent present in the index that
    matches the query, then fill the remaining slots by rank.
    """
    if limit < 2 or not rows:
        return list(rows)
    present = {r["agent"] for r in rows}
    seen_pairs = {(r["session_id"], int(r["turn"])) for r in rows}
    agents = [
        r[0]
        for r in conn.execute(
            "SELECT DISTINCT agent FROM vault_sessions WHERE agent IS NOT NULL ORDER BY agent"
        ).fetchall()
    ]
    extras: list[sqlite3.Row] = []
    for other in agents:
        if other in present:
            continue
        try:
            hit = conn.execute(
                " ".join(
                    base_sql
                    + ["AND s.agent = ?", "ORDER BY rank ASC, t.session_id ASC, t.turn ASC LIMIT 1"]
                ),
                params + [other],
            ).fetchone()
        except sqlite3.OperationalError as exc:
            raise ValueError(f"invalid query: {exc}") from exc
        if hit is not None and (hit["session_id"], int(hit["turn"])) not in seen_pairs:
            extras.append(hit)
            seen_pairs.add((hit["session_id"], int(hit["turn"])))
    if not extras:
        return list(rows)
    pool = sorted(
        list(rows) + extras,
        key=lambda r: (r["rank"], r["session_id"], int(r["turn"])),
    )
    best_by_agent: dict[Any, sqlite3.Row] = {}
    for r in pool:
        best_by_agent.setdefault(r["agent"], r)
    chosen: dict[tuple[str, int], sqlite3.Row] = {}
    if len(best_by_agent) <= limit:
        for r in best_by_agent.values():
            chosen[(r["session_id"], int(r["turn"]))] = r
        for r in pool:
            if len(chosen) >= limit:
                break
            chosen.setdefault((r["session_id"], int(r["turn"])), r)
    else:
        for r in pool[:limit]:
            chosen[(r["session_id"], int(r["turn"]))] = r
    out = sorted(chosen.values(), key=lambda r: (r["rank"], r["session_id"], int(r["turn"])))
    return out[:limit]


def run_search(
    query: str,
    agent: Optional[str] = None,
    profile: Optional[str] = None,
    source: Optional[str] = None,
    since: Optional[str | float] = None,
    limit: int = DEFAULT_LIMIT,
) -> dict[str, Any]:
    """FTS5 search over vault_fts joined to vault_turns/vault_sessions.

    Only the inverted index is queried; the hit text is rebuilt from the
    session blob (vault_turns keeps no content) to build the snippet.
    """
    if query is None or not str(query).strip():
        raise ValueError("empty query")
    limit = int(limit)
    if limit < 1:
        raise ValueError("--limit must be >= 1")
    since_ts = parse_since(since) if since is not None else None
    db = index_db_path()
    conn = _open_index_ro(db)
    try:
        base_sql = [
            "SELECT t.session_id AS session_id, t.turn AS turn, t.role AS role,",
            "       s.profile AS profile, s.agent AS agent, s.source AS source,",
            "       t.timestamp AS timestamp,",
            "       bm25(vault_fts) AS rank",
            "FROM vault_fts",
            "JOIN vault_turns t ON t.rowid = vault_fts.rowid",
            "JOIN vault_sessions s ON s.session_id = t.session_id",
            "WHERE vault_fts MATCH ?",
        ]
        params: list[Any] = [fts_phrase(str(query))]
        if agent:
            base_sql.append("AND s.agent = ?")
            params.append(agent)
        if profile:
            base_sql.append("AND s.profile = ?")
            params.append(profile)
        if source:
            base_sql.append("AND s.source = ?")
            params.append(source)
        if since_ts is not None:
            base_sql.append("AND t.timestamp >= ?")
            params.append(since_ts)
        order_sql = "ORDER BY rank ASC, t.session_id ASC, t.turn ASC LIMIT ?"
        try:
            rows = conn.execute(
                " ".join(base_sql + [order_sql]), params + [limit]
            ).fetchall()
        except sqlite3.OperationalError as exc:
            raise ValueError(f"invalid query {query!r}: {exc}") from exc
        if agent is None:
            rows = _agent_diverse_rows(conn, rows, base_sql, params, limit)

        # Snippets: one blob read per hit session (never per hit).
        contents: dict[str, dict[int, str]] = {}
        snippets: dict[tuple[str, int], str] = {}
        for r in rows:
            sid = r["session_id"]
            turn = int(r["turn"])
            if (sid, turn) in snippets:
                continue
            if sid not in contents:
                meta = _session_row(conn, sid)
                try:
                    turns = _load_session_turns(meta) if meta is not None else []
                    contents[sid] = {int(t["turn"]): t["content"] for t in turns}
                except LookupError:
                    contents[sid] = {}
            snippets[(sid, turn)] = build_snippet(contents[sid].get(turn, ""), str(query))
    finally:
        conn.close()

    hits = [
        {
            "session_id": r["session_id"],
            "turn": int(r["turn"]),
            "role": r["role"],
            "profile": r["profile"],
            "agent": r["agent"],
            "source": r["source"],
            "timestamp": float(r["timestamp"]) if r["timestamp"] is not None else 0.0,
            "snippet": snippets[(r["session_id"], int(r["turn"]))],
            "rank": float(r["rank"]),
        }
        for r in rows
    ]
    return {
        "query": query,
        "count": len(hits),
        "hits": hits,
        "db": str(db),
        "filters": {
            "agent": agent,
            "profile": profile,
            "source": source,
            "since": since_ts,
            "limit": limit,
        },
    }


def _session_row(conn: sqlite3.Connection, session_id: str) -> dict[str, Any] | None:
    r = conn.execute(
        "SELECT " + ", ".join(SESSION_COLUMNS) + " FROM vault_sessions WHERE session_id = ?",
        (session_id,),
    ).fetchone()
    return dict(r) if r is not None else None


def _load_session_turns(meta: dict[str, Any]) -> list[dict[str, Any]]:
    """Rebuild a session's turns from its zstd blob (v2 stores no text).

    Raises LookupError when the blob is missing or fails verification.
    """
    row = dict(meta)
    if not row.get("rows"):
        row["rows"] = None  # manifest row without 'rows': skip the count check
    try:
        return load_blob_turns(row)
    except BlobInvalid as exc:
        raise LookupError(f"content unavailable for {row.get('session_id')}: {exc}") from exc


def _turn_row(row: sqlite3.Row | dict[str, Any], content: str) -> dict[str, Any]:
    return {
        "turn": int(row["turn"]),
        "role": row["role"],
        "content": content,
        "tool_name": row["tool_name"],
        "timestamp": float(row["timestamp"]) if row["timestamp"] is not None else 0.0,
        "message_id": row["message_id"],
    }


def run_show(session_id: str, turn: Optional[int] = None) -> dict[str, Any]:
    """Show one indexed session (metadata + turns) or a single turn."""
    db = index_db_path()
    conn = _open_index_ro(db)
    try:
        meta = _session_row(conn, session_id)
        if meta is None:
            raise LookupError(f"session not found in index: {session_id}")
        count = conn.execute(
            "SELECT COUNT(*) AS n FROM vault_turns WHERE session_id = ?", (session_id,)
        ).fetchone()["n"]
        if turn is not None:
            row = conn.execute(
                "SELECT turn, role, tool_name, timestamp, message_id FROM vault_turns "
                "WHERE session_id = ? AND turn = ?",
                (session_id, int(turn)),
            ).fetchone()
            if row is None:
                raise LookupError(
                    f"turn not found: session={session_id} turn={turn} (session has {int(count)} turns)"
                )
        else:
            rows = conn.execute(
                "SELECT turn, role, tool_name, timestamp, message_id FROM vault_turns "
                "WHERE session_id = ? ORDER BY turn ASC",
                (session_id,),
            ).fetchall()
    finally:
        conn.close()

    exact = {int(t["turn"]): t["content"] for t in _load_session_turns(meta)}
    if turn is not None:
        return {
            "session": meta,
            "turn_count": int(count),
            "turn": _turn_row(row, exact.get(int(turn), "")),
            "db": str(db),
        }
    return {
        "session": meta,
        "turn_count": int(count),
        "turns": [_turn_row(r, exact.get(int(r["turn"]), "")) for r in rows],
        "db": str(db),
    }
