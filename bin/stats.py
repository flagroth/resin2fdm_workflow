"""
A running count of what this copy of the tool has done.

Only used to show the person using it how much work it has saved them, next to
an entirely optional link to pay for it. Nothing is sent anywhere — this is one
small JSON file sitting next to the app, and deleting it just resets the number.
"""

import json
import os
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
STATS_FILE = os.path.join(ROOT, "stats.json")


DEFAULTS = {"miniatures": 0, "runs": 0, "first_used": None, "last_used": None}


def load():
    try:
        with open(STATS_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return dict(DEFAULTS)
    for key, default in DEFAULTS.items():
        data.setdefault(key, default)
    return data


def record(miniatures=0):
    """Add a finished run. Returns the new totals.

    Never raises: a tally is not worth failing a run over.
    """
    data = load()
    try:
        now = datetime.now().isoformat(timespec="seconds")
        data["miniatures"] = int(data.get("miniatures") or 0) + max(0, int(miniatures))
        data["runs"] = int(data.get("runs") or 0) + 1
        data["first_used"] = data.get("first_used") or now
        data["last_used"] = now
        with open(STATS_FILE, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
    except (OSError, ValueError, TypeError):
        pass
    return data


def hours_saved(miniatures, minutes_each=4):
    """A conservative estimate of the hand-work this replaced.

    Four minutes per miniature is the attention, not the waiting: importing to
    the support app, arranging, supporting, exporting, then the Resin2FDM steps
    in Blender and fixing up the slicer profile. Deliberately low — it is meant
    to be a figure nobody would argue with, and it is adjustable in config.json.
    """
    return (miniatures * max(0, minutes_each)) / 60.0


def total():
    return int(load().get("miniatures") or 0)


if __name__ == "__main__":
    print(json.dumps(load(), indent=2))
