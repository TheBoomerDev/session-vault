"""Tests for the v2 index: no plaintext in vault_turns, contentless FTS5,
rebuild/migration from a v1 index and incremental indexing.

Fixtures are TEMPORARY copies (sqlite3 backup from a mode=ro connection) of the
real profile state.db; SRVAULT_HOME / SRVAULT_HERMES_HOME always point to
tmp_path. The real ~/.session-vault is only ever read.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = Path(__file__).resolve().parent
for _p in (str(REPO_ROOT), str(TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from srcvault.common import sha256_bytes, zstd_compress  # noqa: E402
from test_index_search_show import (  # noqa: E402
    KNOWN_PHRASE,
    append_manifest,
    blob_turns,
    build_fixture,
    q,
    run_cli,
    sha256,
)

import pytest  # noqa: E402

from test_index_search_show import REAL_VIDEO_DB  # noqa: E402

# This suite reuses the host-fixture builder: skip when the host has no state.db copy.
pytestmark = pytest.mark.skipif(
    not Path(REAL_VIDEO_DB).exists(),
    reason="needs a Hermes state.db fixture (set SRVAULT_HERMES_HOME; default ~/.hermes)",
)

# Verbatim v1 schema (schema_version='1'): vault_turns.content TEXT in clear,
# external-content FTS pointing at that column, AI/AD/AU triggers.
V1_SCHEMA_SQL = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE vault_sessions (
    session_id TEXT PRIMARY KEY, agent TEXT, profile TEXT, source TEXT, tier TEXT,
    sha256 TEXT, bytes INTEGER, rows INTEGER, blob_path TEXT, pinned INTEGER,
    captured_at INTEGER, indexed_at INTEGER
);
CREATE TABLE vault_turns (
    rowid INTEGER PRIMARY KEY,
    session_id TEXT NOT NULL,
    turn INTEGER NOT NULL,
    role TEXT,
    content TEXT,
    tool_name TEXT,
    timestamp REAL,
    message_id INTEGER,
    UNIQUE(session_id, turn)
);
CREATE INDEX idx_vault_turns_session ON vault_turns(session_id);
CREATE VIRTUAL TABLE vault_fts USING fts5(
    content,
    content='vault_turns',
    content_rowid='rowid'
);
CREATE TRIGGER vault_turns_ai AFTER INSERT ON vault_turns BEGIN
    INSERT INTO vault_fts(rowid, content) VALUES (new.rowid, new.content);
END;
CREATE TRIGGER vault_turns_ad AFTER DELETE ON vault_turns BEGIN
    INSERT INTO vault_fts(vault_fts, rowid, content) VALUES ('delete', old.rowid, old.content);
END;
CREATE TRIGGER vault_turns_au AFTER UPDATE ON vault_turns BEGIN
    INSERT INTO vault_fts(vault_fts, rowid, content) VALUES ('delete', old.rowid, old.content);
    INSERT INTO vault_fts(rowid, content) VALUES (new.rowid, new.content);
END;
"""

SESSION_COLS = (
    "session_id", "agent", "profile", "source", "tier", "sha256", "bytes", "rows",
    "blob_path", "pinned", "captured_at", "indexed_at",
)


def build_v1_index(fx: dict) -> Path:
    """Write a genuine schema_version='1' index.sqlite into the fixture vault."""
    db = fx["index_db"]
    conn = sqlite3.connect(str(db))
    try:
        conn.executescript(V1_SCHEMA_SQL)
        for row in fx["manifest"]:
            turns = blob_turns(fx["vault_home"], row)
            conn.execute(
                "INSERT INTO vault_sessions(" + ", ".join(SESSION_COLS) + ") VALUES ("
                + ", ".join("?" for _ in SESSION_COLS) + ")",
                (
                    row["session_id"], row["agent"], row["profile"], row["source"], row["tier"],
                    row["sha256"], int(row["bytes"]), int(row["rows"]), row["blob_path"],
                    int(row.get("pinned") or 0), int(row["captured_at"]), 1798205182,
                ),
            )
            conn.executemany(
                "INSERT INTO vault_turns(session_id, turn, role, content, tool_name, timestamp, message_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (row["session_id"], t["turn"], t["role"], t["content"], t["tool_name"],
                     t["timestamp"], t["message_id"])
                    for t in turns
                ],
            )
        conn.execute("INSERT INTO meta(key, value) VALUES ('schema_version', '1')")
        conn.execute("INSERT INTO meta(key, value) VALUES ('last_index_at', '1798205182')")
        conn.commit()
    finally:
        conn.close()
    return db


