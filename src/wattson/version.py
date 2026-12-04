"""Which build this is. The Docker build records the commit and time; other installs only know the version."""

from __future__ import annotations

import json
import re
import sys
from datetime import UTC, datetime
from pathlib import Path

from . import __version__

REPO = "https://github.com/markbac/wattson"
RECORD = Path(__file__).with_name("_build.json")
SHA = re.compile(r"[0-9a-f]{40}")


def commit_of(git: Path) -> str | None:
    """The checked-out commit, read from a .git folder that may hold only HEAD, refs and packed-refs."""
    try:
        head = (git / "HEAD").read_text(encoding="utf-8").strip()
        if head.startswith("ref: "):
            ref = head.removeprefix("ref: ")
            if (git / ref).is_file():
                head = (git / ref).read_text(encoding="utf-8").strip()
            else:
                lines = (git / "packed-refs").read_text(encoding="utf-8").splitlines()
                head = next((x.split()[0] for x in lines if x.endswith(f" {ref}")), "")
    except OSError:
        return None
    return head if SHA.fullmatch(head) else None


def about(record: Path = RECORD) -> dict:
    try:
        build = json.loads(record.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        build = {}
    commit = build.get("commit")
    return {
        "version": __version__,
        "commit": commit[:7] if commit else None,
        "url": f"{REPO}/commit/{commit}" if commit else None,
        "built": build.get("built"),
    }


def short() -> str:
    """Such as 0.2.0 (0bbe3ad)."""
    a = about()
    return f"{a['version']} ({a['commit']})" if a["commit"] else a["version"]


def line() -> str:
    """Such as Wattson 0.2.0 (0bbe3ad), built 2026-12-04 15:40 UTC."""
    built = about()["built"]
    return f"Wattson {short()}" + (f", built {built[:16].replace('T', ' ')} UTC" if built else "")


if __name__ == "__main__":  # python -m wattson.version <.git folder> <file to write>
    built = datetime.now(UTC).isoformat(timespec="seconds")
    Path(sys.argv[2]).write_text(json.dumps({"commit": commit_of(Path(sys.argv[1])), "built": built}), encoding="utf-8")
