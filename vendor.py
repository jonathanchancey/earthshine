"""Copies the files this project takes from albedo, unmodified, and records where
they came from.

    python vendor.py ~/src/albedo            # the checkout's HEAD
    python vendor.py ~/src/albedo <revision>
"""

import hashlib
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).parent
SOURCE = ROOT / "earthshine" / "albedo" / "source.json"
UPSTREAM = "https://tangled.org/okami.mom/albedo"
SERVICES = "python/runtime/services"
FILES = {
    "LICENSE": "LICENSE",
    "AUTHORS.md": "earthshine/albedo/AUTHORS.md",
    f"{SERVICES}/albedo_discord.py": "earthshine/albedo/albedo_discord.py",
    f"{SERVICES}/albedo_proxy.py": "earthshine/albedo/albedo_proxy.py",
    f"{SERVICES}/albedo_proxy_http.py": "earthshine/albedo/albedo_proxy_http.py",
    f"{SERVICES}/albedo_ws.py": "earthshine/albedo/albedo_ws.py",
    "e2e/scenario_support/discord_fake_support.py": (
        "tests/albedo/discord_fake_support.py"
    ),
    "test/wait.py": "tests/albedo/wait.py",
}


def git(checkout: Path, *arguments: str) -> bytes:
    command = ["git", "-C", str(checkout), *arguments]
    return subprocess.run(command, check=True, capture_output=True).stdout  # noqa: S603


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> None:
    checkout = Path(sys.argv[1]).expanduser()
    revision = sys.argv[2] if len(sys.argv) > 2 else "HEAD"
    commit = git(checkout, "rev-parse", f"{revision}^{{commit}}").decode().strip()
    for theirs, ours in FILES.items():
        target = ROOT / ours
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(git(checkout, "show", f"{commit}:{theirs}"))
    files = {ours: digest(ROOT / ours) for ours in FILES.values()}
    record = {"upstream": UPSTREAM, "commit": commit, "sha256": files}
    SOURCE.write_text(json.dumps(record, indent=2) + "\n")


if __name__ == "__main__":
    main()
