"""Tests for srcvault gc, restore and purge-state-meta (real fixtures, no skips).

Fixtures are TEMPORARY copies (via sqlite3 backup from a mode=ro connection) of two real
state.db files under $SRVAULT_HERMES_HOME (default ~/.hermes):
  * profiles/video/state.db        (8 sessions / 548 messages, 17 admission keys)
  * profiles/ebook-device/state.db (1 session / 29 messages)
Never the real state.db files. SRVAULT_HOME / SRVAULT_HERMES_HOME always point to tmp_path.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import pytest
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from srcvault.verify import verify_row  # noqa: E402

HERMES_HOME = Path(os.environ.get("SRVAULT_HERMES_HOME") or (Path.home() / ".hermes"))
REAL_VIDEO_DB = HERMES_HOME / "profiles" / "video" / "state.db"
REAL_EBOOK_DB = HERMES_HOME / "profiles" / "ebook-device" / "state.db"

# Host-fixture suite: skip when the host lacks these state.db fixtures.
pytestmark = pytest.mark.skipif(
    not (REAL_VIDEO_DB.exists() and REAL_EBOOK_DB.exists()),
    reason="needs host state.db fixtures (set SRVAULT_HERMES_HOME; default ~/.hermes)",
)
FROZEN_NOW = "1798205182"
EBOOK_SID = "20261016_191115_0217f4"
VIDEO_BIG_SID = "local-1508d722541261bb4f7c412d820ac708282434d91e5b67204ebdb07fa7537a54"
VIDEO_SMALL_SIDS = [
    "local-2475f59a02af0713d1cdd8f8d0bf5eaf6ca40b87061598ddf4f00ef9f5eb942b",
    "local-6c373e730e28c640fa6d3de0aa008d1910d3b5f5477d3cd1a4a1661a4e12b56d",
]
VIDEO_CANDIDATES = sorted([VIDEO_BIG_SID, *VIDEO_SMALL_SIDS])
VIDEO_OTHER_SID = "local-d511b8428a7f68cb24a0be5a34be37a935bad2ff328bbf200fd2e3a89b31074a"
PURGE_PREFIX = "gateway.admission.result.v1."

REAL_SHAS = {
    str(p): hashlib.sha256(p.read_bytes()).hexdigest()
    for p in (REAL_VIDEO_DB, REAL_EBOOK_DB) if p.exists()
}


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def copy_db_via_backup(src_path: Path, dst_path: Path) -> None:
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


def make_env(tmp_path: Path, profile: str) -> dict:
    real = REAL_EBOOK_DB if profile == "ebook-device" else REAL_VIDEO_DB
    hermes_home = tmp_path / "hermes"
    db_path = hermes_home / "profiles" / profile / "state.db"
    copy_db_via_backup(real, db_path)
    vault_home = tmp_path / "vault"
    env = {
        "SRVAULT_HOME": str(vault_home),
        "SRVAULT_HERMES_HOME": str(hermes_home),
    }
    return {"profile": profile, "hermes_home": hermes_home, "db": db_path, "vault": vault_home, "env": env}


def run_cli(args: list[str], env: dict) -> subprocess.CompletedProcess:
    full_env = os.environ.copy()
    full_env.update(env)
    return subprocess.run(
        [sys.executable, "-m", "srcvault", *args],
        cwd=str(REPO_ROOT),
        env=full_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=180,
    )


def run_json(args: list[str], env: dict) -> tuple[subprocess.CompletedProcess, dict]:
    proc = run_cli(args, env)
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        raise AssertionError(f"stdout is not one JSON object: {proc.stdout!r} stderr={proc.stderr!r}")
    return proc, data


def capture(env_info: dict) -> None:
    proc, data = run_json(
        [
            "capture",
            "--agent",
            "hermes",
            "--profile",
            env_info["profile"],
            "--apply",
            "--now",
            FROZEN_NOW,
        ],
        env_info["env"],
    )
    assert proc.returncode == 0, proc.stderr
    assert not data.get("errors"), data.get("errors")


def read_manifest_rows(vault: Path) -> list[dict]:
    path = vault / "manifest.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def db_counts(db_path: Path) -> tuple[int, int, dict]:
    conn = sqlite3.connect(str(db_path))
    try:
        sessions = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
        messages = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        extra = {
            "admissions": conn.execute("SELECT COUNT(*) FROM session_admissions").fetchone()[0],
            "model_usage": conn.execute("SELECT COUNT(*) FROM session_model_usage").fetchone()[0],
            "fk": conn.execute("PRAGMA foreign_key_check").fetchall(),
            "integrity": conn.execute("PRAGMA integrity_check").fetchone()[0],
            "state_meta": conn.execute("SELECT COUNT(*) FROM state_meta").fetchone()[0],
        }
    finally:
        conn.close()
    return sessions, messages, extra


# --- CLI / help -----------------------------------------------------------


def test_cli_help_lists_safety_commands():
    proc = run_cli(["--help"], {})
    assert proc.returncode == 0
    for cmd in ("gc", "restore", "purge-state-meta"):
        assert cmd in proc.stdout


# --- gc -------------------------------------------------------------------


def test_gc_dry_run_does_not_write_video(tmp_path):
    info = make_env(tmp_path, "video")
    capture(info)
    db = info["db"]
    sha_before = sha256_file(db)
    manifest_before = read_manifest_rows(info["vault"])
    assert len(manifest_before) == 3

    proc, data = run_json(
        ["gc", "--agent", "hermes", "--profile", "video", "--dry-run"], info["env"]
    )
    assert proc.returncode == 0
    assert data["dry_run"] is True
    assert data["candidates"] == VIDEO_CANDIDATES
    assert data["protected"] == []
    assert data["refused"] == []
    assert data["deleted_sessions"] == []
    assert data["deleted_messages"] == 0
    assert data["bytes_recovered"] == 0
    assert data["receipts_written"] == 0
    assert data["errors"] == []
    assert data["db_bytes_before"] == data["db_bytes_after"]
    assert sha256_file(db) == sha_before
    assert read_manifest_rows(info["vault"]) == manifest_before


def test_gc_apply_video_deletes_only_verified_sessions(tmp_path):
    info = make_env(tmp_path, "video")
    capture(info)
    db = info["db"]
    sessions_before, messages_before, _ = db_counts(db)
    assert (sessions_before, messages_before) == (8, 548)

    proc, data = run_json(["gc", "--agent", "hermes", "--profile", "video", "--apply"], info["env"])
    assert proc.returncode == 0, data
    assert data["dry_run"] is False
    assert data["errors"] == []
    assert sorted(data["deleted_sessions"]) == VIDEO_CANDIDATES
    assert data["deleted_messages"] == 543
    assert data["bytes_recovered"] > 0
    assert data["db_bytes_before"] > 0
    assert data["db_bytes_after"] > 0
    assert data["foreign_key_check"] == []
    assert data["integrity_check"] == "ok"
    assert data["receipts_written"] == 3

    sessions_after, messages_after, extra = db_counts(db)
    assert (sessions_after, messages_after) == (5, 5)
    assert extra["fk"] == []
    assert extra["integrity"] == "ok"
    assert extra["admissions"] == 3  # only the 3 admissions of untouched sessions remain

    conn = sqlite3.connect(str(db))
    try:
        left = {r[0] for r in conn.execute("SELECT id FROM sessions")}
        for sid in VIDEO_CANDIDATES:
            assert sid not in left
            assert conn.execute("SELECT COUNT(*) FROM messages WHERE session_id=?", (sid,)).fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM session_admissions WHERE target_session_id=?", (sid,)).fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM session_model_usage WHERE session_id=?", (sid,)).fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM worker_executions WHERE session_id=?", (sid,)).fetchone()[0] == 0
    finally:
        conn.close()

    manifest = read_manifest_rows(info["vault"])
    assert len(manifest) == 6
    receipts = [r for r in manifest if r.get("event") == "gc"]
    assert len(receipts) == 3
    assert sum(r["gc_deleted_messages"] for r in receipts) == 543
    assert sum(r["gc_bytes_recovered"] for r in receipts) == data["bytes_recovered"]
    superset = ("session_id", "agent", "profile", "source", "tier", "sha256", "bytes", "rows", "blob_path", "pinned")
    for r in receipts:
        assert r["event"] == "gc"
        assert isinstance(r["gc_deleted_at"], int) and r["gc_deleted_at"] > 0
        assert r["gc_bytes_recovered"] > 0
        assert r["gc_deleted_messages"] > 0
        assert isinstance(r["gc_deleted_dependents"], dict)
        for key in superset:
            assert key in r
    receipt_big = [r for r in receipts if r["session_id"] == VIDEO_BIG_SID][0]
    assert receipt_big["gc_deleted_messages"] == 539
    assert len(receipt_big["sha256"]) == 64  # superset keeps the capture sha256
    assert receipt_big["gc_deleted_dependents"]["session_admissions"] == 13


def test_gc_apply_ebook_device_single_session(tmp_path):
    info = make_env(tmp_path, "ebook-device")
    capture(info)
    db = info["db"]
    sessions_before, messages_before, _ = db_counts(db)
    assert (sessions_before, messages_before) == (1, 29)

    proc, data = run_json(
        ["gc", "--agent", "hermes", "--profile", "ebook-device", "--apply"], info["env"]
    )
    assert proc.returncode == 0, data
    assert data["deleted_sessions"] == [EBOOK_SID]
    assert data["deleted_messages"] == 29
    assert data["bytes_recovered"] > 0
    assert data["errors"] == []
    assert data["foreign_key_check"] == []
    assert data["integrity_check"] == "ok"

    sessions_after, messages_after, extra = db_counts(db)
    assert (sessions_after, messages_after) == (0, 0)
    assert extra["fk"] == []
    assert extra["integrity"] == "ok"
    receipts = [r for r in read_manifest_rows(info["vault"]) if r.get("event") == "gc"]
    assert len(receipts) == 1
    assert receipts[0]["session_id"] == EBOOK_SID
    assert receipts[0]["gc_deleted_messages"] == 29


def test_gc_negative_missing_blob_refuses_and_keeps_db_intact(tmp_path):
    info = make_env(tmp_path, "video")
    capture(info)
    db = info["db"]
    manifest = read_manifest_rows(info["vault"])
    victim = [r for r in manifest if r["session_id"] == VIDEO_SMALL_SIDS[0]][0]
    blob = info["vault"] / victim["blob_path"]
    assert blob.exists()
    blob.unlink()

    sha_before = sha256_file(db)
    proc, data = run_json(["gc", "--agent", "hermes", "--profile", "video", "--apply"], info["env"])
    assert proc.returncode != 0
    assert data["deleted_sessions"] == []
    assert data["refused"] == [VIDEO_SMALL_SIDS[0]]
    assert data["errors"] and data["errors"][0]["session_id"] == VIDEO_SMALL_SIDS[0]
    assert data["receipts_written"] == 0
    assert sha256_file(db) == sha_before
    assert db_counts(db)[:2] == (8, 548)
    assert [r for r in read_manifest_rows(info["vault"]) if r.get("event") == "gc"] == []


def test_gc_negative_corrupt_blob_refuses_and_keeps_db_intact(tmp_path):
    info = make_env(tmp_path, "video")
    capture(info)
    db = info["db"]
    manifest = read_manifest_rows(info["vault"])
    victim = [r for r in manifest if r["session_id"] == VIDEO_BIG_SID][0]
    blob = info["vault"] / victim["blob_path"]
    original = blob.read_bytes()
    blob.write_bytes(original[:-10] + b"corruptdata")

    sha_before = sha256_file(db)
    proc, data = run_json(["gc", "--agent", "hermes", "--profile", "video", "--apply"], info["env"])
    assert proc.returncode != 0
    assert data["deleted_sessions"] == []
    assert data["refused"] == [VIDEO_BIG_SID]
    assert data["errors"]
    assert sha256_file(db) == sha_before
    assert db_counts(db)[:2] == (8, 548)
    assert [r for r in read_manifest_rows(info["vault"]) if r.get("event") == "gc"] == []


def test_gc_pinned_session_protected(tmp_path):
    info = make_env(tmp_path, "video")
    capture(info)
    db = info["db"]
    conn = sqlite3.connect(str(db))
    try:
        conn.execute("UPDATE sessions SET pinned=1 WHERE id=?", (VIDEO_SMALL_SIDS[0],))
        conn.commit()
    finally:
        conn.close()

    proc, data = run_json(["gc", "--agent", "hermes", "--profile", "video", "--apply"], info["env"])
    assert proc.returncode == 0, data
    assert data["protected"] == [VIDEO_SMALL_SIDS[0]]
    assert sorted(data["deleted_sessions"]) == sorted([VIDEO_BIG_SID, VIDEO_SMALL_SIDS[1]])
    coord = sqlite3.connect(str(db))
    try:
        assert coord.execute("SELECT COUNT(*) FROM sessions WHERE id=?", (VIDEO_SMALL_SIDS[0],)).fetchone()[0] == 1
        assert coord.execute("SELECT COUNT(*) FROM messages WHERE session_id=?", (VIDEO_SMALL_SIDS[0],)).fetchone()[0] == 2
    finally:
        coord.close()


def test_gc_manifest_pinned_protected(tmp_path):
    info = make_env(tmp_path, "video")
    capture(info)
    path = info["vault"] / "manifest.jsonl"
    rows = read_manifest_rows(info["vault"])
    for r in rows:
        if r["session_id"] == VIDEO_SMALL_SIDS[1]:
            r["pinned"] = 1
    path.write_text("".join(json.dumps(r, sort_keys=True, separators=(",", ":")) + "\n" for r in rows), encoding="utf-8")

    proc, data = run_json(["gc", "--agent", "hermes", "--profile", "video", "--apply"], info["env"])
    assert proc.returncode == 0, data
    assert data["protected"] == [VIDEO_SMALL_SIDS[1]]
    assert sorted(data["deleted_sessions"]) == sorted([VIDEO_BIG_SID, VIDEO_SMALL_SIDS[0]])


def test_gc_session_with_children_protected(tmp_path):
    info = make_env(tmp_path, "video")
    capture(info)
    db = info["db"]
    conn = sqlite3.connect(str(db))
    try:
        conn.execute("UPDATE sessions SET parent_session_id=? WHERE id=?", (VIDEO_SMALL_SIDS[1], VIDEO_OTHER_SID))
        conn.commit()
    finally:
        conn.close()

    proc, data = run_json(["gc", "--agent", "hermes", "--profile", "video", "--apply"], info["env"])
    assert proc.returncode == 0, data
    assert data["protected"] == [VIDEO_SMALL_SIDS[1]]
    assert data["protected_reasons"][VIDEO_SMALL_SIDS[1]] == "has_children"
    assert sorted(data["deleted_sessions"]) == sorted([VIDEO_BIG_SID, VIDEO_SMALL_SIDS[0]])


# --- restore --------------------------------------------------------------


def _blob_turns(info: dict, session_id: str) -> list[dict]:
    rows = [r for r in read_manifest_rows(info["vault"]) if r["session_id"] == session_id and r.get("event") != "gc"]
    row = max(rows, key=lambda r: int(r.get("captured_at") or 0))
    return verify_row(row, info["vault"])


def test_restore_after_gc_ebook_device(tmp_path):
    info = make_env(tmp_path, "ebook-device")
    capture(info)
    proc, data = run_json(["gc", "--agent", "hermes", "--profile", "ebook-device", "--apply"], info["env"])
    assert proc.returncode == 0, data
    assert db_counts(info["db"])[:2] == (0, 0)

    turns = _blob_turns(info, EBOOK_SID)
    assert len(turns) == 29
    proc, data = run_json(["restore", EBOOK_SID, "--agent", "hermes", "--profile", "ebook-device"], info["env"])
    assert proc.returncode == 0, data
    assert data["restored"] is True
    assert data["session_id"] == EBOOK_SID
    assert data["rows"] == 29

    conn = sqlite3.connect(str(info["db"]))
    conn.row_factory = sqlite3.Row
    try:
        sess = conn.execute("SELECT * FROM sessions WHERE id=?", (EBOOK_SID,)).fetchone()
        assert sess is not None
        assert sess["source"] == "cli"
        assert int(sess["message_count"]) == 29
        assert int(sess["pinned"]) == 0 and int(sess["archived"]) == 0 and int(sess["hidden"]) == 0
        rows = conn.execute(
            "SELECT role, content, tool_name, timestamp FROM messages WHERE session_id=? ORDER BY id ASC",
            (EBOOK_SID,),
        ).fetchall()
        assert len(rows) == len(turns)
        for rb, t in zip(rows, turns):
            exp_content = "" if t.get("content") is None else t.get("content")
            assert rb["role"] == (t.get("role") or "")
            assert ("" if rb["content"] is None else rb["content"]) == exp_content
            assert rb["tool_name"] == t.get("tool_name")
            assert float(rb["timestamp"]) == float(t.get("timestamp") or 0.0)
    finally:
        conn.close()

    hermes_env = os.environ.copy()
    hermes_env["HERMES_HOME"] = str(info["hermes_home"] / "profiles" / "ebook-device")
    listing = subprocess.run(
        ["hermes", "sessions", "list", "--limit", "50"],
        env=hermes_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=120,
    )
    assert listing.returncode == 0, listing.stderr
    assert EBOOK_SID in listing.stdout


def test_restore_refuses_existing_session(tmp_path):
    info = make_env(tmp_path, "ebook-device")
    capture(info)
    gc_proc, _ = run_json(["gc", "--agent", "hermes", "--profile", "ebook-device", "--apply"], info["env"])
    assert gc_proc.returncode == 0
    proc, _ = run_json(["restore", EBOOK_SID, "--agent", "hermes", "--profile", "ebook-device"], info["env"])
    assert proc.returncode == 0
    sha_before = sha256_file(info["db"])
    counts_before = db_counts(info["db"])[:2]

    proc, data = run_json(["restore", EBOOK_SID, "--agent", "hermes", "--profile", "ebook-device"], info["env"])
    assert proc.returncode != 0
    assert "already exists" in data["error"]
    assert sha256_file(info["db"]) == sha_before
    assert db_counts(info["db"])[:2] == counts_before


def test_restore_refuses_missing_blob(tmp_path):
    info = make_env(tmp_path, "ebook-device")
    capture(info)
    rows = read_manifest_rows(info["vault"])
    blob = info["vault"] / rows[0]["blob_path"]
    blob.unlink()
    sha_before = sha256_file(info["db"])

    proc, data = run_json(["restore", EBOOK_SID, "--agent", "hermes", "--profile", "ebook-device"], info["env"])
    assert proc.returncode != 0
    assert "blob" in data["error"].lower()
    assert sha256_file(info["db"]) == sha_before
    assert db_counts(info["db"])[:2] == (1, 29)


# --- purge-state-meta -----------------------------------------------------


def test_purge_state_meta_dry_run_video(tmp_path):
    info = make_env(tmp_path, "video")
    db = info["db"]
    sha_before = sha256_file(db)
    counts_before = db_counts(db)[:2]

    proc, data = run_json(
        ["purge-state-meta", "--older-than", "30d", "--dry-run", "--profile", "video"], info["env"]
    )
    assert proc.returncode == 0, data
    assert data["dry_run"] is True
    assert data["matched_prefix"] == PURGE_PREFIX
    assert data["matched_count"] == 17
    assert data["eligible"] == []
    assert data["deleted"] == []
    assert data["undated"] == []
    assert len(data["skipped_recent"]) == 17
    assert data["bytes_deleted"] == 0
    assert data["errors"] == []
    assert sha256_file(db) == sha_before
    assert db_counts(db)[:2] == counts_before


def test_purge_state_meta_synthetic_old_new_undated_other_prefix(tmp_path):
    info = make_env(tmp_path, "video")
    db = info["db"]
    now = 1798213300.0
    day = 86400.0
    old_sid = "synth-old-session"
    new_sid = "synth-new-session"
    k_old = PURGE_PREFIX + "synthold0001"
    k_new = PURGE_PREFIX + "synthnew0002"
    k_badjson = PURGE_PREFIX + "badjson0003"
    k_missing_session = PURGE_PREFIX + "nosession0004"
    k_no_sid = PURGE_PREFIX + "nosid0005"
    k_v10 = "gateway.admission.result.v10.synth0006"
    k_bare = "gateway.admission.result.v1"
    k_adm = PURGE_PREFIX + "synthadm0007"

    conn = sqlite3.connect(str(db))
    try:
        conn.execute(
            "INSERT INTO sessions (id, source, started_at, ended_at, message_count, pinned, archived, hidden) "
            "VALUES (?,?,?,?,0,0,0,0)",
            (old_sid, "cli", now - 61 * day, now - 60 * day),
        )
        conn.execute(
            "INSERT INTO sessions (id, source, started_at, ended_at, message_count, pinned, archived, hidden) "
            "VALUES (?,?,?,?,0,0,0,0)",
            (new_sid, "cli", now - 2 * day, now - 1 * day),
        )
        conn.execute(
            "INSERT INTO session_admissions (admission_id, request_id, principal_id, target_session_id, "
            "lineage_json, payload_json, payload_digest, intent, status) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                "synthadm0007",
                "req-synth",
                "uid:1001",
                old_sid,
                json.dumps([old_sid, int(now - 60 * day)]),
                json.dumps({"note": "x", "ts": int(now - 59 * day)}),
                "digest-synth",
                "queue",
                "terminal",
            ),
        )
        meta_rows = {
            k_old: json.dumps({"result": {"session_id": old_sid}}),
            k_new: json.dumps({"result": {"session_id": new_sid}}),
            k_badjson: "not-json{",
            k_missing_session: json.dumps({"result": {"session_id": "does-not-exist"}}),
            k_no_sid: json.dumps({"result": {}}),
            k_v10: json.dumps({"result": {"session_id": old_sid}}),
            k_bare: "{}",
            k_adm: json.dumps({"result": {}}),
        }
        for key, value in meta_rows.items():
            conn.execute("INSERT OR REPLACE INTO state_meta (key, value) VALUES (?, ?)", (key, value))
        conn.commit()
    finally:
        conn.close()

    sessions_before, messages_before, _ = db_counts(db)

    proc, data = run_json(
        [
            "purge-state-meta",
            "--older-than",
            "30d",
            "--apply",
            "--profile",
            "video",
            "--now",
            str(now),
        ],
        info["env"],
    )
    assert proc.returncode == 0, data
    assert data["dry_run"] is False
    assert sorted(data["deleted"]) == sorted([k_old, k_adm])
    assert k_new in data["skipped_recent"]
    for key in (k_badjson, k_missing_session, k_no_sid):
        assert key in data["undated"]
        assert key not in data["deleted"]
    assert k_v10 not in data["eligible"]
    expected_bytes = len(meta_rows[k_old]) + len(meta_rows[k_adm])
    assert data["bytes_deleted"] == expected_bytes

    sessions_after, messages_after, extra = db_counts(db)
    assert (sessions_after, messages_after) == (sessions_before, messages_before)
    assert extra["integrity"] == "ok"

    remaining = {
        r[0]
        for r in sqlite3.connect(str(db)).execute("SELECT key FROM state_meta")
    }
    assert k_old not in remaining and k_adm not in remaining
    for key in (k_new, k_badjson, k_missing_session, k_no_sid, k_v10, k_bare):
        assert key in remaining
    assert any(k.startswith("gateway.local_policy.v1:") for k in remaining)
    assert any(k.startswith("gateway.mutation.v1.") for k in remaining)


def test_purge_state_meta_apply_zero_days_video(tmp_path):
    info = make_env(tmp_path, "video")
    db = info["db"]
    conn = sqlite3.connect(str(db))
    try:
        targets = {
            r[0]: len(r[1] or "")
            for r in conn.execute(
                "SELECT key, value FROM state_meta WHERE substr(key, 1, ?) = ?",
                (len(PURGE_PREFIX), PURGE_PREFIX),
            )
        }
    finally:
        conn.close()
    assert len(targets) == 17
    counts_before = db_counts(db)[:2]

    proc, data = run_json(
        ["purge-state-meta", "--older-than", "0d", "--apply", "--profile", "video"], info["env"]
    )
    assert proc.returncode == 0, data
    assert data["matched_count"] == 17
    assert len(data["deleted"]) == 17
    assert data["undated"] == []
    assert data["skipped_recent"] == []
    assert data["bytes_deleted"] == sum(targets.values())
    assert data["errors"] == []

    counts_after = db_counts(db)
    assert counts_after[:2] == counts_before
    extra = counts_after[2]
    assert extra["state_meta"] == 16
    assert extra["integrity"] == "ok"
    assert extra["fk"] == []

    conn = sqlite3.connect(str(db))
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM state_meta WHERE substr(key, 1, ?) = ?",
            (len(PURGE_PREFIX), PURGE_PREFIX),
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM state_meta WHERE key LIKE 'gateway.local_policy.v1:%'"
        ).fetchone()[0] == 8
        assert conn.execute(
            "SELECT COUNT(*) FROM state_meta WHERE key LIKE 'gateway.mutation.v1.%'"
        ).fetchone()[0] == 1
    finally:
        conn.close()


def test_purge_state_meta_rejects_invalid_older_than(tmp_path):
    info = make_env(tmp_path, "video")
    sha_before = sha256_file(info["db"])
    for bad in ("30", "abc", "d", "-5d"):
        proc, data = run_json(
            ["purge-state-meta", f"--older-than={bad}", "--apply", "--profile", "video"], info["env"]
        )
        assert proc.returncode != 0, bad
        assert "error" in data
    assert sha256_file(info["db"]) == sha_before


# --- real state.db untouched ---------------------------------------------


def test_real_state_dbs_unchanged():
    for path, expected in REAL_SHAS.items():
        assert sha256_file(Path(path)) == expected, path