def dbstat_bytes(db: Path, name: str) -> int:
    return int(q(db, "SELECT COALESCE(SUM(pgsize), 0) FROM dbstat WHERE name = ?", (name,))[0][0])


def write_synthetic_session(vault_home: Path, session_id: str, profile: str, turns: list[dict]) -> dict:
    """Create a real zstd blob + manifest row (no state.db needed)."""
    lines = "\n".join(
        json.dumps(
            {
                "turn": i, "role": t["role"], "content": t["content"],
                "tool_name": t.get("tool_name"), "timestamp": t["timestamp"],
                "message_id": 1000 + i,
            },
            ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        )
        for i, t in enumerate(turns)
    )
    data = zstd_compress((lines + "\n").encode("utf-8"))
    rel = f"blobs/hermes/{profile}/2026/12/{session_id}.jsonl.zst"
    blob_file = vault_home / rel
    blob_file.parent.mkdir(parents=True, exist_ok=True)
    blob_file.write_bytes(data)
    row = {
        "session_id": session_id, "agent": "hermes", "profile": profile, "source": "local",
        "tier": "T1", "sha256": sha256_bytes(data), "bytes": len(data), "rows": len(turns),
        "blob_path": rel, "pinned": 0, "captured_at": 1798220000,
    }
    append_manifest(vault_home, row)
    return row


# (1) v2 stores metadata only: no content column, contentless FTS, no plaintext bytes
def test_v2_index_has_no_plaintext_and_contentless_fts(tmp_path):
    fx = build_fixture(tmp_path)
    db = fx["index_db"]

    assert q(db, "SELECT value FROM meta WHERE key='schema_version'") == [("2",)]
    turn_cols = [r[1] for r in q(db, "PRAGMA table_info(vault_turns)")]
    assert turn_cols == [
        "rowid", "session_id", "turn", "role", "tool_name", "timestamp", "message_id",
    ]
    assert "content" not in turn_cols
    turn_sql = q(db, "SELECT sql FROM sqlite_master WHERE name='vault_turns'")[0][0]
    assert "content" not in turn_sql.lower()

    fts_sql = q(db, "SELECT sql FROM sqlite_master WHERE name='vault_fts'")[0][0].replace('"', "'")
    assert "fts5" in fts_sql.lower()
    assert "content=''" in fts_sql and "content='vault_turns'" not in fts_sql
    assert "contentless_delete=1" in fts_sql
    triggers = [r[0] for r in q(db, "SELECT name FROM sqlite_master WHERE type='trigger'")]
    assert triggers == []

    # contentless FTS5 keeps the postings: MATCH + count + join on rowid still work
    n_fts = q(db, "SELECT COUNT(*) FROM vault_fts")[0][0]
    assert n_fts == sum(int(r["rows"]) for r in fx["manifest"]) > 0
    hits = q(
        db,
        "SELECT t.session_id FROM vault_fts JOIN vault_turns t ON t.rowid = vault_fts.rowid "
        "WHERE vault_fts MATCH ? LIMIT 1",
        ('"Hermes"',),
    )
    assert hits and hits[0][0] in {r["session_id"] for r in fx["manifest"]}
    # snippet() is NULL on contentless tables: snippets come from build_snippet()
    assert q(db, "SELECT snippet(vault_fts, 0, '[', ']', '...', 8) FROM vault_fts "
                 "WHERE vault_fts MATCH ?", ('"Hermes"',))[0][0] is None

    # the DB file itself contains no turn text: no plaintext copy anywhere
    raw = db.read_bytes()
    assert KNOWN_PHRASE.encode("utf-8") not in raw
    target = max(fx["manifest"], key=lambda r: int(r["rows"]))
    sample = max(blob_turns(fx["vault_home"], target), key=lambda t: len(t["content"]))["content"]
    assert len(sample) > 80
    assert sample[:80].encode("utf-8") not in raw
    # metadata stays: sessions + turns rows are intact
    assert q(db, "SELECT COUNT(*) FROM vault_sessions")[0][0] == len(fx["manifest"])
    assert q(db, "SELECT COUNT(*) FROM vault_turns")[0][0] == n_fts


