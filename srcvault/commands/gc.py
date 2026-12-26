"""srcvault gc - prune state.db sessions already verified in the vault."""

from __future__ import annotations

import argparse
import json

from ..common import profile_db_path
from ..gc import run_gc


def add_parser(subparsers):
    p = subparsers.add_parser(
        "gc",
        help="Delete state.db sessions that have a verified vault blob (dry-run by default).",
    )
    p.add_argument("--agent", default="hermes", help="agent adapter (default: hermes)")
    p.add_argument("--profile", default="root", help="Hermes profile name (default: root)")
    p.add_argument("--db", default=None, help="explicit state.db path (overrides profile)")
    p.add_argument("--apply", action="store_true", help="delete verified sessions (default: dry-run)")
    p.add_argument("--dry-run", action="store_true", help="list candidates, write nothing (default)")
    p.set_defaults(func=run)
    return p


def run(args: argparse.Namespace) -> int:
    if args.apply and args.dry_run:
        print(json.dumps({"error": "--dry-run and --apply are mutually exclusive"}))
        return 2
    db = args.db if args.db else profile_db_path(args.profile)
    try:
        result = run_gc(
            agent=args.agent,
            profile=args.profile,
            db_path=db,
            apply=bool(args.apply),
        )
    except FileNotFoundError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 1
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps(result, indent=2, sort_keys=True, ensure_ascii=False))
    return 1 if result.get("errors") else 0
