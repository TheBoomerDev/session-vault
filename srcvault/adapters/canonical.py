"""Canonical turn shape shared by every agent adapter (hermes, claude, codex).

The shape is frozen to the one Hermes already writes via common.iter_turns:
{role, content, turn, timestamp, tool_name, message_id}.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

TURN_KEYS = ("role", "content", "turn", "timestamp", "tool_name", "message_id")


def parse_timestamp(value: Any) -> float:
    """Best-effort epoch seconds from ISO-8601 string, number or None."""
    if value is None:
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return 0.0
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        try:
            return float(text)
        except ValueError:
            return 0.0


def message_text(content: Any) -> str:
    """Flatten a message content (str or list of blocks) to plain text."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                btype = block.get("type")
                if btype in ("text", "input_text", "output_text"):
                    text = block.get("text")
                    if isinstance(text, str) and text:
                        parts.append(text)
        return "\n".join(parts)
    if isinstance(content, dict):
        text = content.get("text")
        return text if isinstance(text, str) else ""
    return str(content)


def canonical_turn(
    turn: int,
    role: Any,
    content: Any,
    timestamp: Any,
    tool_name: Any = None,
    message_id: Any = None,
) -> dict[str, Any]:
    """Build one canonical turn dict (same keys/types as Hermes iter_turns)."""
    mid = int(message_id) if message_id is not None else int(turn)
    return {
        "turn": int(turn),
        "role": role if isinstance(role, str) else ("" if role is None else str(role)),
        "content": content if isinstance(content, str) else message_text(content),
        "tool_name": tool_name if tool_name is None else str(tool_name),
        "timestamp": parse_timestamp(timestamp),
        "message_id": mid,
    }


def normalize_turn(obj: dict[str, Any]) -> dict[str, Any]:
    """Re-shape an already-built turn dict to the canonical key set."""
    return canonical_turn(
        turn=int(obj.get("turn", 0)),
        role=obj.get("role", ""),
        content=obj.get("content", ""),
        timestamp=obj.get("timestamp", 0.0),
        tool_name=obj.get("tool_name"),
        message_id=obj.get("message_id"),
    )
