"""Saved restamp views: named sets of stamp paths whose decks are combined.

Views are kept per data directory (keyed by its resolved path), since the
stampables symlink can be re-pointed and one directory's stamps mean nothing
in another. The JSON file looks like:

    {"/real/dir": {"pets": [["animals", "dogs"], ["cats"]]}}
"""
import json
import os
import threading

from fileops import files_under_path


def validate_view_name(text):
    """Returns ``(True, cleaned)`` or ``(False, message)``. A view name is a
    URL segment, so it may not contain '/'."""
    cleaned = text.strip()
    if cleaned == "":
        return (False, "View name is empty.")
    if "/" in cleaned:
        return (False, "View names may not contain a slash ('/').")
    if any(ord(ch) < 32 for ch in cleaned):
        return (False, "View names may not contain control characters.")
    return (True, cleaned)


def view_files(listing, paths):
    """Filenames at or under any of `paths`, each listed once."""
    seen = set()
    for path in paths:
        seen.update(files_under_path(listing, path))
    return sorted(seen)


class ViewStore:
    def __init__(self, state_file):
        self.state_file = state_file
        self._lock = threading.Lock()

    def all(self, directory):
        """name -> list of stamp paths, sorted by name."""
        with self._lock:
            views = self._load().get(os.path.realpath(directory), {})
        return dict(sorted(views.items(), key=lambda kv: kv[0].lower()))

    def get(self, directory, name):
        return self.all(directory).get(name)

    def save(self, directory, name, paths, original=None):
        """Create or replace view `name`. Passing `original` renames that
        view to `name`. Raises ValueError on a bad name, an empty selection,
        or a name already used by a different view."""
        ok, name = validate_view_name(name)
        if not ok:
            raise ValueError(name)
        paths = _dedupe(paths)
        if not paths:
            raise ValueError("Select at least one stamp for the view.")
        with self._lock:
            data = self._load()
            views = data.setdefault(os.path.realpath(directory), {})
            if name in views and name != original:
                raise ValueError(f"A view named '{name}' already exists.")
            if original is not None:
                views.pop(original, None)
            views[name] = paths
            self._save(data)
        return name

    def delete(self, directory, name):
        with self._lock:
            data = self._load()
            views = data.get(os.path.realpath(directory), {})
            if views.pop(name, None) is not None:
                self._save(data)

    def move_prefix(self, directory, old, new, keep_old=False):
        """Follow a subtree move: any selected path at or under `old` is
        re-rooted under `new`. With `keep_old` (some files couldn't move),
        the old path stays selected alongside the new one."""
        with self._lock:
            data = self._load()
            views = data.get(os.path.realpath(directory), {})
            changed = False
            for name, paths in views.items():
                moved = []
                for p in paths:
                    if p[:len(old)] == old:
                        if keep_old:
                            moved.append(p)
                        p = new + p[len(old):]
                    moved.append(p)
                if moved != paths:
                    views[name] = _dedupe(moved)
                    changed = True
            if changed:
                self._save(data)

    def _load(self):
        try:
            with open(self.state_file) as handle:
                return json.load(handle)
        except FileNotFoundError:
            return {}

    def _save(self, data):
        os.makedirs(os.path.dirname(self.state_file) or ".", exist_ok=True)
        temporary = self.state_file + ".tmp"
        with open(temporary, "w") as handle:
            json.dump(data, handle)
        os.replace(temporary, self.state_file)


def _dedupe(paths):
    out = []
    for path in paths:
        path = list(path)
        if path and path not in out:
            out.append(path)
    return out
