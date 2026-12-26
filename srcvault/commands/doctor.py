"""srcvault doctor - size, FTS legacy, admission blobs, sessions, messages."""

from __future__ import annotations

import argparse
import json

from ..adapters.hermes import doctor_data
from ..common import profile_db_path


def add_parser(subparsers):
    p = subparsers.add_parser(
        "doctor",
        help="Inspect a profile state.db: size, legacy FTS, admission blobs, sessions, messages.",
    )
    p.add_argument("--agent", default="hermes", help="agent adapter (default: hermes)")
    p.add_argument("--profile", default="root", help="Hermes profile name (default: root)")
    p.add_argument("--db", default=None, help="explicit state.db path (overrides profile)")
    p.set_defaults(func=run)
    return p


def run(args: argparse.Namespace) -> int:
    db = args.db if args.db else profile_db_path(args.profile)
    try:
        data = doctor_data(profile=args.profile, agent=args.agent, db_path=db)
    except FileNotFoundError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 1
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False))
    return 0
