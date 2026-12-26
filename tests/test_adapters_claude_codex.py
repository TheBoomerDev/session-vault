"""Tests for the claude/codex adapters, canonical turn shape and capture wiring."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from srcvault.adapters import claude as claude_adapter  # noqa: E402
from srcvault.adapters import codex as codex_adapter  # noqa: E402
from srcvault.adapters.canonical import TURN_KEYS, canonical_turn  # noqa: E402
from srcvault.common import iter_turns, zstd_decompress  # noqa: E402

CLAUDE_PROJECT = "proj-a"
CLAUDE_SID = "11111111-2222-3333-4444-555555555555"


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


def write_claude_fixture(root: Path) -> Path:
    path = root / CLAUDE_PROJECT / f"{CLAUDE_SID}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        {"type": "queue-operation", "operation": "enqueue", "timestamp": "2026-12-01T10:00:00.000Z"},
        {"type": "queue-operation", "operation": "dequeue", "timestamp": "2026-12-01T10:00:01.000Z"},
        {"type": "attachment", "attachment": {"type": "hook"}, "timestamp": "2026-12-01T10:00:02.000Z"},
        {
            "type": "user",
            "timestamp": "2026-12-01T10:00:03.000Z",
            "message": {"role": "user", "content": "hola desde claude fixture"},
        },
        {
            "type": "assistant",
            "timestamp": "2026-12-01T10:00:04.000Z",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "respuesta claude fixture"},
                    {"type": "tool_use", "name": "Bash", "input": {}},
                ],
            },
        },
        {"type": "system", "timestamp": "2026-12-01T10:00:05.000Z"},
    ]
    path.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n", encoding="utf-8")
    return path


def write_codex_fixture(root: Path) -> Path:
    path = root / "2026" / "12" / "24" / "rollout-2026-12-24T11-00-00-aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    sid = "99999999-8888-7777-6666-555555555555"
    lines = [
        {
            "timestamp": "2026-12-24T10:00:00.000Z",
            "ordinal": 0,
            "type": "session_meta",
            "payload": {"session_id": sid, "id": "other-id"},
        },
        {
            "timestamp": "2026-12-24T10:00:05.000Z",
            "ordinal": 4,
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "segunda respuesta codex"}],
            },
        },
        {
            "timestamp": "2026-12-24T10:00:02.000Z",
            "ordinal": 1,
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "primera pregunta codex"}],
            },
        },
        {
            "timestamp": "2026-12-24T10:00:03.000Z",
            "ordinal": 2,
            "type": "event_msg",
            "payload": {"type": "token_count", "n": 1},
        },
        {
            "timestamp": "2026-12-24T10:00:04.000Z",
            "ordinal": 3,
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "developer",
                "content": [{"type": "input_text", "text": "boilerplate developer"}],
            },
        },
    ]
    path.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n", encoding="utf-8")
    return path


def _first_blob_turn(blob: Path) -> tuple[dict, list[str]]:
    plain = zstd_decompress(blob.read_bytes())
    lines = [json.loads(ln) for ln in plain.decode("utf-8").splitlines() if ln.strip()]
    return lines[0], sorted(lines[0].keys())


def test_canonical_shape_matches_hermes_and_codex(tmp_path: Path):
    # Hermes side: a real-shaped messages table + common.iter_turns.
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, "
        "content TEXT, tool_name TEXT, timestamp REAL)"
    )
    conn.execute(
        "INSERT INTO messages(id, session_id, role, content, tool_name, timestamp) "
        "VALUES (1, 's1', 'user', 'hola hermes', NULL, 1790000000.0)"
    )
    hermes_turn = next(iter(iter_turns(conn, "s1")))
    conn.close()

    # Codex side: fixture rollout parsed by the real adapter.
    root = tmp_path / "codex"
    path = write_codex_fixture(root)
    codex_turn = next(codex_adapter.iter_turns(path))

    assert sorted(hermes_turn.keys()) == sorted(codex_turn.keys()) == sorted(TURN_KEYS)
    assert sorted(hermes_turn.keys()) == [
        "content", "message_id", "role", "timestamp", "tool_name", "turn"
    ]
    for key in ("role", "content", "turn", "timestamp"):
        assert key in hermes_turn and key in codex_turn
    # Same types for the shared canonical fields.
    for turn in (hermes_turn, codex_turn):
        assert isinstance(turn["role"], str)
        assert isinstance(turn["content"], str)
        assert isinstance(turn["turn"], int)
        assert isinstance(turn["timestamp"], float)
    # canonical_turn produces the exact same key set.
    assert sorted(canonical_turn(0, "user", "x", "2026-12-01T10:00:00Z").keys()) == sorted(TURN_KEYS)


def test_claude_adapter_parses_and_ignores_non_messages(tmp_path: Path):
    root = tmp_path / "claude-projects"
    path = write_claude_fixture(root)
    sessions = claude_adapter.list_sessions(root)
    assert len(sessions) == 1
    row = sessions[0]
    assert row["session_id"] == CLAUDE_SID
    assert row["rows"] == 2
    turns = list(claude_adapter.iter_turns(path))
    assert [t["role"] for t in turns] == ["user", "assistant"]
    assert [t["turn"] for t in turns] == [0, 1]
    assert turns[0]["content"] == "hola desde claude fixture"
    assert turns[1]["content"] == "respuesta claude fixture"
    assert all(sorted(t.keys()) == sorted(TURN_KEYS) for t in turns)


def test_codex_adapter_session_meta_and_ordinal_order(tmp_path: Path):
    root = tmp_path / "codex-sessions"
    path = write_codex_fixture(root)
    sessions = codex_adapter.list_sessions(root)
    assert len(sessions) == 1
    row = sessions[0]
    assert row["session_id"] == "99999999-8888-7777-6666-555555555555"
    assert row["rows"] == 2  # developer boilerplate filtered out
    turns = list(codex_adapter.iter_turns(path))
    assert [t["content"] for t in turns] == ["primera pregunta codex", "segunda respuesta codex"]
    assert [t["turn"] for t in turns] == [0, 1]
    assert [t["role"] for t in turns] == ["user", "assistant"]
    assert all(sorted(t.keys()) == sorted(TURN_KEYS) for t in turns)


def test_claude_capture_dry_run_and_apply_cli(tmp_path: Path):
    claude_root = tmp_path / "claude-projects"
    write_claude_fixture(claude_root)
    vault = tmp_path / "vault"
    env = {"SRVAULT_HOME": str(vault), "SRVAULT_CLAUDE_PROJECTS": str(claude_root)}

    dry = run_cli(["capture", "--agent", "claude", "--dry-run"], env)
    assert dry.returncode == 0, dry.stderr
    dd = json.loads(dry.stdout)
    assert dd["agent"] == "claude" and dd["dry_run"] is True
    assert dd["candidate_count"] == 1
    assert dd["candidates"][0]["session_id"] == CLAUDE_SID
    assert not (vault / "manifest.jsonl").exists()

    proc = run_cli(["capture", "--agent", "claude", "--apply"], env)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["captured"] and out["errors"] == []
    assert len(out["captured"]) == 1
    cap = out["captured"][0]
    assert cap["rows"] == 2
    assert re.fullmatch(r"[0-9a-f]{64}", cap["sha256"])
    assert cap["blob_path"].startswith("blobs/claude/"), cap["blob_path"]
    blob = vault / cap["blob_path"]
    assert blob.exists()
    assert hashlib.sha256(blob.read_bytes()).hexdigest() == cap["sha256"]
    turn, keys = _first_blob_turn(blob)
    assert keys == sorted(TURN_KEYS)
    assert turn["role"] == "user" and turn["content"] == "hola desde claude fixture"

    manifest = [json.loads(l) for l in (vault / "manifest.jsonl").read_text().splitlines() if l.strip()]
    row = [r for r in manifest if r["agent"] == "claude"][-1]
    assert row["session_id"] == CLAUDE_SID
    assert row["rows"] == 2
    assert re.fullmatch(r"[0-9a-f]{64}", row["sha256"])
    assert row["sha256"] == hashlib.sha256(blob.read_bytes()).hexdigest()

    # Re-apply is idempotent: same blob -> "already", no new manifest row.
    again = run_cli(["capture", "--agent", "claude", "--apply"], env)
    assert again.returncode == 0
    ao = json.loads(again.stdout)
    assert ao["already"] == [CLAUDE_SID] and ao["captured"] == []
    assert len([l for l in (vault / "manifest.jsonl").read_text().splitlines() if l.strip()]) == 1


def test_codex_capture_dry_run_and_apply_cli(tmp_path: Path):
    codex_root = tmp_path / "codex-sessions"
    write_codex_fixture(codex_root)
    vault = tmp_path / "vault"
    env = {"SRVAULT_HOME": str(vault), "SRVAULT_CODEX_SESSIONS": str(codex_root)}

    dry = run_cli(["capture", "--agent", "codex", "--dry-run"], env)
    assert dry.returncode == 0, dry.stderr
    dd = json.loads(dry.stdout)
    assert dd["agent"] == "codex" and dd["dry_run"] is True
    assert dd["candidate_count"] == 1
    assert dd["candidates"][0]["session_id"] == "99999999-8888-7777-6666-555555555555"
    assert not (vault / "manifest.jsonl").exists()

    proc = run_cli(["capture", "--agent", "codex", "--apply"], env)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["captured"] and out["errors"] == []
    cap = out["captured"][0]
    assert cap["rows"] == 2
    assert re.fullmatch(r"[0-9a-f]{64}", cap["sha256"])
    assert cap["blob_path"].startswith("blobs/codex/"), cap["blob_path"]
    assert "2026" in cap["blob_path"]
    blob = vault / cap["blob_path"]
    assert blob.exists()
    assert hashlib.sha256(blob.read_bytes()).hexdigest() == cap["sha256"]
    turn, keys = _first_blob_turn(blob)
    assert keys == sorted(TURN_KEYS)
    assert turn["content"] == "primera pregunta codex"
    plain = zstd_decompress(blob.read_bytes()).decode("utf-8")
    assert "segunda respuesta codex" in plain

    manifest = [json.loads(l) for l in (vault / "manifest.jsonl").read_text().splitlines() if l.strip()]
    row = [r for r in manifest if r["agent"] == "codex"][-1]
    assert row["session_id"] == "99999999-8888-7777-6666-555555555555"
    assert row["rows"] == 2 and row["agent"] == "codex"
    assert re.fullmatch(r"[0-9a-f]{64}", row["sha256"])
