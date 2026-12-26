"""Reading Claude Code's transcripts: where they are, and their entries."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from .config import hub_dir


def sanitize(path: str) -> str:
    """The name of a project's folder in ~/.claude/projects, as Claude Code makes it from its path."""
    return re.sub(r"[^a-zA-Z0-9]", "-", path)


def project_dir(cwd: str) -> Path:
    """Where the conversations and memory of the project at `cwd` are."""
    return hub_dir() / "projects" / sanitize(cwd)


def read_entries(path: Path, tail: Optional[int] = None) -> List[Dict[str, Any]]:
    """A transcript's entries, or only those in its last `tail` bytes. Lines that aren't one are skipped."""
    with open(path, "rb") as fh:
        end = fh.seek(0, 2)
        start = 0 if tail is None else max(0, end - tail)
        fh.seek(start)
        lines = fh.read().decode("utf-8", "replace").split("\n")  # splitlines() also splits at U+2028
    if start:
        lines = lines[1:]  # starts mid-line
    out = []
    for line in lines:
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out
