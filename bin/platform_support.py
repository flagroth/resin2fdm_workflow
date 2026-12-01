"""
Where the other programs live, and how to ask the desktop to do things.

Everything in this workflow that is not portable Python lives here: application
locations, the folders Blender and Lychee keep their data in, and the handful of
desktop jobs the tool needs done — open a file with a named app, put a path on
the clipboard, show a folder, read a version, ask whether an app is running.

The rest of the code calls these and never names an operating system.

macOS is the tested platform. The Windows tables are written from the standard
install locations but have not been run — see WINDOWS_NOTES at the bottom.
"""

import os
import subprocess
import sys

MACOS = sys.platform == "darwin"
WINDOWS = os.name == "nt"
LINUX = not MACOS and not WINDOWS


class Missing(Exception):
    """Raised when something the desktop should provide is not there."""


# ---------------------------------------------------------------------------
# Where programs are installed
# ---------------------------------------------------------------------------

def _program_dirs():
    """Windows install roots, widest first."""
    roots = []
    for key in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        value = os.environ.get(key)
        if value:
            roots.append(value)
    return roots


def _windows_blender():
    """Blender installs into a versioned folder, so the version has to be found."""
    found = []
    for root in _program_dirs():
        base = os.path.join(root, "Blender Foundation")
        if not os.path.isdir(base):
            continue
        for entry in sorted(os.listdir(base), reverse=True):
            candidate = os.path.join(base, entry, "blender.exe")
            if os.path.isfile(candidate):
                found.append(candidate)
    # Blender is also sold on Steam, which puts it somewhere else entirely.
    for root in _program_dirs():
        candidate = os.path.join(root, "Steam", "steamapps", "common",
                                 "Blender", "blender.exe")
        if os.path.isfile(candidate):
            found.append(candidate)
    return found


def blender_candidates():
    if MACOS:
        return ["/Applications/Blender.app/Contents/MacOS/Blender",
                "/Applications/Blender/Blender.app/Contents/MacOS/Blender",
                os.path.expanduser("~/Applications/Blender.app/Contents/MacOS/Blender")]
    if WINDOWS:
        return _windows_blender()
    return ["/usr/bin/blender", "/usr/local/bin/blender",
            "/var/lib/flatpak/exports/bin/org.blender.Blender"]


def _slicer_table():
    """(label, application path, profiles folder, executable) per slicer."""
    if MACOS:
        return [
            ("OrcaSlicer", "/Applications/OrcaSlicer.app",
             "/Applications/OrcaSlicer.app/Contents/Resources/profiles",
             "/Applications/OrcaSlicer.app/Contents/MacOS/OrcaSlicer"),
            ("Bambu Studio", "/Applications/BambuStudio.app",
             "/Applications/BambuStudio.app/Contents/Resources/profiles",
             "/Applications/BambuStudio.app/Contents/MacOS/BambuStudio"),
        ]
    if WINDOWS:
        table = []
        for root in _program_dirs():
            for label, folder, exe in (
                    ("OrcaSlicer", "OrcaSlicer", "orca-slicer.exe"),
                    ("Bambu Studio", "Bambu Studio", "bambu-studio.exe")):
                base = os.path.join(root, folder)
                table.append((label, base,
                              os.path.join(base, "resources", "profiles"),
                              os.path.join(base, exe)))
        return table
    return [
        ("OrcaSlicer", "/usr/share/orca-slicer",
         "/usr/share/orca-slicer/profiles", "/usr/bin/orca-slicer"),
        ("Bambu Studio", "/usr/share/bambu-studio",
         "/usr/share/bambu-studio/profiles", "/usr/bin/bambu-studio"),
    ]


def installed_slicer():
    """(label, app_path, profiles_dir, executable) for the first slicer found."""
    for label, app, profiles, exe in _slicer_table():
        if os.path.isdir(app) or os.path.isfile(exe):
            return label, app, profiles, exe
    return None


def slicer_profile_dirs():
    return [profiles for _, _, profiles, _ in _slicer_table()]


def slicer_executables():
    return [exe for _, _, _, exe in _slicer_table()]


def lychee_app():
    if MACOS:
        return "/Applications/LycheeSlicer.app"
    if WINDOWS:
        for root in _program_dirs():
            candidate = os.path.join(root, "LycheeSlicer")
            if os.path.isdir(candidate):
                return candidate
        return os.path.join(_program_dirs()[0] if _program_dirs() else "",
                            "LycheeSlicer")
    return "/opt/LycheeSlicer"


def lychee_executable():
    if MACOS:
        return "/Applications/LycheeSlicer.app/Contents/MacOS/LycheeSlicer"
    if WINDOWS:
        return os.path.join(lychee_app(), "LycheeSlicer.exe")
    return "/opt/LycheeSlicer/lycheeslicer"


def lychee_process_name():
    return "LycheeSlicer.exe" if WINDOWS else "LycheeSlicer"


# ---------------------------------------------------------------------------
# Where programs keep their data
# ---------------------------------------------------------------------------

def app_data_dir(name):
    """The per-user folder an application stores its own data in."""
    if MACOS:
        return os.path.expanduser(f"~/Library/Application Support/{name}")
    if WINDOWS:
        return os.path.join(os.environ.get("APPDATA", ""), name)
    return os.path.expanduser(f"~/.config/{name}")