# (2) search/show rebuild text from the blob: same hits, snippet, exact content
def test_search_snippet_and_show_rebuild_from_blob(tmp_path):
    fx = build_fixture(tmp_path)
    target = max(fx["manifest"], key=lambda r: int(r["rows"]))
    turns = blob_turns(fx["vault_home"], target)
    assert KNOWN_PHRASE in turns[0]["content"]
    assert fx["index_db"].read_bytes().count(b"kDraw") == 0

    proc = run_cli(["search", KNOWN_PHRASE], fx["env"])
    assert proc.returncode == 0, proc.stderr + proc.stdout
    data = json.loads(proc.stdout)
    hit = next(h for h in data["hits"] if h["session_id"] == target["session_id"] and h["turn"] == 0)
    assert hit["profile"] == "video" and hit["agent"] == "hermes" and hit["role"] == turns[0]["role"]
    assert isinstance(hit["snippet"], str) and hit["snippet"]
    assert "[" in hit["snippet"] and "]" in hit["snippet"]
    assert "asimiles" in hit["snippet"].replace("[", "").replace("]", "")

    show = json.loads(run_cli(["show", target["session_id"], "--turn", "0"], fx["env"]).stdout)
    assert show["turn"]["content"] == turns[0]["content"]
    assert show["turn"]["message_id"] == turns[0]["message_id"]
    full = json.loads(run_cli(["show", target["session_id"]], fx["env"]).stdout)
    assert [t["content"] for t in full["turns"]] == [t["content"] for t in turns]


# (3) --rebuild on a pre-existing v1 index migrates in place and shrinks the file
def test_rebuild_migrates_v1_index_and_shrinks_file(tmp_path):
    fx = build_fixture(tmp_path, do_index=False)
    db = build_v1_index(fx)
    size_v1 = db.stat().st_size
    ino_v1 = db.stat().st_ino
    assert q(db, "SELECT value FROM meta WHERE key='schema_version'") == [("1",)]
    assert "content" in [r[1] for r in q(db, "PRAGMA table_info(vault_turns)")]
    assert q(db, "SELECT COUNT(*) FROM vault_fts WHERE vault_fts MATCH ?", ('"Hermes"',))[0][0] > 0
    plain_v1 = dbstat_bytes(db, "vault_turns")
    fts_v1 = dbstat_bytes(db, "vault_fts_data")

    rb = run_cli(["index", "--rebuild"], fx["env"])
    assert rb.returncode == 0, rb.stderr + rb.stdout
    data = json.loads(rb.stdout)
    assert data["errors"] == []
    assert data["migrated"] is True and data["rebuild"] is True
    assert data["schema_version"] == "2"
    assert data["sessions_indexed"] == len(fx["manifest"])
    assert data["turns_indexed"] == sum(int(r["rows"]) for r in fx["manifest"])

    assert db.exists()
    assert q(db, "SELECT value FROM meta WHERE key='schema_version'") == [("2",)]
    assert "content" not in [r[1] for r in q(db, "PRAGMA table_info(vault_turns)")]
    size_v2 = db.stat().st_size
    assert size_v2 < size_v1, f"rebuild did not shrink: v1={size_v1} v2={size_v2}"
    assert db.stat().st_ino != ino_v1, "expected atomic os.replace with a fresh file"
    plain_v2 = dbstat_bytes(db, "vault_turns")
    assert plain_v2 < plain_v1
    fts_v2 = dbstat_bytes(db, "vault_fts_data")
    assert fts_v2 <= fts_v1 * 1.05  # postings kept, no text copy

    # search/show keep working after the migration
    srch = json.loads(run_cli(["search", KNOWN_PHRASE], fx["env"]).stdout)
    target = max(fx["manifest"], key=lambda r: int(r["rows"]))
    hit = next(h for h in srch["hits"] if h["session_id"] == target["session_id"] and h["turn"] == 0)
    assert hit["profile"] == "video" and "[" in hit["snippet"]
    turns = blob_turns(fx["vault_home"], target)
    show = json.loads(run_cli(["show", target["session_id"], "--turn", "0"], fx["env"]).stdout)
    assert show["turn"]["content"] == turns[0]["content"]
    # second run is now a plain incremental no-op (v2 in place)
    again = json.loads(run_cli(["index"], fx["env"]).stdout)
    assert again["migrated"] is False and again["sessions_indexed"] == 0
    assert again["sessions_skipped"] == len(fx["manifest"])
    assert db.stat().st_size == size_v2


