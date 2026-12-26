"""Tests for srcvault index / search / show (own FTS5 index over vault blobs)."""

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

from srcvault.common import zstd_decompress  # noqa: E402

HERMES_HOME = Path(os.environ.get("SRVAULT_HERMES_HOME") or (Path.home() / ".hermes"))
REAL_VIDEO_DB = HERMES_HOME / "profiles" / "video" / "state.db"

# Host-fixture suite: needs a real Hermes state.db to copy. Anywhere else it skips cleanly.
pytestmark = pytest.mark.skipif(
    not REAL_VIDEO_DB.exists(),
    reason="needs a Hermes state.db fixture (set SRVAULT_HERMES_HOME; default ~/.hermes)",
)
FROZEN_NOW = 1798205182.0
KNOWN_PHRASE = "asimiles el conocimiento y lo conviertas en skills"
ARTE_PHRASE = "dirección de arte"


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
        timeout=180,
    )


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def manifest_rows(vault_home: Path) -> list[dict]:
    path = vault_home / "manifest.jsonl"
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]


def blob_turns(vault_home: Path, row: dict) -> list[dict]:
    plain = zstd_decompress((vault_home / row["blob_path"]).read_bytes())
    return [json.loads(l) for l in plain.decode("utf-8").splitlines() if l.strip()]


def append_manifest(vault_home: Path, row: dict) -> None:
    with (vault_home / "manifest.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n")


def build_fixture(tmp_path: Path, do_index: bool = True) -> dict:
    """Copy real state.db -> tmp, capture --apply into a tmp vault, then index."""
    hermes_home = tmp_path / "hermes"
    db_path = hermes_home / "profiles" / "video" / "state.db"
    copy_db_via_backup(REAL_VIDEO_DB, db_path)
    vault_home = tmp_path / "vault"
    env = {"SRVAULT_HOME": str(vault_home), "SRVAULT_HERMES_HOME": str(hermes_home)}
    db_sha_before = sha256(db_path)

    cap = run_cli(
        ["capture", "--agent", "hermes", "--profile", "video", "--apply", "--now", str(FROZEN_NOW)],
        env,
    )
    assert cap.returncode == 0, cap.stderr + cap.stdout
    captured = json.loads(cap.stdout)
    assert captured["errors"] == []

    out: dict = {
        "hermes_home": hermes_home,
        "db_path": db_path,
        "vault_home": vault_home,
        "env": env,
        "db_sha_before": db_sha_before,
        "captured": captured,
        "manifest": manifest_rows(vault_home),
        "index_db": vault_home / "index.sqlite",
        "index_proc": None,
        "index_data": None,
    }
    if do_index:
        idx = run_cli(["index"], env)
        assert idx.returncode == 0, idx.stderr + idx.stdout
        out["index_proc"] = idx
        out["index_data"] = json.loads(idx.stdout)
    return out


