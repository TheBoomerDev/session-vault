"""srcvault restore - re-inject a verified vault blob into a state.db."""

from __future__ import annotations

import argparse
import json

from ..common import profile_db_path
from ..restore import run_restore
from ..verify import BlobVerifyError


def add_parser(subparsers):
    p = subparsers.add_parser(
        "restore",
        help="Re-inject a verified archived session into a state.db (refuses if already present).",
    )
    p.add_argument("session_id", help="session id present as a capture row in the manifest")
    p.add_argument("--agent", default="hermes", help="agent adapter (default: hermes)")
    p.add_argument("--profile", default="root", help="Hermes profile name (default: root)")
    p.add_argument("--db", default=None, help="explicit state.db path (overrides profile)")
    p.set_defaults(func=run)
    return p


def run(args: argparse.Namespace) -> int:
    db = args.db if args.db else profile_db_path(args.profile)
    try:
        result = run_restore(
            session_id=args.session_id,
            agent=args.agent,
            profile=args.profile,
            db_path=db,
        )
    except FileNotFoundError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 1
    except (LookupError, BlobVerifyError, ValueError) as exc:
        print(json.dumps({"error": str(exc), "session_id": args.session_id}, ensure_ascii=False))
        return 1
    except RuntimeError as exc:
        print(json.dumps({"error": str(exc), "session_id": args.session_id}, ensure_ascii=False))
        return 1
    print(json.dumps(result, indent=2, sort_keys=True, ensure_ascii=False))
    return 0
