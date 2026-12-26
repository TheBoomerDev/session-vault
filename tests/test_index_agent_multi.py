"""Multi-agent index/search/show tests over synthetic Hermes/Claude/Codex blobs.

Own fixtures in a temporary vault (no ~/.session-vault, no state.db):
manifest.jsonl rows + .jsonl.zst blobs whose turns use the canonical shape
{turn, role, content, tool_name, timestamp, message_id}.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from srcvault.common import canonical_json, zstd_compress  # noqa: E402

PHRASE = "faro de bitacora"
FROZEN_NOW = 1798205182.0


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


def make_turn(idx: int, role: str, content: str, ts: float, tool_name=None) -> dict:
    return {
        "turn": idx,
        "role": role,
        "content": content,
        "tool_name": tool_name,
        "timestamp": float(ts),
        "message_id": idx,
    }


def write_session(
    vault_home: Path,
    agent: str,
    session_id: str,
    turns: list[dict],
    source: str | None = None,
) -> dict:
    payload = ("\n".join(canonical_json(t) for t in turns) + "\n").encode("utf-8")
    zdata = zstd_compress(payload)
    rel = f"blobs/{agent}/2026/{session_id}.jsonl.zst"
    blob = vault_home / rel
    blob.parent.mkdir(parents=True, exist_ok=True)
    blob.write_bytes(zdata)
    row = {
        "session_id": session_id,
        "agent": agent,
        "profile": "" if agent != "hermes" else "video",
        "source": source or agent,
        "tier": "T1",
        "sha256": hashlib.sha256(zdata).hexdigest(),
        "bytes": len(zdata),
        "rows": len(turns),
        "blob_path": rel,
        "pinned": 0,
        "captured_at": int(FROZEN_NOW),
    }
    with (vault_home / "manifest.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(canonical_json(row) + "\n")
    return row


def init_vault(tmp_path: Path) -> dict:
    vault_home = tmp_path / "vault"
    vault_home.mkdir(parents=True, exist_ok=True)
    env = {
        "SRVAULT_HOME": str(vault_home),
        "SRVAULT_HERMES_HOME": str(tmp_path / "hermes"),
    }
    return {
        "vault_home": vault_home,
        "env": env,
        "index_db": vault_home / "index.sqlite",
    }


def q(db: Path, sql: str, params=()):
    conn = sqlite3.connect(str(db))
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def agents_in_db(db: Path) -> set[str]:
    return {r[0] for r in q(db, "SELECT DISTINCT agent FROM vault_sessions")}


def test_index_three_agents_incremental_over_v2_hermes_only(tmp_path):
    fx = init_vault(tmp_path)
    vault_home, env, db = fx["vault_home"], fx["env"], fx["index_db"]

    # Pre-existing v2 index with only hermes (the real-world starting state).
    write_session(
        vault_home,
        "hermes",
        "hermes-s1",
        [
            make_turn(0, "user", "pregunta hermes inicial", 1798200000.0),
            make_turn(1, "assistant", "respuesta hermes inicial", 1798200001.0),
        ],
    )
    first = run_cli(["index"], env)
    assert first.returncode == 0, first.stderr + first.stdout
    first_data = json.loads(first.stdout)
    assert first_data["sessions_indexed"] == 1
    assert first_data["schema_version"] == "2"
    assert q(db, "SELECT value FROM meta WHERE key = 'schema_version'") == [("2",)]
    assert agents_in_db(db) == {"hermes"}

    # New claude + codex blobs arrive in the manifest after the v2 index exists.
    write_session(
        vault_home,
        "claude",
        "claude-s1",
        [
            make_turn(0, "user", f"{PHRASE} desde claude", 1798200010.0),
            make_turn(1, "assistant", "respuesta claude", 1798200011.0),
        ],
        source="claude",
    )
    write_session(
        vault_home,
        "codex",
        "codex-s1",
        [
            make_turn(0, "user", f"{PHRASE} desde codex", 1798200020.0),
            make_turn(1, "assistant", "respuesta codex", 1798200021.0),
        ],
        source="codex",
    )

    # Dry-run on the existing v2 index: only the 2 new agents would be indexed.
    dry = run_cli(["index", "--dry-run"], env)
    assert dry.returncode == 0, dry.stderr + dry.stdout
    dry_data = json.loads(dry.stdout)
    assert dry_data["dry"] is True
    assert dry_data["sessions_would_index"] == 2
    assert dry_data["sessions_skipped"] == 1
    assert sorted(dry_data["sessions_to_index"]) == ["claude-s1", "codex-s1"]
    assert agents_in_db(db) == {"hermes"}

    # Incremental index over the same v2 db keeps hermes and adds claude/codex.
    second = run_cli(["index"], env)
    assert second.returncode == 0, second.stderr + second.stdout
    second_data = json.loads(second.stdout)
    assert second_data["sessions_indexed"] == 2
    assert second_data["sessions_skipped"] == 1
    assert second_data["migrated"] is False
    assert second_data["errors"] == []
    assert sorted(second_data["indexed"]) == ["claude-s1", "codex-s1"]
    assert q(db, "SELECT value FROM meta WHERE key = 'schema_version'") == [("2",)]
    assert agents_in_db(db) == {"hermes", "claude", "codex"}
    assert sorted(r[0] for r in q(db, "SELECT session_id FROM vault_sessions")) == [
        "claude-s1",
        "codex-s1",
        "hermes-s1",
    ]
    assert q(db, "SELECT COUNT(*) FROM vault_turns")[0][0] == 6
    assert q(db, "SELECT COUNT(*) FROM vault_fts")[0][0] == 6

    # Re-run is a no-op for all three agents.
    third = run_cli(["index"], env)
    assert third.returncode == 0, third.stderr + third.stdout
    third_data = json.loads(third.stdout)
    assert third_data["sessions_indexed"] == 0
    assert third_data["sessions_skipped"] == 3


def test_search_multiagent_unfiltered_and_agent_filters_with_cli(tmp_path):
    fx = init_vault(tmp_path)
    vault_home, env, db = fx["vault_home"], fx["env"], fx["index_db"]

    # Hermes dominates bm25: many turns with the phrase repeated.
    hermes_turns = [
        make_turn(i, "user" if i % 2 == 0 else "assistant", f"{PHRASE} {PHRASE} hermes {i}", 1798200000.0 + i)
        for i in range(30)
    ]
    write_session(vault_home, "hermes", "hermes-h1", hermes_turns)
    write_session(
        vault_home,
        "claude",
        "claude-c1",
        [
            make_turn(0, "user", f"nota claude {PHRASE}", 1798200100.0),
            make_turn(1, "assistant", "respuesta claude", 1798200101.0),
        ],
        source="claude",
    )
    write_session(
        vault_home,
        "codex",
        "codex-x1",
        [
            make_turn(0, "user", "nota codex sin coincidencia", 1798200200.0),
            make_turn(1, "assistant", f"respuesta codex {PHRASE}", 1798200201.0),
        ],
        source="codex",
    )
    idx = run_cli(["index"], env)
    assert idx.returncode == 0, idx.stderr + idx.stdout
    assert json.loads(idx.stdout)["sessions_indexed"] == 3

    # Unfiltered search: top-20 would be all hermes by bm25, diversity keeps
    # claude and codex represented in the same response.
    plain = run_cli(["search", PHRASE], env)
    assert plain.returncode == 0, plain.stderr + plain.stdout
    base = json.loads(plain.stdout)
    agents = {h["agent"] for h in base["hits"]}
    assert {"claude", "codex"} <= agents, agents
    assert len(agents) >= 2
    assert base["count"] == len(base["hits"]) == 20
    for h in base["hits"]:
        assert {"agent", "session_id", "turn"} <= set(h)
        assert h["agent"] in {"hermes", "claude", "codex"}
    assert [h["rank"] for h in base["hits"]] == sorted(h["rank"] for h in base["hits"])
    assert any(h["agent"] == "claude" and h["session_id"] == "claude-c1" and h["turn"] == 0 for h in base["hits"])
    assert any(h["agent"] == "codex" and h["session_id"] == "codex-x1" and h["turn"] == 1 for h in base["hits"])

    # --agent claude / --agent codex filter strictly (CLI).
    claude_proc = run_cli(["search", PHRASE, "--agent", "claude"], env)
    assert claude_proc.returncode == 0, claude_proc.stderr
    claude_hits = json.loads(claude_proc.stdout)["hits"]
    assert claude_hits and all(h["agent"] == "claude" and h["session_id"] == "claude-c1" for h in claude_hits)
    codex_proc = run_cli(["search", PHRASE, "--agent", "codex"], env)
    assert codex_proc.returncode == 0, codex_proc.stderr
    codex_hits = json.loads(codex_proc.stdout)["hits"]
    assert codex_hits and all(h["agent"] == "codex" and h["session_id"] == "codex-x1" for h in codex_hits)
    assert any(h["turn"] == 1 for h in codex_hits)

    # limit=1 still returns exactly one hit; limit=100 stays rank-ordered.
    one = json.loads(run_cli(["search", PHRASE, "--limit", "1"], env).stdout)
    assert one["count"] == 1 and len(one["hits"]) == 1
    many = json.loads(run_cli(["search", PHRASE, "--limit", "100"], env).stdout)["hits"]
    assert [h["rank"] for h in many] == sorted(h["rank"] for h in many)
    assert {h["agent"] for h in many} >= {"hermes", "claude", "codex"}

    # Query matching only hermes returns hermes only (no invented agent hit).
    only_hermes = json.loads(run_cli(["search", "hermes 7"], env).stdout)
    assert only_hermes["count"] >= 1
    assert all(h["agent"] == "hermes" for h in only_hermes["hits"])


def test_show_claude_and_codex_sessions_expose_agent(tmp_path):
    fx = init_vault(tmp_path)
    vault_home, env = fx["vault_home"], fx["env"]

    claude_turns = [
        make_turn(0, "user", f"{PHRASE} turno claude 0", 1798200010.0),
        make_turn(1, "assistant", "turno claude 1", 1798200011.0),
    ]
    codex_turns = [
        make_turn(0, "user", "turno codex 0", 1798200020.0),
        make_turn(1, "assistant", f"{PHRASE} turno codex 1", 1798200021.0),
    ]
    write_session(vault_home, "claude", "claude-s1", claude_turns, source="claude")
    write_session(vault_home, "codex", "codex-s1", codex_turns, source="codex")
    idx = run_cli(["index"], env)
    assert idx.returncode == 0, idx.stderr + idx.stdout

    for sid, agent, turns in (
        ("claude-s1", "claude", claude_turns),
        ("codex-s1", "codex", codex_turns),
    ):
        full = run_cli(["show", sid], env)
        assert full.returncode == 0, full.stderr + full.stdout
        data = json.loads(full.stdout)
        assert data["session"]["session_id"] == sid
        assert data["session"]["agent"] == agent
        assert data["turn_count"] == 2
        assert [t["turn"] for t in data["turns"]] == [0, 1]
        assert [t["content"] for t in data["turns"]] == [t["content"] for t in turns]
        assert [t["role"] for t in data["turns"]] == [t["role"] for t in turns]

        one = run_cli(["show", sid, "--turn", "1"], env)
        assert one.returncode == 0, one.stderr + one.stdout
        one_data = json.loads(one.stdout)
        assert one_data["session"]["agent"] == agent
        assert one_data["turn"]["turn"] == 1
        assert one_data["turn"]["content"] == turns[1]["content"]
