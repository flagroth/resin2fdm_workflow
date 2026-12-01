#!/usr/bin/env python3
"""
Cross-platform front end for the Resin2FDM workflow.

The macOS build has a native SwiftUI window; this is the one that runs
everywhere else. Same job, same contract: collect the settings, run
``bin/r2fdm.py --events --no-prompt``, and follow the JSON progress lines it
prints back. Nothing here reimplements the pipeline.

Tkinter, because it ships with Python on Windows and needs nothing installed —
which keeps the whole tool dependency-free, the same as everything else here.

    python3 bin/gui_tk/app.py
"""

import json
import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

HERE = os.path.dirname(os.path.abspath(__file__))
BIN = os.path.dirname(HERE)
ROOT = os.path.dirname(BIN)
sys.path.insert(0, BIN)

import platform_support as host      # noqa: E402

SCRIPT = os.path.join(BIN, "r2fdm.py")
MODEL_TYPES = (".stl", ".obj", ".3mf")

PAD = 12


# ---------------------------------------------------------------------------
# Running the tool
# ---------------------------------------------------------------------------

def python_for_tool():
    """The interpreter to run the pipeline with — this one, unless frozen."""
    return sys.executable or "python3"


def run_tool(arguments, timeout=180):
    """Run a short utility command and hand back (status, stdout)."""
    try:
        result = subprocess.run(
            [python_for_tool(), SCRIPT] + arguments,
            capture_output=True, text=True, cwd=ROOT, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, json.dumps({"ok": False, "error": str(exc)})
    return result.returncode, result.stdout


def decode(text, default=None):
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return default


def read_config():
    try:
        with open(os.path.join(ROOT, "config.json"), "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def miniatures_converted():
    """How many miniatures this copy has converted, from stats.json."""
    try:
        with open(os.path.join(ROOT, "stats.json"), "r", encoding="utf-8") as fh:
            return int(json.load(fh).get("miniatures") or 0)
    except (OSError, ValueError, TypeError):
        return 0


def error_from(text):
    payload = decode(text) or {}
    return payload.get("error") if isinstance(payload, dict) else None


# ---------------------------------------------------------------------------
# Small widgets
# ---------------------------------------------------------------------------

class SectionLabel(ttk.Label):
    def __init__(self, parent, text):
        ttk.Label.__init__(self, parent, text=text.upper(), style="Section.TLabel")


class ChoiceCard(ttk.Frame):
    """One option in a pair: a radio button, an explanation, and — where it
    earns it — a note that this is the one to pick.

    A plain radio button has nowhere to put either, and the whole point of these
    two settings is that one of them is right almost every time.
    """

    def __init__(self, parent, variable, value, title, blurb, recommended=False,
                 command=None):
        ttk.Frame.__init__(self, parent, style="Card.TFrame", padding=9)
        self.variable = variable
        self.value = value

        head = ttk.Frame(self, style="Card.TFrame")
        head.pack(fill="x")
        ttk.Radiobutton(head, text=title, variable=variable, value=value,
                        command=command, style="Card.TRadiobutton").pack(side="left")
        if recommended:
            ttk.Label(head, text="RECOMMENDED", style="Pill.TLabel").pack(
                side="right", padx=(6, 0))

        ttk.Label(self, text=blurb, style="Blurb.TLabel",
                  wraplength=250, justify="left").pack(
                      fill="x", padx=(20, 0), pady=(3, 0))

        for widget in (self, head):
            widget.bind("<Button-1>", self._choose)

    def _choose(self, _event=None):
        self.variable.set(self.value)
        self.event_generate("<<ChoiceChanged>>")


class ScrollList(ttk.Frame):
    """A scrollable column of widgets.

    The obvious way to write this — canvas <Configure> sets the inner frame's
    width, inner frame <Configure> sets the canvas scroll region — feeds back on
    itself and spins the Tk event loop forever, inside C, where a Python signal
    handler never even gets a look in. Both handlers therefore do nothing unless
    the value has actually changed, which breaks the cycle.
    """

    def __init__(self, parent, height=140):
        ttk.Frame.__init__(self, parent)
        self.canvas = tk.Canvas(self, height=height, highlightthickness=0,
                                borderwidth=0)
        scrollbar = ttk.Scrollbar(self, orient="vertical",
                                  command=self.canvas.yview)
        self.body = ttk.Frame(self.canvas)
        self.window = self.canvas.create_window((0, 0), window=self.body,
                                                anchor="nw")
        self.canvas.configure(yscrollcommand=scrollbar.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        self._region = None
        self._width = None
        self.body.bind("<Configure>", self._body_changed)
        self.canvas.bind("<Configure>", self._canvas_changed)

    def _body_changed(self, _event=None):
        region = self.canvas.bbox("all")
        if region != self._region:
            self._region = region
            self.canvas.configure(scrollregion=region)

    def _canvas_changed(self, event):
        if event.width != self._width:
            self._width = event.width
            self.canvas.itemconfigure(self.window, width=event.width)

    def clear(self):
        for child in self.body.winfo_children():
            child.destroy()
        self._region = None


# ---------------------------------------------------------------------------
# Setup window
# ---------------------------------------------------------------------------

STATUS_MARK = {"ok": "✓", "warn": "!", "missing": "✕"}


class SetupWindow(tk.Toplevel):
    def __init__(self, parent):
        tk.Toplevel.__init__(self, parent)
        self.app = parent
        self.title("Setup")
        self.geometry("620x560")
        self.transient(parent)

        header = ttk.Frame(self, padding=(PAD, PAD, PAD, 6))
        header.pack(fill="x")
        ttk.Label(header, text="Setup", style="Title.TLabel").pack(anchor="w")
        ttk.Label(header, text="What this tool needs, and whether you have it.",
                  style="Blurb.TLabel").pack(anchor="w")

        self.rows = ScrollList(self, height=400)
        self.rows.pack(fill="both", expand=True, padx=PAD)

        footer = ttk.Frame(self, padding=PAD)
        footer.pack(fill="x")
        self.busy = ttk.Label(footer, text="", style="Blurb.TLabel")
        self.busy.pack(side="left")
        ttk.Button(footer, text="Close", command=self.destroy).pack(side="right")
        ttk.Button(footer, text="Re-check", command=self.refresh).pack(
            side="right", padx=(0, 6))

        self.refresh()

    def refresh(self):
        self.busy.configure(text="Checking…")
        self.update_idletasks()
        report = self.app.load_setup()
        self.busy.configure(text="")
        self.rows.clear()

        for check in (report or {}).get("checks", []):
            row = ttk.Frame(self.rows.body, padding=(0, 8))
            row.pack(fill="x")
            mark = STATUS_MARK.get(check["status"], "?")
            style = {"ok": "Good.TLabel", "warn": "Warn.TLabel"}.get(
                check["status"], "Bad.TLabel")
            ttk.Label(row, text=mark, style=style, width=2).pack(side="left", anchor="n")

            body = ttk.Frame(row)
            body.pack(side="left", fill="x", expand=True, padx=(4, 8))
            ttk.Label(body, text=check["label"], style="Strong.TLabel").pack(anchor="w")
            ttk.Label(body, text=check["detail"], style="Blurb.TLabel",
                      wraplength=400, justify="left").pack(anchor="w")

            self._action(row, check)
            ttk.Separator(self.rows.body, orient="horizontal").pack(fill="x")

    def _action(self, row, check):
        fix = check.get("fix")
        if fix == "download" and check.get("url"):
            ttk.Button(row, text="Get it…",
                       command=lambda u=check["url"]: open_url(u)).pack(side="right")
        elif fix == "settings" and check.get("url"):
            ttk.Button(row, text="Open Settings…",
                       command=lambda u=check["url"]: open_url(u)).pack(side="right")
        elif fix == "install-addon":
            ttk.Button(row, text="Install…",
                       command=self.install_addon).pack(side="right")
        elif fix == "import-profile":
            ttk.Button(row, text="Import…",
                       command=lambda: ProfilesWindow(self.app)).pack(side="right")

    def install_addon(self):
        path = filedialog.askopenfilename(
            title="Choose the Resin2FDM add-on you downloaded",
            filetypes=[("Add-on", "*.zip *.py"), ("All files", "*.*")])
        if not path:
            return
        self.busy.configure(text="Installing into Blender…")
        self.update_idletasks()
        status, output = run_tool(["--install-addon", path], timeout=600)
        self.busy.configure(text="")
        if status != 0:
            messagebox.showerror("Could not install",
                                 error_from(output) or "Blender refused the add-on.",
                                 parent=self)
        self.refresh()


def open_url(url):
    if url.startswith("x-apple.systempreferences:") and host.MACOS:
        subprocess.run(["open", url], check=False)
        return
    import webbrowser
    webbrowser.open(url)


# ---------------------------------------------------------------------------
# Profiles
# ---------------------------------------------------------------------------

class ProfilesWindow(tk.Toplevel):
    def __init__(self, parent):
        tk.Toplevel.__init__(self, parent)
        self.app = parent
        self.title("Print profiles")
        self.geometry("640x560")
        self.transient(parent)

        header = ttk.Frame(self, padding=(PAD, PAD, PAD, 6))
        header.pack(fill="x")
        ttk.Label(header, text="Print profiles", style="Title.TLabel").pack(anchor="w")
        ttk.Label(header, wraplength=580, justify="left", style="Blurb.TLabel",
                  text="Each profile is a printer, a filament and a layer height "
                       "— exactly what the finished file will be set up for."
                  ).pack(anchor="w")

        self.rows = ScrollList(self, height=390)
        self.rows.pack(fill="both", expand=True, padx=PAD)

        footer = ttk.Frame(self, padding=PAD)
        footer.pack(fill="x")
        ttk.Button(footer, text="Import Project…",
                   command=self.import_project).pack(side="left")
        ttk.Button(footer, text="From Presets…",
                   command=lambda: PresetImportWindow(self.app, self)).pack(
                       side="left", padx=6)
        ttk.Button(footer, text="Close", command=self.close).pack(side="right")

        self.refresh()

    def close(self):
        self.app.refresh_profiles()
        self.destroy()

    def refresh(self):
        self.app.refresh_profiles()
        self.rows.clear()
        profiles = self.app.profiles

        if not profiles:
            ttk.Label(self.rows.body, wraplength=560, justify="left",
                      style="Blurb.TLabel", padding=(0, 20),
                      text="No profiles yet.\n\nIn OrcaSlicer, pick your printer, "
                           "filament and process, then File > Export > Export "
                           "Project. Import that file here.").pack(anchor="w")
            return

        for profile in profiles:
            row = ttk.Frame(self.rows.body, padding=(0, 9))
            row.pack(fill="x")
            ttk.Label(row, text=profile["name"], style="Strong.TLabel").pack(anchor="w")
            ttk.Label(row, text=subtitle_for(profile), style="Blurb.TLabel").pack(anchor="w")

            if profile.get("complete") is False:
                ttk.Label(row, style="Warn.TLabel", wraplength=560, justify="left",
                          text="Built from presets, so it states only what those "
                               "presets change. Fine with the paid Resin2FDM add-on; "
                               "the free one needs a complete configuration — "
                               "re-import from File > Export > Export Project."
                          ).pack(anchor="w", pady=(4, 0))

            controls = ttk.Frame(row)
            controls.pack(fill="x", pady=(5, 0))

            cap = tk.BooleanVar(value=bool(profile.get("respect_max_layer_height", True)))
            ttk.Checkbutton(
                controls, variable=cap,
                text="Keep supports within the printer's maximum layer height",
                command=lambda p=profile, v=cap: self.set_option(
                    p["id"], "respect_max_layer_height", v.get())).pack(anchor="w")

            off = tk.BooleanVar(value=bool(profile.get("disable_slicer_supports", True)))
            ttk.Checkbutton(
                controls, variable=off,
                text="Switch the slicer's own supports off",
                command=lambda p=profile, v=off: self.set_option(
                    p["id"], "disable_slicer_supports", v.get())).pack(anchor="w")

            ttk.Button(controls, text="Delete",
                       command=lambda p=profile: self.delete(p)).pack(anchor="w",
                                                                      pady=(4, 0))
            ttk.Separator(self.rows.body, orient="horizontal").pack(fill="x")

    def set_option(self, profile_id, key, value):
        run_tool(["--set-profile-option", profile_id, key,
                  "true" if value else "false"])
        self.app.refresh_profiles()

    def delete(self, profile):
        if not messagebox.askyesno(
                "Delete profile",
                "Delete “%s”?\n\nFiles you have already converted keep "
                "their settings. Only the profile is removed." % profile["name"],
                parent=self):
            return
        run_tool(["--delete-profile", profile["id"]])
        self.refresh()

    def import_project(self):
        path = filedialog.askopenfilename(
            title="Choose a project exported from OrcaSlicer",
            filetypes=[("Slicer project", "*.3mf"), ("All files", "*.*")])
        if not path:
            return
        status, output = run_tool(["--import-project", path])
        if status != 0:
            messagebox.showerror("Could not import",
                                 error_from(output) or "That file could not be read.",
                                 parent=self)
        self.refresh()


class PresetImportWindow(tk.Toplevel):
    def __init__(self, app, owner):
        tk.Toplevel.__init__(self, owner)
        self.app = app
        self.owner = owner
        self.title("Import from presets")
        self.geometry("560x430")
        self.transient(owner)
        self.process_path = None

        frame = ttk.Frame(self, padding=PAD)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="Import from presets", style="Title.TLabel").pack(anchor="w")
        ttk.Label(frame, wraplength=510, justify="left", style="Blurb.TLabel",
                  text="For profiles that came as an OrcaSlicer process preset. Name "
                       "the printer and filament they should go with, and their full "
                       "settings are pulled from your slicer."
                  ).pack(anchor="w", pady=(0, 10))

        picker = ttk.Frame(frame)
        picker.pack(fill="x", pady=3)
        ttk.Label(picker, text="Process preset", width=16).pack(side="left")
        self.process_label = ttk.Label(picker, text="None chosen", style="Blurb.TLabel")
        self.process_label.pack(side="left", fill="x", expand=True)
        ttk.Button(picker, text="Choose…", command=self.pick).pack(side="right")

        self.machine = self._combo(frame, "Printer", app.machines)
        self.filament = self._combo(frame, "Filament", app.filaments)

        name_row = ttk.Frame(frame)
        name_row.pack(fill="x", pady=3)
        ttk.Label(name_row, text="Name", width=16).pack(side="left")
        self.name = ttk.Entry(name_row)
        self.name.pack(side="left", fill="x", expand=True)

        buttons = ttk.Frame(frame)
        buttons.pack(fill="x", side="bottom", pady=(12, 0))
        ttk.Button(buttons, text="Import", command=self.go).pack(side="right")
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(
            side="right", padx=6)

    def _combo(self, parent, label, values):
        row = ttk.Frame(parent)
        row.pack(fill="x", pady=3)
        ttk.Label(row, text=label, width=16).pack(side="left")
        box = ttk.Combobox(row, values=values, height=14)
        box.pack(side="left", fill="x", expand=True)
        # Thousands of presets is too many to scroll, so typing filters the list.
        box.bind("<KeyRelease>", lambda e, b=box, v=values: self._filter(b, v))
        return box

    @staticmethod
    def _filter(box, values):
        typed = box.get().strip().lower()
        if len(typed) < 2:
            box.configure(values=values[:200])
            return
        box.configure(values=[v for v in values if typed in v.lower()][:60])

    def pick(self):
        path = filedialog.askopenfilename(
            title="Choose a process preset exported from OrcaSlicer",
            filetypes=[("Preset", "*.json"), ("All files", "*.*")])
        if path:
            self.process_path = path
            self.process_label.configure(text=os.path.basename(path))

    def go(self):
        if not self.process_path:
            messagebox.showwarning("Nothing chosen",
                                   "Choose the process preset first.", parent=self)
            return
        arguments = ["--import-preset", self.process_path,
                     "--machine", self.machine.get().strip(),
                     "--filament", self.filament.get().strip()]
        if self.name.get().strip():
            arguments += ["--name", self.name.get().strip()]
        status, output = run_tool(arguments)
        if status != 0:
            messagebox.showerror("Could not import",
                                 error_from(output) or "That preset could not be used.",
                                 parent=self)
            return
        self.owner.refresh()
        self.destroy()


def subtitle_for(profile):
    bits = []
    if profile.get("printer_model"):
        bits.append(profile["printer_model"])
    if profile.get("layer_height"):
        bits.append("%g mm layers" % profile["layer_height"])
    if profile.get("support_layer_height"):
        bits.append("supports %g mm" % profile["support_layer_height"])
    if profile.get("nozzle"):
        bits.append("%s mm nozzle" % profile["nozzle"])
    return "  ·  ".join(bits)


# ---------------------------------------------------------------------------
# Main window
# ---------------------------------------------------------------------------

SUPPORT_CHOICES = [
    ("needs", "Make supports", True,
     "Lychee generates fresh resin supports first — hands-off, and it works "
     "on any model."),
    ("has", "Already supported", False,
     "The model already carries resin supports. Faster, but some pre-supported "
     "files have them welded on and cannot be converted."),
]

BATCH_CHOICES = [
    ("together", "All together", True,
     "One Lychee session for the whole batch. Much quicker, and the plate gets "
     "arranged as a set."),
    ("one-at-a-time", "One at a time", False,
     "Finish each model completely before the next is staged. Slower, but one "
     "failure cannot hold up the rest."),
]


class App(tk.Tk):
    def __init__(self):
        tk.Tk.__init__(self)
        self.title("Resin2FDM Workflow")
        self.geometry("620x760")
        self.minsize(560, 640)

        self.files = []
        self.profiles = []
        self.machines = []
        self.filaments = []
        self.setup_report = None
        self.process = None
        self.events = queue.Queue()

        self.support_var = tk.StringVar(value="needs")
        self.batch_var = tk.StringVar(value="together")
        self.auto_lychee = tk.BooleanVar(value=True)
        self.merged = tk.BooleanVar(value=True)
        self.open_slicer = tk.BooleanVar(value=True)
        self.profile_var = tk.StringVar()

        self._styles()
        self._build()
        self.refresh_profiles()
        self.after(120, self._first_check)
        self.after(120, self._drain)

    # ---------------------------------------------------------------- styles
    def _styles(self):
        style = ttk.Style(self)
        if "clam" in style.theme_names() and not host.MACOS:
            style.theme_use("clam")
        base = style.lookup("TLabel", "font") or "TkDefaultFont"
        style.configure("Title.TLabel", font=(None, 15, "bold"))
        style.configure("Strong.TLabel", font=(None, 12, "bold"))
        style.configure("Section.TLabel", font=(None, 9, "bold"), foreground="#7a7a7a")
        style.configure("Blurb.TLabel", font=(None, 10), foreground="#6a6a6a")
        style.configure("Good.TLabel", foreground="#1a7f37", font=(None, 12, "bold"))
        style.configure("Warn.TLabel", foreground="#a2600a")
        style.configure("Bad.TLabel", foreground="#b3261e", font=(None, 12, "bold"))
        style.configure("Pill.TLabel", font=(None, 8, "bold"), foreground="#C24F0A")
        style.configure("Tally.TLabel", font=(None, 15, "bold"), foreground="#C24F0A")
        style.configure("Support.TButton", font=(None, 13, "bold"), padding=(14, 9))
        style.configure("Card.TFrame", relief="solid", borderwidth=1)
        style.configure("Card.TRadiobutton", font=(None, 11))

    # ---------------------------------------------------------------- layout
    def _build(self):
        outer = ttk.Frame(self, padding=PAD)
        outer.pack(fill="both", expand=True)

        # Sections that come and go live in slots that are packed once, in
        # order. Packing relative to a sibling ("before=") only works while that
        # sibling is itself packed, which is not true of anything optional.
        self.banner_slot = ttk.Frame(outer)
        self.banner_slot.pack(fill="x")
        self.banner = ttk.Frame(self.banner_slot)
        self.banner_text = ttk.Label(self.banner, style="Warn.TLabel",
                                     wraplength=430, justify="left")
        self.banner_text.pack(side="left", fill="x", expand=True)
        ttk.Button(self.banner, text="Fix…",
                   command=lambda: SetupWindow(self)).pack(side="right")

        # --- files ---
        SectionLabel(outer, "Miniatures").pack(anchor="w")
        files_box = ttk.Frame(outer, style="Card.TFrame", padding=6)
        files_box.pack(fill="x", pady=(3, 10))
        self.file_list = tk.Listbox(files_box, height=5, activestyle="none",
                                    highlightthickness=0, borderwidth=0)
        self.file_list.pack(fill="both", expand=True)
        buttons = ttk.Frame(files_box)
        buttons.pack(fill="x", pady=(5, 0))
        ttk.Button(buttons, text="Add Files…", command=self.add_files).pack(side="left")
        ttk.Button(buttons, text="Add Folder…", command=self.add_folder).pack(
            side="left", padx=5)
        ttk.Button(buttons, text="Clear", command=self.clear_files).pack(side="left")

        # --- profile ---
        SectionLabel(outer, "Print profile").pack(anchor="w")
        profile_row = ttk.Frame(outer)
        profile_row.pack(fill="x", pady=(3, 0))
        self.profile_box = ttk.Combobox(profile_row, textvariable=self.profile_var,
                                        state="readonly", height=12)
        self.profile_box.pack(side="left", fill="x", expand=True)
        self.profile_box.bind("<<ComboboxSelected>>", lambda e: self.show_profile())
        ttk.Button(profile_row, text="Manage…",
                   command=lambda: ProfilesWindow(self)).pack(side="left", padx=(6, 0))
        self.profile_detail = ttk.Label(outer, style="Blurb.TLabel")
        self.profile_detail.pack(anchor="w", pady=(2, 10))

        # --- supports ---
        SectionLabel(outer, "Supports").pack(anchor="w")
        self.support_row = ttk.Frame(outer)
        self.support_row.pack(fill="x", pady=(3, 10))
        for value, title, recommended, blurb in SUPPORT_CHOICES:
            card = ChoiceCard(self.support_row, self.support_var, value, title,
                              blurb, recommended, command=self.sync_visibility)
            card.pack(side="left", fill="both", expand=True, padx=(0, 6))

        # --- batch (packed and unpacked in place, so it is built in order) ---
        self.batch_wrap = ttk.Frame(outer)
        SectionLabel(self.batch_wrap, "Work through them").pack(anchor="w")
        batch_row = ttk.Frame(self.batch_wrap)
        batch_row.pack(fill="x", pady=(3, 0))
        for value, title, recommended, blurb in BATCH_CHOICES:
            ChoiceCard(batch_row, self.batch_var, value, title, blurb,
                       recommended).pack(side="left", fill="both", expand=True,
                                         padx=(0, 6))

        # --- options ---
        SectionLabel(outer, "Options").pack(anchor="w", pady=(10, 0))
        options = ttk.Frame(outer, style="Card.TFrame", padding=8)
        options.pack(fill="x", pady=(3, 10))
        self.auto_row = ttk.Checkbutton(
            options, text="Let the tool drive Lychee automatically",
            variable=self.auto_lychee)
        self.auto_row.pack(anchor="w")
        self.merged_row = ttk.Checkbutton(
            options, text="Support export is one merged plate file",
            variable=self.merged)
        self.merged_row.pack(anchor="w")
        ttk.Checkbutton(options, text="Open in OrcaSlicer when finished",
                        variable=self.open_slicer).pack(anchor="w")

        # --- progress ---
        self.status = ttk.Label(outer, text="", style="Strong.TLabel")
        self.status.pack(anchor="w")
        self.stage = ttk.Label(outer, text="", style="Blurb.TLabel", wraplength=560,
                               justify="left")
        self.stage.pack(anchor="w")
        self.progress = ttk.Progressbar(outer, mode="indeterminate")

        self.dynamic = ttk.Frame(outer)
        self.dynamic.pack(fill="both", expand=True)
        self.hand_over = ttk.Frame(self.dynamic, style="Card.TFrame", padding=8)
        self.hand_over_text = ttk.Label(
            self.hand_over, style="Warn.TLabel", wraplength=540, justify="left")
        self.hand_over_text.pack(anchor="w")
        ttk.Button(self.hand_over, text="Carry On Now",
                   command=self.carry_on).pack(anchor="e", pady=(5, 0))

        self.results = ScrollList(self.dynamic, height=120)

        # --- footer ---
        footer = ttk.Frame(outer)
        footer.pack(fill="x", side="bottom", pady=(10, 0))
        ttk.Button(footer, text="Setup", command=lambda: SetupWindow(self)).pack(side="left")

        # The permanent, unmissable ask: a band across the bottom, never a
        # dialog and never something that appears mid-run.
        config = read_config()
        support_url = (config.get("support_url") or "").strip()
        self.hours_saved = miniatures_converted() * float(
            config.get("minutes_saved_per_miniature") or 4) / 60.0

        self.band = ttk.Frame(outer, style="Card.TFrame", padding=13)
        text_side = ttk.Frame(self.band, style="Card.TFrame")
        text_side.pack(side="left", fill="x", expand=True)
        self.tally = ttk.Label(text_side, style="Tally.TLabel")
        self.tally.pack(anchor="w")
        self.tally_sub = ttk.Label(text_side, style="Blurb.TLabel", wraplength=380,
                                   justify="left")
        self.tally_sub.pack(anchor="w")

        if support_url.lower().startswith(("http://", "https://")) \
                and " " not in support_url:
            ttk.Button(self.band,
                       text=config.get("support_label") or "Support this tool",
                       style="Support.TButton",
                       command=lambda u=support_url: open_url(u)).pack(side="right",
                                                                      padx=(10, 0))
            self.band.pack(fill="x", side="bottom", pady=(10, 0))

        self.show_tally(miniatures_converted())
        self.show_button = ttk.Button(footer, text="Show Files",
                                      command=self.reveal_output)
        self.start_button = ttk.Button(footer, text="Start", command=self.start)
        self.start_button.pack(side="right")
        self.cancel_button = ttk.Button(footer, text="Cancel", command=self.cancel)

        self.output_dir = ""
        self.sync_visibility()

    # ---------------------------------------------------------------- state
    def show_tally(self, total):
        hours = getattr(self, "hours_saved", 0.0)
        if not total:
            self.tally.configure(text="Free, and staying that way")
            self.tally_sub.configure(
                text="A lot of time went into this project. Any support is "
                     "appreciated.")
            return
        if hours >= 1.5:
            phrase = "Roughly %d hours" % round(hours)
        elif hours >= 0.75:
            phrase = "The better part of an hour"
        else:
            phrase = "About %d minutes" % max(1, round(hours * 60))
        self.tally.configure(
            text="%d %s converted" % (total, "miniature" if total == 1 else "miniatures"))
        self.tally_sub.configure(
            text="%s you didn't spend clicking through Lychee and Blender by hand."
                 % phrase)

    def sync_visibility(self, *_):
        needs = self.support_var.get() == "needs"
        if needs and len(self.files) > 1:
            self.batch_wrap.pack(fill="x", pady=(0, 4))
        else:
            self.batch_wrap.pack_forget()
        for widget in (self.auto_row, self.merged_row):
            widget.configure(state="normal" if needs else "disabled")

    def _first_check(self):
        """Check the setup without freezing the window while it runs."""
        def work():
            report = decode(run_tool(["--check"], timeout=300)[1])
            self.events.put(("setup", report))
        threading.Thread(target=work, daemon=True).start()

    def load_setup(self):
        status, output = run_tool(["--check"], timeout=300)
        self.setup_report = decode(output) or {"checks": [], "ready": True,
                                               "blocking": []}
        self.apply_banner()
        return self.setup_report

    def apply_banner(self):
        report = self.setup_report or {}
        missing = [c for c in report.get("checks", []) if c["status"] == "missing"]
        if not missing:
            self.banner.pack_forget()
            return
        first = missing[0]
        text = ("%s is missing — %s" % (first["label"], first["detail"])
                if len(missing) == 1
                else "%d things still need setting up. %s"
                     % (len(missing), first["detail"]))
        self.banner_text.configure(text=text)
        self.banner.pack(fill="x", pady=(0, 10))

    def refresh_profiles(self):
        status, output = run_tool(["--list-profiles"])
        self.profiles = decode(output, []) or []
        names = [p["name"] for p in self.profiles]
        self.profile_box.configure(values=names)
        if names and self.profile_var.get() not in names:
            self.profile_var.set(names[0])
        if not names:
            self.profile_var.set("")
        self.show_profile()
        if not self.machines:
            self.machines = decode(run_tool(["--list-presets", "machine"])[1], []) or []
            self.filaments = decode(run_tool(["--list-presets", "filament"])[1], []) or []

    def chosen_profile(self):
        for profile in self.profiles:
            if profile["name"] == self.profile_var.get():
                return profile
        return None

    def show_profile(self):
        profile = self.chosen_profile()
        self.profile_detail.configure(
            text=subtitle_for(profile) if profile else "No profile imported yet.")

    # ---------------------------------------------------------------- files
    def add_files(self):
        paths = filedialog.askopenfilenames(
            title="Choose miniature files",
            filetypes=[("Models", "*.stl *.obj *.3mf"), ("All files", "*.*")])
        self._add(paths)

    def add_folder(self):
        folder = filedialog.askdirectory(title="Choose a folder of miniatures")
        if not folder:
            return
        self._add([os.path.join(folder, e) for e in sorted(os.listdir(folder))
                   if e.lower().endswith(MODEL_TYPES)])

    def _add(self, paths):
        for path in paths:
            if path and path not in self.files:
                self.files.append(path)
                self.file_list.insert("end", os.path.basename(path))
        self.sync_visibility()

    def clear_files(self):
        self.files = []
        self.file_list.delete(0, "end")
        self.sync_visibility()

    # ---------------------------------------------------------------- run
    def start(self):
        if self.process:
            return
        profile = self.chosen_profile()
        if not self.files:
            messagebox.showwarning("Nothing to do", "Add some miniatures first.")
            return
        if not profile:
            messagebox.showwarning(
                "No print profile",
                "Import a print profile first — the tool has no idea what "
                "printer you have until you give it one.")
            ProfilesWindow(self)
            return

        arguments = [python_for_tool(), SCRIPT,
                     "--profile", profile["id"],
                     "--batch", self.batch_var.get(),
                     "--events", "--no-prompt"]
        arguments.append("--needs-supports" if self.support_var.get() == "needs"
                         else "--supported")
        arguments.append("--auto-lychee" if self.auto_lychee.get() else "--no-auto-lychee")
        arguments.append("--merged" if self.merged.get() else "--no-merged")
        if not self.open_slicer.get():
            arguments.append("--no-slicer")
        arguments += self.files

        self.results.clear()
        self._show_results(False)
        self.show_button.pack_forget()
        self.status.configure(text="Starting…")
        self.stage.configure(text="")
        self.progress.pack(fill="x", pady=(4, 6))
        self.progress.start(12)
        self.start_button.pack_forget()
        self.cancel_button.pack(side="right")

        self.process = subprocess.Popen(
            arguments, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1, cwd=ROOT)
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in self.process.stdout:
            self.events.put(line.rstrip("\n"))
        self.events.put(None)

    def cancel(self):
        if self.process:
            self.process.terminate()
        self._finish("Cancelled")

    def carry_on(self):
        if not self.watch_dir:
            return
        try:
            open(os.path.join(self.watch_dir, ".continue"), "w").close()
        except OSError:
            pass
        self._show_hand_over(False)

    def reveal_output(self):
        if self.output_dir:
            host.reveal(self.output_dir)

    watch_dir = ""

    def _show_hand_over(self, visible):
        self._hand_over_visible = visible
        self._layout_dynamic()

    def _show_results(self, visible):
        self._results_visible = visible
        self._layout_dynamic()

    def _layout_dynamic(self):
        """Re-pack the optional sections in a fixed order."""
        for widget in (self.hand_over, self.results):
            widget.pack_forget()
        if getattr(self, "_hand_over_visible", False):
            self.hand_over.pack(fill="x", pady=(4, 6))
        if getattr(self, "_results_visible", False):
            self.results.pack(fill="both", expand=True, pady=(4, 0))

    def _finish(self, message):
        self.progress.stop()
        self.progress.pack_forget()
        self.cancel_button.pack_forget()
        self.start_button.pack(side="right")
        self._show_hand_over(False)
        self.process = None
        self.status.configure(text=message)
        self.stage.configure(text="")

    # ---------------------------------------------------------------- events
    def _drain(self):
        try:
            while True:
                line = self.events.get_nowait()
                if isinstance(line, tuple) and line[0] == "setup":
                    self.setup_report = line[1] or {"checks": [], "ready": True,
                                                    "blocking": []}
                    self.apply_banner()
                    continue
                if line is None:
                    if self.process:
                        self._finish(self.status.cget("text") or "Stopped")
                    continue
                self._consume(line)
        except queue.Empty:
            pass
        self.after(120, self._drain)

    def _consume(self, line):
        marker = "@@UI@@ "
        if marker not in line:
            return
        payload = decode(line.split(marker, 1)[1])
        if not isinstance(payload, dict):
            return
        event = payload.get("event")

        if event == "models_found":
            self.status.configure(text="Preparing %d model(s)…" % payload.get("count", 0))
        elif event == "supports_started":
            self.watch_dir = payload.get("watch_dir", "")
            self.status.configure(
                text="Generating supports in Lychee" if payload.get("auto")
                else "Waiting for Lychee")
        elif event == "supports_step":
            self.stage.configure(text=payload.get("detail", ""))
        elif event == "supports_manual":
            self.watch_dir = payload.get("watch_dir", "")
            self.hand_over_text.configure(
                text="Your turn in Lychee: arrange the plate, auto-support it, then "
                     "export as STL into the run's “2 supported” folder — "
                     "the path is already on your clipboard. This picks up on its own "
                     "as each file lands.")
            self._show_hand_over(True)
        elif event == "support_received":
            self.stage.configure(text="Picked up %s (%s of %s)" % (
                payload.get("name"), payload.get("done"), payload.get("total")))
        elif event == "converting":
            self._show_hand_over(False)
            self.status.configure(text="Converting %d model(s)…" % payload.get("count", 0))
        elif event == "model_start":
            self.stage.configure(text=payload.get("name", ""))
        elif event == "model_result":
            self._result(payload)
        elif event == "fatal":
            self._result(dict(payload, name="Run stopped", ok=False))
        elif event == "profile_incomplete":
            messagebox.showerror("Profile is not complete enough",
                                 payload.get("message", ""))
        elif event == "finished":
            if payload.get("miniatures_total") is not None:
                self.show_tally(payload["miniatures_total"])
            if payload.get("hours_saved") is not None:
                self.hours_saved = float(payload["hours_saved"])
                self.show_tally(payload.get("miniatures_total", 0))
            self.output_dir = payload.get("output_dir", "")
            good = payload.get("succeeded", 0)
            bad = payload.get("failed", 0)
            self._finish("Done — %d ready to print%s"
                         % (good, ", %d could not be converted" % bad if bad else ""))
            if self.output_dir:
                self.show_button.pack(side="right", padx=(0, 6))

    def _result(self, payload):
        self._show_results(True)
        row = ttk.Frame(self.results.body, padding=(0, 3))
        row.pack(fill="x")
        good = payload.get("ok")
        ttk.Label(row, text="✓" if good else "✕",
                  style="Good.TLabel" if good else "Bad.TLabel",
                  width=2).pack(side="left", anchor="n")
        body = ttk.Frame(row)
        body.pack(side="left", fill="x", expand=True)
        ttk.Label(body, text=payload.get("name", "model")).pack(anchor="w")
        if not good:
            if payload.get("headline"):
                ttk.Label(body, text=payload["headline"], style="Bad.TLabel").pack(anchor="w")
            if payload.get("explanation"):
                ttk.Label(body, text=payload["explanation"], style="Blurb.TLabel",
                          wraplength=470, justify="left").pack(anchor="w")


def main():
    App().mainloop()


if __name__ == "__main__":
    main()
