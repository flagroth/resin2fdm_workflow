"""
Drive Lychee Slicer without clicking, over the Chrome DevTools Protocol.

Lychee is an Electron app, so its window is web content and can be driven the
same way a browser can. It opens a debugging port on every launch and writes it
to ``DevToolsActivePort`` in its application-support folder — passing
``--remote-debugging-port`` collides with that and kills CDP entirely, so the
port is always read from that file.

Everything here is stdlib, including a small WebSocket client, because the
alternative was requiring a Node install (or borrowing another Electron app's
runtime) just to open one socket.

Two halves, because Lychee's window is web content but its save panel is a real
macOS sheet: this module does everything inside the app, then hands off to
``lychee_save.sh``, which types the destination into the native panel.
"""

import base64
import json
import os
import socket
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import platform_support as host    # noqa: E402  where Lychee lives

APP_NAME = "LycheeSlicer"
APP_PATH = host.lychee_app()
PORT_FILE = host.lychee_port_file()

# The element ids and button labels below are Lychee 7.6.x. A different release
# may move them, which is why every failure here falls back to asking the user
# to finish by hand rather than failing the run.
KNOWN_VERSION = "7.6.6"

BLOCKED = "__BLOCKED__"          # renderer is frozen (a native sheet is up)


class LycheeError(Exception):
    """Raised when Lychee cannot be reached or driven."""


# Events go to stdout only when this module is the process being run — that is
# how the driver subprocess reports progress. Imported as a library (clear_scene
# is called in-process) the caller does its own reporting, and printing here
# would just leak protocol lines into the console.
EMIT = False


def emit(step, **fields):
    if not EMIT:
        return
    fields["step"] = step
    print("@@LY@@ " + json.dumps(fields), flush=True)


# ---------------------------------------------------------------------------
# A minimal WebSocket client (RFC 6455, client side, text frames only)
# ---------------------------------------------------------------------------

