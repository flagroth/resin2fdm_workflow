#!/usr/bin/env bash
# Build a clean, shareable copy of the workflow.
#
#   bash bin/package.sh [version]
#
# Produces  dist/Resin2FDM-Workflow-<version>.zip  containing only what someone
# else needs. Deliberately left out:
#
#   * your runs, logs and converted files
#   * your imported print profiles — they describe your printer, not theirs
#   * "Printer Profiles" — Painted4Combat sell those; they are not ours to pass on
#   * the Resin2FDM add-on itself, and Blender, Lychee and OrcaSlicer — all of
#     which the app checks for and links to on first launch
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
VERSION="${1:-1.0}"
STAGE="$ROOT/dist/Resin2FDM Workflow"

rm -rf "$ROOT/dist"
mkdir -p "$STAGE/bin/gui" "$STAGE/Profiles" "$STAGE/runs" "$STAGE/logs"

# --- code ----------------------------------------------------------------
# Every .py and the shell helpers — a fixed list silently ships a broken copy
# the first time a module is added.
for f in "$HERE"/*.py "$HERE"/lychee_save.sh "$HERE"/package.sh; do
  cp "$f" "$STAGE/bin/$(basename "$f")"
done
cp "$HERE/gui/App.swift" "$HERE/gui/build.sh" "$STAGE/bin/gui/"
mkdir -p "$STAGE/bin/gui_tk"
cp "$HERE/gui_tk/app.py" "$STAGE/bin/gui_tk/app.py"
chmod +x "$STAGE/bin/r2fdm.py" "$STAGE/bin/lychee_save.sh" \
         "$STAGE/bin/package.sh" "$STAGE/bin/launch.py"

# Launchers for the platforms without the native app.
for f in "Start Resin2FDM.bat" "Start Resin2FDM.command" \
         "READ ME FIRST (macOS).txt" "READ ME FIRST (Windows).txt"; do
  [ -f "$ROOT/$f" ] && cp "$ROOT/$f" "$STAGE/$f"
done
chmod +x "$STAGE/Start Resin2FDM.command" 2>/dev/null || true

# --- the app -------------------------------------------------------------
# Rebuilt from source so the shipped binary always matches the shipped App.swift.
bash "$HERE/gui/build.sh" >/dev/null
cp -R "$ROOT/Resin2FDM.app" "$STAGE/Resin2FDM.app"

# --- docs ----------------------------------------------------------------
for f in Guide.html QuickStart.html README.md; do
  [ -f "$ROOT/$f" ] && cp "$ROOT/$f" "$STAGE/$f"
done

# --- a clean starting config --------------------------------------------
"$(command -v python3)" - "$STAGE" <<'PY'
import json, os, sys
sys.path.insert(0, os.path.join(os.path.dirname(sys.argv[1]), "..", "bin"))
sys.path.insert(0, os.path.join(sys.argv[1], "bin"))
import r2fdm
with open(os.path.join(sys.argv[1], "config.json"), "w", encoding="utf-8") as fh:
    json.dump(r2fdm.DEFAULT_CONFIG, fh, indent=2)
PY

cat > "$STAGE/Profiles/README.txt" <<'TXT'
Your print profiles live here, one folder each.

There are none yet, and the tool cannot convert anything until there is at
least one — it has no idea what printer you have until you tell it.

Add one from the app: Setup > Print profile > Import, or the Manage button
next to the profile menu. The easy route is:

  1. Open OrcaSlicer and pick your printer, your filament and the process
     (layer height) you want your miniatures printed at.
  2. File > Export > Export Project As...  and save the 3mf anywhere.
  3. Import that file here.

That project carries every setting the slicer would have used, so the files
this tool produces open ready to slice.

Profiles are plain JSON. Copying a folder from here to another machine moves
the profile with it.
TXT

touch "$STAGE/runs/.keep" "$STAGE/logs/.keep"

# --- two downloads -------------------------------------------------------
# One zip carrying a macOS .app would puzzle a Windows user and vice versa, so
# each platform gets only what it can run.
find "$STAGE" -name '.DS_Store' -delete
find "$STAGE" -name '__pycache__' -type d -exec rm -rf {} + 2>/dev/null || true

build_zip() {   # name, then paths to strip
  local label="$1"; shift
  local work="$ROOT/dist/$label/Resin2FDM Workflow"
  mkdir -p "$ROOT/dist/$label"
  cp -R "$STAGE" "$work"
  for drop in "$@"; do rm -rf "$work/$drop"; done
  ( cd "$ROOT/dist/$label" && zip -qr "$ROOT/dist/Resin2FDM-Workflow-$VERSION-$label.zip" \
      "Resin2FDM Workflow" )
  rm -rf "$ROOT/dist/$label"
  printf '  %-34s %s\n' "Resin2FDM-Workflow-$VERSION-$label.zip" \
    "$(du -h "$ROOT/dist/Resin2FDM-Workflow-$VERSION-$label.zip" | cut -f1)"
}

echo "Packaged into $ROOT/dist:"
build_zip macOS \
  "Start Resin2FDM.bat" "READ ME FIRST (Windows).txt"
build_zip Windows-beta \
  "Resin2FDM.app" "bin/gui" "Start Resin2FDM.command" "READ ME FIRST (macOS).txt"

rm -rf "$STAGE"
echo
echo "  Note: nothing in here is signed by an Apple developer, so on someone"
echo "  else's Mac the first launch is blocked until the download flag is"
echo "  cleared. \"macOS - read me first.txt\" explains it, and"
echo "  \"Start Resin2FDM.command\" clears it automatically."
