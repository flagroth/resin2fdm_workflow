"""
Blender-side worker for the Resin2FDM workflow tool.

Runs inside Blender in background mode:

    blender --background --python r2fdm_blender.py -- <job.json>

The job file is written by r2fdm.py and lists the models to convert plus the
Resin2FDM settings to use. Progress is reported back on stdout as lines
prefixed with ``@@R2FDM@@`` followed by a JSON object, so the host tool can
parse them without depending on Blender's own console noise.

Two editions of the add-on exist and they are not the same code base:

  * **Resin2FDM Advanced** — installs as a Blender extension and ships a
    ``scripting`` module with a whole-pipeline ``process_model()``, tip
    detection, mesh repair and a settings-carrying 3MF export.
  * **Resin2FDM Lite** — the free one. A single-file legacy add-on with ten
    operators and nothing else: no scripting module, no tip handling, no 3MF.
    Its import and export operators open a file browser, which never returns in
    background mode, so this worker does the file I/O itself and calls only the
    operators that work headless.

Both routes end at the same place: a miniature and a supports object, exported.
Where Lite leaves plain STLs, the host assembles the 3MF afterwards.

Why this exists instead of the shipped batch_cli.py: that script does
``from Resin2FDM.scripting import batch_process``, which only resolves when
Resin2FDM is installed the legacy way. Installed as a Blender extension the
module lives at ``bl_ext.<repo>.Resin2FDM``, and the plain import raises
ModuleNotFoundError. resolve_addon() below finds every install style.
"""

import importlib
import json
import os
import sys
import traceback


def emit(event, **fields):
    """Print one machine-readable progress record for the host tool."""
    fields["event"] = event
    print("@@R2FDM@@ " + json.dumps(fields), flush=True)


# ---------------------------------------------------------------------------
# Finding the add-on
# ---------------------------------------------------------------------------

ADVANCED_NAMES = ("resin2fdm",)
LITE_HINTS = ("lite",)


def _addon_candidates():
    """Every installed module that looks like one of the Resin2FDM add-ons."""
    import addon_utils

    found = []
    for module in addon_utils.modules():
        leaf = module.__name__.split(".")[-1]
        squashed = leaf.replace(" ", "").replace("_", "").lower()
        if squashed.startswith("resin2fdm"):
            found.append((module.__name__, "lite" if "lite" in squashed else "advanced"))
    return found


def resolve_addon():
    """Locate, enable and import whichever Resin2FDM is installed.

    Returns (edition, module_name, scripting_module_or_None). Advanced is
    preferred when both are present, because it can do strictly more.
    """
    import addon_utils

    candidates = _addon_candidates()
    if not candidates:
        raise RuntimeError(
            "No Resin2FDM add-on is installed in this Blender.\n"
            "Install the free Lite version, or the paid Advanced one:\n"
            "  blender --command extension install-file -r user_default -e "
            "Resin2FDM-Advanced.zip")

    # Prefer Advanced when both are installed: it can do strictly more. An
    # explicit choice wins, which is what RESIN2FDM_EDITION is for.
    wanted = os.environ.get("RESIN2FDM_EDITION", "").strip().lower()
    candidates.sort(key=lambda item: 0 if item[1] == "advanced" else 1)
    if wanted in ("lite", "advanced"):
        preferred = [c for c in candidates if c[1] == wanted]
        if preferred:
            candidates = preferred
    name, edition = candidates[0]

    if not addon_utils.check(name)[1]:
        addon_utils.enable(name, default_set=True, persistent=True)

    addon = importlib.import_module(name)
    sys.modules.setdefault("Resin2FDM", addon)

    scripting = None
    if edition == "advanced":
        try:
            scripting = importlib.import_module(name + ".scripting")
            sys.modules.setdefault("Resin2FDM.scripting", scripting)
        except ImportError:
            # An extension layout without the scripting module is really a Lite
            # install under an Advanced-looking name.
            edition = "lite"

    return edition, name, scripting