class _WebSocket:
    def __init__(self, url, timeout=10):
        if not url.startswith("ws://"):
            raise LycheeError(f"Unexpected debugger URL: {url}")
        host_port, _, path = url[len("ws://"):].partition("/")
        host, _, port = host_port.partition(":")

        self._sock = socket.create_connection((host, int(port or 80)), timeout=timeout)
        self._sock.settimeout(timeout)
        self._buf = b""

        key = base64.b64encode(os.urandom(16)).decode()
        self._sock.sendall((
            f"GET /{path} HTTP/1.1\r\n"
            f"Host: {host_port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode())

        while b"\r\n\r\n" not in self._buf:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise LycheeError("Debugger closed the connection during handshake.")
            self._buf += chunk
        head, _, self._buf = self._buf.partition(b"\r\n\r\n")
        status = head.split(b"\r\n")[0].decode(errors="replace")
        if "101" not in status:
            raise LycheeError(f"Debugger refused the connection: {status}")

    def settimeout(self, seconds):
        self._sock.settimeout(seconds)

    def send(self, text):
        payload = text.encode()
        mask = os.urandom(4)
        header = bytearray([0x81])          # FIN + text frame
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 1 << 16:
            header.append(0x80 | 126)
            header += struct.pack(">H", length)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", length)
        header += mask
        masked = bytes(byte ^ mask[i % 4] for i, byte in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def _read(self, count):
        while len(self._buf) < count:
            chunk = self._sock.recv(65536)
            if not chunk:
                raise LycheeError("Debugger connection closed.")
            self._buf += chunk
        out, self._buf = self._buf[:count], self._buf[count:]
        return out

    def recv(self):
        """Next text message. Control frames are handled transparently."""
        message = b""
        while True:
            first, second = self._read(2)
            final = first & 0x80
            opcode = first & 0x0F
            masked = second & 0x80
            length = second & 0x7F
            if length == 126:
                length = struct.unpack(">H", self._read(2))[0]
            elif length == 127:
                length = struct.unpack(">Q", self._read(8))[0]
            key = self._read(4) if masked else None
            payload = self._read(length) if length else b""
            if key:
                payload = bytes(b ^ key[i % 4] for i, b in enumerate(payload))

            if opcode == 0x8:                       # close
                raise LycheeError("Debugger connection closed.")
            if opcode == 0x9:                       # ping -> pong
                self._sock.sendall(bytes([0x8A, 0x80]) + os.urandom(4))
                continue
            if opcode == 0xA:                       # pong
                continue
            message += payload
            if final:
                return message.decode("utf-8", "replace")

    def close(self):
        try:
            self._sock.close()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# CDP session
# ---------------------------------------------------------------------------

class Session:
    def __init__(self, timeout=10):
        port = read_port()
        targets = _http_json(f"http://127.0.0.1:{port}/json/list")
        target = next((t for t in targets if t.get("title") == "UI"), None)
        if target is None:
            target = next((t for t in targets if t.get("type") == "page"), None)
        if target is None:
            raise LycheeError("Lychee's window was not found on the debugger port.")
        self._ws = _WebSocket(target["webSocketDebuggerUrl"], timeout=timeout)
        self._id = 0

    def evaluate(self, expression, timeout=8):
        """Run JavaScript in Lychee's window.

        Returns the value, or BLOCKED when no reply arrives in time — which is
        what happens once a native save sheet freezes the renderer. Callers must
        stop evaluating when they see it, or they will hang forever.
        """
        self._id += 1
        want = self._id
        self._ws.settimeout(timeout)
        self._ws.send(json.dumps({
            "id": want,
            "method": "Runtime.evaluate",
            "params": {"expression": expression,
                       "returnByValue": True, "awaitPromise": True},
        }))
        deadline = time.time() + timeout
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                return BLOCKED
            self._ws.settimeout(remaining)
            try:
                message = json.loads(self._ws.recv())
            except (socket.timeout, TimeoutError):
                return BLOCKED
            if message.get("id") != want:
                continue                     # a protocol event; not our reply
            result = message.get("result", {})
            if "exceptionDetails" in result:
                detail = result["exceptionDetails"]
                text = (detail.get("exception", {}).get("description")
                        or detail.get("text") or "script error")
                raise LycheeError(text.splitlines()[0])
            return result.get("result", {}).get("value")

    def close(self):
        self._ws.close()


def _http_json(url, timeout=5):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return json.loads(response.read().decode())
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise LycheeError(f"Could not reach Lychee's debugger: {exc}")


def read_port():
    if not os.path.isfile(PORT_FILE):
        raise LycheeError(
            "Lychee has not written a debugger port. Start Lychee, then try again.")
    with open(PORT_FILE, "r", encoding="utf-8") as fh:
        return fh.readline().strip()


# ---------------------------------------------------------------------------
# Page helpers
# ---------------------------------------------------------------------------

def _click_by(finder):
    return """(() => {
  const el = %s;
  if (!el) return 'not-found';
  const r = el.getBoundingClientRect();
  if (r.width === 0 || r.height === 0) return 'hidden';
  el.click();
  return 'clicked';
})()""" % finder


def _by_id(element_id):
    return _click_by(f"document.getElementById({json.dumps(element_id)})")


def _by_text(pattern):
    return _click_by(
        "[...document.querySelectorAll('button,a,[role=button]')]"
        ".find(e => new RegExp(%s, 'i').test((e.textContent||'').trim())"
        " && e.offsetParent !== null)" % json.dumps(pattern))


# Lychee keeps its state in a Redux store whose slices are normalised: each is
# an Immutable Map of {selectedId, byId, allIds, ...} under a "present" key for
# undo history. Counting the slice itself therefore counts those keys, not the
# models — which reads as a constant 4 no matter what is on the plate. The real
# count is the length of allIds.
def _count(slice_name):
    return """(() => {
  try {
    const present = window.store.getState().get(%s).get('present');
    const ids = present.get('allIds');
    return ids ? ids.size : 0;
  } catch (e) { return null; }
})()""" % json.dumps(slice_name)


COUNT_OBJECTS = _count("objects")
COUNT_SUPPORTS = _count("supports")


VISIBLE_BY_ID = """(() => {
  const el = document.getElementById(%s);
  if (!el) return false;
  const r = el.getBoundingClientRect();
  return r.width > 0 && r.height > 0;
})()"""

VISIBLE_BY_TEXT = """(() => {
  const el = [...document.querySelectorAll('button,a,[role=button]')]
    .find(e => new RegExp(%s, 'i').test((e.textContent||'').trim())
               && e.offsetParent !== null);
  if (!el) return false;
  const r = el.getBoundingClientRect();
  return r.width > 0 && r.height > 0;
})()"""


def wait_until(session, expression, timeout=10, interval=0.15):
    """Poll a browser-side predicate until it is true. Returns whether it was.

    Every step of a Lychee run used to be followed by a fixed sleep long enough
    to cover the slowest case — a menu animating open, a plate rearranging. Most
    of those finish in a fraction of the time, so the run spent most of its life
    waiting for things that had already happened. Asking instead costs one cheap
    round trip and returns the moment it is true.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            value = session.evaluate(expression, timeout=min(5, timeout))
        except LycheeError:
            return False
        if value is BLOCKED or value == BLOCKED:
            return False
        if value:
            return True
        time.sleep(interval)
    return False


def click_when_ready(session, element_id=None, text=None, timeout=10):
    """Wait for a control to be on screen, then click it."""
    if element_id is not None:
        ready = wait_until(session, VISIBLE_BY_ID % json.dumps(element_id), timeout)
        return session.evaluate(_by_id(element_id)) if ready else "not-found"
    ready = wait_until(session, VISIBLE_BY_TEXT % json.dumps(text), timeout)
    return session.evaluate(_by_text(text)) if ready else "not-found"


def wait_for_objects(count=1, timeout=90):
    """Wait for Lychee to finish importing. Returns how many landed.

    Opening Lychee with files hands the import off to the app, which takes
    anywhere between under a second and half a minute depending on mesh size —
    so this asks rather than assuming the slowest case.
    """
    deadline = time.time() + timeout
    session = None
    while time.time() < deadline:
        try:
            session = session or Session()
            loaded = session.evaluate(COUNT_OBJECTS)
            if loaded and loaded >= count:
                return loaded
        except LycheeError:
            session = None          # Lychee may still be starting up
        time.sleep(0.5)
    try:
        return (session.evaluate(COUNT_OBJECTS) if session else 0) or 0
    except LycheeError:
        return 0


def dismiss_modals(session, rounds=60, wait=0.5):
    """Clear whatever dialog is up: the free-version advert, or a confirmation.

    The advert's Continue button stays disabled for a ~20 s countdown, so this
    retries rather than assuming one click is enough.
    """
    dismissed = 0
    for _ in range(rounds):
        state = session.evaluate("""(() => {
  const backdrop = document.getElementById('modalBackdrop');
  const open = backdrop && backdrop.offsetParent !== null;
  const btn = [...document.querySelectorAll('button')].find(b =>
    /^(Continue|OK|Close|Got it)$/i.test((b.textContent||'').trim())
    && b.offsetParent !== null);
  if (!btn) return open ? 'modal-no-button' : 'clear';
  if (btn.disabled) return 'waiting';
  btn.click();
  return 'dismissed:' + btn.textContent.trim();
})()""")
        if state == BLOCKED:
            emit("renderer_blocked", detail="save sheet open")
            return dismissed
        if state == "clear":
            return dismissed
        if isinstance(state, str) and state.startswith("dismissed"):
            dismissed += 1
            emit("modal", detail=state)
        time.sleep(wait)
    return dismissed


# ---------------------------------------------------------------------------
# Operations
# ---------------------------------------------------------------------------

def installed():
    return os.path.isdir(APP_PATH)


def version():
    return host.app_version(APP_PATH)


def running():
    return host.process_running(host.lychee_process_name())


BOUNDS_SIGNATURE = """(() => {
  try {
    const present = window.store.getState().get('objects').get('present');
    const byId = present.get('byId');
    let signature = '';
    byId.forEach(o => {
      try {
        const p = o.get ? o.get('position') : null;
        signature += p ? JSON.stringify(p.toJS ? p.toJS() : p) : '?';
      } catch (e) { signature += '?'; }
    });
    return signature;
  } catch (e) { return null; }
})()"""


def wait_still(session, timeout=20, interval=0.4, stable_rounds=2):
    """Wait until the objects on the plate stop moving."""
    deadline = time.time() + timeout
    last, stable = None, 0
    while time.time() < deadline:
        signature = session.evaluate(BOUNDS_SIGNATURE)
        if signature == BLOCKED or signature is None:
            time.sleep(interval)
            continue
        if signature == last:
            stable += 1
            if stable >= stable_rounds:
                return True
        else:
            stable, last = 0, signature
        time.sleep(interval)
    return False


def clear_scene():
    """Empty Lychee's plate so models from a previous run are not exported too.

    Returns (before, after) counts, or None if the plate could not be read.
    """
    try:
        session = Session()
    except LycheeError:
        return None
    try:
        before = session.evaluate(COUNT_OBJECTS)
        if not before:
            return (0, 0)
        # File > New must be reached through the menu — clicking the item alone
        # does nothing while the dropdown is closed — and it asks to confirm.
        session.evaluate(_by_id("dropdown-topbar_file"))
        click_when_ready(session, element_id="Menu_new", timeout=6)
        click_when_ready(session, text="^(Ok|OK|Yes|Confirm)$", timeout=6)
        wait_until(session, COUNT_OBJECTS + " === 0", timeout=8, interval=0.2)
        after = session.evaluate(COUNT_OBJECTS) or 0
        emit("clear", before=before, after=after)
        return (before, after)
    except LycheeError as exc:
        emit("clear_failed", message=str(exc))
        return None
    finally:
        session.close()


def drive(export_dir, support_timeout=900):
    """Arrange, auto-support and export everything on the plate.

    Returns True when a file was written. Any failure returns False, leaving the
    caller to fall back to asking the user to finish in Lychee by hand.
    """
    os.makedirs(export_dir, exist_ok=True)

    try:
        session = Session()
    except LycheeError as exc:
        emit("error", message=str(exc))
        return False

    try:
        emit("connected", version=version())

        objects = session.evaluate(COUNT_OBJECTS)
        emit("objects", count=objects)
        if not objects:
            emit("error", message=(
                "Lychee's plate is empty — the models were not imported, so "
                "there is nothing to support."))
            return False

        dismiss_modals(session, rounds=4, wait=0.4)

        # --- arrange ------------------------------------------------------
        session.evaluate(_by_id("menu_layout"))
        click_when_ready(session, element_id="menu_layout_arrange", timeout=8)
        emit("arrange", result=click_when_ready(session, text="^Arrange All$", timeout=8))

        # Arranging moves objects about; it is done when nothing is moving any
        # more, which is far quicker to detect than it is to wait out.
        wait_still(session, timeout=20)

        # --- auto support -------------------------------------------------
        session.evaluate(_by_id("menu_supports"))
        click_when_ready(session, element_id="Menu_selectAllOnPlate", timeout=8)
        emit("supporting",
             result=click_when_ready(session, element_id="Menu_autoSupport", timeout=8))

        # Supports land in the store as they generate; wait for the count to
        # settle rather than guessing how long a plate takes.
        deadline = time.time() + support_timeout
        last, stable = -1, 0
        while time.time() < deadline:
            time.sleep(1)
            dismiss_modals(session, rounds=1, wait=0)   # the post-support OK
            count = session.evaluate(COUNT_SUPPORTS)
            if count == last and count:
                stable += 1
                if stable >= 3:                          # unchanged ~3 s
                    break
            else:
                stable, last = 0, count
        emit("supports_done", count=last)

        # --- export -------------------------------------------------------
        session.evaluate(_by_id("menu_export"))
        click_when_ready(session, element_id="undefined_.stl", timeout=8)
        emit("export_click",
             result=click_when_ready(session, text="^Export to 3D file$", timeout=8))

        # The free version shows an advert whose Continue button stays disabled
        # for about twenty seconds. That wait is Lychee's, not ours — but poll
        # often so the run moves on the instant the button goes live. Then stop:
        # once the native sheet opens the renderer is frozen and any further CDP
        # call would hang.
        dismiss_modals(session, rounds=90, wait=0.5)
        emit("awaiting_save_sheet")
    except LycheeError as exc:
        emit("error", message=str(exc))
        return False
    finally:
        session.close()

    return save_sheet(export_dir)


def save_sheet(export_dir):
    """Type the destination into Lychee's native save panel."""
    if not host.MACOS:
        # No implementation for this desktop yet: the save panel is a native
        # window, and the only driver written so far is AppleScript. The caller
        # falls back to asking the user, which costs one dialog and no data.
        emit("error", message=(
            f"Filling in Lychee's save dialog automatically is macOS-only for "
            f"now — finish the export by hand and the run will pick it up."))
        return False

    helper = os.path.join(HERE, "lychee_save.sh")
    try:
        result = subprocess.run(["bash", helper, export_dir],
                                capture_output=True, text=True, timeout=180)
    except (OSError, subprocess.TimeoutExpired):
        emit("error", message="The save dialog did not finish in time.")
        return False

    saved = False
    for line in result.stdout.splitlines():
        if not line.startswith("@@LY@@ "):
            continue
        try:
            event = json.loads(line[len("@@LY@@ "):])
        except ValueError:
            continue
        if event.get("step") == "saved":
            emit("saved", file=event.get("file"))
            saved = True
        elif event.get("step") == "save_sheet":
            emit("error", message=f"Save dialog: {event.get('result')}")
    return saved


def accessibility_ok():
    """Whether this process may send keystrokes — needed for the save panel.

    Asking System Events to do something harmless is the only reliable test;
    macOS has no read-only query for another process's permission state.
    """
    return host.can_send_keystrokes()


if __name__ == "__main__":
    import sys

    globals()["EMIT"] = True

    command = sys.argv[1] if len(sys.argv) > 1 else "status"
    if command == "status":
        emit("status", installed=installed(), version=version(),
             running=running(), accessibility=accessibility_ok(),
             platform=host.label())
    elif command == "clear":
        print(clear_scene())
    elif command == "drive":
        raise SystemExit(0 if drive(sys.argv[2]) else 1)
    else:
        raise SystemExit(f"unknown command: {command}")
