"""A nightly copy of everything Wattson has recorded, checked by reading it back.

It lives beside the data, so on its own it protects against mistakes and damage, not a broken disk. Whatever copies it
to another machine should leave ``copied.json`` next to it, and Wattson will say if those copies stop.
"""

from __future__ import annotations

import json
import logging
import re
import tarfile
from datetime import datetime, timedelta, tzinfo
from pathlib import Path

log = logging.getLogger(__name__)
AFTER = 3  # local hour
DAILY, MONTHLY = 14, 12
NAME = re.compile(r"wattson-(\d{4}-\d{2})-(\d{2})\.tar\.gz")
COPY_STALE = timedelta(days=3)


class BackupError(RuntimeError):
    pass


def _contents(state_dir: Path) -> list[Path]:
    return sorted([*state_dir.glob("*.json"), *(state_dir / "days").glob("*.json")])


def make(state_dir: Path, now: datetime, tz: tzinfo) -> Path | None:
    """Today's backup, unless it is there already or it is too early. Raises BackupError if it can't be read back."""
    local = now.astimezone(tz)
    folder = state_dir / "backups"
    path = folder / f"wattson-{local:%Y-%m-%d}.tar.gz"
    files = _contents(state_dir)
    if path.exists() or not files or (local.hour < AFTER and any(NAME.fullmatch(p.name) for p in folder.glob("*"))):
        return None
    folder.mkdir(parents=True, exist_ok=True)
    tmp = folder / "unfinished.tmp"
    with tarfile.open(tmp, "w:gz") as tar:
        for f in files:
            tar.add(f, f.relative_to(state_dir).as_posix())
    check(tmp, len(files))
    tmp.replace(path)
    prune(folder)
    log.info("Backed up %d files, %d KB", len(files), path.stat().st_size // 1024)
    return path


def check(path: Path, expected: int) -> None:
    """Read every file back out. A backup nobody can open is worse than none."""
    n = 0
    try:
        with tarfile.open(path, "r:gz") as tar:
            for member in tar:
                json.loads(tar.extractfile(member).read())
                n += 1
    except (tarfile.TarError, OSError, EOFError, ValueError, AttributeError) as e:
        raise BackupError(f"The new backup can't be read back: {type(e).__name__}") from e
    if n != expected:
        raise BackupError(f"The new backup has {n} files instead of {expected}")


def prune(folder: Path) -> None:
    """Keep the last fourteen, and the first of each of the last twelve months."""
    names = sorted(p.name for p in folder.glob("*") if NAME.fullmatch(p.name))
    first: dict[str, str] = {}
    for n in names:
        first.setdefault(NAME.fullmatch(n)[1], n)
    keep = set(names[-DAILY:]) | set(list(first.values())[-MONTHLY:])
    for n in set(names) - keep:
        (folder / n).unlink()


def status(state_dir: Path) -> dict | None:
    """The latest backup, and when it was last copied elsewhere."""
    folder = state_dir / "backups"
    names = sorted(p for p in folder.glob("*") if NAME.fullmatch(p.name)) if folder.exists() else []
    if not names:
        return None
    latest = names[-1]
    copied = None
    try:
        copied = json.loads((folder / "copied.json").read_text(encoding="utf-8"))
        datetime.fromisoformat(copied["at"])
    except (OSError, ValueError, KeyError, TypeError):
        copied = None
    return {
        "latest": latest.name[8:18],
        "kb": latest.stat().st_size // 1024,
        "kept": len(names),
        "copied_at": copied["at"] if copied else None,
        "copied_to": str(copied.get("to", "another machine")) if copied else None,
    }


def trouble(state: dict | None, now: datetime) -> str | None:
    """What is wrong with the backups, in words, or None."""
    if state is None:
        return None
    if state["copied_at"] and now - datetime.fromisoformat(state["copied_at"]) > COPY_STALE:
        return f"Backups haven't reached {state['copied_to']} since {state['copied_at'][:10]}."
    return None
