"""Tests for srcvault capture (dry-run/apply, blobstore, manifest, tiers)."""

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

from srcvault.capture import classify  # noqa: E402
from srcvault.common import zstd_decompress  # noqa: E402

HERMES_HOME = Path(os.environ.get("SRVAULT_HERMES_HOME") or (Path.home() / ".hermes"))
REAL_VIDEO_DB = HERMES_HOME / "profiles" / "video" / "state.db"

# Host-fixture suite: needs a real Hermes state.db to copy. Anywhere else it skips cleanly.
pytestmark = pytest.mark.skipif(
    not REAL_VIDEO_DB.exists(),
    reason="needs a Hermes state.db fixture (set SRVAULT_HERMES_HOME; default ~/.hermes)",
)
FROZEN_NOW = 1798205182.0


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


def make_fixture(tmp_path: Path) -> tuple[Path, Path, Path]:
    hermes_home = tmp_path / "hermes"
    db_path = hermes_home / "profiles" / "video" / "state.db"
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


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_classify_tiers_synthetic():
    now = 1_800_000_000.0
    day = 86400.0
    human_old = {"source": "telegram", "started_at": now - 10 * day, "ended_at": None,
                 "last_activity_at": now - 10 * day, "pinned": 0, "project_id": None}
    machine_old = {"source": "cron", "started_at": now - 10 * day, "ended_at": None,
                   "last_activity_at": now - 10 * day, "pinned": 0, "project_id": None}
    recent = {"source": "cli", "started_at": now - 2 * day, "ended_at": None,
              "last_activity_at": now - 2 * day, "pinned": 0, "project_id": None}
    pinned_recent = {"source": "cron", "started_at": now - day, "ended_at": None,
                     "last_activity_at": now - day, "pinned": 1, "project_id": None}
    project_recent = {"source": "cron", "started_at": now - day, "ended_at": None,
                      "last_activity_at": now - day, "pinned": 0, "project_id": "p1"}
    assert classify(human_old, now)[0] == "T1"
    assert classify(machine_old, now)[0] == "T2"
    assert classify(recent, now)[0] == "T0"
    assert classify(pinned_recent, now)[0] == "T1"
    assert classify(project_recent, now)[0] == "T1"
    assert abs(classify(human_old, now)[1] - 10.0) < 1e-6


def test_capture_dry_run_lists_tiers(tmp_path):
    hermes_home, db_path, vault_home = make_fixture(tmp_path)
    env = {"SRVAULT_HOME": str(vault_home), "SRVAULT_HERMES_HOME": str(hermes_home)}
    proc = run_cli(
        ["capture", "--agent", "hermes", "--profile", "video", "--dry-run", "--now", str(FROZEN_NOW)],
        env,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["dry_run"] is True
    assert set(data["tiers"].keys()) == {"T0", "T1", "T2"}
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        all_ids = {r[0] for r in conn.execute("SELECT id FROM sessions")}
    finally:
        conn.close()
    listed = {e["session_id"] for t in data["tiers"].values() for e in t}
    assert listed == all_ids
    assert data["tier_counts"]["T1"] >= 1  # local/tui human sessions ~9d old
    assert data["tier_counts"]["T2"] >= 1  # oneshot machine session ~52d old
    assert data["tier_counts"]["T0"] >= 1  # recent sessions < 7d
    assert all(c["tier"] in ("T1", "T2") and c["rows"] > 0 for c in data["candidates"])
    assert data["candidate_count"] == len(data["candidates"])
    # dry-run must not create vault files
    assert not (vault_home / "manifest.jsonl").exists()
    assert not (vault_home / "blobs").exists()


def test_capture_apply_writes_blob_manifest_and_sha_reidentifies(tmp_path):
    hermes_home, db_path, vault_home = make_fixture(tmp_path)
    env = {"SRVAULT_HOME": str(vault_home), "SRVAULT_HERMES_HOME": str(hermes_home)}
    db_sha_before = _sha256(db_path)

    proc = run_cli(
        ["capture", "--agent", "hermes", "--profile", "video", "--apply", "--now", str(FROZEN_NOW)],
        env,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["dry_run"] is False
    assert len(data["captured"]) >= 2
    assert data["errors"] == []

    manifest_path = vault_home / "manifest.jsonl"
    assert manifest_path.exists()
    manifest_rows = [json.loads(l) for l in manifest_path.read_text(encoding="utf-8").splitlines() if l.strip()]
    by_sid = {r["session_id"]: r for r in manifest_rows}
    required = {"session_id", "agent", "profile", "source", "tier", "sha256", "bytes", "rows",
                "blob_path", "pinned", "captured_at"}
    for cap in data["captured"]:
        sid = cap["session_id"]
        assert sid in by_sid
        row = by_sid[sid]
        assert required <= set(row.keys())
        assert row["agent"] == "hermes" and row["profile"] == "video"
        assert row["tier"] in ("T1", "T2")
        assert row["tier"] == cap["tier"]
        blob_file = vault_home / row["blob_path"]
        assert blob_file.exists()
        assert row["blob_path"].startswith("blobs/hermes/video/")
        assert row["blob_path"].endswith(".jsonl.zst")
        # SHA-256 re-identification: file bytes hash == manifest hash == reported hash
        disk_sha = hashlib.sha256(blob_file.read_bytes()).hexdigest()
        assert disk_sha == row["sha256"] == cap["sha256"]
        assert blob_file.stat().st_size == row["bytes"]
        # Parse blob: decompress + JSONL turns deterministic
        plain = zstd_decompress(blob_file.read_bytes())
        turns = [json.loads(l) for l in plain.decode("utf-8").splitlines() if l.strip()]
        assert len(turns) == row["rows"]
        assert [t["turn"] for t in turns] == list(range(len(turns)))
        prev_mid = None
        for t in turns:
            assert {"turn", "role", "content", "tool_name", "timestamp", "message_id"} <= set(t.keys())
            assert isinstance(t["content"], str)
            if prev_mid is not None:
                assert t["message_id"] > prev_mid
            prev_mid = t["message_id"]

    # source state.db copy was only read, never written
    assert _sha256(db_path) == db_sha_before


def test_capture_apply_is_idempotent(tmp_path):
    hermes_home, db_path, vault_home = make_fixture(tmp_path)
    env = {"SRVAULT_HOME": str(vault_home), "SRVAULT_HERMES_HOME": str(hermes_home)}
    args = ["capture", "--agent", "hermes", "--profile", "video", "--apply", "--now", str(FROZEN_NOW)]
    first = run_cli(args, env)
    assert first.returncode == 0, first.stderr
    first_data = json.loads(first.stdout)
    manifest_path = vault_home / "manifest.jsonl"
    lines_after_first = len([l for l in manifest_path.read_text().splitlines() if l.strip()])

    second = run_cli(args, env)
    assert second.returncode == 0, second.stderr
    second_data = json.loads(second.stdout)
    assert second_data["captured"] == []
    assert sorted(second_data["already"]) == sorted(c["session_id"] for c in first_data["captured"])
    lines_after_second = len([l for l in manifest_path.read_text().splitlines() if l.strip()])
    assert lines_after_second == lines_after_first
