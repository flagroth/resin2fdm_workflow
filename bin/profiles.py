"""
Print profiles, supplied by whoever is using the tool.

Resin2FDM's 3MF export always writes its own bundled project template, which is
hard-wired to one machine at one layer height. That template has to be replaced
with the settings for the printer actually doing the printing — and since this
tool has no idea what that printer is, the settings come from the user.

A profile is imported once and then reused. Two ways in:

  * an OrcaSlicer / Bambu Studio **project file** (.3mf) — recommended, and the
    only route that works for every printer. Set up printer, filament and
    process in the slicer, export the project, import it here. The project
    carries a complete, already-flattened config: 500-odd settings, exactly what
    the slicer itself would use.

  * a set of **exported presets** (.json) — a process preset, plus the names of
    an installed machine and filament preset. Their ``inherits`` chains are
    resolved against the slicer's own bundled profiles. This is for profiles
    bought or downloaded as presets (Painted4Combat and similar), which state
    only what they change and are useless without their parents.

Profiles live in ``Profiles/<id>/profile.json`` next to the app, so they travel
with the folder and can be backed up or shared by copying it.
"""

import json
import os
import re
import unicodedata
import sys
import zipfile
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import platform_support as host    # noqa: E402  where the slicer lives
ROOT = os.path.dirname(HERE)
PROFILE_DIR = os.path.join(ROOT, "Profiles")

PROJECT_SETTINGS = "Metadata/project_settings.config"

# Where OrcaSlicer and Bambu Studio keep the bundled system profiles that
# exported presets inherit from. Only needed for the preset import route.
SLICER_RESOURCES = host.slicer_profile_dirs()

# Keys that describe a preset rather than a setting — never copied across.
META_KEYS = {"from", "inherits", "instantiation", "is_custom_defined", "name",
             "version", "type", "setting_id", "filament_id"}

# Every build plate Orca knows about. A bed-temperature override is written to
# all of them, so the plate picked in the slicer cannot change it.
PLATE_TYPES = ["hot_plate", "cool_plate", "eng_plate", "textured_plate",
               "supertack_plate"]

# Settings a project file carries that describe that particular project rather
# than the printer setup. Carrying them over would drag the old plate contents
# and arrangement into every future export.
PROJECT_ONLY_KEYS = {
    "first_layer_print_sequence", "other_layers_print_sequence",
    "first_layer_sequence_choice", "other_layers_sequence_choice",
    "filament_map", "print_sequence", "from",
}


# Settings that describe the machine itself. If a profile is missing one of
# these, the exported file silently keeps the template's printer.
CRITICAL_KEYS = (
    "printer_model", "printable_area", "printable_height", "gcode_flavor",
    "machine_start_gcode", "nozzle_diameter", "layer_height",
)


class ProfileError(Exception):
    """Raised when a profile cannot be imported, found or read."""


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------

def _slug(text):
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    text = re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-").lower()
    return text or "profile"


def _unique_id(base):
    candidate = base
    counter = 2
    while os.path.isdir(os.path.join(PROFILE_DIR, candidate)):
        candidate = f"{base}-{counter}"
        counter += 1
    return candidate


def store_dir():
    os.makedirs(PROFILE_DIR, exist_ok=True)
    return PROFILE_DIR


def profile_path(profile_id):
    return os.path.join(PROFILE_DIR, profile_id, "profile.json")


def load(profile_id):
    path = profile_path(profile_id)
    if not os.path.isfile(path):
        raise ProfileError(
            f"No profile called '{profile_id}'. Import one from an OrcaSlicer "
            f"project file first.")
    with open(path, "r", encoding="utf-8") as fh:
        profile = json.load(fh)
    profile["id"] = profile_id
    return profile


def save(profile):
    folder = os.path.join(store_dir(), profile["id"])
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, "profile.json"), "w", encoding="utf-8") as fh:
        json.dump(profile, fh, indent=2)
    return profile


