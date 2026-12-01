#!/usr/bin/env python3
"""
Start the cross-platform window, on whatever Python can actually draw it.

Tkinter ships with the python.org installer on Windows and with the system
Python on macOS, but a Homebrew or pyenv Python often has no Tk at all — and
that is frequently the one on PATH. Rather than fail with a ModuleNotFoundError
nobody can act on, this looks for an interpreter that has Tk and hands over to
it.

    python3 bin/launch.py
"""

import os
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.join(HERE, "gui_tk", "app.py")


def has_tk(python):
    try:
        result = subprocess.run([python, "-c", "import tkinter"],
                                capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def candidates():
    found = [sys.executable]
    if os.name == "nt":
        for name in ("py", "python", "python3"):
            path = shutil.which(name)
            if path:
                found.append(path)
        for root in (os.environ.get("LOCALAPPDATA", ""),
                     os.environ.get("ProgramFiles", "")):
            if not root:
                continue
            base = os.path.join(root, "Programs", "Python")
            if os.path.isdir(base):
                for entry in sorted(os.listdir(base), reverse=True):
                    found.append(os.path.join(base, entry, "python.exe"))
    else:
        found += ["/usr/bin/python3",
                  shutil.which("python3") or "",
                  "/usr/local/bin/python3",
                  "/opt/homebrew/bin/python3"]
    seen, unique = set(), []
    for path in found:
        if path and path not in seen and (os.path.isfile(path) or shutil.which(path)):
            seen.add(path)
            unique.append(path)
    return unique


def main():
    for python in candidates():
        if has_tk(python):
            if os.path.abspath(python) == os.path.abspath(sys.executable):
                sys.path.insert(0, os.path.join(HERE, "gui_tk"))
                import app
                return app.main()
            os.execv(python, [python, APP])
    sys.stderr.write(
        "No Python with Tk was found, so the window cannot be opened.\n"
        "  Windows: install Python from python.org — Tk is included.\n"
        "  macOS:   use /usr/bin/python3, or 'brew install python-tk'.\n"
        "  Linux:   install the python3-tk package.\n"
        "The tool still works from the command line: python3 bin/r2fdm.py --help\n")
    return 1


if __name__ == "__main__":
    sys.exit(main() or 0)
