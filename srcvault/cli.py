"""CLI with auto-discovery of srcvault/commands/<mod>.py."""

from __future__ import annotations

import argparse
import importlib
import pkgutil
import sys
from types import ModuleType

import srcvault.commands as commands_pkg


def discover_commands() -> list[ModuleType]:
    """Import every srcvault/commands/<mod>.py not starting with '_'."""
    mods: list[ModuleType] = []
    for info in pkgutil.iter_modules(commands_pkg.__path__):
        if info.name.startswith("_"):
            continue
        mod = importlib.import_module(f"{commands_pkg.__name__}.{info.name}")
        if hasattr(mod, "add_parser"):
            mods.append(mod)
    return mods


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="srcvault",
        description="Agnostic session archive + own FTS index (state.db out of the hot path).",
    )
    parser.add_argument("--version", action="version", version="srcvault 0.1.0")
    subparsers = parser.add_subparsers(dest="command", metavar="<command>")
    for mod in discover_commands():
        mod.add_parser(subparsers)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    func = getattr(args, "func", None)
    if func is None:
        parser.print_help()
        return 2
    return int(func(args))


if __name__ == "__main__":
    sys.exit(main())
