#!/usr/bin/env python3
"""
Resin2FDM workflow tool — one run from a miniature to a sliceable file.

    r2fdm.py MODEL [MODEL ...]

For each model it will, as needed:

  1. Generate resin supports in Lychee Slicer — hands-off when it can drive
     Lychee itself, otherwise by opening Lychee with your models loaded and
     waiting for you to export them.
  2. Convert with Resin2FDM in Blender, headlessly: separate the miniature from
     its supports, thicken the supports so they survive FDM, level, export.
  3. Put your print profile inside the result, so the file opens in OrcaSlicer
     already set up for your printer — including supports at their own,
     thicker layer height.

The tool has no built-in printer. Import a profile once (an OrcaSlicer project
export, or a process preset plus an installed machine and filament) and every
run uses it.

Run with --help for options.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.parse
import uuid
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import deps             # noqa: E402  what is installed, and whether it is enough
import lychee           # noqa: E402  drives Lychee Slicer over CDP
import platform_support as host   # noqa: E402  desktop jobs, per platform
import profiles         # noqa: E402  the imported print-profile store
import stats            # noqa: E402  how many miniatures this copy has done
import threemf_build    # noqa: E402  assembles a 3MF from exported STL parts
import threemf_patch    # noqa: E402  rewrites settings inside an exported 3MF

ROOT = os.path.dirname(HERE)

RUNS_DIR = os.path.join(ROOT, "runs")
LOG_DIR = os.path.join(ROOT, "logs")
CONFIG_FILE = os.path.join(ROOT, "config.json")

MODEL_EXTENSIONS = {".stl", ".obj", ".3mf"}

# Filename hints used only to pre-fill the "does this already have supports?"
# prompt. Always confirmed before anything happens.
SUPPORTED_HINTS = ("support", "presup", "pre-sup", "_sup", "supported")
UNSUPPORTED_HINTS = ("supportless", "no support", "nosupport", "unsupported", "no_support")

DEFAULT_CONFIG = {
    "_comment": "Defaults for the Resin2FDM workflow tool. Edit freely.",

    "_profile_note": (
        "Which imported print profile to use, by id. Profiles live in the "
        "Profiles folder next to this file; import one from the app, or with "
        "--import-project / --import-preset."
    ),
    "profile": None,

    "_thickness_note": (
        "Added to the existing resin support diameter, not the final size. "
        "Tuned for a 0.2 mm nozzle: resin supports are typically 0.5-0.6 mm, so "
        "+0.4 lands near the 1.0 mm the Resin2FDM docs recommend as the thin end "
        "of the range. Raise both if supports snap off mid-print; lower them if "
        "they are hard to remove. On a 0.4 nozzle, start around +0.6."
    ),
    "support_thickness": 0.4,
    "tips_thickness": 0.3,

    "_batch_note": (
        "With several models that need supports: 'together' stages them all and "
        "supports them in one session; 'one-at-a-time' carries each model all "
        "the way through before the next is staged."
    ),
    "batch_mode": "together",

    "_auto_lychee_note": (
        "Drive Lychee automatically: clear the plate, arrange, auto-support and "
        "export, with no clicking. Needs Lychee running and macOS Accessibility "
        "permission for its save dialog. Falls back to asking you to do it by "
        "hand if anything goes wrong, so a run is never lost."
    ),
    "auto_lychee": True,

    "_merged_note": (
        "Lychee's free version exports the whole plate as one file rather than "
        "one file per model. Leave true for that. Set false if your support app "
        "can write a separate file per miniature."
    ),
    "merged_export": True,

    "_export_mode_note": (
        "'auto' lets the tool decide: the paid add-on writes a 3MF with settings "
        "in it, and without that the parts come out as STLs and the 3MF is "
        "assembled here. Force it with '3mf' or 'both' if you ever need to."
    ),
    "export_mode": "auto",
    "auto_select_sensitivity": 50,
    "run_tip_detection": True,
    "run_mesh_repair": False,
    "separate_tips": False,
    "tip_type": "CONICAL",
    "tip_sensitivity": None,
    "skip_support_repair": False,
    "slicer_profile": None,
    "support_preset": None,
    "use_enhanced_3mf": True,

    "_support_note": (
        "The app shows a button that opens this link, next to a count of how "
        "many miniatures it has converted. Empty means no button. Change it "
        "with: r2fdm.py --set-support <url>"
    ),
    "support_url": "https://ko-fi.com/arielshalem",
    "support_label": "Support this tool · $3",
    "_minutes_note": (
        "What the 'time saved' line is built from. Four minutes per miniature "
        "is a deliberately low estimate of doing it by hand: importing, "
        "arranging, supporting, exporting, then the Blender steps."
    ),
    "minutes_saved_per_miniature": 4,

    "slicer_app": "OrcaSlicer",
    "open_slicer": True,
    "blender_path": "",
    "support_app": "LycheeSlicer",
    "remember_last_choice": True,
}


# ---------------------------------------------------------------------------
# Console helpers
# ---------------------------------------------------------------------------

BOLD, DIM, GREEN, YELLOW, RED, BLUE, RESET = (
    "\033[1m", "\033[2m", "\033[32m", "\033[33m", "\033[31m", "\033[34m", "\033[0m"
)

# Set by --events. When on, the tool also prints one JSON line per milestone so
# the app front end can follow along without parsing decorated console text.
EMIT_EVENTS = False
# Set by --no-prompt. Every question then answers itself from the flags and
# config instead of blocking on input, which is what the app needs.
NO_PROMPT = False


def say(msg=""):
    print(msg, flush=True)


def emit_event(kind, **fields):
    if EMIT_EVENTS:
        fields["event"] = kind
        print("@@UI@@ " + json.dumps(fields), flush=True)


def step(msg):
    say(f"\n{BLUE}{BOLD}> {msg}{RESET}")


def ok(msg):
    say(f"  {GREEN}OK{RESET} {msg}")


def warn(msg):
    say(f"  {YELLOW}!{RESET} {msg}")
    emit_event("warning", message=msg)


def fail(msg):
    say(f"  {RED}x{RESET} {msg}")


def ask_yes_no(question, default=True):
    if NO_PROMPT:
        return default
    suffix = "Y/n" if default else "y/N"
    try:
        answer = input(f"  {question} [{suffix}] ").strip().lower()
    except EOFError:
        return default
    if not answer:
        return default
    return answer.startswith("y")


def choose(title, options, default_key):
    """options is a list of (key, label). Returns a key."""
    if NO_PROMPT or not options:
        return default_key
    say(f"\n  {BOLD}{title}{RESET}")
    for index, (key, label) in enumerate(options, 1):
        marker = "*" if key == default_key else " "
        say(f"   {marker} {index}. {label}")
    try:
        answer = input(f"  Choose 1-{len(options)} [{default_key}]: ").strip()
    except EOFError:
        return default_key
    if not answer:
        return default_key
    if answer.isdigit() and 1 <= int(answer) <= len(options):
        return options[int(answer) - 1][0]
    return answer if any(key == answer for key, _ in options) else default_key


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def load_config():
    config = dict(DEFAULT_CONFIG)
    if os.path.isfile(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as fh:
                config.update(json.load(fh))
        except (OSError, ValueError) as exc:
            warn(f"Could not read config.json ({exc}); using defaults.")
    return config


def write_default_config():
    if not os.path.isfile(CONFIG_FILE):
        with open(CONFIG_FILE, "w", encoding="utf-8") as fh:
            json.dump(DEFAULT_CONFIG, fh, indent=2)


def remember(**values):
    """Persist a few menu choices without letting one-off flags leak in."""
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as fh:
            stored = json.load(fh)
    except (OSError, ValueError):
        stored = {}
    stored.update(values)
    try:
        with open(CONFIG_FILE, "w", encoding="utf-8") as fh:
            json.dump(stored, fh, indent=2)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Input collection
# ---------------------------------------------------------------------------

def collect_models(paths):
    """Expand the given files/folders into a sorted list of model files."""
    found = []
    for path in paths:
        path = os.path.abspath(os.path.expanduser(path))
        if os.path.isdir(path):
            for entry in sorted(os.listdir(path)):
                full = os.path.join(path, entry)
                if os.path.isfile(full) and os.path.splitext(entry)[1].lower() in MODEL_EXTENSIONS:
                    found.append(full)
        elif os.path.isfile(path):
            if os.path.splitext(path)[1].lower() in MODEL_EXTENSIONS:
                found.append(path)
            else:
                warn(f"Skipping unsupported file type: {os.path.basename(path)}")
        else:
            warn(f"Not found: {path}")
    return found


def guess_has_supports(path):
    """Best guess from the filename, used only to pre-fill the prompt."""
    name = os.path.basename(path).lower()
    if any(hint in name for hint in UNSUPPORTED_HINTS):
        return False
    if any(hint in name for hint in SUPPORTED_HINTS):
        return True
    return None


def snapshot(folder):
    """Map of filename -> size for model files currently in a folder."""
    result = {}
    if not os.path.isdir(folder):
        return result
    for entry in os.listdir(folder):
        if os.path.splitext(entry)[1].lower() in MODEL_EXTENSIONS:
            try:
                result[entry] = os.path.getsize(os.path.join(folder, entry))
            except OSError:
                pass
    return result


CONTINUE_SENTINEL = ".continue"


def new_run_dir():
    """A fresh, isolated working folder for one run: runs/<stamp>-<id>/.

    Keeping each run's staging and export folders separate stops files piling up
    in one shared inbox, and makes new-export detection trivial: the watch
    folder starts empty, so anything appearing in it belongs to this run.
    """
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    run = os.path.join(RUNS_DIR, f"{stamp}-{uuid.uuid4().hex[:6]}")
    os.makedirs(run, exist_ok=True)
    return run


# ---------------------------------------------------------------------------
# Stage 1 — resin support generation
# ---------------------------------------------------------------------------

def run_lychee(export_dir):
    """Drive Lychee end to end. Returns True if a file was exported."""
    emit_event("supports_step", stage="driving",
               detail="Arranging and generating supports in Lychee")
    say(f"  {DIM}Driving Lychee: arrange, auto-support, export...{RESET}")

    handlers = {
        "objects": lambda e: ok(f"Lychee has {e.get('count')} object(s) loaded"),
        "arrange": lambda e: emit_event("supports_step", stage="arranging",
                                        detail="Arranging the plate"),
        "supporting": lambda e: emit_event(
            "supports_step", stage="supporting",
            detail="Generating supports — this is the slow part"),
        "supports_done": lambda e: ok(f"Supports generated ({e.get('count')})"),
        "export_click": lambda e: emit_event(
            "supports_step", stage="exporting",
            detail="Exporting — waiting out Lychee's free-version advert"),
        "awaiting_save_sheet": lambda e: emit_event(
            "supports_step", stage="saving", detail="Filling in the save dialog"),
        "saved": lambda e: ok(f"Lychee exported {e.get('file')}"),
        "modal": lambda e: say(f"  {DIM}dismissed {e.get('detail', 'dialog')}{RESET}"),
        "error": lambda e: warn(f"Lychee: {e.get('message')}"),
    }

    # The driver runs in its own process so a hung Lychee cannot take the run
    # with it, and so its events can be followed line by line.
    command = [sys.executable, os.path.join(HERE, "lychee.py"), "drive", export_dir]
    try:
        process = subprocess.Popen(command, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, text=True, bufsize=1)
    except OSError as exc:
        warn(f"Could not start the Lychee driver ({exc}).")
        return False

    for line in process.stdout:
        line = line.strip()
        if not line.startswith("@@LY@@ "):
            continue
        try:
            event = json.loads(line[len("@@LY@@ "):])
        except ValueError:
            continue
        handler = handlers.get(event.get("step"))
        if handler:
            handler(event)

    process.wait()
    return process.returncode == 0


def support_round(model_paths, needs_dir, watch_dir, config,
                  expect_files=None, auto_lychee=True, timeout_minutes=180):
    """Get resin supports onto every staged model, then collect the exports.

    Handles one model or a whole batch identically: every model is staged, the
    support app is opened with them loaded, and the watch folder is polled until
    as many finished exports have appeared as were asked for.

    Stopping early is always possible — drop a file called ``.continue`` into the
    watch folder (which is what the app's Continue button does), or press Ctrl-C.
    Whatever has landed so far is used.

    Returns the paths of the exports that appeared.
    """
    app_name = config.get("support_app", "LycheeSlicer")
    os.makedirs(needs_dir, exist_ok=True)
    os.makedirs(watch_dir, exist_ok=True)

    sentinel = os.path.join(watch_dir, CONTINUE_SENTINEL)
    if os.path.exists(sentinel):
        os.remove(sentinel)

    staged = []
    for model in model_paths:
        target = os.path.join(needs_dir, os.path.basename(model))
        if os.path.abspath(target) != os.path.abspath(model):
            shutil.copy2(model, target)
        staged.append(target)

    before = snapshot(watch_dir)
    wanted = len(staged)
    want_files = expect_files or wanted
    merged = want_files < wanted

    if auto_lychee and not lychee.installed():
        warn("Lychee Slicer is not installed, so supports cannot be generated "
             "automatically.")
        auto_lychee = False

    emit_event("supports_started", count=wanted,
               models=[os.path.basename(p) for p in staged],
               staging_dir=needs_dir, watch_dir=watch_dir,
               app=app_name, auto=auto_lychee, merged=merged)

    step(f"Generating resin supports for {wanted} model(s)")
    for path in staged:
        say(f"    - {os.path.basename(path)}")

    # Lychee registers STL/OBJ/3MF as document types, so the staged files can be
    # handed straight to it — no manual drag.
    # Clear before handing the models over, never after: a second clear would
    # wipe the import that had just landed and leave an empty plate.
    if auto_lychee:
        cleared = lychee.clear_scene()
        if cleared and cleared[0]:
            ok(f"Cleared Lychee's plate ({cleared[0]} -> {cleared[1]})")
    host.open_with(app_name, staged, executable=host.lychee_executable())

    if auto_lychee:
        # Wait for the import to actually finish rather than for a fixed guess:
        # a small mini lands in under a second, a dense one can take half a
        # minute, and the old flat wait paid the worst case every time.
        loaded = lychee.wait_for_objects(count=wanted, timeout=120)
        if loaded:
            ok(f"Lychee loaded {loaded} object(s)")
        if not run_lychee(watch_dir):
            warn("The hands-off run did not finish — take over in Lychee.")
            auto_lychee = False

    if not auto_lychee:
        _prompt_for_manual_supports(app_name, staged, watch_dir, want_files, merged)

    return _wait_for_exports(watch_dir, before, want_files, sentinel, timeout_minutes)


def _prompt_for_manual_supports(app_name, staged, watch_dir, want_files, merged):
    """Explain what to do in the support app, with the path one paste away."""
    clip_ok = False
    try:
        clip_ok = host.copy_to_clipboard(watch_dir)
    except OSError:
        pass
    host.reveal(watch_dir)

    emit_event("supports_manual", watch_dir=watch_dir, count=want_files,
               merged=merged, app=app_name)

    say()
    say(f"  {BOLD}Over to you in {app_name}:{RESET}")
    say(f"    1. Arrange the plate  (Layout > Arrange All)")
    say(f"    2. Auto-support it    (Supports > select all, then Auto Support)")
    if merged:
        say(f"    3. Export the whole plate as ONE STL into:")
    else:
        say(f"    3. Export each model as an STL into:")
    say(f"       {BOLD}{watch_dir}{RESET}")
    if clip_ok:
        say(f"       {DIM}(path copied — in the save dialog press "
            f"Cmd+Shift+G, then Cmd+V){RESET}")
    say()
    say(f"  {DIM}Waiting for {want_files} export(s). Ctrl-C to carry on with "
        f"whatever has arrived.{RESET}")
    say()


def _wait_for_exports(watch_dir, before, want_files, sentinel, timeout_minutes):
    deadline = time.time() + timeout_minutes * 60
    sizes, settled = {}, {}
    spinner, tick = "|/-\\", 0

    try:
        while time.time() < deadline:
            current = snapshot(watch_dir)
            for name, size in current.items():
                if name in before and before[name] == size:
                    continue          # was already here, unchanged
                if name in settled:
                    continue          # already counted
                if sizes.get(name) == size and size > 0:
                    # Unchanged across two polls: the export has finished writing.
                    settled[name] = size
                    sys.stdout.write("\r" + " " * 74 + "\r")
                    ok(f"Picked up {name}  ({len(settled)}/{want_files})")
                    emit_event("support_received", name=name,
                               path=os.path.join(watch_dir, name),
                               done=len(settled), total=want_files)
                sizes[name] = size

            if len(settled) >= want_files:
                break
            if os.path.exists(sentinel):
                sys.stdout.write("\r" + " " * 74 + "\r")
                say(f"  {DIM}Carrying on.{RESET}")
                os.remove(sentinel)
                break

            sys.stdout.write(f"\r  {spinner[tick % 4]} waiting for exports "
                             f"({len(settled)}/{want_files}) ... ")
            sys.stdout.flush()
            tick += 1
            time.sleep(2)
    except KeyboardInterrupt:
        sys.stdout.write("\r" + " " * 74 + "\r")
        say(f"  {DIM}Stopped waiting.{RESET}")

    sys.stdout.write("\r" + " " * 74 + "\r")

    if not settled:
        fail("No supported exports arrived.")
        emit_event("supports_failed",
                   message="Nothing was exported from the support app.")
        return []
    if len(settled) < want_files:
        warn(f"Only {len(settled)} of {want_files} exports arrived — "
             "carrying on with those.")
    return [os.path.join(watch_dir, name) for name in sorted(settled)]


# ---------------------------------------------------------------------------
# Stage 2 — conversion in Blender
# ---------------------------------------------------------------------------

# Failure reasons the worker reports, turned into something worth reading.
REASON_TEXT = {
    "welded": (
        "Supports are welded on",
        "This model's supports were fused into the miniature as one solid, so "
        "there is nothing to separate. Use the unsupported version of the model "
        "and let the tool generate supports for it."),
    "no_supports": (
        "No supports found",
        "Nothing on this model looked like resin supports. If it really has "
        "none, choose “Make supports” instead of “Already supported”."),
    "split_failed": (
        "Could not separate the parts",
        "The miniature and its supports could not be told apart. This usually "
        "means the model arrived already merged, or partly welded."),
    "import_failed": (
        "Could not be read",
        "Blender imported nothing from this file. It may be empty or corrupt."),
    "export_failed": (
        "Could not be written",
        "The converted parts could not be exported — check there is disk space "
        "and that the output folder is writable."),
    "addon_missing": (
        "Resin2FDM is not installed",
        "Install the Resin2FDM add-on into Blender — the free Lite version is "
        "enough to convert and thicken supports."),
}


def describe_failure(record):
    """(headline, explanation) for a failed model."""
    reason = record.get("reason")
    if reason in REASON_TEXT:
        return REASON_TEXT[reason]
    detail = (record.get("error") or "").strip().splitlines()
    return ("Conversion failed", detail[-1] if detail else "Unknown error.")


def run_conversion(models, config, blender, output_dir, verbose=False,
                   merged=False, expected_minis=None, export_mode="3mf"):
    """Run the Resin2FDM pipeline over the given models. Returns result records."""
    os.makedirs(LOG_DIR, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    job_file = os.path.join(LOG_DIR, f"job-{stamp}.json")
    result_file = os.path.join(LOG_DIR, f"result-{stamp}.json")
    log_file = os.path.join(LOG_DIR, f"blender-{stamp}.log")

    settings = {key: config[key] for key in (
        "support_thickness", "tips_thickness", "auto_select_sensitivity",
        "run_tip_detection", "run_mesh_repair", "separate_tips", "tip_type",
        "tip_sensitivity", "skip_support_repair", "slicer_profile",
        "support_preset", "use_enhanced_3mf", "support_layer_height",
    ) if key in config}
    settings["export_mode"] = export_mode
    settings["merged"] = bool(merged)
    if expected_minis:
        settings["expected_minis"] = expected_minis

    job = {
        "settings": settings,
        "result_file": result_file,
        "models": [{"input": m, "output_folder": output_dir} for m in models],
    }
    with open(job_file, "w", encoding="utf-8") as fh:
        json.dump(job, fh, indent=2)

    command = [blender, "--background",
               "--python", os.path.join(HERE, "r2fdm_blender.py"),
               "--", job_file]

    results = []
    state = {"edition": None}
    with open(log_file, "w", encoding="utf-8") as log:
        process = subprocess.Popen(command, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, text=True, bufsize=1)
        for line in process.stdout:
            log.write(line)
            if line.startswith("@@R2FDM@@ "):
                try:
                    payload = json.loads(line[len("@@R2FDM@@ "):])
                except ValueError:
                    continue
                handle_event(payload, results, state)
            elif verbose:
                say(f"    {DIM}{line.rstrip()}{RESET}")
        process.wait()

    if not results and process.returncode != 0:
        fail(f"Blender exited with code {process.returncode}. Log: {log_file}")

    return results, log_file, state


EDITION_LABEL = {"advanced": "Resin2FDM Advanced", "lite": "Resin2FDM Lite (free)"}


def handle_event(payload, results, state):
    event = payload.get("event")
    if event == "addon_ready":
        state["edition"] = payload.get("edition")
        state["features"] = payload.get("features", {})
        label = EDITION_LABEL.get(payload.get("edition"), payload.get("edition"))
        ok(f"{label} loaded")
        emit_event("addon", edition=payload.get("edition"), label=label,
                   features=payload.get("features", {}))
    elif event == "downgraded":
        dropped = ", ".join(payload.get("dropped", []))
        warn(f"Not available in this Resin2FDM edition, so skipped: {dropped}.")
    elif event == "split":
        ok(f"Separated {payload.get('minis')} miniature(s) from "
           f"{payload.get('parts')} loose parts")
    elif event == "warning":
        warn(payload.get("message", ""))
    elif event == "model_start":
        say(f"  {DIM}[{payload['index']}/{payload['total']}]{RESET} {payload['name']} ...")
        emit_event("model_start", name=payload["name"],
                   index=payload["index"], total=payload["total"])
    elif event == "model_done":
        results.append(payload)
        name = os.path.basename(payload.get("input", ""))
        if payload.get("success"):
            ok(f"{name} — converted in {payload.get('elapsed', 0)}s")
            emit_event("model_result", name=name, ok=True)
        else:
            headline, explanation = describe_failure(payload)
            fail(f"{name} — {headline}")
            say(f"      {DIM}{explanation}{RESET}")
            emit_event("model_result", name=name, ok=False,
                       reason=payload.get("reason"),
                       headline=headline, explanation=explanation)
    elif event == "fatal":
        headline, explanation = describe_failure(payload)
        fail(f"{headline}: {payload.get('error', '')}")
        emit_event("fatal", headline=headline, explanation=explanation,
                   reason=payload.get("reason"))


# ---------------------------------------------------------------------------
# Stage 3 — putting the print profile into the result
# ---------------------------------------------------------------------------

def select_profile(args, config):
    """Pick the print profile for this run."""
    available = profiles.list_profiles()
    if not available:
        return None

    chosen = args.profile or config.get("profile")
    ids = {p["id"] for p in available}

    if chosen not in ids:
        if args.profile:
            fail(f"No profile called '{args.profile}'. "
                 f"Available: {', '.join(sorted(ids))}")
            return None
        chosen = choose("Which print profile?",
                        [(p["id"], f"{p['name']}  ({p['layer_height']} mm, "
                                   f"{p['nozzle']} mm nozzle)") for p in available],
                        available[0]["id"])

    profile = profiles.load(chosen)
    if config.get("remember_last_choice", True):
        remember(profile=chosen)

    say()
    ok(profiles.describe(profile))
    support_height = profiles.support_layer_height(profile)
    say(f"  {DIM}Supports print at {support_height} mm — "
        f"fit a {profile.get('nozzle')} mm nozzle.{RESET}")
    for note in profiles.check(profile):
        warn(note)

    emit_event("profile", id=profile["id"], name=profile["name"],
               printer=profile.get("printer_model"),
               layer_height=profile.get("layer_height"),
               support_layer_height=support_height,
               nozzle=profile.get("nozzle"))
    return profile


def finish_exports(records, profile, output_dir):
    """Turn every converted model into one 3MF carrying the print profile.

    Two routes in, one result. The paid add-on writes a 3MF already, so its
    settings are rewritten in place. The free one writes plain STLs, so the 3MF
    is assembled here — same objects, same per-object support overrides.
    """
    step("Applying your print profile")
    support_height = profiles.support_layer_height(profile)
    finished = []
    parts_dir = os.path.join(output_dir, "parts")

    for record in records:
        if not record.get("success"):
            continue

        exported = record.get("exported", [])
        projects = [p for p in exported if p.lower().endswith(".3mf")]

        if projects:
            for path in projects:
                if _patch_project(path, profile):
                    finished.append(path)
            continue

        parts = record.get("parts") or {}
        if not (parts.get("miniature") and parts.get("supports")):
            warn(f"{os.path.basename(record['input'])} produced no usable parts.")
            continue

        base = os.path.splitext(os.path.basename(record["input"]))[0]
        target = os.path.join(output_dir, base + ".3mf")
        pieces = [
            {"name": "Miniature", "stl": parts["miniature"]},
            {"name": "Supports", "stl": parts["supports"],
             "overrides": threemf_build.support_overrides(support_height)},
        ]
        if parts.get("tips"):
            pieces.append({"name": "Support tips", "stl": parts["tips"],
                           "overrides": threemf_build.support_overrides(support_height)})

        try:
            settings, notes = profiles.full_settings(profile)
            threemf_build.build(target, pieces, settings, title=base)
        except (threemf_build.BuildError, profiles.ProfileError) as exc:
            fail(str(exc))
            continue
        for note in notes:
            warn(note)

        # Keep the intermediate STLs, out of the way — they are what to look at
        # if a converted file ever comes out wrong.
        os.makedirs(parts_dir, exist_ok=True)
        for path in exported:
            try:
                shutil.move(path, os.path.join(parts_dir, os.path.basename(path)))
            except OSError:
                pass

        ok(f"{os.path.basename(target)} — built with your profile")
        _report_settings(target, profile)
        finished.append(target)

    return finished


def _patch_project(path, profile):
    try:
        base = threemf_patch.read_project_settings(path)
        overlay, notes = profiles.build_overlay(profile, base)
        changed = threemf_patch.apply_overlay(path, overlay)
    except (threemf_patch.PatchError, profiles.ProfileError) as exc:
        fail(str(exc))
        return False
    for note in notes:
        warn(note)
    ok(f"{os.path.basename(path)} — {changed} settings updated")
    _report_settings(path, profile)
    return True


def _report_settings(path, profile):
    """Read back what the file actually ended up with."""
    try:
        check = threemf_patch.summarise(path, [
            "printer_settings_id", "print_settings_id", "layer_height",
            "nozzle_diameter", "hot_plate_temp_initial_layer", "hot_plate_temp",
        ])
    except threemf_patch.PatchError:
        return

    def first(value):
        return value[0] if isinstance(value, list) and value else value

    say(f"      {DIM}{check['printer_settings_id']} · "
        f"{check['print_settings_id']} · layer {check['layer_height']} mm · "
        f"supports {profiles.support_layer_height(profile)} mm · "
        f"bed {first(check['hot_plate_temp_initial_layer'])}/"
        f"{first(check['hot_plate_temp'])} C{RESET}")


def open_in_slicer(files, app_name):
    projects = [p for p in files if p.lower().endswith(".3mf")] or files
    slicer = host.installed_slicer()
    host.open_with(app_name, projects, executable=slicer[3] if slicer else None)


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------

def build_parser():
    parser = argparse.ArgumentParser(
        prog="r2fdm.py",
        description="Convert resin-supported miniatures for FDM printing.",
        formatter_class=argparse.RawDescriptionHelpFormatter)

    parser.add_argument("models", nargs="*", help="Model files or folders (STL/OBJ/3MF)")

    group = parser.add_mutually_exclusive_group()
    group.add_argument("--supported", action="store_true",
                       help="Every model already has resin supports")
    group.add_argument("--needs-supports", action="store_true",
                       help="Generate resin supports for every model first")

    parser.add_argument("--profile", default=None, metavar="ID",
                        help="Imported print profile to use")
    parser.add_argument("--out", default=None, help="Output folder")
    parser.add_argument("--thickness", type=float, default=None, metavar="MM",
                        help="Support thickness to add")
    parser.add_argument("--tips-thickness", type=float, default=None, metavar="MM",
                        help="Tip thickness to add")
    parser.add_argument("--sensitivity", type=float, default=None, metavar="0-100",
                        help="Auto-select sensitivity")
    parser.add_argument("--repair", action="store_true", help="Run manifold mesh repair")
    parser.add_argument("--batch", default=None, choices=["together", "one-at-a-time"],
                        help="How to work through several models")

    auto_group = parser.add_mutually_exclusive_group()
    auto_group.add_argument("--auto-lychee", action="store_true",
                            help="Drive Lychee automatically")
    auto_group.add_argument("--no-auto-lychee", action="store_true",
                            help="Open Lychee and wait for you")

    merged_group = parser.add_mutually_exclusive_group()
    merged_group.add_argument("--merged", action="store_true",
                              help="The support app exports one merged plate file")
    merged_group.add_argument("--no-merged", action="store_true",
                              help="The support app exports one file per model")

    # Setup and profile management, used by the app and available by hand.
    parser.add_argument("--check", action="store_true",
                        help="Report what is installed, as JSON, and exit")
    parser.add_argument("--list-profiles", action="store_true",
                        help="List imported print profiles, as JSON, and exit")
    parser.add_argument("--import-project", metavar="FILE",
                        help="Import a print profile from a slicer project 3MF")
    parser.add_argument("--import-preset", metavar="FILE",
                        help="Import a print profile from a process preset JSON")
    parser.add_argument("--machine", metavar="NAME",
                        help="Machine preset name, with --import-preset")
    parser.add_argument("--filament", metavar="NAME",
                        help="Filament preset name, with --import-preset")
    parser.add_argument("--name", metavar="NAME", help="Name for the imported profile")
    parser.add_argument("--delete-profile", metavar="ID", help="Delete a print profile")
    parser.add_argument("--set-profile-option", nargs=3,
                        metavar=("ID", "KEY", "VALUE"),
                        help="Change one setting on an imported profile")
    parser.add_argument("--list-presets", choices=["machine", "filament"],
                        help="List installed slicer presets, as JSON, and exit")
    parser.add_argument("--install-addon", metavar="ZIP",
                        help="Install a Resin2FDM add-on zip into Blender")
    parser.add_argument("--set-support", metavar="URL",
                        help="Where the app's support button should go. "
                             "Pass an empty string to remove the button.")
    parser.add_argument("--set-support-label", metavar="TEXT",
                        help="What the support button should say")
    parser.add_argument("--stats", action="store_true",
                        help="Show what this copy has converted so far")

    parser.add_argument("--events", action="store_true",
                        help="Print machine-readable progress lines for the app")
    parser.add_argument("--no-prompt", action="store_true",
                        help="Never ask questions; use flags and config")
    parser.add_argument("--no-slicer", action="store_true", help="Do not open the slicer")
    parser.add_argument("--verbose", action="store_true", help="Show raw Blender output")
    return parser


def handle_utility_commands(args, config):
    """The app's setup calls. Returns an exit code, or None to carry on."""
    if args.check:
        print(json.dumps(deps.run_all(config.get("blender_path", "")), indent=2))
        return 0

    if args.list_presets:
        names = (profiles.available_machines() if args.list_presets == "machine"
                 else profiles.available_filaments())
        print(json.dumps(names))
        return 0

    if args.stats:
        print(json.dumps(stats.load(), indent=2))
        return 0

    if args.set_support is not None or args.set_support_label is not None:
        if args.set_support is not None:
            link = args.set_support.strip()
            if link:
                # A bare "ko-fi.com/name" is what people will paste, so add the
                # scheme — then actually check the result, because prefixing
                # anything makes it start with https:// whether or not it is a
                # web address.
                if not link.lower().startswith(("http://", "https://")):
                    link = "https://" + link
                parsed = urllib.parse.urlparse(link)
                if (parsed.scheme not in ("http", "https")
                        or not parsed.netloc
                        or " " in link
                        or "." not in parsed.netloc):
                    print(json.dumps({
                        "ok": False,
                        "error": f"{args.set_support!r} is not a web address. "
                                 "It should look like ko-fi.com/yourname."}))
                    return 1
            remember(support_url=link)
        if args.set_support_label is not None:
            remember(support_label=args.set_support_label)
        current = load_config()
        print(json.dumps({
            "ok": True,
            "support_url": current.get("support_url", ""),
            "support_label": current.get("support_label", ""),
            "button": "shown" if current.get("support_url") else "hidden",
        }, indent=2))
        return 0

    if args.list_profiles:
        print(json.dumps(profiles.list_profiles(), indent=2))
        return 0

    if args.install_addon:
        try:
            kind = deps.install_addon(args.install_addon, config.get("blender_path") or None)
            print(json.dumps({"ok": True, "kind": kind}))
            return 0
        except Exception as exc:
            print(json.dumps({"ok": False, "error": str(exc)}))
            return 1

    if args.import_project:
        try:
            profile = profiles.import_project(args.import_project, args.name)
            print(json.dumps({"ok": True, "profile": profiles.summary(profile)}, indent=2))
            return 0
        except profiles.ProfileError as exc:
            print(json.dumps({"ok": False, "error": str(exc)}))
            return 1

    if args.import_preset:
        if not args.machine or not args.filament:
            print(json.dumps({
                "ok": False,
                "error": "A preset import also needs --machine and --filament, "
                         "naming presets installed in OrcaSlicer."}))
            return 1
        try:
            profile = profiles.import_presets(args.import_preset, args.machine,
                                              args.filament, args.name)
            print(json.dumps({"ok": True, "profile": profiles.summary(profile)}, indent=2))
            return 0
        except (profiles.ProfileError, ValueError) as exc:
            print(json.dumps({"ok": False, "error": str(exc)}))
            return 1

    if args.delete_profile:
        try:
            profiles.delete(args.delete_profile)
            print(json.dumps({"ok": True}))
            return 0
        except profiles.ProfileError as exc:
            print(json.dumps({"ok": False, "error": str(exc)}))
            return 1

    if args.set_profile_option:
        profile_id, key, value = args.set_profile_option
        try:
            profile = profiles.load(profile_id)
        except profiles.ProfileError as exc:
            print(json.dumps({"ok": False, "error": str(exc)}))
            return 1
        if value in ("null", "none", ""):
            parsed = None
        elif value.lower() in ("true", "false"):
            parsed = value.lower() == "true"
        else:
            try:
                parsed = float(value) if "." in value else int(value)
            except ValueError:
                parsed = value
        profile[key] = parsed
        profiles.save(profile)
        print(json.dumps({"ok": True, "profile": profiles.summary(profile)}, indent=2))
        return 0

    return None


# ---------------------------------------------------------------------------

def main():
    global EMIT_EVENTS, NO_PROMPT
    args = build_parser().parse_args()
    EMIT_EVENTS = args.events
    NO_PROMPT = args.no_prompt
    write_default_config()
    config = load_config()

    code = handle_utility_commands(args, config)
    if code is not None:
        return code

    # CLI flags win over config.json.
    if args.thickness is not None:
        config["support_thickness"] = args.thickness
    if args.tips_thickness is not None:
        config["tips_thickness"] = args.tips_thickness
    if args.sensitivity is not None:
        config["auto_select_sensitivity"] = args.sensitivity
    if args.repair:
        config["run_mesh_repair"] = True
    if args.no_slicer:
        config["open_slicer"] = False

    auto_lychee = config.get("auto_lychee", True)
    if args.auto_lychee:
        auto_lychee = True
    if args.no_auto_lychee:
        auto_lychee = False

    merged_export = config.get("merged_export", True)
    if args.merged:
        merged_export = True
    if args.no_merged:
        merged_export = False

    say(f"{BOLD}Resin2FDM Workflow{RESET}")

    # --- is everything installed? ----------------------------------------
    status = deps.run_all(config.get("blender_path", ""))
    emit_event("setup", ready=status["ready"], blocking=status["blocking"],
               checks=status["checks"])
    if not status["ready"]:
        for check in status["checks"]:
            if check["status"] == "missing":
                fail(f"{check['label']}: {check['detail']}")
        say(f"\n  {DIM}Open Setup in the app, or run --check for details.{RESET}\n")
        return 1

    blender = deps.find_blender(config.get("blender_path", ""))
    profile = select_profile(args, config)
    if profile is None:
        fail("No print profile chosen.")
        return 1
    config["support_layer_height"] = profiles.support_layer_height(profile)

    # The paid add-on writes a settings-carrying 3MF itself; without it the
    # worker exports STLs and the 3MF is assembled here instead.
    configured = config.get("export_mode", "auto")
    if configured in ("3mf", "both"):
        export_mode = configured
    else:
        edition, _ = deps.find_addon()
        export_mode = "3mf" if edition == "advanced" else "both"

    # Building the 3MF from scratch needs a profile that is a complete slicer
    # configuration. Say so now rather than after a conversion has run.
    if export_mode == "both":
        buildable, reason = profiles.can_build_from_scratch(profile)
        if not buildable:
            fail(reason)
            emit_event("profile_incomplete", message=reason,
                       profile=profile["id"])
            return 1

    run_dir = new_run_dir()
    run_needs = os.path.join(run_dir, "1 needs supports")
    run_supported = os.path.join(run_dir, "2 supported")
    output_dir = (os.path.abspath(args.out) if args.out
                  else os.path.join(run_dir, "3 ready to print"))
    os.makedirs(output_dir, exist_ok=True)
    say(f"  {DIM}Run folder: {run_dir}{RESET}")
    emit_event("run_started", run_dir=run_dir, output_dir=output_dir)

    # --- what are we converting? -----------------------------------------
    paths = args.models
    if not paths:
        try:
            entered = input("  Drag a model file or folder here, then press Enter: ").strip()
        except EOFError:
            entered = ""
        entered = entered.replace("\\ ", " ").strip().strip("'\"")
        if not entered:
            fail("Nothing to do.")
            return 1
        paths = [entered]

    models = collect_models(paths)
    if not models:
        fail("No STL/OBJ/3MF files found in what you gave me.")
        return 1

    step(f"Found {len(models)} model(s)")
    for model in models:
        say(f"  - {os.path.basename(model)}")
    emit_event("models_found", count=len(models),
               names=[os.path.basename(m) for m in models])

    ready, unsupported = [], []
    for model in models:
        if args.supported:
            ready.append(model)
            continue
        if args.needs_supports:
            unsupported.append(model)
            continue
        guess = guess_has_supports(model)
        say()
        if guess is True:
            has = ask_yes_no(f"'{os.path.basename(model)}' looks pre-supported. "
                             f"Already has resin supports?", default=True)
        elif guess is False:
            has = not ask_yes_no(f"'{os.path.basename(model)}' looks unsupported. "
                                 f"Generate supports for it?", default=True)
        else:
            has = ask_yes_no(f"Does '{os.path.basename(model)}' already have "
                             f"resin supports?", default=True)
        (ready if has else unsupported).append(model)

    emit_event("plan", supported=len(ready), needs_supports=len(unsupported))

    # "together" is one support session for the lot, then a single conversion
    # batch. "one-at-a-time" carries each model all the way through before the
    # next is staged.
    mode = args.batch or config.get("batch_mode", "together")
    one_at_a_time = mode == "one-at-a-time" and (len(unsupported) + len(ready)) > 1

    groups = []
    if one_at_a_time:
        groups = [([m], True) for m in unsupported] + [([m], False) for m in ready]
    else:
        if unsupported:
            groups.append((unsupported, True))
        if ready:
            groups.append((ready, False))

    all_finished, total_failed, total_succeeded = [], 0, 0
    minis_done = 0

    for index, (group, needs_supports) in enumerate(groups, 1):
        if one_at_a_time:
            step(f"Model {index} of {len(groups)}: {os.path.basename(group[0])}")

        to_convert = list(group)
        if needs_supports:
            to_convert = support_round(
                group, run_needs, run_supported, config,
                expect_files=1 if merged_export else None,
                auto_lychee=auto_lychee)
            if not to_convert:
                warn("Nothing to convert for this group.")
                continue

        group_merged = merged_export and needs_supports
        finished, succeeded, failed = convert_and_finish(
            to_convert, config, blender, output_dir, args, profile,
            merged=group_merged,
            expected_minis=len(group) if group_merged else None,
            export_mode=export_mode)
        all_finished.extend(finished)
        total_succeeded += succeeded
        total_failed += failed
        if finished:
            # One merged export can carry a whole group, so the models the user
            # handed over is the honest count, not the number of files written.
            minis_done += len(group) if group_merged else succeeded

    if not all_finished:
        fail("Nothing was exported.")
        emit_event("finished", succeeded=0, failed=total_failed,
                   output_dir=output_dir, files=[])
        return 1

    totals = stats.record(miniatures=minis_done)
    minutes_each = int(config.get("minutes_saved_per_miniature") or 4)
    emit_event("finished", succeeded=total_succeeded, failed=total_failed,
               output_dir=output_dir,
               files=[os.path.basename(p) for p in all_finished],
               miniatures_total=totals.get("miniatures", 0),
               runs_total=totals.get("runs", 0),
               hours_saved=round(stats.hours_saved(totals.get("miniatures", 0),
                                                   minutes_each), 1))
    say(f"\n{GREEN}{BOLD}Done.{RESET}\n")
    return 0 if not total_failed else 1


def convert_and_finish(models, config, blender, output_dir, args, profile,
                       merged=False, expected_minis=None, export_mode="3mf"):
    """Convert a group of models and put the profile into the results.

    Returns (finished_paths, succeeded_count, failed_count).
    """
    emit_event("converting", count=len(models),
               names=[os.path.basename(m) for m in models])
    step(f"Converting {len(models)} model(s) with Resin2FDM")
    say(f"  {DIM}supports +{config['support_thickness']} mm, "
        f"tips +{config['tips_thickness']} mm{RESET}")

    results, log_file, state = run_conversion(
        models, config, blender, output_dir, args.verbose,
        merged=merged, expected_minis=expected_minis, export_mode=export_mode)

    succeeded = [r for r in results if r.get("success")]
    failed = [r for r in results if not r.get("success")]
    if failed:
        say(f"  {DIM}Full Blender log: {log_file}{RESET}")

    if not succeeded:
        return [], 0, len(failed)

    finished = finish_exports(succeeded, profile, output_dir)
    if not finished:
        return [], 0, len(failed) + len(succeeded)

    say(f"\n  Files in {BOLD}{output_dir}{RESET}:")
    for path in finished:
        say(f"    - {os.path.basename(path)}")

    if config.get("open_slicer", True):
        step(f"Opening in {config.get('slicer_app', 'OrcaSlicer')}")
        open_in_slicer(finished, config.get("slicer_app", "OrcaSlicer"))
        say(f"\n  {BOLD}Next:{RESET} Slice plate, then Print.")

    return finished, len(succeeded), len(failed)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        say(f"\n\n{YELLOW}Cancelled.{RESET}\n")
        sys.exit(130)