def feature_report(module_name, edition):
    """What this install can actually do, so the host can drop what it cannot."""
    if edition == "lite":
        # Lite's ten operators cover splitting, assigning, thickening, the level
        # cube and export. Everything else in the workflow is absent.
        return {
            "tip_detection": False, "support_tips": False,
            "manifold_repair": False, "detection_ops": False,
            "auto_select": False, "tips_features": False,
            "enhanced_3mf": False,
        }
    info = {}
    try:
        flags = importlib.import_module(module_name + ".feature_flags")
        info = dict(flags.features.get_info())
    except Exception:
        pass
    try:
        integration = importlib.import_module(module_name + ".threemf_integration")
        info["enhanced_3mf"] = bool(integration.threemf_io.available)
    except Exception:
        info["enhanced_3mf"] = False
    return info


# ---------------------------------------------------------------------------
# Scene helpers
# ---------------------------------------------------------------------------

# A properly supported miniature separates into dozens or hundreds of pieces.
# Anything under this is suspicious; a single part means the supports share
# vertices with the model and cannot be split at all.
SUSPICIOUS_PART_COUNT = 4


def _clear_scene():
    """Empty the scene without touching preferences.

    read_factory_settings() would also reset the add-on state and unregister
    Resin2FDM's operators, so the pipeline would fail with "bpy.ops.
    resin2fdm.prepare_scene could not be found" straight afterwards.
    """
    import bpy

    if bpy.context.mode != "OBJECT":
        bpy.ops.object.mode_set(mode="OBJECT")
    bpy.ops.object.select_all(action="SELECT")
    bpy.ops.object.delete(use_global=False)
    try:
        bpy.ops.outliner.orphans_purge(do_local_ids=True, do_linked_ids=True,
                                       do_recursive=True)
    except Exception:
        pass          # purging is only housekeeping; never fail the run for it


def _import_model(filepath):
    """Import STL/OBJ/3MF with whichever operator this Blender provides."""
    import bpy

    extension = os.path.splitext(filepath)[1].lower()
    if extension == ".stl":
        if hasattr(bpy.ops.wm, "stl_import"):
            bpy.ops.wm.stl_import(filepath=filepath)
        else:
            bpy.ops.import_mesh.stl(filepath=filepath)
    elif extension == ".obj":
        if hasattr(bpy.ops.wm, "obj_import"):
            bpy.ops.wm.obj_import(filepath=filepath)
        else:
            bpy.ops.import_scene.obj(filepath=filepath)
    elif extension == ".3mf":
        # Only available when a 3MF add-on is installed; the host warns first.
        bpy.ops.import_mesh.threemf(filepath=filepath)
    else:
        raise RuntimeError(f"Cannot import {extension} files.")


def _export_stl(filepath, objects):
    """Export the given objects to one STL, on old and new Blender alike."""
    import bpy

    bpy.ops.object.select_all(action="DESELECT")
    for obj in objects:
        obj.select_set(True)
    bpy.context.view_layer.objects.active = objects[0]

    if hasattr(bpy.ops.wm, "stl_export"):
        bpy.ops.wm.stl_export(filepath=filepath, export_selected_objects=True,
                              global_scale=1.0)
    else:
        bpy.ops.export_mesh.stl(filepath=filepath, use_selection=True,
                                global_scale=1.0)
    return os.path.isfile(filepath)


def count_loose_parts(filepath):
    """Import a model on its own and count its disconnected pieces.

    Resin2FDM warns about welded geometry with a popup, which never appears in
    background mode — so the pipeline would run on, treat the fused supports as
    part of the miniature, and export a model with its supports still attached.
    Checking first turns that silent wrong answer into a clear failure.
    """
    import bpy

    _clear_scene()
    if os.path.splitext(filepath)[1].lower() not in (".stl", ".obj"):
        return None          # 3MF and anything else: let the pipeline judge

    try:
        _import_model(filepath)
    except Exception:
        return None

    meshes = [o for o in bpy.context.scene.objects if o.type == "MESH"]
    if not meshes:
        return None

    bpy.ops.object.select_all(action="SELECT")
    bpy.context.view_layer.objects.active = meshes[0]
    bpy.ops.object.mode_set(mode="EDIT")
    bpy.ops.mesh.select_all(action="SELECT")
    bpy.ops.mesh.separate(type="LOOSE")
    bpy.ops.object.mode_set(mode="OBJECT")

    parts = len([o for o in bpy.context.scene.objects if o.type == "MESH"])
    _clear_scene()
    return parts


