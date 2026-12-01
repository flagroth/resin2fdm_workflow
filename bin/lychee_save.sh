#!/usr/bin/env bash
# Drive Lychee's native save panel to a given folder.
#
# The panel is a real macOS sheet, not web content, so CDP cannot touch it.
# System Events can: Cmd+Shift+G opens "Go to folder", the path is pasted from
# the clipboard, and Return confirms twice (once for the path, once to save).
set -uo pipefail
DEST="${1:?usage: lychee_save.sh <export-dir>}"
mkdir -p "$DEST"

# Wait for the sheet to actually appear before typing at it.
for _ in $(seq 1 40); do
  sheets=$(osascript -e 'tell application "System Events" to tell process "LycheeSlicer" to return count of sheets of window 1' 2>/dev/null || echo 0)
  [ "$sheets" = "1" ] && break
  sleep 1
done
if [ "${sheets:-0}" != "1" ]; then
  echo "@@LY@@ {\"step\":\"save_sheet\",\"result\":\"never appeared\"}"
  exit 1
fi

printf '%s' "$DEST" | pbcopy
osascript <<APPLESCRIPT >/dev/null 2>&1
tell application "System Events"
  tell process "LycheeSlicer"
    set frontmost to true
    delay 0.6
    keystroke "g" using {command down, shift down}
    delay 1.3
    keystroke "v" using {command down}
    delay 0.9
    key code 36
    delay 1.6
    keystroke return
  end tell
end tell
APPLESCRIPT

# Confirm the sheet closed and a file landed.
for _ in $(seq 1 30); do
  sleep 1
  sheets=$(osascript -e 'tell application "System Events" to tell process "LycheeSlicer" to return count of sheets of window 1' 2>/dev/null || echo 0)
  [ "$sheets" = "0" ] && break
done
found=$(find "$DEST" -name "*.stl" -mmin -3 2>/dev/null | head -1)
if [ -n "$found" ]; then
  echo "@@LY@@ {\"step\":\"saved\",\"file\":\"$(basename "$found")\"}"
else
  echo "@@LY@@ {\"step\":\"save_sheet\",\"result\":\"no file written\"}"
  exit 1
fi
