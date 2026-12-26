"""Tell a ~/.claude that was wiped or replaced from one where something was deleted.

Deletions in ~/.claude spread: to the other accounts (profiles.py) and, with `cas share`, to the
other machines (shared.py). Both compare it with what they saw at their last sync, so an empty or
new ~/.claude would read as "everything was deleted" and be copied everywhere.
"""

from __future__ import annotations

import shutil
from typing import List, Optional

from .config import cas_home, hub_dir, read_json, write_json_atomic


def _projects_id() -> Optional[int]:
    """Which folder ~/.claude/projects is (its inode); None if it's missing or empty."""
    projects = hub_dir() / "projects"
    try:
        if any(not e.name.startswith(".") for e in projects.iterdir()):
            return projects.stat().st_ino
    except (FileNotFoundError, NotADirectoryError):
        pass
    return None


def forget_if_wiped() -> List[str]:
    """Call before every sync. If ~/.claude was wiped, forget what the last syncs saw: the next one
    is then a first sync, which deletes nothing and brings back what the other copies still have.

    The sign is projects/, which holds every conversation: deleting other things leaves it alone,
    and one that Claude Code or cas made again after a wipe is a different folder.
    """
    seen_path = cas_home() / "hub-seen.json"
    data = read_json(seen_path, None)
    seen = data.get("projects") if isinstance(data, dict) else None
    now = _projects_id()
    wiped = (seen is not None and now != seen) or not hub_dir().is_dir()
    if wiped:
        for base in ("sync-base", "shared-base"):
            if (cas_home() / base).exists():
                shutil.rmtree(cas_home() / base)  # an error stops the sync, rather than spread deletions
    if now != seen:
        write_json_atomic(seen_path, {"projects": now})  # last: until the bases are gone it still counts as wiped
    return [f"{hub_dir()} was wiped or replaced: starting a fresh sync, nothing is deleted"] if wiped else []
