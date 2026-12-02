"""Where the tools keep their settings, tokens, history and outputs, and how one tool opens another.

From source: the repository folder (as before). Packaged as an .exe (PyInstaller): the folder
holding VideoAI.exe, so nothing is written inside the bundle and data survives updates.
"""

from __future__ import annotations

import sys
from pathlib import Path

FROZEN = bool(getattr(sys, "frozen", False))
APP_DIR = Path(sys.executable).resolve().parent if FROZEN else Path(__file__).resolve().parents[1]
TOOL_FLAG = "--tool"


def tool_command(module: str, *args: str) -> list[str]:
    """Command that opens the tool whose entry script is `<module>.py` in the repository root."""
    if FROZEN:
        return [sys.executable, TOOL_FLAG, module, *args]
    return [sys.executable, str(APP_DIR / f"{module}.py"), *args]
