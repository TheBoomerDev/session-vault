"""srcvault show - read one indexed session (metadata + turns) or a single turn."""

from __future__ import annotations

import argparse
import json

from ..index import IndexMissing, run_show


def add_parser(subparsers):
    p = subparsers.add_parser(
        "show",
        help="Show an indexed session (all turns) or one turn with --turn N (0-based, as in the blob).",
    )
    p.add_argument("session_id", help="session id present in the vault index")
    p.add_argument("--turn", type=int, default=None, help="only this turn (0-based)")
    p.add_argument("--json", action="store_true", help="JSON output (always JSON; kept for compatibility)")
    p.set_defaults(func=run)
    return p


def run(args: argparse.Namespace) -> int:
    try:
        result = run_show(args.session_id, turn=args.turn)
    except IndexMissing as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 1
    except LookupError as exc:
        print(json.dumps({"error": str(exc), "session_id": args.session_id, "turn": args.turn}, ensure_ascii=False))
        return 1
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps(result, indent=2, sort_keys=True, ensure_ascii=False))
    return 0
