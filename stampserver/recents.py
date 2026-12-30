"""Recently used stamps, kept in a hidden file beside the media they label.

The history deliberately lives only in the stamped directory itself: it moves
with the content, and no stamp name is written to a central state file or log.
"""
import json
import os
from collections import Counter

# Keep in lockstep with rankserver/rankserver.py, which refuses to serve it.
RECENTS_FILE = ".stamp_recents.json"
HISTORY = 50
SHOWN = 4


def _load(directory):
    """Stamp paths applied in `directory`, oldest first. An unreadable or
    malformed history counts as empty: it only drives shortcuts."""
    try:
        with open(os.path.join(directory, RECENTS_FILE)) as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [path for path in data
            if isinstance(path, list) and path and all(isinstance(s, str) for s in path)]


def _save(directory, history):
    target = os.path.join(directory, RECENTS_FILE)
    temporary = target + ".tmp"
    with open(temporary, "w") as handle:
        json.dump(history, handle)
    os.replace(temporary, target)


def record(directory, path):
    _save(directory, (_load(directory) + [list(path)])[-HISTORY:])


def move_prefix(directory, old, new):
    """Follow a subtree rename, so a shortcut doesn't bring back the old name."""
    history = _load(directory)
    moved = [new + p[len(old):] if p[:len(old)] == old else p for p in history]
    if moved != history:
        _save(directory, moved)


def top(directory):
    """The most used stamp paths in the recent history (ties go to the latest
    used), sorted by name so buttons don't swap places as counts change."""
    history = [tuple(path) for path in _load(directory)]
    counts = Counter(history)
    last_used = {path: i for i, path in enumerate(history)}
    best = sorted(counts, key=lambda p: (-counts[p], -last_used[p]))[:SHOWN]
    return [list(path) for path in sorted(best, key=lambda p: [s.lower() for s in p])]
