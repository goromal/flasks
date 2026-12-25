import json
import os
import re
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from latest import LatestVersion, RecentChanges, _parse_ls_refs, is_behind, parse_version


@pytest.mark.parametrize("s,expected", [
    ("9.6.6", (9, 6, 6)),
    ("9.6.6\n", (9, 6, 6)),
    ("v9.6.5", (9, 6, 5)),  # spokes report ~/.anix-version with a v prefix
    ("9.6.6 (local)", (9, 6, 6)),
    ("10.0.12", (10, 0, 12)),
    ("Local Build", None),
    ("Local Build (anixpkgs)", None),
    ("unknown", None),
    ("1b40e63", None),
    ("", None),
    (None, None),
])
def test_parse_version(s, expected):
    assert parse_version(s) == expected


def test_is_behind():
    assert is_behind("9.6.5", "9.6.6") is True
    assert is_behind("v9.6.5", "9.6.6") is True
    assert is_behind("v9.6.6", "9.6.6") is False
    assert is_behind("9.6.6 (local)", "9.6.6") is False
    assert is_behind("9.10.0", "9.9.9") is False  # numeric, not lexicographic
    assert is_behind("9.7.0", "9.6.6") is False
    assert is_behind("Local Build", "9.6.6") is None
    assert is_behind("9.6.6", None) is None


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def no_head():
    raise OSError("offline")


def wait_idle(lv):
    for _ in range(200):
        if not lv._refreshing:
            return
        time.sleep(0.01)
    raise AssertionError("refresh never finished")


def test_fetches_in_background_and_caches_until_ttl():
    calls = []
    responses = ["9.6.6\n", "9.7.0"]
    release = threading.Event()

    def fetch(url):
        release.wait(5)
        calls.append(url)
        return responses[len(calls) - 1]

    clock = Clock()
    lv = LatestVersion(url="u", ttl=300, fetch=fetch, head=no_head, clock=clock)
    assert lv.get() is None  # never blocks: first call only starts the fetch
    assert lv.get() is None  # no second fetch while one is in flight
    release.set()
    wait_idle(lv)
    assert lv.get() == "9.6.6"
    clock.t = 299
    assert lv.get() == "9.6.6"
    assert calls == ["u"]
    release.clear()
    clock.t = 300
    assert lv.get() == "9.6.6"  # stale value served while refreshing
    release.set()
    wait_idle(lv)
    assert lv.get() == "9.7.0"
    assert calls == ["u", "u"]


@pytest.mark.parametrize("failure", [OSError("offline"), "<html>404</html>"])
def test_keeps_last_known_value_on_failure(failure):
    results = ["9.6.6", failure]

    def fetch(url):
        r = results.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    clock = Clock()
    lv = LatestVersion(ttl=10, fetch=fetch, head=no_head, clock=clock)
    lv.get()
    wait_idle(lv)
    clock.t = 10
    lv.get()
    wait_idle(lv)
    assert lv.get() == "9.6.6"
    assert results == []


def test_reads_version_at_master_sha_and_skips_refetch_until_it_moves():
    calls = []
    heads = ["a" * 40, "a" * 40, "b" * 40]

    def fetch(url):
        calls.append(url)
        return {"a": "9.23.0", "b": "9.24.0"}[url.split("/")[-2][0]]

    clock = Clock()
    lv = LatestVersion(ttl=30, fetch=fetch, head=lambda: heads.pop(0), clock=clock)
    for t in (0, 30, 60):
        clock.t = t
        lv.get()
        wait_idle(lv)
    assert lv.get() == "9.24.0"
    assert lv.sha == "b" * 40
    assert calls == [f"https://raw.githubusercontent.com/goromal/anixpkgs/{'a' * 40}/ANIX_VERSION",
                     f"https://raw.githubusercontent.com/goromal/anixpkgs/{'b' * 40}/ANIX_VERSION"]


def test_parse_ls_refs():
    sha = "11f7f0fd37a3926bb790cfc8a2767e0977ea156b"
    assert _parse_ls_refs(f"003f{sha} refs/heads/master\n0000") == sha
    with pytest.raises(ValueError):
        _parse_ls_refs("0000")


def test_falls_back_to_master_path_when_sha_check_fails():
    calls = []
    lv = LatestVersion(url="u", fetch=lambda url: calls.append(url) or "9.6.6", head=no_head)
    assert lv._load() == "9.6.6"
    assert calls == ["u"] and lv.sha is None


def test_recent_changes_refresh_early_when_master_moves_but_not_too_often():
    loads = []
    head = ["a"]

    def fetch(url):
        loads.append(url)
        return "[]"

    clock = Clock()
    rc = RecentChanges(ttl=900, min_interval=150, fetch=fetch, head=lambda: head[0], clock=clock)
    rc.get()
    wait_idle(rc)
    assert len(loads) == 1
    clock.t = 100
    rc.get()
    wait_idle(rc)
    assert len(loads) == 1  # master unchanged
    head[0] = "b"
    rc.get()
    wait_idle(rc)
    assert len(loads) == 1  # moved, but within min_interval of the last load
    clock.t = 150
    rc.get()
    wait_idle(rc)
    assert len(loads) == 2
    clock.t = 400
    rc.get()
    wait_idle(rc)
    assert len(loads) == 2  # already loaded at "b"