WELDED_ERROR = (
    "The supports are welded into the miniature — the two meshes were combined "
    "into one solid, so there is nothing to separate. Use this model's "
    "unsupported version and let the tool generate supports for it instead."
)


# ---------------------------------------------------------------------------
# Choosing which parts are the miniature
# ---------------------------------------------------------------------------

def select_by_size_gap(expected_minis=None):
    """Select the miniature bodies among the loose parts, by face count.

    Resin2FDM's own auto-select is volume-gap based and tuned for a single mini,
    so on a plate carrying several it leaves most mini bodies in SUPPORTS. Face
    count separates them far more cleanly: a mini body is tens of thousands of
    faces, a support column a few hundred, with a large multiplicative gap
    between the two clusters.

    This is also the whole selection step for Lite, which has no auto-select.
    """
    import bpy

    candidates = [
        o for o in bpy.context.scene.objects
        if o.type == "MESH"
        and not o.get("resin2fdm_managed")
        and not o.name.upper().startswith(("SUPPORT", "MINIATURE", "BASE"))
    ]
    if not candidates:
        return False

    ranked = sorted(candidates, key=lambda o: len(o.data.polygons), reverse=True)
    counts = [len(o.data.polygons) for o in ranked]

    # The largest multiplicative jump in the sorted face counts is the boundary
    # between mini bodies (big) and supports (small). Scan only the top slice —
    # supports vastly outnumber minis.
    best_ratio, cut = 0.0, None
    for i in range(1, min(len(counts), 200)):
        if counts[i] > 0 and counts[i - 1] / counts[i] > best_ratio:
            best_ratio, cut = counts[i - 1] / counts[i], i
    threshold = (counts[cut - 1] + counts[cut]) / 2.0 if cut else 0

    minis = [o for o in ranked if len(o.data.polygons) > threshold]
    bpy.ops.object.select_all(action="DESELECT")
    for obj in minis:
        obj.select_set(True)
    if minis:
        bpy.context.view_layer.objects.active = minis[0]

    emit("split", minis=len(minis), parts=len(candidates),
         expected=expected_minis, gap=round(best_ratio, 1))
    if expected_minis and len(minis) != expected_minis:
        emit("warning", message=(
            f"Separated {len(minis)} miniatures but {expected_minis} were sent "
            f"for supporting — check the result before printing."))
    return bool(minis)


def _set_slider(prop_name, value):
    """Fija un slider del add-on, sea un float directo o un grupo con .thickness."""
    import bpy

    scene = bpy.context.scene
    if not hasattr(scene, prop_name):
        return False
    current = getattr(scene, prop_name)
    if isinstance(current, (int, float)):
        setattr(scene, prop_name, value)
        return True
    for attr in ("thickness", "value"):
        if hasattr(current, attr):
            setattr(current, attr, value)
            return True
    return False

# ---------------------------------------------------------------------------
# The Lite pipeline
# ---------------------------------------------------------------------------