def delete(profile_id):
    import shutil
    folder = os.path.join(PROFILE_DIR, profile_id)
    if not os.path.isdir(folder):
        raise ProfileError(f"No profile called '{profile_id}'.")
    shutil.rmtree(folder)


def list_profiles():
    """Every stored profile, as summaries — without the settings payload."""
    if not os.path.isdir(PROFILE_DIR):
        return []
    found = []
    for entry in sorted(os.listdir(PROFILE_DIR)):
        path = os.path.join(PROFILE_DIR, entry, "profile.json")
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as fh:
                profile = json.load(fh)
        except (OSError, ValueError):
            continue
        found.append(summary(dict(profile, id=entry)))
    found.sort(key=lambda p: p["name"].lower())
    return found


SUMMARY_KEYS = (
    "id", "name", "printer_model", "printer_settings_id", "print_settings_id",
    "filament_settings_id", "nozzle", "layer_height", "min_layer_height",
    "max_layer_height", "support_layer_multiplier", "respect_max_layer_height",
    "bed_temp_initial_layer",
    "bed_temp_other_layers", "disable_slicer_supports", "source_kind",
    "source_name", "imported", "setting_count",
)


def summary(profile):
    out = {key: profile.get(key) for key in SUMMARY_KEYS}
    out["support_layer_height"] = support_layer_height(profile)
    out["complete"] = can_build_from_scratch(profile)[0]
    return out


def describe(profile):
    bits = [profile.get("name", profile.get("id", "profile"))]
    if profile.get("printer_model"):
        bits.append(profile["printer_model"])
    if profile.get("layer_height"):
        bits.append(f"{profile['layer_height']} mm layers")
    if profile.get("nozzle"):
        bits.append(f"{profile['nozzle']} mm nozzle")
    return "  ·  ".join(bits)


# ---------------------------------------------------------------------------
# Reading settings out of a slicer's own files
# ---------------------------------------------------------------------------

def _as_scalar(value):
    """Orca stores many per-extruder settings as one-element lists."""
    if isinstance(value, list):
        return value[0] if value else None
    return value


def _as_float(value, default=None):
    try:
        return float(_as_scalar(value))
    except (TypeError, ValueError):
        return default


def read_project_settings(path):
    """Pull the project config out of a slicer project 3MF."""
    try:
        with zipfile.ZipFile(path, "r") as archive:
            names = archive.namelist()
            if PROJECT_SETTINGS not in names:
                raise ProfileError(
                    f"{os.path.basename(path)} is a 3MF but carries no slicer "
                    "settings, so it is a plain model rather than a project. In "
                    "OrcaSlicer use File > Export > Export Project, not Export "
                    "Plate as STL.")
            return json.loads(archive.read(PROJECT_SETTINGS).decode("utf-8"))
    except zipfile.BadZipFile as exc:
        raise ProfileError(f"{os.path.basename(path)} is not a readable 3MF: {exc}")


def find_slicer_resources():
    for path in SLICER_RESOURCES:
        if os.path.isdir(path):
            return path
    return None


def _vendor_dirs(resources):
    """Every vendor folder inside a slicer's profiles directory."""
    if not resources:
        return []
    return [os.path.join(resources, entry) for entry in sorted(os.listdir(resources))
            if os.path.isdir(os.path.join(resources, entry))]


def _preset_names(kind):
    """Names of every installed system preset of a kind: machine/filament/process."""
    resources = find_slicer_resources()
    names = set()
    for vendor in _vendor_dirs(resources):
        folder = os.path.join(vendor, kind)
        if not os.path.isdir(folder):
            continue
        for entry in os.listdir(folder):
            if entry.endswith(".json"):
                names.add(os.path.splitext(entry)[0])
    return sorted(names)


def available_machines():
    """Installed machine presets, minus the abstract 'common' parents."""
    return [n for n in _preset_names("machine")
            if "common" not in n.lower() and "fdm_" not in n.lower()]


def available_filaments():
    return [n for n in _preset_names("filament")
            if "common" not in n.lower() and not n.lower().startswith("fdm_")]