def _refresh_at(rc, clock, t):
    clock.t = t
    rc.get()
    wait_idle(rc)
    return rc.value[0]["version"]


def test_recent_changes_retry_after_a_failed_refresh(caplog):
    head, bumps, down, clock = ["a"], [], [False], Clock()

    def fetch(url):
        if down[0]:
            raise OSError("blip")
        return _github([_commit("A (#1)", "2026-10-25T00:00:00Z")], bumps, {})(url)

    rc = RecentChanges(ttl=900, min_interval=150, fetch=fetch, head=lambda: head[0], clock=clock)
    assert _refresh_at(rc, clock, 0) is None
    head[0] = "b"
    bumps.append(_commit("Bump patch ANIX_VERSION -> 1.0.1", "2026-10-25T00:00:27Z"))
    down[0] = True
    assert _refresh_at(rc, clock, 150) is None
    assert _refresh_at(rc, clock, 300) is None
    assert [r.message for r in caplog.records] == [
        "RecentChanges refresh failed, keeping the last known value: OSError('blip')"]
    down[0] = False
    assert _refresh_at(rc, clock, 449) is None
    assert _refresh_at(rc, clock, 450) == "1.0.1"


def test_recent_changes_recheck_an_unreleased_entry_after_a_stale_response():
    bumps, clock = [], Clock()

    def fetch(url):
        return _github([_commit("A (#1)", "2026-10-25T00:00:00Z")], bumps, {})(url)

    rc = RecentChanges(ttl=900, min_interval=150, fetch=fetch, head=lambda: "b", clock=clock)
    assert _refresh_at(rc, clock, 0) is None
    bumps.append(_commit("Bump patch ANIX_VERSION -> 1.0.1", "2026-10-25T00:00:27Z"))
    assert _refresh_at(rc, clock, 149) is None
    assert _refresh_at(rc, clock, 150) == "1.0.1"


def test_recent_changes_stop_rechecking_an_entry_left_unreleased():
    loads, clock = [], Clock()

    def fetch(url):
        if "path=changes" in url:
            loads.append(clock.t)
        return _github([_commit("A (#1)", "2026-10-25T00:00:00Z")], [], {})(url)

    rc = RecentChanges(ttl=900, min_interval=150, fetch=fetch, head=lambda: "b", clock=clock)
    for t in range(0, 3000, 50):
        _refresh_at(rc, clock, t)
    assert loads == [0, 150, 300, 450, 600, 750, 1650, 2550]


def test_changelog_files_are_read_at_the_loaded_sha():
    urls = []

    def fetch(url):
        urls.append(url)
        return _github([_commit("A (#7)", "2026-10-25T00:00:00Z")], [], {"pr-7.md": "A"})(url)

    RecentChanges(count=1, fetch=fetch, head=lambda: "c" * 40)._load()
    assert f"https://raw.githubusercontent.com/goromal/anixpkgs/{'c' * 40}/changes/pr-7.md" in urls


def _commit(message, date, sha="abc"):
    return {"commit": {"message": message, "committer": {"date": date}},
            "html_url": f"https://github.com/goromal/anixpkgs/commit/{sha}"}


def _github(changes, bumps, files):
    """Fake GitHub; honors per_page (newest first) but not since."""
    def fetch(url):
        per_page = int(re.search(r"per_page=(\d+)", url).group(1)) if "per_page=" in url else None
        if "path=changes" in url:
            return json.dumps(changes[:per_page])
        if "path=ANIX_VERSION" in url:
            return json.dumps(bumps[:per_page])
        name = url.rsplit("/", 1)[1]
        if name in files:
            return files[name]
        raise OSError("404")
    return fetch


def test_recent_changes_pairs_entries_with_their_release_bump():
    changes = [
        _commit("Unreleased thing (#12)", "2026-10-25T06:00:00Z"),
        _commit("Second fix (#11)\n\nbody", "2026-10-25T05:36:26Z"),
        _commit("No changelog file (#10)", "2026-10-25T02:13:01Z"),
        _commit("Hand-edited changelog", "2026-10-24T01:00:00Z", sha="def"),
    ]
    bumps = [
        _commit("Bump patch ANIX_VERSION -> 9.16.3", "2026-10-25T05:36:40Z"),
        _commit("Bump patch ANIX_VERSION -> 9.16.2", "2026-10-25T02:13:19Z"),
        _commit("Manual ANIX_VERSION tweak", "2026-10-24T12:00:00Z"),
        _commit("ANIX_VERSION -> 9.16.1", "2026-10-24T11:00:00Z"),  # version, no level
        _commit("Bump minor ANIX_VERSION -> 9.16.0", "2026-10-24T01:00:30Z"),
    ]
    files = {"pr-12.md": "Unreleased thing\n", "pr-11.md": "Second fix, as written in the PR comment\n"}
    rc = RecentChanges(count=4, fetch=_github(changes, bumps, files))
    got = rc._load()
    assert [(c["text"], c["pr"], c["version"], c["level"]) for c in got] == [
        ("Unreleased thing", 12, None, None),
        ("Second fix, as written in the PR comment", 11, "9.16.3", "patch"),
        ("No changelog file", 10, "9.16.2", "patch"),  # falls back to the commit title
        ("Hand-edited changelog", None, "9.16.0", "minor"),
    ]
    assert got[1]["pr_url"] == "https://github.com/goromal/anixpkgs/pull/11"
    assert got[3]["pr_url"] == "https://github.com/goromal/anixpkgs/commit/def"
    assert got[1]["date"] == "2026-10-25T05:36:26Z"