def q(db: Path, sql: str, params: tuple = ()) -> list[tuple]:
    conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
    try:
        return [tuple(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


# (a) frozen schema + counts
def test_index_creates_frozen_schema_and_turns_match_manifest(tmp_path):
    fx = build_fixture(tmp_path)
    db = fx["index_db"]
    assert db.exists()

    names = {r[0] for r in q(db, "SELECT name FROM sqlite_master")}
    assert {"meta", "vault_sessions", "vault_turns", "vault_fts"} <= names
    assert "idx_vault_turns_session" in names

    assert q(db, "SELECT key, value FROM meta WHERE key='schema_version'") == [("schema_version", "2")]

    sess_cols = [r[1] for r in q(db, "PRAGMA table_info(vault_sessions)")]
    assert sess_cols == [
        "session_id", "agent", "profile", "source", "tier", "sha256", "bytes", "rows",
        "blob_path", "pinned", "captured_at", "indexed_at",
    ]
    turn_cols = [r[1] for r in q(db, "PRAGMA table_info(vault_turns)")]
    assert turn_cols == [
        "rowid", "session_id", "turn", "role", "tool_name", "timestamp", "message_id",
    ]
    fts_sql = q(db, "SELECT sql FROM sqlite_master WHERE name='vault_fts'")[0][0]
    assert "fts5" in fts_sql.lower()
    assert "content=''" in fts_sql.replace('"', "'")
    assert "contentless_delete=1" in fts_sql.replace('"', "'")

    manifest = fx["manifest"]
    expected_rows = sum(int(r["rows"]) for r in manifest)
    data = fx["index_data"]
    assert data["dry"] is False
    assert data["turns_indexed"] == expected_rows > 0
    assert data["sessions_indexed"] == len(manifest)
    assert data["errors"] == []
    assert data["db"] == str(db)

    assert q(db, "SELECT COUNT(*) FROM vault_sessions")[0][0] == len(manifest)
    assert q(db, "SELECT COUNT(*) FROM vault_turns")[0][0] == expected_rows
    assert q(db, "SELECT COUNT(*) FROM vault_fts")[0][0] == expected_rows
    sess = q(db, "SELECT session_id, agent, profile, sha256, bytes, rows, blob_path, captured_at FROM vault_sessions")
    by_sid = {r[0]: r for r in sess}
    for row in manifest:
        got = by_sid[row["session_id"]]
        assert got[1:] == ("hermes", "video", row["sha256"], row["bytes"], row["rows"], row["blob_path"], row["captured_at"])
    assert q(db, "SELECT COUNT(*) FROM vault_turns WHERE session_id IS NULL OR turn IS NULL")[0][0] == 0
    assert q(db, "SELECT COUNT(*) FROM (SELECT session_id, turn FROM vault_turns GROUP BY 1,2 HAVING COUNT(*)>1)")[0][0] == 0


# (b) search finds known phrase with right session_id and turn
def test_search_returns_session_id_and_turn_for_known_phrase(tmp_path):
    fx = build_fixture(tmp_path)
    db = fx["index_db"]
    # the phrase is literal content of turn 0 of the biggest archived session
    target = max(fx["manifest"], key=lambda r: int(r["rows"]))
    turns = blob_turns(fx["vault_home"], target)
    assert KNOWN_PHRASE in turns[0]["content"]
    assert turns[0]["turn"] == 0

    proc = run_cli(["search", KNOWN_PHRASE], fx["env"])
    assert proc.returncode == 0, proc.stderr + proc.stdout
    data = json.loads(proc.stdout)
    assert data["query"] == KNOWN_PHRASE
    assert data["count"] == len(data["hits"]) >= 1
    hit = next(h for h in data["hits"] if h["session_id"] == target["session_id"] and h["turn"] == 0)
    assert hit["role"] == turns[0]["role"]
    assert hit["profile"] == "video" and hit["agent"] == "hermes" and hit["source"] == target["source"]
    assert isinstance(hit["snippet"], str) and hit["snippet"]
    assert "[" in hit["snippet"]
    assert hit["timestamp"] == turns[0]["timestamp"]

    # the bare SQL side also answers MATCH through vault_fts -> vault_turns
    n = q(db, "SELECT COUNT(*) FROM vault_fts WHERE vault_fts MATCH ?", ('"Hermes"',))[0][0]
    assert n > 0
    joined = q(
        db,
        "SELECT t.session_id, t.turn FROM vault_fts JOIN vault_turns t ON t.rowid=vault_fts.rowid "
        "WHERE vault_fts MATCH ? ORDER BY t.session_id, t.turn LIMIT 1",
        ('"Hermes"',),
    )
    assert joined and joined[0][0] in {r["session_id"] for r in fx["manifest"]}

    # no results is still exit 0 with count 0
    empty = run_cli(["search", "zzzqqqxxyywwvvtt"], fx["env"])
    assert empty.returncode == 0
    assert json.loads(empty.stdout)["hits"] == []
    assert json.loads(empty.stdout)["count"] == 0


# (c) show <sid> --turn N == exact blob content
def test_show_turn_returns_exact_blob_content(tmp_path):
    fx = build_fixture(tmp_path)
    target = max(fx["manifest"], key=lambda r: int(r["rows"]))
    turns = blob_turns(fx["vault_home"], target)
    sid = target["session_id"]

    for n in (0, 7, len(turns) - 1):
        proc = run_cli(["show", sid, "--turn", str(n)], fx["env"])
        assert proc.returncode == 0, proc.stderr + proc.stdout
        data = json.loads(proc.stdout)
        assert data["turn"]["turn"] == n
        assert data["turn"]["content"] == turns[n]["content"]
        assert data["turn"]["role"] == turns[n]["role"]
        assert data["turn"]["tool_name"] == turns[n]["tool_name"]
        assert data["turn"]["timestamp"] == turns[n]["timestamp"]
        assert data["turn"]["message_id"] == turns[n]["message_id"]
        assert data["session"]["session_id"] == sid
        assert data["session"]["sha256"] == target["sha256"]
        assert data["turn_count"] == len(turns)
        assert "turns" not in data

    full = run_cli(["show", sid, "--json"], fx["env"])
    assert full.returncode == 0, full.stderr + full.stdout
    data = json.loads(full.stdout)
    assert data["session"]["session_id"] == sid
    assert data["turn_count"] == len(turns) == data["session"]["rows"]
    assert [t["turn"] for t in data["turns"]] == list(range(len(turns)))
    assert [t["content"] for t in data["turns"]] == [t["content"] for t in turns]


# (d) idempotent re-run
def test_index_rerun_is_idempotent(tmp_path):
    fx = build_fixture(tmp_path)
    db = fx["index_db"]
    before = (
        q(db, "SELECT COUNT(*) FROM vault_sessions")[0][0],
        q(db, "SELECT COUNT(*) FROM vault_turns")[0][0],
        q(db, "SELECT COUNT(*) FROM vault_fts")[0][0],
    )
    proc = run_cli(["index"], fx["env"])
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["sessions_indexed"] == 0
    assert data["sessions_skipped"] >= len(fx["manifest"]) > 0
    assert data["turns_indexed"] == 0
    assert data["errors"] == []
    after = (
        q(db, "SELECT COUNT(*) FROM vault_sessions")[0][0],
        q(db, "SELECT COUNT(*) FROM vault_turns")[0][0],
        q(db, "SELECT COUNT(*) FROM vault_fts")[0][0],
    )
    assert after == before
    # --rebuild reindexes everything with the same final state
    rb = run_cli(["index", "--rebuild"], fx["env"])
    assert rb.returncode == 0, rb.stderr
    rb_data = json.loads(rb.stdout)
    assert rb_data["sessions_indexed"] == len(fx["manifest"])
    assert rb_data["turns_indexed"] == before[1]
    assert q(db, "SELECT COUNT(*) FROM vault_fts")[0][0] == before[2]
    assert q(db, "SELECT COUNT(*) FROM vault_turns")[0][0] == before[1]


# (e) filters
def test_search_filters_agent_profile_source_since_limit(tmp_path):
    fx = build_fixture(tmp_path)

    oneshot = {r["session_id"] for r in fx["manifest"] if r["source"] == "oneshot"}
    local = {r["session_id"] for r in fx["manifest"] if r["source"] == "local"}
    assert oneshot and local

    base = json.loads(run_cli(["search", ARTE_PHRASE], fx["env"]).stdout)
    assert base["count"] >= 2
    assert {h["session_id"] for h in base["hits"]} & oneshot

    by_source = json.loads(run_cli(["search", ARTE_PHRASE, "--source", "oneshot"], fx["env"]).stdout)
    assert by_source["count"] >= 2
    assert {h["session_id"] for h in by_source["hits"]} <= oneshot
    assert all(h["source"] == "oneshot" for h in by_source["hits"])

    local_src = json.loads(run_cli(["search", ARTE_PHRASE, "--source", "local"], fx["env"]).stdout)
    assert all(h["source"] == "local" for h in local_src["hits"])
    assert not ({h["session_id"] for h in local_src["hits"]} & oneshot)
    assert by_source["count"] + local_src["count"] == base["count"]
    nones = json.loads(run_cli(["search", KNOWN_PHRASE, "--source", "local"], fx["env"]).stdout)
    assert nones["count"] >= 1 and all(h["source"] == "local" for h in nones["hits"])
    assert {h["session_id"] for h in nones["hits"]} <= local

    by_profile = json.loads(run_cli(["search", ARTE_PHRASE, "--profile", "video"], fx["env"]).stdout)
    assert by_profile["count"] == base["count"]
    assert all(h["profile"] == "video" for h in by_profile["hits"])
    other_profile = json.loads(run_cli(["search", ARTE_PHRASE, "--profile", "otro"], fx["env"]).stdout)
    assert other_profile["count"] == 0 and other_profile["hits"] == []

    by_agent = json.loads(run_cli(["search", ARTE_PHRASE, "--agent", "hermes"], fx["env"]).stdout)
    assert by_agent["count"] == base["count"]
    assert all(h["agent"] == "hermes" for h in by_agent["hits"])
    other_agent = json.loads(run_cli(["search", ARTE_PHRASE, "--agent", "otro"], fx["env"]).stdout)
    assert other_agent["count"] == 0

    # --since: epoch 0 keeps everything, far future drops everything, date form parses
    s0 = json.loads(run_cli(["search", ARTE_PHRASE, "--since", "0"], fx["env"]).stdout)
    assert s0["count"] == base["count"]
    s_future = json.loads(run_cli(["search", ARTE_PHRASE, "--since", "4102444800"], fx["env"]).stdout)
    assert s_future["count"] == 0
    s_date_future = json.loads(run_cli(["search", ARTE_PHRASE, "--since", "2100-01-01"], fx["env"]).stdout)
    assert s_date_future["count"] == 0
    s_mid = json.loads(run_cli(["search", ARTE_PHRASE, "--since", "0"], fx["env"]).stdout)
    assert s_mid["filters"]["since"] == 0.0
    bad_since = run_cli(["search", ARTE_PHRASE, "--since", "not-a-date"], fx["env"])
    assert bad_since.returncode != 0 and "error" in json.loads(bad_since.stdout)

    limited = json.loads(run_cli(["search", ARTE_PHRASE, "--limit", "1"], fx["env"]).stdout)
    assert limited["count"] == 1 and len(limited["hits"]) == 1
    top = json.loads(run_cli(["search", ARTE_PHRASE, "--limit", "100"], fx["env"]).stdout)["hits"]
    assert [h["rank"] for h in top] == sorted(h["rank"] for h in top)

    # user text is a phrase, never raw SQL/FTS syntax
    quoted_proc = run_cli(["search", 'que "exige" la regla 7'], fx["env"])
    assert quoted_proc.returncode == 0, quoted_proc.stdout
    quoted = json.loads(quoted_proc.stdout)
    assert quoted["count"] == len(quoted["hits"])  # quotes are escaped, not FTS syntax
    inj = run_cli(["search", "x' OR 1=1 --"], fx["env"])
    assert inj.returncode == 0
    assert json.loads(inj.stdout)["count"] == 0


# (f) missing / corrupt blob -> errors[] and not indexed
def test_index_reports_missing_and_corrupt_blob_without_indexing(tmp_path):
    fx = build_fixture(tmp_path)
    db = fx["index_db"]
    base_turns = q(db, "SELECT COUNT(*) FROM vault_turns")[0][0]
    good = fx["manifest"][0]
    before_sids = {r[0] for r in q(db, "SELECT session_id FROM vault_sessions")}

    missing_sid = "deadbeef" * 8
    corrupt_sid = "feedface" * 8
    append_manifest(
        fx["vault_home"],
        {
            "session_id": missing_sid, "agent": "hermes", "profile": "video", "source": "local",
            "tier": "T1", "sha256": "0" * 64, "bytes": 10, "rows": 1,
            "blob_path": "blobs/hermes/video/2026/does-not-exist.jsonl.zst",
            "pinned": 0, "captured_at": 1798210000,
        },
    )
    append_manifest(
        fx["vault_home"],
        {
            "session_id": corrupt_sid, "agent": "hermes", "profile": "video", "source": "local",
            "tier": "T1", "sha256": "f" * 64, "bytes": good["bytes"], "rows": good["rows"],
            "blob_path": good["blob_path"], "pinned": 0, "captured_at": 1798210000,
        },
    )

    proc = run_cli(["index"], fx["env"])
    assert proc.returncode == 0, proc.stderr + proc.stdout
    data = json.loads(proc.stdout)
    errs = {e["session_id"]: e["error"] for e in data["errors"]}
    assert missing_sid in errs and "blob missing" in errs[missing_sid]
    assert corrupt_sid in errs and "sha256 mismatch" in errs[corrupt_sid]
    assert data["sessions_indexed"] == 0

    after_sids = {r[0] for r in q(db, "SELECT session_id FROM vault_sessions")}
    assert after_sids == before_sids
    assert missing_sid not in after_sids and corrupt_sid not in after_sids
    assert q(db, "SELECT COUNT(*) FROM vault_turns")[0][0] == base_turns
    assert q(db, "SELECT COUNT(*) FROM vault_fts")[0][0] == base_turns
    assert q(db, "SELECT COUNT(*) FROM vault_turns WHERE session_id IN (?, ?)", (missing_sid, corrupt_sid))[0][0] == 0
    # show refuses unknown sessions
    show = run_cli(["show", missing_sid], fx["env"])
    assert show.returncode != 0 and "error" in json.loads(show.stdout)


# (g)+(h) state.db copy untouched, nothing written outside SRVAULT_HOME
def test_db_copy_unchanged_and_no_index_outside_vault(tmp_path):
    home_vault = Path.home() / ".session-vault"
    home_before = sorted(str(p) for p in home_vault.rglob("*")) if home_vault.exists() else None

    fx = build_fixture(tmp_path, do_index=False)
    sid = max(fx["manifest"], key=lambda r: int(r["rows"]))["session_id"]
    assert sha256(fx["db_path"]) == fx["db_sha_before"]

    idx = run_cli(["index"], fx["env"])
    assert idx.returncode == 0, idx.stderr
    assert sha256(fx["db_path"]) == fx["db_sha_before"]

    srch = run_cli(["search", KNOWN_PHRASE], fx["env"])
    assert srch.returncode == 0, srch.stderr
    assert sha256(fx["db_path"]) == fx["db_sha_before"]

    show = run_cli(["show", sid, "--turn", "0"], fx["env"])
    assert show.returncode == 0, show.stderr
    assert sha256(fx["db_path"]) == fx["db_sha_before"]

    # no index.sqlite (or stray tmp files) outside the tmp vault
    assert not (fx["hermes_home"] / "index.sqlite").exists()
    assert not (fx["db_path"].parent / "index.sqlite").exists()
    assert not (REPO_ROOT / "index.sqlite").exists()
    assert not (fx["hermes_home"] / "profiles" / "video" / "index.sqlite").exists()
    assert sorted(p.name for p in fx["vault_home"].iterdir()) == ["blobs", "index.sqlite", "manifest.jsonl"]
    assert not list(fx["vault_home"].glob("*.tmp.*"))
    assert not list(fx["vault_home"].glob("index.sqlite-journal"))
    home_after = sorted(str(p) for p in home_vault.rglob("*")) if home_vault.exists() else None
    assert home_after == home_before, "index/search/show must never touch ~/.session-vault"


# dry-run and error paths
def test_index_dry_run_writes_nothing(tmp_path):
    fx = build_fixture(tmp_path, do_index=False)
    db = fx["index_db"]
    assert not db.exists()
    proc = run_cli(["index", "--dry-run"], fx["env"])
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["dry"] is True
    assert data["sessions_indexed"] == 0 and data["turns_indexed"] == 0
    assert data["sessions_would_index"] == len(fx["manifest"])
    assert data["turns_would_index"] == sum(int(r["rows"]) for r in fx["manifest"])
    assert data["sessions_skipped"] == 0
    assert not db.exists()
    assert not (fx["vault_home"] / "index.sqlite-journal").exists()


def test_index_requires_manifest_and_search_requires_index(tmp_path):
    hermes_home = tmp_path / "hermes"
    vault_home = tmp_path / "vault"
    env = {"SRVAULT_HOME": str(vault_home), "SRVAULT_HERMES_HOME": str(hermes_home)}
    vault_home.mkdir(parents=True)

    no_manifest = run_cli(["index"], env)
    assert no_manifest.returncode != 0
    assert "manifest" in json.loads(no_manifest.stdout)["error"]
    assert not (vault_home / "index.sqlite").exists()

    no_index = run_cli(["search", "hola"], env)
    assert no_index.returncode != 0
    assert "run: srcvault index" in json.loads(no_index.stdout)["error"]
    assert not (vault_home / "index.sqlite").exists()

    no_db_show = run_cli(["show", "whatever"], env)
    assert no_db_show.returncode != 0
    assert "run: srcvault index" in json.loads(no_db_show.stdout)["error"]

    # index on an empty manifest (file present) is a valid no-op
    (vault_home / "manifest.jsonl").write_text("", encoding="utf-8")
    empty = run_cli(["index"], env)
    assert empty.returncode == 0, empty.stderr
    ed = json.loads(empty.stdout)
    assert ed["sessions_indexed"] == 0 and ed["sessions_skipped"] == 0 and ed["errors"] == []
    assert (vault_home / "index.sqlite").exists()
    assert json.loads(run_cli(["search", "hola"], env).stdout)["count"] == 0
    missing_show = run_cli(["show", "no-such-session"], env)
    assert missing_show.returncode != 0 and "session not found" in json.loads(missing_show.stdout)["error"]


def test_show_unknown_turn_fails_and_index_filters_work(tmp_path):
    fx = build_fixture(tmp_path)
    target = max(fx["manifest"], key=lambda r: int(r["rows"]))
    sid = target["session_id"]
    bad_turn = run_cli(["show", sid, "--turn", str(int(target["rows"]) + 5)], fx["env"])
    assert bad_turn.returncode != 0
    assert "turn not found" in json.loads(bad_turn.stdout)["error"]
    neg = run_cli(["show", sid, "--turn", "-1"], fx["env"])
    assert neg.returncode != 0

    # --profile/--agent on index select only matching manifest rows
    only = run_cli(["index", "--agent", "hermes", "--profile", "otro"], fx["env"])
    assert only.returncode == 0
    assert json.loads(only.stdout)["sessions_indexed"] == 0
    assert json.loads(only.stdout)["sessions_skipped"] == 0
    other_agent = run_cli(["index", "--agent", "codex"], fx["env"])
    assert other_agent.returncode == 0
    assert json.loads(other_agent.stdout)["sessions_indexed"] == 0
