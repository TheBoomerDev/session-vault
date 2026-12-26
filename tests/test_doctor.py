"""Tests for srcvault doctor (fixture: copy of a small real state.db, never the real one)."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import pytest
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

HERMES_HOME = Path(os.environ.get("SRVAULT_HERMES_HOME") or (Path.home() / ".hermes"))
REAL_VIDEO_DB = HERMES_HOME / "profiles" / "video" / "state.db"

# Host-fixture suite: needs a real Hermes state.db to copy. Anywhere else it skips cleanly.
pytestmark = pytest.mark.skipif(
    not REAL_VIDEO_DB.exists(),
    reason="needs a Hermes state.db fixture (set SRVAULT_HERMES_HOME; default ~/.hermes)",
)


def copy_db_via_backup(src_path: Path, dst_path: Path) -> None:
    """Copy a state.db consistently (includes WAL) using sqlite3 backup, read-only source."""
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True)
    try:
        dst = sqlite3.connect(str(dst_path))
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


def make_fixture(tmp_path: Path) -> tuple[Path, Path, Path]:
    hermes_home = tmp_path / "hermes"
    profile_dir = hermes_home / "profiles" / "video"
    db_path = profile_dir / "state.db"
    copy_db_via_backup(REAL_VIDEO_DB, db_path)
    vault_home = tmp_path / "vault"
    return hermes_home, db_path, vault_home


def run_cli(args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess:
    full_env = os.environ.copy()
    full_env.update(env)
    return subprocess.run(
        [sys.executable, "-m", "srcvault", *args],
        cwd=str(REPO_ROOT),
        env=full_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=120,
    )


def test_help_exit_zero_and_lists_doctor_capture(tmp_path):
    proc = run_cli(["--help"], {"SRVAULT_HOME": str(tmp_path / "v"), "SRVAULT_HERMES_HOME": str(tmp_path / "h")})
    assert proc.returncode == 0, proc.stderr
    assert "doctor" in proc.stdout
    assert "capture" in proc.stdout


def test_doctor_json_has_required_keys_and_values_match_db(tmp_path):
    hermes_home, db_path, vault_home = make_fixture(tmp_path)
    env = {
        "SRVAULT_HOME": str(vault_home),
        "SRVAULT_HERMES_HOME": str(hermes_home),
    }
    proc = run_cli(["doctor", "--agent", "hermes", "--profile", "video"], env)
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    for key in ("size_mb", "legacy_fts", "admission_blobs_mb", "sessions", "messages"):
        assert key in data, f"missing key {key}"
    assert isinstance(data["size_mb"], (int, float))
    assert isinstance(data["legacy_fts"], bool)
    assert isinstance(data["admission_blobs_mb"], (int, float))
    assert isinstance(data["sessions"], int)
    assert isinstance(data["messages"], int)

    # Independent recomputation on the copied db (read-only).
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        sessions = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
        messages = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        adm_bytes = conn.execute(
            "SELECT COALESCE(SUM(LENGTH(CAST(value AS BLOB))), 0) FROM state_meta "
            "WHERE key LIKE 'gateway.admission.result.v1.%'"
        ).fetchone()[0]
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()
    assert data["sessions"] == sessions
    assert data["messages"] == messages
    assert data["legacy_fts"] == bool({"messages_fts_content", "messages_fts_trigram_content"} & tables)
    assert abs(data["size_mb"] - round(db_path.stat().st_size / (1024 * 1024), 3)) < 1e-6
    assert abs(data["admission_blobs_mb"] - round(adm_bytes / (1024 * 1024), 3)) < 1e-6
    assert data["messages"] > 0 and data["sessions"] > 0
    # Real video profile is compact v23 -> no legacy *_content tables.
    assert data["legacy_fts"] is False


def test_doctor_detects_legacy_fts_and_admission_blobs(tmp_path):
    hermes_home = tmp_path / "hermes"
    db_path = hermes_home / "profiles" / "mini" / "state.db"
    db_path.parent.mkdir(parents=True)
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE schema_version (version INTEGER);
        INSERT INTO schema_version VALUES (35);
        CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT, started_at REAL, ended_at REAL,
                               last_activity_at REAL, pinned INTEGER DEFAULT 0, project_id TEXT);
        CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT,
                               tool_name TEXT, timestamp REAL);
        CREATE TABLE state_meta (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE messages_fts_content (id INTEGER PRIMARY KEY, c0 TEXT);
        INSERT INTO sessions VALUES ('s1', 'cli', 1.0, 2.0, 2.0, 0, NULL);
        INSERT INTO messages VALUES (1, 's1', 'user', 'hola', NULL, 1.0);
        INSERT INTO state_meta VALUES ('gateway.admission.result.v1.abc', printf('%.*c', 300000, 'x'));
        INSERT INTO state_meta VALUES ('other.key', 'yyyy');
        """
    )
    conn.commit()
    conn.close()
    env = {"SRVAULT_HOME": str(tmp_path / "v"), "SRVAULT_HERMES_HOME": str(hermes_home)}
    proc = run_cli(["doctor", "--agent", "hermes", "--profile", "mini"], env)
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["legacy_fts"] is True
    assert data["admission_blobs_mb"] > 0
    assert data["admission_blobs_count"] == 1
    assert data["sessions"] == 1
    assert data["messages"] == 1


def test_doctor_missing_db_exits_1_with_json_error(tmp_path):
    env = {"SRVAULT_HOME": str(tmp_path / "v"), "SRVAULT_HERMES_HOME": str(tmp_path / "hermes")}
    proc = run_cli(["doctor", "--agent", "hermes", "--profile", "noexiste"], env)
    assert proc.returncode == 1
    data = json.loads(proc.stdout)
    assert "error" in data
