"""Tiering policy + blobstore + manifest writes for `srcvault capture`."""

from __future__ import annotations

import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from .adapters import claude as claude_adapter
from .adapters import codex as codex_adapter
from .adapters import hermes as hermes_adapter
from .adapters.canonical import normalize_turn
from .common import (
    append_manifest,
    canonical_json,
    connect_ro,
    iter_turns,
    read_manifest,
    sha256_bytes,
    vault_root,
    zstd_compress,
    zstd_decompress,
)

T0_DAYS = 7.0
HUMAN_SOURCES = {
    "telegram",
    "cli",
    "tui",
    "local",
    "web",
    "webui",
    "api",
    "whatsapp",
    "discord",
    "slack",
    "signal",
}
MACHINE_SOURCES = {"cron", "subagent", "kanban", "oneshot"}
EXTERNAL_AGENTS = ("claude", "codex")


def _activity_ts(row: dict[str, Any]) -> float:
    vals = [
        float(v)
        for v in (row.get("ended_at"), row.get("last_activity_at"), row.get("started_at"))
        if v is not None
    ]
    return max(vals) if vals else 0.0


def classify(row: dict[str, Any], now: Optional[float] = None) -> tuple[str, float]:
    """Return (tier, age_days).

    T0: younger than 7 days (still hot, not archived).
    T1: human sources (or unknown sources) >= 7 days, or pinned / with project_id
        (pinned sessions are always archived before any delete).
    T2: machine sources (cron/subagent/kanban/oneshot) >= 7 days.
    """
    now = time.time() if now is None else now
    age_days = max(0.0, (now - _activity_ts(row)) / 86400.0)
    pinned = bool(row.get("pinned"))
    project_id = row.get("project_id")
    source = (row.get("source") or "").lower()
    if pinned or project_id:
        return "T1", age_days
    if age_days < T0_DAYS:
        return "T0", age_days
    if source in MACHINE_SOURCES:
        return "T2", age_days
    return "T1", age_days


def blob_rel_path(agent: str, profile: str, session_id: str, started_at: float) -> str:
    year = datetime.fromtimestamp(float(started_at or 0), tz=timezone.utc).strftime("%Y")
    parts = ["blobs", agent]
    if profile:
        parts.append(profile)
    parts.extend([year, f"{session_id}.jsonl.zst"])
    return "/".join(parts)


def _write_bytes_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp.{os.getpid()}")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def build_blob(conn, session_id: str) -> tuple[bytes, int]:
    """Return (zst bytes, row count) for a session."""
    lines = [canonical_json(normalize_turn(t)) for t in iter_turns(conn, session_id)]
    payload = ("\n".join(lines) + ("\n" if lines else "")).encode("utf-8")
    return zstd_compress(payload), len(lines)


def build_blob_from_turns(turns: list[dict[str, Any]]) -> tuple[bytes, int]:
    """Return (zst bytes, row count) for turns read from an external agent file."""
    lines = [canonical_json(normalize_turn(t)) for t in turns]
    payload = ("\n".join(lines) + ("\n" if lines else "")).encode("utf-8")
    return zstd_compress(payload), len(lines)


def _external_turns(agent: str, path: str) -> list[dict[str, Any]]:
    if agent == "claude":
        return list(claude_adapter.iter_turns(Path(path)))
    if agent == "codex":
        return list(codex_adapter.iter_turns(Path(path)))
    raise ValueError(f"unsupported agent: {agent}")