def process_lite(filepath, output_folder, settings, expected_minis=None):
    """Run the conversion using only the operators Lite provides.

    Returns a record shaped like the Advanced path's.
    """
    import time

    import bpy

    start = time.time()
    base = os.path.splitext(os.path.basename(filepath))[0]
    record = {"input": filepath, "success": False, "exported": [],
              "parts": {}, "elapsed": 0.0, "error": None, "reason": None}

    try:
        _clear_scene()
        _import_model(filepath)

        if not [o for o in bpy.context.scene.objects if o.type == "MESH"]:
            record.update(error="Nothing was imported from this file.",
                          reason="import_failed")
            return record

        bpy.ops.resin2fdm.split_by_loose_parts()

        if not select_by_size_gap(expected_minis):
            record.update(error="Could not tell the miniature from its supports.",
                          reason="split_failed")
            return record

        # Lite merges everything that is not selected into SUPPORTS, and refuses
        # when there is nothing left over — which is what a model with no
        # supports at all looks like.
        result = bpy.ops.resin2fdm.assign_miniature()
        if "FINISHED" not in result:
            record.update(
                error=("Nothing was left over to become supports, so this model "
                       "looks like a bare miniature with no resin supports on it."),
                reason="no_supports")
            return record

        supports = bpy.context.scene.objects.get("SUPPORTS")
        miniature = bpy.context.scene.objects.get("MINIATURE")
        if supports is None or miniature is None:
            record.update(error="The add-on did not produce both objects.",
                          reason="split_failed")
            return record

        thickness = settings.get("support_thickness")
        if thickness:
            if not _set_slider("resin2fdm_thickness_slider", float(thickness)):
                emit("warning", message="No se pudo fijar el grosor de los supports; "
                                        "se usa el valor por defecto del add-on.")
        bpy.context.view_layer.objects.active = supports
        bpy.ops.resin2fdm.thicken()
        bpy.ops.resin2fdm.apply_thickness()

        # The level cube gives the slicer a first layer to grip; Lite joins it
        # into MINIATURE itself.
        bpy.ops.resin2fdm.generate_level()

        os.makedirs(output_folder, exist_ok=True)
        mini_path = os.path.join(output_folder, f"{base}-miniature.stl")
        supp_path = os.path.join(output_folder, f"{base}-supports.stl")

        miniature = bpy.context.scene.objects.get("MINIATURE")
        supports = bpy.context.scene.objects.get("SUPPORTS")
        if not _export_stl(mini_path, [miniature]):
            record.update(error="The miniature could not be exported.",
                          reason="export_failed")
            return record
        if not _export_stl(supp_path, [supports]):
            record.update(error="The supports could not be exported.",
                          reason="export_failed")
            return record

        record["exported"] = [mini_path, supp_path]
        record["parts"] = {"miniature": mini_path, "supports": supp_path}
        record["success"] = True
    except Exception:
        record["error"] = traceback.format_exc(limit=3)
        record["reason"] = "exception"

    record["elapsed"] = round(time.time() - start, 1)
    return record


# ---------------------------------------------------------------------------
# The Advanced pipeline
# ---------------------------------------------------------------------------

def process_advanced(scripting, filepath, output_folder, settings, features):
    """Run the add-on's own whole-pipeline entry point."""
    result = scripting.process_model(
        filepath=filepath,
        output_folder=output_folder,
        support_thickness=settings.get("support_thickness"),
        tips_thickness=settings.get("tips_thickness"),
        export_mode=settings.get("export_mode", "3mf"),
        run_tip_detection=settings.get("run_tip_detection", True),
        run_mesh_repair=settings.get("run_mesh_repair", False),
        auto_select_sensitivity=settings.get("auto_select_sensitivity", 50),
        separate_tips=settings.get("separate_tips", False),
        tip_type=settings.get("tip_type"),
        tip_sensitivity=settings.get("tip_sensitivity"),
        skip_support_repair=settings.get("skip_support_repair", False),
        slicer_profile=settings.get("slicer_profile"),
        support_preset=settings.get("support_preset"),
        use_enhanced_3mf=settings.get("use_enhanced_3mf", True),
    )
    record = {
        "input": filepath,
        "success": bool(result.success),
        "exported": list(result.exported_files),
        "elapsed": round(result.elapsed, 1),
        "error": result.error,
        "reason": None if result.success else "addon_error",
        "parts": {},
    }
    # An STL export gives the host the pieces it needs to build the 3MF itself.
    for path in record["exported"]:
        lowered = path.lower()
        if lowered.endswith("-miniature.stl"):
            record["parts"]["miniature"] = path
        elif lowered.endswith("-supports.stl"):
            record["parts"]["supports"] = path
        elif lowered.endswith("-support_tips.stl"):
            record["parts"]["tips"] = path
    return record


