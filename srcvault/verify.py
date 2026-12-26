"""Shared verification of a manifest capture row against its vault blob.

verify_row(row, vault=None) validates, in this order:
  * blob_path is a relative path (no absolute, no '..') that resolves inside vault_root
  * the blob file exists
  * byte size on disk == manifest.bytes
  * sha256 on disk == manifest.sha256
  * zstd decompression succeeds
  * every non-empty JSONL line parses as a JSON object
  * number of JSONL rows == manifest.rows

On success it returns the parsed list of turns (dicts). On any mismatch it raises
BlobVerifyError with a human-readable reason. Never writes anything.
"""

from __future__ import annotations

import json
from pathlib import Path, PurePosixPath
from typing import Any, Optional

from .common import sha256_bytes, vault_root as default_vault_root, zstd_decompress


class BlobVerifyError(ValueError):
    """Raised when a manifest row cannot be verified against the vault blob."""


def resolve_blob_path(row: dict[str, Any], vault: Optional[Path | str] = None) -> Path:
    """Resolve manifest.blob_path under vault_root, rejecting escapes."""
    if not isinstance(row, dict):
        raise BlobVerifyError("manifest row is not an object")
    root = Path(vault).expanduser() if vault is not None else default_vault_root()
    rel = row.get("blob_path")
    if not isinstance(rel, str) or not rel.strip():
        raise BlobVerifyError("blob_path missing or not a string")
    if rel.startswith("/") or rel.startswith("~") or "\\" in rel or PurePosixPath(rel).is_absolute():
        raise BlobVerifyError(f"blob_path must be relative (no absolute paths): {rel!r}")
    parts = PurePosixPath(rel).parts
    if not parts or any(p == ".." for p in parts):
        raise BlobVerifyError(f"blob_path contains '..': {rel!r}")
    root_res = root.resolve()
    target = (root / rel).resolve()
    try:
        target.relative_to(root_res)
    except ValueError:
        raise BlobVerifyError(f"blob_path escapes vault_root: {rel!r}") from None
    return target


def verify_row(row: dict[str, Any], vault: Optional[Path | str] = None) -> list[dict]:
    """Verify one capture manifest row; return parsed turns or raise BlobVerifyError."""
    if not isinstance(row, dict):
        raise BlobVerifyError("manifest row is not an object")
    blob_file = resolve_blob_path(row, vault)
    if not blob_file.is_file():
        raise BlobVerifyError(f"blob missing: {row.get('blob_path')}")

    exp_bytes = row.get("bytes")
    if not isinstance(exp_bytes, int) or isinstance(exp_bytes, bool):
        raise BlobVerifyError("manifest bytes missing or not an integer")
    exp_sha = row.get("sha256")
    if not isinstance(exp_sha, str) or not exp_sha:
        raise BlobVerifyError("manifest sha256 missing or not a string")
    exp_rows = row.get("rows")
    if not isinstance(exp_rows, int) or isinstance(exp_rows, bool):
        raise BlobVerifyError("manifest rows missing or not an integer")

    data = blob_file.read_bytes()
    if len(data) != exp_bytes:
        raise BlobVerifyError(f"bytes mismatch: disk={len(data)} manifest={exp_bytes}")
    actual_sha = sha256_bytes(data)
    if actual_sha != exp_sha:
        raise BlobVerifyError(f"sha256 mismatch: disk={actual_sha} manifest={exp_sha}")

    try:
        plain = zstd_decompress(data)
    except Exception as exc:  # noqa: BLE001 - surface as verification failure
        raise BlobVerifyError(f"zstd decompress failed: {exc}") from None
    try:
        text = plain.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BlobVerifyError(f"blob is not valid UTF-8: {exc}") from None

    turns: list[dict] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as exc:
            raise BlobVerifyError(f"invalid JSONL at line {lineno}: {exc}") from None
        if not isinstance(obj, dict):
            raise BlobVerifyError(f"JSONL line {lineno} is not a JSON object")
        turns.append(obj)

    if len(turns) != exp_rows:
        raise BlobVerifyError(f"rows mismatch: blob={len(turns)} manifest={exp_rows}")
    return turns


def verify_row_safe(
    row: dict[str, Any], vault: Optional[Path | str] = None
) -> tuple[Optional[list[dict]], Optional[str]]:
    """Same as verify_row but returns (turns, None) or (None, error_message)."""
    try:
        return verify_row(row, vault), None
    except BlobVerifyError as exc:
        return None, str(exc)