def _find_preset(kind, name):
    """Locate a named system preset in any installed vendor folder."""
    resources = find_slicer_resources()
    for vendor in _vendor_dirs(resources):
        path = os.path.join(vendor, kind, name + ".json")
        if os.path.isfile(path):
            return path
    return None


def _flatten_preset(kind, name, seen=None):
    """Load a system preset and resolve its ``inherits`` chain into one dict."""
    seen = seen or set()
    if not name or name in seen:
        return {}
    seen.add(name)

    path = _find_preset(kind, name)
    if not path:
        return {}
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)

    resolved = _flatten_preset(kind, data.get("inherits"), seen)
    resolved.update({k: v for k, v in data.items() if k not in META_KEYS})
    return resolved


# ---------------------------------------------------------------------------
# Import
# ---------------------------------------------------------------------------

def _profile_from_settings(settings, name, source_kind, source_name,
                           profile_id=None):
    """Build a stored profile record around a complete settings dict."""
    settings = {k: v for k, v in settings.items() if k not in PROJECT_ONLY_KEYS}

    layer_height = _as_float(settings.get("layer_height"))
    if not layer_height:
        raise ProfileError(
            "That file has no layer height, so it is not a usable print "
            "profile. Pick a process preset in the slicer before exporting.")

    nozzle = _as_scalar(settings.get("nozzle_diameter"))
    filament_id = _as_scalar(settings.get("filament_settings_id"))

    profile = {
        "id": profile_id or _unique_id(_slug(name)),
        "name": name,
        "source_kind": source_kind,
        "source_name": source_name,
        "imported": datetime.now().isoformat(timespec="seconds"),

        "printer_model": settings.get("printer_model"),
        "printer_settings_id": settings.get("printer_settings_id"),
        "print_settings_id": settings.get("print_settings_id"),
        "filament_settings_id": filament_id,
        "nozzle": str(nozzle) if nozzle is not None else None,

        "layer_height": layer_height,
        "min_layer_height": _as_float(settings.get("min_layer_height")),
        "max_layer_height": _as_float(settings.get("max_layer_height")),

        # Supports print thick and fast — they are scaffolding, not surface.
        # Twice the miniature's layer height is the Resin2FDM walkthrough's rule.
        "support_layer_multiplier": 2.0,

        # Doubling the layer height can land above what the machine will do on
        # a fine nozzle. Capping is the safe default; turn it off to print
        # supports at the full doubled height anyway, which slicers generally
        # accept for a per-object override.
        "respect_max_layer_height": True,

        # null means "leave whatever the profile itself says". A number
        # overrides it on every plate type.
        "bed_temp_initial_layer": None,
        "bed_temp_other_layers": None,

        "disable_slicer_supports": True,

        "setting_count": len(settings),
        "settings": settings,
    }
    return profile


def import_project(path, name=None):
    """Import a profile from an OrcaSlicer / Bambu Studio project 3MF."""
    if not os.path.isfile(path):
        raise ProfileError(f"No such file: {path}")
    if not path.lower().endswith(".3mf"):
        raise ProfileError(
            f"{os.path.basename(path)} is not a 3MF. Export a project from "
            "OrcaSlicer with File > Export > Export Project.")

    settings = read_project_settings(path)
    if not name:
        printer = settings.get("printer_model") or "Printer"
        process = _as_scalar(settings.get("print_settings_id")) or ""
        layer = _as_scalar(settings.get("layer_height"))
        name = f"{printer} · {process}" if process else f"{printer} · {layer} mm"

    profile = _profile_from_settings(
        settings, name, "project", os.path.basename(path))
    return save(profile)