def _run_hermes_capture(
    agent: str,
    profile: str,
    db_path: Path,
    apply: bool = False,
    now: Optional[float] = None,
) -> dict[str, Any]:
    """Dry-run or apply capture for one profile. Read-only over state.db."""
    now = time.time() if now is None else now
    sessions = hermes_adapter.list_sessions(db_path)
    tiers: dict[str, list[dict[str, Any]]] = {"T0": [], "T1": [], "T2": []}
    for row in sessions:
        tier, age_days = classify(row, now)
        entry = {
            "session_id": row["id"],
            "source": row["source"],
            "tier": tier,
            "age_days": round(age_days, 2),
            "rows": int(row["rows"]),
            "pinned": int(bool(row["pinned"])),
            "started_at": row["started_at"],
        }
        tiers[tier].append(entry)

    empty = [
        e for t in ("T1", "T2") for e in tiers[t] if e["rows"] == 0
    ]
    candidates = [
        e for t in ("T1", "T2") for e in tiers[t] if e["rows"] > 0
    ]
    candidates.sort(key=lambda e: (e["tier"], e["session_id"]))

    result: dict[str, Any] = {
        "agent": agent,
        "profile": profile,
        "db": str(db_path),
        "dry_run": not apply,
        "now": int(now),
        "tiers": tiers,
        "candidates": candidates,
        "candidate_count": len(candidates),
        "tier_counts": {k: len(v) for k, v in tiers.items()},
        "empty_skipped": [e["session_id"] for e in empty],
        "vault": str(vault_root()),
    }
    if not apply:
        result["captured"] = []
        result["already"] = []
        result["errors"] = []
        return result

    existing = {r.get("session_id"): r for r in read_manifest() if r.get("agent") == agent and r.get("profile") == profile}
    captured: list[dict[str, Any]] = []
    already: list[str] = []
    errors: list[dict[str, str]] = []
    conn = connect_ro(db_path)
    try:
        for e in sorted(candidates, key=lambda x: (x["session_id"], x["started_at"])):
            sid = e["session_id"]
            try:
                zdata, rows = build_blob(conn, sid)
                digest = sha256_bytes(zdata)
                prev = existing.get(sid)
                if prev and prev.get("sha256") == digest and (vault_root() / prev.get("blob_path", "")).exists():
                    already.append(sid)
                    continue
                rel = blob_rel_path(agent, profile, sid, e["started_at"])
                blob_file = vault_root() / rel
                _write_bytes_atomic(blob_file, zdata)
                # Verify from disk: sha256 + decompress + row count.
                disk = blob_file.read_bytes()
                disk_sha = sha256_bytes(disk)
                if disk_sha != digest:
                    raise RuntimeError(f"sha256 mismatch after write: {disk_sha} != {digest}")
                plain = zstd_decompress(disk)
                disk_rows = len([ln for ln in plain.split(b"\n") if ln.strip()])
                if disk_rows != rows:
                    raise RuntimeError(f"row count mismatch: {disk_rows} != {rows}")
                row = {
                    "session_id": sid,
                    "agent": agent,
                    "profile": profile,
                    "source": e["source"],
                    "tier": e["tier"],
                    "sha256": digest,
                    "bytes": len(zdata),
                    "rows": rows,
                    "blob_path": rel,
                    "pinned": int(e["pinned"]),
                    "captured_at": int(time.time()),
                }
                append_manifest(row)
                existing[sid] = row
                captured.append(
                    {
                        "session_id": sid,
                        "source": e["source"],
                        "tier": e["tier"],
                        "sha256": digest,
                        "bytes": len(zdata),
                        "rows": rows,
                        "blob_path": rel,
                    }
                )
            except Exception as exc:  # noqa: BLE001 - per-session receipt
                errors.append({"session_id": sid, "error": str(exc)})
    finally:
        conn.close()

    result["captured"] = captured
    result["already"] = already
    result["errors"] = errors
    result["manifest"] = str(vault_root() / "manifest.jsonl")
    return result


def _external_list_sessions(agent: str) -> list[dict[str, Any]]:
    if agent == "claude":
        return claude_adapter.list_sessions()
    if agent == "codex":
        return codex_adapter.list_sessions()
    raise ValueError(f"unsupported agent: {agent}")


