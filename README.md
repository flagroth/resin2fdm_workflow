# Resin2FDM Workflow

Turn resin-supported miniatures into files an FDM printer can actually make,
without doing any of the steps by hand.

Drop minis into the app; it generates resin supports if they're missing, runs
the Resin2FDM conversion in Blender, and hands OrcaSlicer a file that is already
set up for your printer — with the supports printing at their own, coarser layer
height.

**Open `Guide.html` first.** It covers setup and everyday use. This file is the
short version plus the technical detail behind it.

---

## Setting up

Open **Resin2FDM.app** and click **Setup**. It checks for everything and links
to whatever is missing:

| | |
|---|---|
| **Blender** 4.2+ | Runs the conversion in the background |
| **Resin2FDM add-on** | Painted4Combat's Blender add-on. Free *Lite* or paid *Advanced* — both work |
| **OrcaSlicer** | Where the finished file opens. Bambu Studio also works |
| **Lychee Slicer** | Only needed for models that arrive without resin supports |

Then import one print profile — the tool has no built-in printer and cannot
convert anything until it knows what you print on. In OrcaSlicer, set up your
printer, filament and layer height, then **File → Export → Export Project As…**,
and import that `.3mf` from the app.

## Everyday use

Drop minis in, pick the profile, say whether they already have resin supports,
press **Start**. A pre-supported mini takes about a second; generating supports
takes a few minutes.

Every run gets its own folder under `runs/`.

---

## How it fits together

```
Resin2FDM.app          SwiftUI front end — the only thing you need to open
  └── bin/r2fdm.py     orchestrator: staging, support rounds, conversion, profiles
        ├── deps.py           what's installed, and installing the add-on
        ├── profiles.py       the imported print-profile store
        ├── lychee.py         drives Lychee Slicer over the DevTools protocol
        ├── lychee_save.sh    types into Lychee's native save panel
        ├── r2fdm_blender.py  runs inside Blender: the actual conversion
        ├── threemf_build.py  assembles a 3MF from exported STL parts
        └── threemf_patch.py  rewrites settings inside an existing 3MF
```

Everything is Python 3 standard library and shell. No packages to install.

### Profiles

A profile is a complete slicer configuration plus a few decisions about how
supports should print. Two ways in:

- **A project export** (`.3mf`) — recommended, works for any printer, and the
  only kind that works with the free add-on. The project carries a complete,
  already-flattened config: ~500 settings, exactly what the slicer itself would
  use, including the project-level values (`filament_ids`,
  `flush_volumes_matrix`, `curr_bed_type`) that no preset states.
- **A process preset** (`.json`) plus the names of an installed machine and
  filament preset. Their `inherits` chains are resolved against OrcaSlicer's
  bundled profiles. This is for profiles sold as presets, which state only what
  they change and are useless without their parents. The result is ~250
  settings — enough to merge into a 3MF the paid add-on already wrote, not
  enough to build one from scratch.

Profiles live in `Profiles/<id>/profile.json`. Copy a folder to move one.

### What gets changed in your settings

Your profile is written into the exported file as-is, with three exceptions:

- **`enable_support = 0`.** The converted resin supports are real geometry;
  leaving the slicer's own supports on grows a second set through them. On one
  measured test that cost 85 extra minutes and 612 support blocks.
- **Supports get their own layer height** — twice the miniature's, clamped to
  the printer's `max_layer_height`. Turn the clamp off per profile if you'd
  rather have the full doubled height.
- **Bed temperature**, only if you set an override. It's then written to every
  plate type so the plate chosen in the slicer can't change it.
- **`print_compatible_printers`** is pinned to the profile's own printer. The
  add-on's template names its author's machine there, so without this the file
  arrives claiming to be for a printer you do not own and the slicer rejects
  the process.

### Free add-on vs paid

The worker detects which edition is installed and adapts:

- **Advanced** — its own `process_model()` runs the whole pipeline, including
  tip detection and mesh repair, and exports a 3MF with settings inside it,
  which is then rewritten to match your profile.
- **Lite** — a single-file add-on with ten operators and no scripting module.
  Its import and export operators open a file browser, which never returns in
  background mode, so the worker does file I/O itself and calls only the
  operators that work headless. The result is two STLs, and `threemf_build.py`
  assembles the 3MF.

Anything the installed edition can't do is dropped with a message, never a
failure.

### Splitting a merged plate

Lychee's free version exports the whole plate as one file. The miniatures are
separated from the supports by the largest multiplicative gap in the sorted
face counts — a mini body is tens of thousands of triangles, a support column a
few hundred, and the boundary between the two clusters is unmistakable. If the
count doesn't match what was staged, the run says so rather than guessing.

### Driving Lychee

Lychee is an Electron app, so its window is web content and can be driven over
the Chrome DevTools Protocol. It writes its debugger port to
`~/Library/Application Support/LycheeSlicer/DevToolsActivePort` on every launch;
passing `--remote-debugging-port` collides with that and kills CDP entirely.