def import_presets(process_path, machine_name, filament_name, name=None):
    """Import a profile from an exported process preset plus system presets.

    The process preset states only what it changes — often as few as 20 keys,
    with no line widths at all — so its parent chain has to be resolved too, or
    every unstated setting silently keeps whatever Resin2FDM's own template had.
    """
    if not os.path.isfile(process_path):
        raise ProfileError(f"No such file: {process_path}")
    if not find_slicer_resources():
        raise ProfileError(
            "Presets can only be imported when OrcaSlicer or Bambu Studio is "
            "installed, because that is where the parent profiles they inherit "
            "from live. Import an exported project (.3mf) instead.")

    with open(process_path, "r", encoding="utf-8") as fh:
        process = json.load(fh)

    machine = _flatten_preset("machine", machine_name)
    if not machine:
        raise ProfileError(
            f"No installed machine preset called '{machine_name}'. Pick one "
            "from the list — the name has to match the slicer's exactly.")
    filament = _flatten_preset("filament", filament_name)
    if not filament:
        raise ProfileError(f"No installed filament preset called '{filament_name}'.")

    settings = {}
    settings.update(machine)
    settings.update(filament)
    parent = _flatten_preset("process", process.get("inherits"))
    settings.update(parent)
    settings.update({k: v for k, v in process.items() if k not in META_KEYS})

    # Identity, so the slicer's dropdowns show what this actually is.
    settings["printer_settings_id"] = machine_name
    settings["filament_settings_id"] = [filament_name]
    settings["print_settings_id"] = (
        process.get("name") or os.path.splitext(os.path.basename(process_path))[0])
    settings.setdefault("printer_technology", "FFF")

    notes = []
    if not parent and process.get("inherits"):
        notes.append(
            f"The process preset inherits from '{process['inherits']}', which is "
            "not installed in this slicer. Settings it does not state itself "
            "fall back to the slicer default — check line widths before printing.")

    if not name:
        name = f"{settings.get('printer_model') or machine_name} · {settings['print_settings_id']}"

    profile = _profile_from_settings(
        settings, name, "presets", os.path.basename(process_path))
    profile["import_notes"] = notes
    return save(profile)


# ---------------------------------------------------------------------------
# Applying a profile to an exported 3MF
# ---------------------------------------------------------------------------

def support_layer_height(profile):
    """Layer height for the SUPPORTS object, clamped to what the printer allows.

    Resin2FDM's own default is a flat 0.12 whatever the profile says, which
    stops matching as soon as the miniature layer height changes. Doubling the
    miniature's is the walkthrough's rule — but on a fine nozzle double can
    exceed the machine's maximum, so it is capped.
    """
    layer = profile.get("layer_height")
    if not layer:
        return None
    multiplier = profile.get("support_layer_multiplier") or 2.0
    value = layer * multiplier
    ceiling = profile.get("max_layer_height")
    if ceiling and profile.get("respect_max_layer_height", True):
        value = min(value, ceiling)
    floor = profile.get("min_layer_height")
    if floor:
        value = max(value, floor)
    return round(value, 3)


def support_layer_capped(profile):
    """True when the printer's maximum layer height cut the support height down."""
    layer = profile.get("layer_height")
    ceiling = profile.get("max_layer_height")
    if not layer or not ceiling:
        return False
    if not profile.get("respect_max_layer_height", True):
        return False
    wanted = layer * (profile.get("support_layer_multiplier") or 2.0)
    return wanted > ceiling + 1e-9