def downgrade_settings(settings, features):
    """Drop anything this install cannot do, and say what was dropped."""
    dropped = []
    if settings.get("run_tip_detection") and not features.get("tip_detection"):
        settings["run_tip_detection"] = False
        dropped.append("tip detection")
    if settings.get("run_mesh_repair") and not features.get("manifold_repair"):
        settings["run_mesh_repair"] = False
        dropped.append("mesh repair")
    if settings.get("separate_tips") and not features.get("support_tips"):
        settings["separate_tips"] = False
        dropped.append("separate tips")
    if settings.get("auto_select_sensitivity") is not None \
            and not features.get("detection_ops") and not settings.get("merged"):
        settings["auto_select_sensitivity"] = None
        dropped.append("auto-select")
    return dropped


# ---------------------------------------------------------------------------

def main():
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    if not argv:
        emit("fatal", error="No job file passed to the Blender worker.")
        sys.exit(2)

    with open(argv[0], "r", encoding="utf-8") as fh:
        job = json.load(fh)

    try:
        edition, module_name, scripting = resolve_addon()
    except Exception as exc:
        emit("fatal", error=str(exc), reason="addon_missing")
        sys.exit(2)

    features = feature_report(module_name, edition)
    emit("addon_ready", module=module_name, edition=edition, features=features)

    settings = job["settings"]

    # Probe-only runs exist so the app can show what this install can do without
    # converting anything.
    if job.get("probe"):
        emit("batch_done", succeeded=0, total=0)
        return

    dropped = downgrade_settings(settings, features)
    if dropped:
        emit("downgraded", dropped=dropped, edition=edition)

    expected_minis = settings.get("expected_minis")

    if edition == "advanced":
        # Support objects print at their own layer height. Resin2FDM reads that
        # from a scene property that process_model never sets, so it would stay
        # at the add-on default no matter which profile was chosen. The scene is
        # rebuilt inside process_model, so the value has to be applied after
        # that and before the export — which is exactly where _export runs.
        support_layer_height = settings.get("support_layer_height")
        if support_layer_height:
            import bpy

            original_export = scripting._export

            def export_with_support_layer_height(*args, **kwargs):
                try:
                    bpy.context.scene.resin2fdm_orca_layer_height = float(support_layer_height)
                except Exception as exc:
                    emit("warning", message=f"Could not set support layer height: {exc}")
                return original_export(*args, **kwargs)

            scripting._export = export_with_support_layer_height

        # Merged plates carry many minis at once, which the add-on's own
        # selector was never meant for. Swap in the face-count classifier.
        if settings.get("merged"):
            scripting.select_miniature_parts = (
                lambda sensitivity=None: select_by_size_gap(expected_minis))
            emit("merged_mode", expected=expected_minis)

    results = []
    models = job["models"]
    for index, model in enumerate(models, 1):
        src = model["input"]
        out_dir = model["output_folder"]
        os.makedirs(out_dir, exist_ok=True)
        emit("model_start", index=index, total=len(models),
             name=os.path.basename(src))

        try:
            parts = count_loose_parts(src)
        except Exception:
            parts = None

        if parts == 1:
            record = {"input": src, "success": False, "exported": [], "parts": {},
                      "elapsed": 0.0, "loose_parts": 1,
                      "reason": "welded", "error": WELDED_ERROR}
            results.append(record)
            emit("model_done", index=index, **record)
            continue

        if parts is not None and parts < SUSPICIOUS_PART_COUNT:
            emit("warning", message=(
                f"{os.path.basename(src)} separated into only {parts} pieces — "
                f"its supports may be partly welded on. Check the result."))

        try:
            if edition == "lite":
                record = process_lite(src, out_dir, settings, expected_minis)
            else:
                record = process_advanced(scripting, src, out_dir, settings, features)
        except Exception:
            record = {"input": src, "success": False, "exported": [], "parts": {},
                      "elapsed": 0.0, "reason": "exception",
                      "error": traceback.format_exc(limit=3)}

        results.append(record)
        emit("model_done", index=index, **record)

    with open(job["result_file"], "w", encoding="utf-8") as fh:
        json.dump({"results": results, "edition": edition, "features": features}, fh, indent=2)

    emit("batch_done", succeeded=sum(1 for r in results if r["success"]),
         total=len(results))


if __name__ == "__main__":
    main()