def blender_user_dir():
    """Blender's per-user root, which holds one folder per Blender version."""
    if MACOS:
        return os.path.expanduser("~/Library/Application Support/Blender")
    if WINDOWS:
        return os.path.join(os.environ.get("APPDATA", ""),
                            "Blender Foundation", "Blender")
    return os.path.expanduser("~/.config/blender")


def lychee_port_file():
    """Where Lychee writes the debugging port it opens on launch."""
    return os.path.join(app_data_dir("LycheeSlicer"), "DevToolsActivePort")


# ---------------------------------------------------------------------------
# Asking the desktop to do something
# ---------------------------------------------------------------------------

def open_with(app_name, paths, executable=None):
    """Open files with a named application."""
    paths = [str(p) for p in paths]
    if MACOS:
        return subprocess.run(["open", "-a", app_name] + paths,
                              check=False).returncode == 0
    if WINDOWS:
        if executable and os.path.isfile(executable):
            try:
                subprocess.Popen([executable] + paths)
                return True
            except OSError:
                pass
        # "start" needs a shell and swallows the first quoted argument as a
        # window title, hence the empty one.
        return subprocess.run(["cmd", "/c", "start", "", app_name] + paths,
                              check=False).returncode == 0
    return subprocess.run(["xdg-open"] + paths, check=False).returncode == 0


def reveal(path):
    """Show a folder in the file manager."""
    if MACOS:
        return subprocess.run(["open", str(path)], check=False).returncode == 0
    if WINDOWS:
        return subprocess.run(["explorer", str(path)], check=False).returncode in (0, 1)
    return subprocess.run(["xdg-open", str(path)], check=False).returncode == 0


def copy_to_clipboard(text):
    """Put text on the clipboard. Returns whether it worked."""
    try:
        if MACOS:
            return subprocess.run(["pbcopy"], input=text, text=True).returncode == 0
        if WINDOWS:
            # clip.exe reads stdin and keeps a trailing newline out of the way.
            return subprocess.run(["clip"], input=text, text=True).returncode == 0
        for command in (["wl-copy"], ["xclip", "-selection", "clipboard"], ["xsel", "-b"]):
            try:
                if subprocess.run(command, input=text, text=True).returncode == 0:
                    return True
            except OSError:
                continue
    except OSError:
        pass
    return False


def app_version(app_path):
    """The version of an installed application, or None."""
    try:
        if MACOS:
            plist = os.path.join(app_path, "Contents", "Info.plist")
            if not os.path.isfile(plist):
                return None
            result = subprocess.run(
                ["defaults", "read", plist, "CFBundleShortVersionString"],
                capture_output=True, text=True, timeout=15)
            return result.stdout.strip() or None
        if WINDOWS:
            # PowerShell ships with Windows, so this needs nothing installed.
            target = app_path
            if os.path.isdir(app_path):
                exes = [f for f in os.listdir(app_path) if f.lower().endswith(".exe")]
                if not exes:
                    return None
                target = os.path.join(app_path, exes[0])
            result = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 f"(Get-Item -LiteralPath '{target}').VersionInfo.ProductVersion"],
                capture_output=True, text=True, timeout=30)
            return result.stdout.strip() or None
    except (OSError, subprocess.TimeoutExpired):
        return None
    return None


def process_running(name):
    """Whether a process with this name is running."""
    try:
        if WINDOWS:
            result = subprocess.run(
                ["tasklist", "/FI", f"IMAGENAME eq {name}", "/NH"],
                capture_output=True, text=True, timeout=20)
            return name.lower() in result.stdout.lower()
        result = subprocess.run(["pgrep", "-x", name],
                                capture_output=True, text=True, timeout=15)
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def can_send_keystrokes():
    """Whether this process may drive another application's windows.

    macOS gates synthetic input behind Accessibility permission and there is no
    read-only way to query it, so the check is to ask System Events to do
    something harmless. Windows does not gate it the same way — an ordinary
    process can drive another ordinary process's windows — so there is nothing
    to grant and nothing to check.
    """
    if not MACOS:
        return True
    try:
        result = subprocess.run(
            ["osascript", "-e",
             'tell application "System Events" to return name of first process'],
            capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


ACCESSIBILITY_SETTINGS = (
    "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility")


def label():
    if MACOS:
        return "macOS"
    if WINDOWS:
        return "Windows"
    return "Linux"


WINDOWS_NOTES = """
Not yet run on Windows. Written from the documented install locations; the
things most likely to need adjusting on a real machine:

  * Blender's install folder is versioned ("Blender 4.5"), and the Steam build
    lives elsewhere again. Both are searched, but a custom install path will
    need setting by hand in config.json.
  * OrcaSlicer's executable has been named both orca-slicer.exe and
    OrcaSlicer.exe across releases.
  * Reading a version out of an .exe goes through PowerShell, which is present
    on every supported Windows but can be locked down by policy.
  * Driving Lychee's save dialog is the one job with no Windows implementation
    at all — see lychee_save.sh, which is AppleScript. Until that is written,
    Windows runs fall back to asking the user to export by hand, which the tool
    already supports and which loses nothing but the last click.
"""
