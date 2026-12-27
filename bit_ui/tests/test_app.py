import json

import pytest

import bit_ui

CHECKS = [
    {"name": "internet", "kind": "KIND_HEALTH", "state": "STATE_PASSED", "running": False},
    {"name": "sync_data", "kind": "KIND_HEALTH", "state": "STATE_IDLE", "running": True},
]


@pytest.fixture
def bitctl(tmp_path):
    """Fake bitctl that lists CHECKS and logs run commands."""
    path, log = tmp_path / "bitctl", tmp_path / "log"

    def make(run="exit 0", checks=json.dumps(CHECKS)):
        path.write_text(f"#!/bin/sh\nif [ \"$*\" = 'list --json' ]; then echo '{checks}'; exit; fi\n"
                        f"echo \"$*\" >> {log}\n{run}\n")
        path.chmod(0o755)
        return bit_ui.create_app("/bit", str(path)).test_client()

    make.log = log
    return make


def test_lists_checks(bitctl):
    d = bitctl().get("/bit/api/checks").get_json()
    assert d["checks"] == CHECKS and d["now"] > 0


def test_runs_one_named_check(bitctl):
    r = bitctl().post("/bit/api/run", json={"name": "internet"})
    assert r.status_code == 202
    assert bitctl.log.read_text() == "run -- internet\n"


@pytest.mark.parametrize("body,code", [
    ({}, 404), ({"name": ""}, 404), ({"name": None}, 404), ({"name": ["internet"]}, 404),
    ({"name": "--wait"}, 404), ({"name": "sync_data"}, 409),
])
def test_refuses_everything_else(bitctl, body, code):
    # In particular never `bitctl run` with no name, which starts every regression.
    assert bitctl().post("/bit/api/run", json=body).status_code == code
    assert not bitctl.log.exists()


def test_ignores_cross_site_form_posts(bitctl):
    r = bitctl().post("/bit/api/run", data='{"name": "internet"}', content_type="text/plain")
    assert r.status_code == 404
    assert not bitctl.log.exists()


def test_reports_bitd_errors(bitctl):
    refusal = 'echo \'Error: code: "x", message: "already running: internet", source: None\' >&2; exit 1'
    r = bitctl(run=refusal).post("/bit/api/run", json={"name": "internet"})
    assert r.status_code == 503 and r.get_json()["error"] == "already running: internet"
    r = bitctl(checks="not json").get("/bit/api/checks")
    assert r.status_code == 503 and "invalid JSON" in r.get_json()["error"]
    r = bit_ui.create_app("", "/nonexistent").test_client().get("/api/checks")
    assert r.status_code == 503


def test_page_renders(bitctl):
    app = bit_ui.create_app("/bit", "bitctl", ["cozy_video"], "/rcrsync/")
    page = app.test_client().get("/bit/").get_data(as_text=True)
    assert '"cozy_video"' in page and '"/rcrsync/"' in page
