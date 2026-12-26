"""srcvault index - build/refresh the FTS5 index from vault blobs."""

from __future__ import annotations

import argparse
import json

from ..index import ManifestMissing, run_index


def add_parser(subparsers):
    p = subparsers.add_parser(
        "index",
        help="Build/refresh <vault>/index.sqlite (FTS5) from manifest blobs (never touches state.db).",
    )
    p.add_argument("--agent", default=None, help="only index manifest rows of this agent")
    p.add_argument("--profile", default=None, help="only index manifest rows of this profile")
    p.add_argument("--rebuild", action="store_true", help="drop indexed rows and reindex everything")
    p.add_argument("--dry-run", action="store_true", help="list what would be indexed; write nothing")
    p.set_defaults(func=run)
    return p


def run(args: argparse.Namespace) -> int:
    try:
        result = run_index(
            agent=args.agent,
            profile=args.profile,
            rebuild=args.rebuild,
            dry=args.dry_run,
        )
    except ManifestMissing as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 1
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps(result, indent=2, sort_keys=True, ensure_ascii=False))
    return 0
