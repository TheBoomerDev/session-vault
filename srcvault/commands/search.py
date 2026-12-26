"""srcvault search - full-text search over the own FTS5 index."""

from __future__ import annotations

import argparse
import json

from ..index import DEFAULT_LIMIT, IndexMissing, run_search


def add_parser(subparsers):
    p = subparsers.add_parser(
        "search",
        help="Search archived turns in <vault>/index.sqlite (returns session_id + turn).",
    )
    p.add_argument("query", help="phrase to search (treated as an FTS5 phrase, never raw SQL)")
    p.add_argument("--agent", default=None, help="filter by agent")
    p.add_argument("--profile", default=None, help="filter by profile")
    p.add_argument("--source", default=None, help="filter by manifest source (local, oneshot, cron...)")
    p.add_argument("--since", default=None, help="only turns with timestamp >= YYYY-MM-DD or epoch")
    p.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help=f"max hits (default {DEFAULT_LIMIT})")
    p.set_defaults(func=run)
    return p


def run(args: argparse.Namespace) -> int:
    try:
        result = run_search(
            query=args.query,
            agent=args.agent,
            profile=args.profile,
            source=args.source,
            since=args.since,
            limit=args.limit,
        )
    except IndexMissing as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 1
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps(result, indent=2, sort_keys=True, ensure_ascii=False))
    return 0
