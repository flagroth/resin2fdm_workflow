"""
Rewrite the slicer settings embedded in an exported 3MF.

A Resin2FDM 3MF is a normal 3MF archive with two extra Orca/Bambu members:

    Metadata/project_settings.config   the whole print project, as JSON
    Metadata/model_settings.config     per-object overrides, as XML

Only the first is touched here. The per-object support overrides in
model_settings.config are already written correctly by Resin2FDM, because the
workflow tool sets the support layer height on the Blender side before export.
"""

import json
import os
import shutil
import zipfile

PROJECT_SETTINGS = "Metadata/project_settings.config"


class PatchError(Exception):
    """Raised when a 3MF cannot be read or rewritten."""


def read_project_settings(path):
    with zipfile.ZipFile(path, "r") as archive:
        if PROJECT_SETTINGS not in archive.namelist():
            raise PatchError(
                f"{os.path.basename(path)} has no embedded slicer settings. "
                "This happens when ThreeMF-io is missing, so the export fell "
                "back to a plain 3MF.")
        return json.loads(archive.read(PROJECT_SETTINGS).decode("utf-8"))


def apply_overlay(path, overlay):
    """Merge *overlay* into the 3MF's project settings, in place.

    Returns the number of settings that actually changed.
    """
    settings = read_project_settings(path)

    changed = sum(1 for key, value in overlay.items() if settings.get(key) != value)
    settings.update(overlay)
    payload = json.dumps(settings, indent=4, ensure_ascii=False).encode("utf-8")

    temp_path = path + ".tmp"
    try:
        with zipfile.ZipFile(path, "r") as source:
            with zipfile.ZipFile(temp_path, "w", zipfile.ZIP_DEFLATED) as target:
                for item in source.infolist():
                    if item.filename == PROJECT_SETTINGS:
                        continue
                    # Preserve each member's own compression type.
                    target.writestr(item, source.read(item.filename))
                target.writestr(PROJECT_SETTINGS, payload)
        shutil.move(temp_path, path)
    except Exception as exc:
        if os.path.exists(temp_path):
            os.remove(temp_path)
        raise PatchError(f"Could not rewrite {os.path.basename(path)}: {exc}") from exc

    return changed


def summarise(path, keys):
    """Read back selected settings, for confirming what a file ended up with."""
    settings = read_project_settings(path)
    return {key: settings.get(key) for key in keys}