def build_overlay(profile, base_settings):
    """Work out every project setting that has to change for this run.

    Returns (overlay_dict, notes). The profile's settings replace the template's
    wholesale — it is a complete config, and taking only the keys the template
    already knows about would drop anything the template's slicer version had
    not heard of yet.
    """
    notes = []
    settings = profile.get("settings")
    if not settings:
        raise ProfileError(
            f"Profile '{profile.get('name', profile.get('id'))}' has no stored "
            "settings. Re-import it.")

    overlay = dict(settings)

    # A profile built from presets only carries what those presets state; the
    # rest correctly falls back to the slicer's own defaults, so a plain count
    # of absent keys says nothing. What does matter is a missing setting that
    # describes the machine, because then the exported file would keep the
    # template's printer instead of yours.
    absent = [key for key in CRITICAL_KEYS if not overlay.get(key)]
    if absent:
        notes.append(
            "Your profile does not state " + ", ".join(absent) + ". The exported "
            "file keeps whatever Resin2FDM's own template had there, which is a "
            "different printer — re-import from an OrcaSlicer project export "
            "(File > Export > Export Project) to fix it.")

    # Orca records which printers a process and filament are allowed on. The
    # template Resin2FDM exports carries its own machine's name there, and a
    # profile built from presets often does not state it at all — so the file
    # would arrive claiming to be for a printer you do not own, and the slicer
    # rejects the process ("process not compatible with printer"). Pin both
    # lists to the printer this profile is actually for.
    printer_id = profile.get("printer_settings_id")
    if printer_id:
        overlay["print_compatible_printers"] = [printer_id]
        if not overlay.get("compatible_printers"):
            overlay["compatible_printers"] = [printer_id]

    # Bed temperature, applied to every plate type so the choice of plate in
    # the slicer cannot silently change it. Left alone unless overridden.
    bed_other = profile.get("bed_temp_other_layers")
    bed_initial = profile.get("bed_temp_initial_layer")
    for plate in PLATE_TYPES:
        if bed_other is not None and f"{plate}_temp" in overlay:
            overlay[f"{plate}_temp"] = [str(bed_other)]
        if bed_initial is not None and f"{plate}_temp_initial_layer" in overlay:
            overlay[f"{plate}_temp_initial_layer"] = [str(bed_initial)]

    # Miniature profiles normally ship with slicer supports switched on, since
    # they are written for printing minis the ordinary way. In this workflow the
    # supports already exist as real geometry — the converted resin supports —
    # so leaving this on makes the slicer grow a second set of tree supports
    # around and through them.
    if profile.get("disable_slicer_supports", True):
        overlay["enable_support"] = "0"

    return overlay, notes


# Settings that only a slicer's own project export carries: they are computed
# per project, not stated by any preset. Without them the config is not one the
# slicer can load, so a 3MF built from scratch around it is rejected.
PROJECT_LEVEL_KEYS = ("filament_ids", "flush_volumes_matrix", "curr_bed_type")


def can_build_from_scratch(profile):
    """Whether this profile is complete enough to build a 3MF around.

    Merging a profile into a 3MF the add-on already wrote works with anything —
    the settings it does not state are already in the file. Building the 3MF
    from nothing is stricter: the config has to stand on its own.

    Returns (ok, reason).
    """
    settings = profile.get("settings") or {}
    missing = [k for k in PROJECT_LEVEL_KEYS if k not in settings]
    if not missing:
        return True, None
    return False, (
        f"'{profile.get('name', profile.get('id'))}' was built from presets, "
        "which state only what they change — so it is not a complete slicer "
        "configuration. That is fine with the paid Resin2FDM add-on, which "
        "writes its own 3MF, but the free one leaves plain STLs and this tool "
        "has to build the 3MF itself, which needs the full picture.\n"
        "    Fix it in OrcaSlicer: pick this printer, filament and process, "
        "then File > Export > Export Project, and import that file as a new "
        "profile.")


def full_settings(profile):
    """The complete project config to build a 3MF around."""
    ok, reason = can_build_from_scratch(profile)
    if not ok:
        raise ProfileError(reason)
    overlay, notes = build_overlay(profile, profile.get("settings") or {})
    return overlay, notes


def check(profile):
    """Warnings worth showing before a run. Returns a list of strings."""
    warnings = []
    if support_layer_capped(profile):
        warnings.append(
            f"Supports capped at {support_layer_height(profile)} mm — "
            f"{profile['layer_height'] * (profile.get('support_layer_multiplier') or 2.0):.3f} mm "
            f"would be over this printer's {profile['max_layer_height']} mm maximum.")
    if profile.get("printer_technology") == "SLA":
        warnings.append("This profile is for a resin printer, not an FDM one.")
    for note in profile.get("import_notes") or []:
        warnings.append(note)
    return warnings
