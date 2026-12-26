"""The `claude` shell function that makes a plain `claude` start on the current account."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import List, Optional

from .config import home, write_text_atomic

SHELL_BEGIN = "# >>> claude-account-switcher >>>"
SHELL_END = "# <<< claude-account-switcher <<<"
SHELL_BLOCK = (
    SHELL_BEGIN + "\n"
    "# Plain `claude` starts on the account cas is using now (`cas uninstall` removes this).\n"
    'function claude { if command -v cas >/dev/null 2>&1; then command cas claude "$@"; '
    'else command claude "$@"; fi; }\n'
    + SHELL_END + "\n"
)
_SHELL_RE = re.escape(SHELL_BEGIN) + r".*?" + re.escape(SHELL_END) + r"\n?"
SHELL_BLOCK_RE = re.compile(_SHELL_RE, re.S)
SHELL_BLOCK_REMOVE_RE = re.compile(r"(?:(?<=\n)\n)?" + _SHELL_RE, re.S)  # plus the blank line we added


def shell_rc_files(existing_only: bool = False) -> List[Path]:
    rcs = [f for f in (home() / ".zshrc", home() / ".bashrc") if f.exists() or f.is_symlink()]
    if rcs or existing_only:
        return rcs
    return [home() / (".bashrc" if os.path.basename(os.environ.get("SHELL", "")) == "bash" else ".zshrc")]


def _read_rc(rc: Path) -> Optional[str]:
    try:
        return rc.read_text(encoding="utf-8") if rc.exists() else ""
    except (OSError, UnicodeDecodeError):
        return None


def shell_hook_rc(shell: Optional[str] = None) -> Optional[Path]:
    """The rc file that holds the `claude` function: the one `shell` reads, if it has it."""
    have = [rc for rc in shell_rc_files(existing_only=True) if SHELL_BEGIN in (_read_rc(rc) or "")]
    mine = ".bashrc" if os.path.basename(shell or "") == "bash" else ".zshrc"
    return next((rc for rc in have if rc.name == mine), have[0] if have else None)


def shell_hook_installed() -> bool:
    return shell_hook_rc() is not None


def install_shell_hook() -> str:
    """Make plain `claude` start on the current account: a shell function in ~/.zshrc / ~/.bashrc."""
    out = []
    for rc in shell_rc_files():
        real = Path(os.path.realpath(rc))  # keep a dotfiles symlink pointing where it did
        text = _read_rc(real)
        if text is None:
            out.append(f"skipped {rc}: unreadable")
            continue
        if SHELL_BLOCK_RE.search(text):
            new = SHELL_BLOCK_RE.sub(lambda _m: SHELL_BLOCK, text, count=1)
        else:
            new = text + ("" if not text else ("\n" if text.endswith("\n") else "\n\n")) + SHELL_BLOCK
        if new == text:
            out.append(f"{rc.name} already set")
            continue
        write_text_atomic(real, new, None if real.exists() else 0o644)
        out.append(f"added to {rc}")
    return "plain `claude` starts on the current account: " + ", ".join(out) + \
        " (takes effect in new terminals, or after `source` in this one)"


def remove_shell_hook() -> List[str]:
    out = []
    for rc in shell_rc_files(existing_only=True):
        real = Path(os.path.realpath(rc))
        text = _read_rc(real)
        if text and SHELL_BEGIN in text:
            write_text_atomic(real, SHELL_BLOCK_REMOVE_RE.sub("", text, count=1))
            out.append(f"shell function removed from {rc}")
    return out
