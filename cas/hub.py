"""Tell a ~/.claude that was wiped or replaced from one where something was deleted.

Deletions in ~/.claude spread: to the other accounts (profiles.py) and, with `cas share`, to the
other machines (shared.py). Both compare it with what they saw at their last sync, so an empty or
new ~/.claude would read as "everything was deleted" and be copied everywhere.
"""

from __future__ import annotations

import shutil
from typing import Dict, List, Optional

from .config import cas_home, hub_dir, read_json, write_json_atomic


def _hub_ids() -> Dict[str, Optional[int]]:
    """Which folders ~/.claude and its projects/ are (their inodes); None for one that's missing, or
    for a projects/ that is empty."""
    hub, projects = hub_dir(), hub_dir() / "projects"
    ids: Dict[str, Optional[int]] = {"hub": None, "projects": None}
    try:
        ids["hub"] = hub.stat().st_ino
        if any(not e.name.startswith(".") for e in projects.iterdir()):
            ids["projects"] = projects.stat().st_ino
    except (FileNotFoundError, NotADirectoryError):
        pass
    return ids


def forget_if_wiped() -> List[str]:
    """Call before every sync. If ~/.claude was wiped, forget what the last syncs saw: the next one
    is then a first sync, which deletes nothing and brings back what the other copies still have.

    The sign is ~/.claude itself, or projects/, which holds every conversation: deleting other things
    leaves them alone, and one that Claude Code or cas made again after a wipe is a different folder.
    Without a note of what they were (the first sync after an update from an older cas), a wipe can't
    be told from deletions, so that counts as one too.
    """
    seen_path = cas_home() / "hub-seen.json"
    seen = read_json(seen_path, None)
    seen = seen if isinstance(seen, dict) else None
    now = _hub_ids()
    bases = [b for b in (cas_home() / "sync-base", cas_home() / "shared-base") if b.exists()]
    if seen is None:
        wiped, why = bool(bases), "first sync since cas was updated"
    else:
        wiped = now["hub"] is None or any(seen.get(k) not in (None, now[k]) for k in now)
        why = f"{hub_dir()} was wiped or replaced"
    if wiped:
        for base in bases:
            shutil.rmtree(base)  # an error stops the sync, rather than spread deletions
    if now != seen:
        write_json_atomic(seen_path, now)  # last: until the bases are gone it still counts as wiped
    return [f"{why}: starting a fresh sync, nothing is deleted"] if wiped else []
