"""
What the workflow needs installed, and whether it is.

The tool orchestrates three other applications. When one is missing the failure
surfaces deep inside a run — Blender exits non-zero, or Lychee never opens, or
the export lands with no slicer settings in it. Checking up front turns all of
that into one screen that says what to install and where to get it.

Every check is cheap: file-system probes and one ``blender --version``. Nothing
here launches an application or blocks on the network.
"""

import json
import os
import re
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import platform_support as host    # noqa: E402  where the other programs live

ROOT = os.path.dirname(HERE)

LYCHEE_APP = host.lychee_app()

# The Lychee release the automation was written against. Lychee moves element
# ids between releases, so a different version is a warning rather than a
# failure: everything still works by hand.
LYCHEE_KNOWN_GOOD = "7.6.6"

# Blender 4.2 introduced the extensions system the paid add-on installs into.
# The free one is a legacy add-on and loads on 4.0 upwards.
BLENDER_MIN = (4, 0)
BLENDER_RECOMMENDED = (4, 2)

DOWNLOADS = {
    "blender": "https://www.blender.org/download/",
    "lychee": "https://mango3d.io/download/",
    "orcaslicer": "https://github.com/SoftFever/OrcaSlicer/releases",
    # The free edition is sold (for nothing) through Gumroad; the paid one comes
    # with any tier of the author's Patreon, which is also where the print
    # profiles live.
    "addon_lite": "https://painted4combat.gumroad.com/l/Resin2FdmLite",
    "addon_advanced": "https://www.patreon.com/Painted4Combat",
}

ACCESSIBILITY_SETTINGS = host.ACCESSIBILITY_SETTINGS


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _app_version(app_path):
    return host.app_version(app_path)


def _version_tuple(text):
    if not text:
        return ()
    return tuple(int(part) for part in re.findall(r"\d+", text)[:3])


def check(key, label, status, detail, **extra):
    record = {"key": key, "label": label, "status": status, "detail": detail}
    record.update(extra)
    return record


# ---------------------------------------------------------------------------
# Individual checks
# ---------------------------------------------------------------------------

