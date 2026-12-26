"""Tell a ~/.claude that was wiped or replaced from one where a few things were deleted.

Deletions in ~/.claude spread: to the other accounts (profiles.py) and, with `cas share`, to the
other machines (shared.py). Both compare it with what they saw at their last sync, so an empty or
new ~/.claude would read as "everything was deleted" and be copied everywhere.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import List

from .config import cas_home, hub_dir, read_json, write_json_atomic

WATCHED = ["projects", "agents", "commands", "skills", "settings.json", "CLAUDE.md", "keybindings.json"]


def _has(path: Path) -> bool:
    try:
        if path.is_dir():
            return any(not e.name.startswith(".") for e in path.iterdir())
        return path.is_symlink() or path.exists()
    except OSError:
        return True  # can't be read right now, which isn't the same as gone


def check() -> List[str]:
    """Call before every sync. If ~/.claude was wiped, forget what the last syncs saw: the next one
    is then a first sync, which deletes nothing and brings back what the other copies still have.

    Wiped means that projects/ is empty (it never is once Claude Code has run), or that more than
    half of the things cas watches went away at once, because Claude Code recreates some by itself.
    """
    seen_path = cas_home() / "hub-seen.json"
    now = [name for name in WATCHED if _has(hub_dir() / name)]
    seen = read_json(seen_path, None)
    seen = seen if isinstance(seen, list) else []
    gone = [name for name in seen if name not in now]
    wiped = "projects" in gone or (len(gone) >= 2 and 2 * len(gone) > len(seen))
    if wiped:
        for base in ("sync-base", "shared-base"):
            if (cas_home() / base).exists():
                shutil.rmtree(cas_home() / base)  # an error stops the sync, rather than spread deletions
    if now != seen:
        write_json_atomic(seen_path, now)  # last: until the bases are gone, it still counts as wiped
    return [f"{hub_dir()} was wiped or replaced: starting a fresh sync, nothing is deleted"] if wiped else []