`lychee.py` includes a small WebSocket client so this needs nothing but Python.
The sequence is: clear the plate, import, Arrange All, select all, Auto Support,
dismiss the confirmation, export, wait out the free-version advert, then hand
off to `lychee_save.sh` — because the save panel is a real macOS sheet, and
while it's open the renderer is frozen and any further CDP call would hang.

The element ids belong to Lychee 7.6.6. If they move, the run falls back to
asking you to finish by hand rather than failing.

---

## Command line

The app is a front end for `bin/r2fdm.py`; everything is available directly.

```bash
python3 bin/r2fdm.py --check
python3 bin/r2fdm.py --list-profiles
python3 bin/r2fdm.py --import-project ~/Desktop/setup.3mf --name "A1 mini · 0.08"
python3 bin/r2fdm.py --supported --profile a1-mini-0-08 ~/Minis/*.stl
python3 bin/r2fdm.py --needs-supports --auto-lychee --merged ~/Minis/orc.stl
```

`--help` lists the rest.

## Rebuilding and sharing

```bash
bash bin/gui/build.sh      # rebuild Resin2FDM.app from App.swift
bash bin/package.sh 1.0    # build dist/Resin2FDM-Workflow-1.0.zip
```

The package contains the app and the code, and deliberately nothing else — no
runs, logs or profiles, and none of the paid presets or add-ons, which aren't
ours to redistribute.

## Windows and Linux — beta

macOS gets the native `Resin2FDM.app`. Everywhere else there is a portable
Tkinter window with the same controls:

```
Start Resin2FDM.bat        Windows
Start Resin2FDM.command    macOS / Linux
python3 bin/launch.py      anywhere
```

`launch.py` exists because Tk is bundled with the python.org installer and the
macOS system Python, but often missing from Homebrew and pyenv builds — so it
finds an interpreter that has Tk rather than failing with an import error.

Everything platform-specific lives in `bin/platform_support.py`: install
locations, per-user data folders, and the handful of desktop jobs (open a file
with an app, clipboard, reveal a folder, read a version, is-it-running). Nothing
else names an operating system.

**What is tested where.** The pipeline, the profile store, the 3MF builder and
the Lychee automation are exercised on macOS. The Windows paths are written from
the documented install locations and have been exercised only by forcing the
platform flags — no one has yet run this on Windows. Expect to set
`blender_path` in `config.json` by hand if Blender is installed somewhere
unusual.

**The one thing that does not work on Windows yet.** Lychee's save dialog is a
native window, and the only driver written so far is AppleScript. On Windows a
support run stops at the Save box and waits for you to press Save — the folder
is open, its path is on the clipboard, and the run continues by itself the
moment the file lands. Everything else is still automatic. The Setup screen says
so rather than letting you discover it mid-run.

## Handing it to another Mac

Nothing here is signed by a paying Apple developer, so a copy that arrives by
download or AirDrop carries `com.apple.quarantine` and macOS blocks the first
launch — the app with a *"damaged and can't be opened"* message, which is
misleading. Clearing the flag is the whole fix:

```bash
xattr -dr com.apple.quarantine "/path/to/Resin2FDM Workflow"
```

`Start Resin2FDM.command` does this for the whole folder itself, so
right-clicking it and choosing **Open** unblocks `Resin2FDM.app` too. Unzipping
from Terminal rather than Finder avoids the flag entirely. `macOS - read me
first.txt` ships in the package saying all of this.

Signing properly needs a $99/yr Apple Developer account and notarisation; with
one, `codesign --deep --sign "Developer ID Application: …"` in `bin/gui/build.sh`
plus `xcrun notarytool submit` on the zip would remove the step for everyone.

## Giving it away

The app can show a support button, with a running tally of miniatures converted
next to it — the number makes the case so the button does not have to. It is off
unless `config.json` has a link:

```bash
python3 bin/r2fdm.py --set-support ko-fi.com/yourname
python3 bin/r2fdm.py --set-support ""          # removes the button again
```

which writes into `config.json`:

```json
"support_url": "https://ko-fi.com/yourname",
"support_label": "Support this tool · $3"
```

Both the native and the portable window read it at launch, so changing it needs
no rebuild.

It sits in a band across the bottom of the window, with the tally and a rough
estimate of what that would have cost by hand. Nothing interrupts a run and
there is nothing to dismiss. `minutes_saved_per_miniature` (4) is what the time
estimate is built from — deliberately conservative, and adjustable.

The tally lives in `stats.json` beside it — miniatures, runs, first
and last used. Nothing is sent anywhere; deleting the file resets the number,
and it is not included in a packaged release, so everyone starts at zero. Only `http`/`https` links are accepted, so a tampered config cannot
make the app open something else. Leave `support_url` empty and no button
appears — which is how it ships.

## Known limits

- Windows and Linux are beta and unproven on real hardware; macOS is the
  tested platform.
- Lychee automation is pinned to 7.6.6's element ids.
- Merged-plate splitting is a heuristic. It warns when the count is wrong.
- Models whose supports are *welded* into the body — fused into one solid —
  cannot be converted by anything. Use the unsupported version instead.
- A profile built from presets cannot be used with the free add-on. Preset
  files state only what they change, and building a 3MF from scratch needs a
  complete configuration. Import a project export instead; the tool checks
  before it starts work and says so.