def find_blender(configured=""):
    candidates = ([configured, os.environ.get("BLENDER_PATH", ""),
                   shutil.which("blender") or ""] + host.blender_candidates())
    for path in candidates:
        if path and os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def blender_version(path):
    try:
        result = subprocess.run([path, "--version"], capture_output=True,
                                text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    match = re.search(r"Blender\s+(\d+\.\d+(?:\.\d+)?)", result.stdout)
    return match.group(1) if match else None


def check_python():
    version = ".".join(str(part) for part in sys.version_info[:3])
    if sys.version_info < (3, 9):
        return check("python", "Python 3", "warn",
                     f"Python {version} is older than this tool was written for.",
                     found=version)
    return check("python", "Python 3", "ok", f"Python {version}", found=version)


def check_blender(configured=""):
    path = find_blender(configured)
    if not path:
        return check("blender", "Blender", "missing",
                     "Not installed. Blender does the actual conversion — it "
                     "runs in the background and you never see it.",
                     url=DOWNLOADS["blender"], fix="download")

    version = blender_version(path)
    parts = _version_tuple(version)
    if parts and parts[:2] < BLENDER_MIN:
        return check("blender", "Blender", "warn",
                     f"Blender {version} is too old — {BLENDER_MIN[0]}.{BLENDER_MIN[1]} "
                     "or newer is needed.",
                     found=version, path=path, url=DOWNLOADS["blender"], fix="download")
    return check("blender", "Blender", "ok",
                 f"Blender {version or 'installed'}", found=version, path=path)


def _blender_support_dirs(version):
    """Where this Blender keeps user add-ons, newest first."""
    base = host.blender_user_dir()
    if not os.path.isdir(base):
        return []
    versions = sorted(
        (entry for entry in os.listdir(base)
         if re.fullmatch(r"\d+\.\d+", entry)),
        key=_version_tuple, reverse=True)
    if version:
        wanted = ".".join(str(p) for p in _version_tuple(version)[:2])
        versions.sort(key=lambda entry: 0 if entry == wanted else 1)
    return [os.path.join(base, entry) for entry in versions]


def find_addon(blender_ver=None):
    """Locate an installed Resin2FDM. Returns (edition, path) or (None, None).

    On-disk detection, so the setup screen stays instant. The authoritative
    answer comes from Blender itself the first time a run starts.
    """
    advanced = None
    lite = None
    for support in _blender_support_dirs(blender_ver):
        extensions = os.path.join(support, "extensions")
        if os.path.isdir(extensions):
            for repo in os.listdir(extensions):
                folder = os.path.join(extensions, repo)
                if not os.path.isdir(folder):
                    continue
                for entry in os.listdir(folder):
                    if not entry.lower().replace("_", "").startswith("resin2fdm"):
                        continue
                    path = os.path.join(folder, entry)
                    if os.path.isfile(os.path.join(path, "scripting.py")):
                        advanced = advanced or path
                    else:
                        lite = lite or path

        addons = os.path.join(support, "scripts", "addons")
        if os.path.isdir(addons):
            for entry in os.listdir(addons):
                squashed = entry.lower().replace(" ", "").replace("_", "")
                if not squashed.startswith("resin2fdm"):
                    continue
                path = os.path.join(addons, entry)
                if "lite" in squashed:
                    lite = lite or path
                elif os.path.isfile(os.path.join(path, "scripting.py")):
                    advanced = advanced or path
                else:
                    lite = lite or path

    if advanced:
        return "advanced", advanced
    if lite:
        return "lite", lite
    return None, None


def check_addon(blender_ver=None):
    edition, path = find_addon(blender_ver)
    if not edition:
        return check("addon", "Resin2FDM add-on", "missing",
                     "Not installed in Blender. This is the add-on that turns "
                     "resin supports into printable ones. The free Lite version "
                     "is enough to get going; the paid Advanced one adds tip "
                     "detection and mesh repair, and comes with any tier of "
                     "Painted4Combat's Patreon. Download it, then press Install.",
                     fix="install-addon", vendor="Painted4Combat",
                     url=DOWNLOADS["addon_lite"],
                     url_paid=DOWNLOADS["addon_advanced"])

    if edition == "lite":
        return check("addon", "Resin2FDM add-on", "ok",
                     "Lite (free) — converts and thickens supports, which is all "
                     "this tool needs. Tip detection and mesh repair come with "
                     "the paid Advanced version.",
                     edition="lite", path=path, fix="install-addon",
                     vendor="Painted4Combat", url=DOWNLOADS["addon_advanced"])

    return check("addon", "Resin2FDM add-on", "ok", "Advanced — every feature available.",
                 edition="advanced", path=path)


def check_lychee():
    if not os.path.isdir(LYCHEE_APP):
        return check("lychee", "Lychee Slicer", "warn",
                     "Not installed. Only needed for models that arrive without "
                     "resin supports — Lychee generates them. Pre-supported "
                     "models convert without it.",
                     url=DOWNLOADS["lychee"], fix="download")

    version = _app_version(LYCHEE_APP)
    if version and version != LYCHEE_KNOWN_GOOD:
        return check("lychee", "Lychee Slicer", "warn",
                     f"Lychee {version} is installed. The hands-off automation "
                     f"was built against {LYCHEE_KNOWN_GOOD}; on another version "
                     "it may not find the buttons, and the tool will ask you to "
                     "arrange, support and export by hand instead.",
                     found=version)
    return check("lychee", "Lychee Slicer", "ok", f"Lychee {version or 'installed'}",
                 found=version)


def check_slicer():
    found_slicer = host.installed_slicer()
    if found_slicer:
        label, path, _profiles, _exe = found_slicer
        version = _app_version(path)
        return check("slicer", "OrcaSlicer", "ok",
                     f"{label} {version or 'installed'}",
                     found=version, app=label, path=path)
    return check("slicer", "OrcaSlicer", "missing",
                 "Not installed. The finished file opens here to be sliced and "
                 "sent to the printer, and its bundled printer profiles are what "
                 "imported presets inherit from.",
                 url=DOWNLOADS["orcaslicer"], fix="download")


def check_accessibility():
    """Whether this process may send keystrokes.

    Needed only for the last step of the hands-off Lychee run: its save panel is
    a real macOS sheet, so the destination has to be typed into it.
    """
    if not host.MACOS:
        # Only macOS gates one program driving another's windows.
        return check("accessibility", "Accessibility permission", "ok",
                     f"Not needed on {host.label()}.")

    if host.can_send_keystrokes():
        return check("accessibility", "Accessibility permission", "ok",
                     "Granted — the tool can finish Lychee's save dialog itself.")
    return check("accessibility", "Accessibility permission", "warn",
                 "Not granted. Everything works except the last step of the "
                 "hands-off Lychee run: you will be asked to pick the export "
                 "folder yourself. Grant it to Resin2FDM in System Settings > "
                 "Privacy & Security > Accessibility.",
                 fix="settings", url=ACCESSIBILITY_SETTINGS)


def check_profiles():
    try:
        sys.path.insert(0, HERE)
        import profiles

        found = profiles.list_profiles()
    except Exception as exc:
        return check("profiles", "Print profile", "missing",
                     f"Could not read the profile store: {exc}")

    if not found:
        return check("profiles", "Print profile", "missing",
                     "None imported yet. The tool has no idea what you print on "
                     "until you give it one: set your printer, filament and "
                     "layer height up in OrcaSlicer, then File > Export > Export "
                     "Project, and import that file here.",
                     fix="import-profile", count=0)
    return check("profiles", "Print profile", "ok",
                 f"{len(found)} imported: " + ", ".join(p["name"] for p in found[:3])
                 + ("…" if len(found) > 3 else ""),
                 count=len(found))


# ---------------------------------------------------------------------------

def check_save_dialog():
    """Whether the last step of a hands-off Lychee run can be automated here."""
    if host.MACOS:
        return None
    return check("save_dialog", "Lychee's save dialog", "warn",
                 f"Filling this in automatically is macOS-only so far, so on "
                 f"{host.label()} a support run stops at Lychee's Save box and "
                 "waits for you to press Save. The folder is already open and "
                 "its path is on your clipboard, and the run carries on by "
                 "itself the moment the file lands. Everything else — clearing "
                 "the plate, arranging, generating supports, exporting — is "
                 "still automatic.",
                 beta=True)


def run_all(configured_blender=""):
    """Every check, in the order they matter."""
    blender = check_blender(configured_blender)
    results = [
        check_python(),
        blender,
        check_addon(blender.get("found")),
        check_profiles(),
        check_slicer(),
        check_lychee(),
        check_accessibility(),
    ]
    save_dialog = check_save_dialog()
    if save_dialog:
        results.append(save_dialog)
    blocking = [r for r in results if r["status"] == "missing"]
    return {
        "checks": results,
        "ready": not blocking,
        "blocking": [r["key"] for r in blocking],
    }


def install_addon(zip_path, blender_path=None):
    """Install a Resin2FDM add-on zip into Blender.

    The paid add-on ships as an extension; the free one as a legacy .py inside a
    zip. Extensions install through Blender's own command; a legacy add-on is
    just a file copy into the user scripts folder.
    """
    import zipfile

    blender = blender_path or find_blender()
    if not blender:
        raise RuntimeError("Blender was not found, so the add-on cannot be installed.")
    if not os.path.isfile(zip_path):
        raise RuntimeError(f"No such file: {zip_path}")

    if zip_path.lower().endswith(".py"):
        return _install_legacy_file(zip_path, blender)

    with zipfile.ZipFile(zip_path) as archive:
        names = archive.namelist()
    is_extension = any(n.endswith("blender_manifest.toml") for n in names)

    if is_extension:
        result = subprocess.run(
            [blender, "--command", "extension", "install-file",
             "-r", "user_default", "-e", zip_path],
            capture_output=True, text=True, timeout=300)
        if result.returncode != 0:
            raise RuntimeError(
                (result.stderr or result.stdout or "").strip()
                or "Blender refused the add-on.")
        return "extension"

    # A legacy add-on zip: unpack the single .py into the user scripts folder.
    version = blender_version(blender)
    supports = _blender_support_dirs(version)
    if not supports:
        raise RuntimeError("Blender has no user folder yet — start Blender once first.")
    target = os.path.join(supports[0], "scripts", "addons")
    os.makedirs(target, exist_ok=True)
    with zipfile.ZipFile(zip_path) as archive:
        members = [n for n in archive.namelist() if n.endswith(".py")
                   and not n.startswith("__MACOSX")]
        if not members:
            raise RuntimeError("That zip contains no Blender add-on.")
        for member in members:
            archive.extract(member, target)
    return "legacy"


def _install_legacy_file(py_path, blender):
    version = blender_version(blender)
    supports = _blender_support_dirs(version)
    if not supports:
        raise RuntimeError("Blender has no user folder yet — start Blender once first.")
    target = os.path.join(supports[0], "scripts", "addons")
    os.makedirs(target, exist_ok=True)
    shutil.copy2(py_path, os.path.join(target, os.path.basename(py_path)))
    return "legacy"


if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[1] == "install-addon":
        try:
            kind = install_addon(sys.argv[2])
            print(json.dumps({"ok": True, "kind": kind}))
        except Exception as exc:
            print(json.dumps({"ok": False, "error": str(exc)}))
            raise SystemExit(1)
    else:
        print(json.dumps(run_all(), indent=2))
