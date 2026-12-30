"""Native "open file" dialog for Streamlit pages, on macOS and Windows.

macOS uses osascript's `choose file`. Elsewhere a tkinter dialog runs in a child
Python process, because Tk windows misbehave when opened from Streamlit's
script thread. The dialog opens on the machine running Streamlit, which here is
the same machine as the browser.
"""

from __future__ import annotations

import json
import subprocess
import sys

_TK_SCRIPT = r"""
import json, sys, tkinter
from tkinter import filedialog
title, filetypes = json.loads(sys.argv[1])
root = tkinter.Tk()
root.withdraw()
root.attributes("-topmost", True)  # otherwise the dialog can open behind the browser
path = filedialog.askopenfilename(parent=root, title=title, filetypes=[tuple(t) for t in filetypes])
root.destroy()
print(path or "")
"""


def pick_file(title: str, extensions: list[str], description: str = "Files") -> str | None:
    """Show an open-file dialog limited to `extensions` (e.g. ["mp3", "wav"]).
    Returns the chosen path, or None if cancelled."""
    if sys.platform == "darwin":
        types = ", ".join(f'"{e}"' for e in extensions)
        script = f'POSIX path of (choose file with prompt "{title}" of type {{{types}}})'
        cmd = ["osascript", "-e", script]
    else:
        patterns = " ".join(f"*.{e}" for e in extensions)
        cmd = [sys.executable, "-c", _TK_SCRIPT,
               json.dumps([title, [[description, patterns], ["All files", "*.*"]]])]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    path = result.stdout.strip()
    return path if result.returncode == 0 and path else None
