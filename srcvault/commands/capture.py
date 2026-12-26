"""srcvault capture - export candidate sessions to compressed vault blobs."""

from __future__ import annotations

import argparse
import json

from ..capture import EXTERNAL_AGENTS, run_capture
from ..common import profile_db_path


def add_parser(subparsers):
    p = subparsers.add_parser(
        "capture",
        help="Export sessions by tier to ~/.session-vault/blobs + manifest.jsonl (read-only on state.db).",
    )
    p.add_argument(
        "--agent",
        default="hermes",
        choices=("hermes", "claude", "codex"),
        help="agent adapter (default: hermes)",
    )
    p.add_argument(
        "--profile",
        default=None,
        help="Hermes profile name (default: root; ignored for claude/codex)",
    )
    p.add_argument("--db", default=None, help="explicit state.db path (overrides profile)")
    p.add_argument("--dry-run", action="store_true", help="list candidates by tier, write nothing (default)")
    p.add_argument("--apply", action="store_true", help="write blobs + manifest rows")
    p.add_argument("--limit", type=int, default=None, help="max sessions to list/capture (claude/codex)")
    p.add_argument("--now", type=float, default=None, help=argparse.SUPPRESS)
    p.set_defaults(func=run)
    return p


def run(args: argparse.Namespace) -> int:
    if args.dry_run and args.apply:
        print(json.dumps({"error": "--dry-run and --apply are mutually exclusive"}))
        return 2
    apply = bool(args.apply)
    try:
        if args.agent in EXTERNAL_AGENTS:
            result = run_capture(
                agent=args.agent,
                apply=apply,
                now=args.now,
                limit=args.limit,
            )
        else:
            profile = args.profile if args.profile else "root"
            db = args.db if args.db else profile_db_path(profile)
            result = run_capture(
                agent=args.agent,
                profile=profile,
                db_path=db,
                apply=apply,
                now=args.now,
            )
    except FileNotFoundError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 1
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps(result, indent=2, sort_keys=True, ensure_ascii=False))
    return 0 if not result.get("errors") else 1