def _run_external_capture(
    agent: str,
    apply: bool = False,
    now: Optional[float] = None,
    limit: Optional[int] = None,
) -> dict[str, Any]:
    """Capture claude/codex transcripts straight from their JSONL files (read-only).

    External agent transcripts are always archive candidates (tier T1); the
    T0/T2 tiering policy belongs to Hermes state.db and is not applied here.
    """
    now = time.time() if now is None else now
    sessions = _external_list_sessions(agent)
    tiers: dict[str, list[dict[str, Any]]] = {"T0": [], "T1": [], "T2": []}
    for row in sessions:
        ended = float(row.get("ended_at") or row.get("started_at") or 0.0)
        age_days = max(0.0, (now - ended) / 86400.0)
        tiers["T1"].append(
            {
                "session_id": row["session_id"],
                "source": row["source"],
                "tier": "T1",
                "age_days": round(age_days, 2),
                "rows": int(row["rows"]),
                "pinned": 0,
                "started_at": row["started_at"],
                "path": row.get("path"),
            }
        )

    empty = [e for e in tiers["T1"] if e["rows"] == 0]
    candidates = sorted(
        [e for e in tiers["T1"] if e["rows"] > 0], key=lambda e: e["session_id"]
    )
    total_candidates = len(candidates)
    if limit is not None and limit >= 0:
        candidates = candidates[: int(limit)]

    result: dict[str, Any] = {
        "agent": agent,
        "profile": "",
        "db": None,
        "dry_run": not apply,
        "now": int(now),
        "tiers": tiers,
        "candidates": candidates,
        "candidate_count": len(candidates),
        "candidates_total": total_candidates,
        "tier_counts": {k: len(v) for k, v in tiers.items()},
        "empty_skipped": [e["session_id"] for e in empty],
        "vault": str(vault_root()),
    }
    if limit is not None:
        result["limit"] = int(limit)
    if not apply:
        result["captured"] = []
        result["already"] = []
        result["errors"] = []
        return result

    profile = ""
    existing = {
        r.get("session_id"): r
        for r in read_manifest()
        if r.get("agent") == agent and (r.get("profile") or "") == profile
    }
    captured: list[dict[str, Any]] = []
    already: list[str] = []
    errors: list[dict[str, str]] = []
    for e in sorted(candidates, key=lambda x: (x["session_id"], x["started_at"])):
        sid = e["session_id"]
        try:
            turns = _external_turns(agent, e.get("path") or "")
            zdata, rows = build_blob_from_turns(turns)
            if rows == 0:
                errors.append({"session_id": sid, "error": "no canonical turns after parse"})
                continue
            digest = sha256_bytes(zdata)
            prev = existing.get(sid)
            if prev and prev.get("sha256") == digest and (vault_root() / prev.get("blob_path", "")).exists():
                already.append(sid)
                continue
            rel = blob_rel_path(agent, profile, sid, e["started_at"])
            blob_file = vault_root() / rel
            _write_bytes_atomic(blob_file, zdata)
            disk = blob_file.read_bytes()
            disk_sha = sha256_bytes(disk)
            if disk_sha != digest:
                raise RuntimeError(f"sha256 mismatch after write: {disk_sha} != {digest}")
            plain = zstd_decompress(disk)
            disk_rows = len([ln for ln in plain.split(b"\n") if ln.strip()])
            if disk_rows != rows:
                raise RuntimeError(f"row count mismatch: {disk_rows} != {rows}")
            row = {
                "session_id": sid,
                "agent": agent,
                "profile": profile,
                "source": e["source"],
                "tier": e["tier"],
                "sha256": digest,
                "bytes": len(zdata),
                "rows": rows,
                "blob_path": rel,
                "pinned": 0,
                "captured_at": int(time.time()),
            }
            append_manifest(row)
            existing[sid] = row
            captured.append(
                {
                    "session_id": sid,
                    "source": e["source"],
                    "tier": e["tier"],
                    "sha256": digest,
                    "bytes": len(zdata),
                    "rows": rows,
                    "blob_path": rel,
                }
            )
        except Exception as exc:  # noqa: BLE001 - per-session receipt
            errors.append({"session_id": sid, "error": str(exc)})

    result["captured"] = captured
    result["already"] = already
    result["errors"] = errors
    result["manifest"] = str(vault_root() / "manifest.jsonl")
    return result


def run_capture(
    agent: str,
    profile: str = "",
    db_path: Optional[Path] = None,
    apply: bool = False,
    now: Optional[float] = None,
    limit: Optional[int] = None,
) -> dict[str, Any]:
    """Dry-run or apply capture. Hermes reads state.db (read-only); claude/codex read their JSONL."""
    if agent == "hermes":
        if db_path is None:
            raise ValueError("hermes capture requires a state.db path (--db or --profile)")
        return _run_hermes_capture(agent, profile, db_path, apply=apply, now=now)
    if agent in EXTERNAL_AGENTS:
        return _run_external_capture(agent, apply=apply, now=now, limit=limit)
    raise ValueError(f"unsupported agent: {agent}")