# (4) incremental index still picks up new manifest rows (new blob + new FTS rows)
def test_incremental_index_adds_new_manifest_rows(tmp_path):
    fx = build_fixture(tmp_path)
    db = fx["index_db"]
    before_turns = q(db, "SELECT COUNT(*) FROM vault_turns")[0][0]
    before_fts = q(db, "SELECT COUNT(*) FROM vault_fts")[0][0]
    before_turns_bytes = dbstat_bytes(db, "vault_turns")

    phrase = "aguja incremental zeta cuarenta y siete"
    exotic = 'Acentos: dirección de arte\n"comillas" y \\ barra — fin'
    new_sid = "local-" + "ab" * 32
    row = write_synthetic_session(
        fx["vault_home"],
        new_sid,
        "video",
        [
            {"role": "user", "content": f"hola {phrase} final", "timestamp": 1798220001.5},
            {"role": "assistant", "content": exotic, "tool_name": "terminal", "timestamp": 1798220002.25},
        ],
    )

    proc = run_cli(["index"], fx["env"])
    assert proc.returncode == 0, proc.stderr + proc.stdout
    data = json.loads(proc.stdout)
    assert data["migrated"] is False
    assert data["errors"] == []
    assert data["sessions_indexed"] == 1
    assert data["turns_indexed"] == 2
    assert data["indexed"] == [new_sid]
    assert q(db, "SELECT COUNT(*) FROM vault_turns")[0][0] == before_turns + 2
    assert q(db, "SELECT COUNT(*) FROM vault_fts")[0][0] == before_fts + 2
    assert dbstat_bytes(db, "vault_turns") >= before_turns_bytes
    assert db.read_bytes().count(phrase.split()[0].encode("utf-8")) == 0  # still no text copy

    srch = json.loads(run_cli(["search", phrase], fx["env"]).stdout)
    assert srch["count"] == 1
    hit = srch["hits"][0]
    assert hit["session_id"] == new_sid and hit["turn"] == 0
    assert hit["profile"] == "video" and hit["agent"] == "hermes" and hit["role"] == "user"
    assert hit["snippet"].startswith("...") is False
    assert "[aguja" in hit["snippet"] and hit["timestamp"] == 1798220001.5

    show = json.loads(run_cli(["show", new_sid, "--turn", "1"], fx["env"]).stdout)
    assert show["turn"]["content"] == exotic
    assert show["turn"]["tool_name"] == "terminal"
    assert show["turn"]["timestamp"] == 1798220002.25
    assert show["turn_count"] == 2
    assert show["session"]["sha256"] == row["sha256"]
    # the same session is skipped on the next plain index run
    again = json.loads(run_cli(["index"], fx["env"]).stdout)
    assert again["sessions_indexed"] == 0 and again["turns_indexed"] == 0
