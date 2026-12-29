"""Command dispatcher for the loot CLI."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path


COMMANDS = {
    "db": Path("scripts") / "get_steamdb_ids.py",
    "steam": Path("scripts") / "scrape_steam.py",
    "validate": Path("scripts") / "validate_steam_data.py",
}


def _print_usage(error: bool = False) -> None:
    print(
        "Usage: loot <command> [arguments]\n\n"
        "Commands:\n"
        "  db       Get Steam app IDs from a copied SteamDB request\n"
        "  steam    Scrape Steam game information for app IDs\n"
        "  validate Check or repair the generated Steam data files",
        file=sys.stderr if error else sys.stdout,
    )


def main() -> int:
    args = sys.argv[1:]
    if not args:
        _print_usage(error=True)
        return 2
    if args[0] in ("-h", "--help"):
        _print_usage()
        return 0

    command = args[0]
    script_path = COMMANDS.get(command)
    if script_path is None:
        print(f"loot: unknown command {command!r}", file=sys.stderr)
        _print_usage(error=True)
        return 2

    project_root = Path(__file__).resolve().parents[2]
    script = project_root / script_path
    if not script.is_file():
        print(f"loot: could not find command script: {script}", file=sys.stderr)
        return 1

    return subprocess.run([sys.executable, str(script), *args[1:]], check=False).returncode