def test_recent_changes_keeps_last_known_list_when_github_fails():
    calls = []

    def fetch(url):
        calls.append(url)
        if len(calls) > 3:
            raise OSError("rate limited")
        return _github([_commit("A (#1)", "2026-10-25T00:00:00Z")],
                       [_commit("Bump patch ANIX_VERSION -> 1.0.1", "2026-10-25T00:00:10Z")],
                       {"pr-1.md": "A"})(url)

    clock = Clock()
    rc = RecentChanges(ttl=10, fetch=fetch, clock=clock)
    rc.get()
    wait_idle(rc)
    first = rc.get()
    assert first[0]["version"] == "1.0.1"
    clock.t = 10
    rc.get()
    wait_idle(rc)
    assert rc.get() == first


def test_recent_changes_level_is_none_when_bump_message_omits_it():
    rc = RecentChanges(count=1, fetch=_github(
        [_commit("A (#1)", "2026-10-25T00:00:00Z")],
        [_commit("ANIX_VERSION -> 2.0.0", "2026-10-25T00:00:10Z")],
        {}))
    assert [(c["version"], c["level"]) for c in rc._load()] == [("2.0.0", None)]


def test_changelog_entries_without_a_bump_ship_in_the_next_one():
    changes = [
        _commit("Merged after the last release (#4)", "2026-10-25T04:00:00Z"),
        _commit("Released with the fix below (#3)", "2026-10-25T03:00:00Z"),
        _commit("No release label (#2)", "2026-10-25T02:00:00Z"),
        _commit("No release label either (#1)", "2026-10-25T01:00:00Z"),
    ]
    bumps = [_commit("Bump minor ANIX_VERSION -> 9.17.0", "2026-10-25T03:00:15Z")]
    got = RecentChanges(count=4, fetch=_github(changes, bumps, {}))._load()
    assert [(c["pr"], c["version"], c["level"]) for c in got] == [
        (4, None, None), (3, "9.17.0", "minor"), (2, "9.17.0", "minor"), (1, "9.17.0", "minor")]


def test_bumps_without_changelog_entries_are_skipped_not_misattributed():
    # Twelve entry-less releases after the entry: more than any fixed-size window.
    bumps = [_commit(f"Bump patch ANIX_VERSION -> 9.16.{n}", f"2026-10-25T{n:02d}:00:00Z")
             for n in range(23, 11, -1)]
    bumps.append(_commit("Bump minor ANIX_VERSION -> 9.16.0", "2026-10-24T00:00:10Z"))
    urls = []

    def fetch(url):
        urls.append(url)
        return _github([_commit("Only entry (#1)", "2026-10-24T00:00:00Z")], bumps, {})(url)

    got = RecentChanges(count=5, fetch=fetch)._load()
    assert [(c["pr"], c["version"], c["level"]) for c in got] == [(1, "9.16.0", "minor")]
    bump_url = next(u for u in urls if "path=ANIX_VERSION" in u)
    assert "since=2026-10-24T00:00:00Z" in bump_url and "per_page=100" in bump_url


def test_entries_older_than_a_full_bump_page_get_no_version(monkeypatch):
    import latest
    monkeypatch.setattr(latest, "BUMPS_PAGE", 2)
    changes = [
        _commit("Recent (#2)", "2026-10-25T05:00:00Z"),
        _commit("Old (#1)", "2026-10-25T01:00:00Z"),
    ]
    # A full page: bumps between #1 and 9.16.4 may be missing, so #1's is unknown.
    bumps = [
        _commit("Bump patch ANIX_VERSION -> 9.16.5", "2026-10-25T06:00:00Z"),
        _commit("Bump patch ANIX_VERSION -> 9.16.4", "2026-10-25T04:00:00Z"),
    ]
    got = RecentChanges(count=2, fetch=_github(changes, bumps, {}))._load()
    assert [(c["pr"], c["version"]) for c in got] == [(2, "9.16.5"), (1, None)]


def test_no_changelog_entries_skips_the_bump_fetch():
    urls = []

    def fetch(url):
        urls.append(url)
        return "[]"

    assert RecentChanges(fetch=fetch)._load() == []
    assert len(urls) == 1
