import io
import os

import pytest
from PIL import Image

import cozy
import queue_store
import runner
import wormhole as wormhole_mod

USERNAME = "someone"


class FakeStore:
    def __init__(self, state_dir="/tmp"):
        self._running = False
        self.cleared = False
        self.started = None
        self.started_rect = None
        self.started_source = None
        self.started_staged_path = None
        self.started_basename = None
        self.started_fit = None
        self.state_fit = None
        self.image_path = "/nonexistent/output.png"
        self.crop_image_path = "/nonexistent/output-crop.png"
        self.state_dir = state_dir
        self.prompt_db = None
        self.image_src = None

    def read_state(self):
        return {"workflow": "imggen", "prompt": "p", "width": 400, "height": 800,
                "image": "", "rect": None, "basename": "",
                "fit": self.state_fit,
                "prompt_db": None, "known_hosts": [], "image_src": None,
                "job": {"status": "running" if self._running else "idle",
                        "progress": 42, "error": None, "record_pixels": 320000,
                        "started_at": "2026-06-23T10:00:00-06:00",
                        "finished_at": "2026-06-23T10:00:30-06:00"},
                "output": False, "crop_output": False}

    def set_inputs(self, **kw):
        pass

    def set_prompt_db(self, host, path):
        self.prompt_db = (host, path)

    def set_image_src(self, host, path, filter_text=None):
        self.image_src = (host, path, filter_text)

    def start(self, name, path, prompt, w, h, image="", eta_pixels=None,
              source_path=None, rect=None, staged_path=None, basename=None,
              fit=None, regions=None, run_prompt=None, max_input_bytes=0,
              input_dir=None):
        if self._running:
            return False
        self._running = True
        self.started_regions = regions
        self.started_run_prompt = run_prompt
        self.started = (name, prompt, w, h, image, eta_pixels)
        self.started_rect = rect
        self.started_source = source_path
        self.started_staged_path = staged_path
        self.started_basename = basename
        self.started_fit = fit
        return True

    def clear(self):
        self.cleared = True


@pytest.fixture
def client(tmp_path):
    store = FakeStore()
    app = cozy.create_app(username=USERNAME, store=store, workflows=["imggen", "imggen2"],
                          workflow_dir=str(tmp_path), subdomain="/cozy")
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    c = app.test_client()
    c._store = store
    return c


def _login(c):
    return c.post("/cozy/login", data={"username": USERNAME, "password": "test"},
                  follow_redirects=False)


def test_index_requires_login(client):
    r = client.get("/cozy/", follow_redirects=False)
    assert r.status_code in (301, 302)


def test_status_requires_login(client):
    r = client.get("/cozy/api/status", follow_redirects=False)
    assert r.status_code in (301, 302, 401)


def test_login_uses_configured_username(client, monkeypatch):
    monkeypatch.setattr(cozy, "_check_password", lambda pw: True)
    client.post("/cozy/login", data={"username": "not-" + USERNAME, "password": "test"})
    assert client.get("/cozy/api/status").status_code == 401
    _login(client)
    assert client.get("/cozy/api/status").status_code == 200


def test_unauthenticated_api_gets_json_401_not_a_login_page(client):
    # A redirect would hand a script 200 + login HTML, which only fails later
    # when it tries to parse it as JSON.
    r = client.get("/cozy/api/status", follow_redirects=False)
    assert r.status_code == 401
    assert r.get_json()["error"] == "unauthorized"


TOKEN = "s3cret-api-token"


@pytest.fixture
def token_app(tmp_path):
    """App with an API token configured, plus cleanup of the module global."""
    from werkzeug.security import generate_password_hash
    store = FakeStore()
    qs = queue_store.QueueStore(str(tmp_path))

    class FakeSched:
        rest_gap = 30

        def start(self):
            return True

        def stop(self):
            pass

        def is_active(self):
            return False

    app = cozy.create_app(username=USERNAME, store=store, workflows=["imggen"],
                          workflow_dir=str(tmp_path), subdomain="/cozy",
                          input_dir=str(tmp_path), output_dir=str(tmp_path),
                          workflow_kinds={"imggen": "generate"},
                          queue_store=qs, scheduler=FakeSched(),
                          api_token_hash=generate_password_hash(TOKEN))
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    yield app.test_client(), qs
    cozy._API_TOKEN_HASH = None


def _bearer(token):
    return {"Authorization": "Bearer " + token}


def test_bearer_token_queues_a_job_without_a_session(token_app):
    # The whole point: a script with a token and no cookie jar can queue work.
    c, qs = token_app
    r = c.post("/cozy/api/queue/add", headers=_bearer(TOKEN),
               json={"workflow": "imggen", "prompt": "p", "width": 400,
                     "height": 800, "basename": "seaside"})
    assert r.status_code == 200
    jid = r.get_json()["id"]
    jobs = qs.read()["jobs"]
    assert [j["id"] for j in jobs] == [jid]
    assert jobs[0]["basename"] == "seaside"


def test_bearer_token_reads_queue_status(token_app):
    c, _ = token_app
    r = c.get("/cozy/api/queue/status", headers=_bearer(TOKEN))
    assert r.status_code == 200 and r.get_json()["jobs"] == []


@pytest.mark.parametrize("header", [
    {"Authorization": "Bearer wrong-token"},
    {"Authorization": "Bearer "},
    {"Authorization": "Basic " + TOKEN},   # right secret, wrong scheme
    {"Authorization": TOKEN},              # no scheme at all
    {},
])
def test_bad_credentials_are_rejected(token_app, header):
    c, qs = token_app
    r = c.post("/cozy/api/queue/add", headers=header,
               json={"workflow": "imggen", "prompt": "p", "width": 400,
                     "height": 800})
    assert r.status_code == 401
    assert qs.read()["jobs"] == []


def test_bearer_scheme_is_case_insensitive(token_app):
    # RFC 7235 makes the scheme case-insensitive; clients do send "bearer".
    c, _ = token_app
    assert c.get("/cozy/api/queue/status",
                 headers={"Authorization": "bearer " + TOKEN}).status_code == 200


def test_token_auth_is_off_when_no_token_is_configured(client):
    # The deployed secrets file predates this feature and has no token; an
    # app without one must not accept a bearer header at all.
    assert cozy._API_TOKEN_HASH is None
    r = client.get("/cozy/api/status", headers=_bearer(TOKEN))
    assert r.status_code == 401


def test_token_does_not_disturb_the_browser_login_redirect(token_app):
    # Non-API paths still send a human to the login page.
    c, _ = token_app
    r = c.get("/cozy/", follow_redirects=False)
    assert r.status_code in (301, 302)


def test_unknown_workflow_400(client, monkeypatch):
    monkeypatch.setattr(cozy, "_check_password", lambda pw: True)
    _login(client)
    r = client.post("/cozy/api/generate", json={"workflow": "nope", "prompt": "x",
                                                 "width": 400, "height": 800})
    assert r.status_code == 400


def test_generate_then_conflict(client, monkeypatch, tmp_path):
    monkeypatch.setattr(cozy, "_check_password", lambda pw: True)
    open(os.path.join(str(tmp_path), "imggen.api.json"), "w").write("{}")
    _login(client)
    r1 = client.post("/cozy/api/generate", json={"workflow": "imggen", "prompt": "x",
                                                 "width": 400, "height": 800})
    assert r1.status_code == 200
    assert client._store.started == ("imggen", "x", 400, 800, "", None)
    r2 = client.post("/cozy/api/generate", json={"workflow": "imggen", "prompt": "x",
                                                 "width": 400, "height": 800})
    assert r2.status_code == 409


def test_generate_passes_basename_through(client, monkeypatch, tmp_path):
    monkeypatch.setattr(cozy, "_check_password", lambda pw: True)
    open(os.path.join(str(tmp_path), "imggen.api.json"), "w").write("{}")
    _login(client)
    r = client.post("/cozy/api/generate",
                    json={"workflow": "imggen", "prompt": "x", "width": 400,
                          "height": 800, "basename": "  seaside  "})
    assert r.status_code == 200
    assert client._store.started_basename == "seaside"


def test_generate_without_basename_leaves_it_unset(client, monkeypatch, tmp_path):
    monkeypatch.setattr(cozy, "_check_password", lambda pw: True)
    open(os.path.join(str(tmp_path), "imggen.api.json"), "w").write("{}")
    _login(client)
    # Absent and blank both mean "use the workflow's own prefix", so both must
    # reach the store as None rather than as an empty string.
    for payload in ({}, {"basename": ""}, {"basename": "   "}):
        client._store._running = False
        r = client.post("/cozy/api/generate",
                        json=dict(workflow="imggen", prompt="x", width=400,
                                  height=800, **payload))
        assert r.status_code == 200
        assert client._store.started_basename is None


@pytest.mark.parametrize("bad", ["../escape", "a/b", "%date%", ".hidden", ""])
def test_generate_rejects_illegal_basenames(client, monkeypatch, tmp_path, bad):
    monkeypatch.setattr(cozy, "_check_password", lambda pw: True)
    open(os.path.join(str(tmp_path), "imggen.api.json"), "w").write("{}")
    _login(client)
    r = client.post("/cozy/api/generate",
                    json={"workflow": "imggen", "prompt": "x", "width": 400,
                          "height": 800, "basename": bad})
    # "" is legal-as-unset; everything else must be refused before it can reach
    # ComfyUI's filename_prefix, where "/" and "%" have special meaning.
    assert r.status_code == (200 if bad == "" else 400)


def test_status_and_clear(client, monkeypatch):
    monkeypatch.setattr(cozy, "_check_password", lambda pw: True)
    _login(client)
    s = client.get("/cozy/api/status")
    assert s.status_code == 200
    body = s.get_json()
    assert body["status"] == "idle" and body["progress"] == 42 and body["has_image"] is False
    assert body["duration"] == 30.0
    c = client.post("/cozy/api/clear")
    assert c.status_code == 200
    assert client._store.cleared is True


@pytest.fixture
def edit_client(tmp_path, monkeypatch):
    monkeypatch.setattr(cozy, "_check_password", lambda pw: True)
    store = FakeStore()
    img_dir = tmp_path / "input"
    img_dir.mkdir()
    (img_dir / "me.png").write_bytes(b"\x89PNG\r\n")
    out_dir = tmp_path / "output"
    out_dir.mkdir()
    (out_dir / "gen.png").write_bytes(b"\x89PNG\r\n")
    (tmp_path / "secret.txt").write_text("nope")
    (tmp_path / "imgedit.api.json").write_text("{}")
    app = cozy.create_app(username=USERNAME, store=store, workflows=["imggen", "imgedit"],
                          workflow_dir=str(tmp_path), subdomain="/cozy",
                          input_dir=str(img_dir), output_dir=str(out_dir),
                          workflow_kinds={"imggen": "generate", "imgedit": "edit"})
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    c = app.test_client()
    c._store = store
    return c


def test_input_images_lists_both_dirs(edit_client):
    _login(edit_client)
    items = edit_client.get("/cozy/api/input-images").get_json()["images"]
    by_value = {it["value"]: it for it in items}
    # input-dir files keep a bare relative path; output-dir files carry the
    # ComfyUI ' [output]' annotation so LoadImage reads them from the output dir.
    assert by_value["me.png"]["source"] == "input"
    assert by_value["gen.png [output]"]["source"] == "output"
    assert by_value["gen.png [output]"]["label"] == "gen.png"


def test_input_image_serves_from_both_dirs_and_rejects_traversal(edit_client):
    _login(edit_client)
    assert edit_client.get("/cozy/api/input-image?name=me.png").status_code == 200
    assert edit_client.get(
        "/cozy/api/input-image?name=gen.png [output]").status_code == 200
    assert edit_client.get("/cozy/api/input-image?name=../secret.txt").status_code == 404
    assert edit_client.get(
        "/cozy/api/input-image?name=../secret.txt [output]").status_code == 404
    assert edit_client.get("/cozy/api/input-image?name=missing.png").status_code == 404


def test_edit_generate_requires_image(edit_client):
    _login(edit_client)
    bad = edit_client.post("/cozy/api/generate",
                           json={"workflow": "imgedit", "prompt": "hi"})
    assert bad.status_code == 400
    ok = edit_client.post("/cozy/api/generate",
                          json={"workflow": "imgedit", "prompt": "hi", "image": "me.png"})
    assert ok.status_code == 200
    assert edit_client._store.started[0] == "imgedit"


def test_edit_generate_accepts_output_image(edit_client):
    _login(edit_client)
    # A prior generation, picked from the output dir, re-fed as the edit input.
    ok = edit_client.post(
        "/cozy/api/generate",
        json={"workflow": "imgedit", "prompt": "hi", "image": "gen.png [output]"})
    assert ok.status_code == 200
    # The annotated value is passed through verbatim to the job store (and on to
    # ComfyUI's LoadImage), not stripped.
    assert edit_client._store.started[4] == "gen.png [output]"


def test_edit_generate_rejects_output_traversal(edit_client):
    _login(edit_client)
    bad = edit_client.post(
        "/cozy/api/generate",
        json={"workflow": "imgedit", "prompt": "hi", "image": "../secret.txt [output]"})
    assert bad.status_code == 400


def _restart_client(tmp_path, monkeypatch, restart_cmd):
    monkeypatch.setattr(cozy, "_check_password", lambda pw: True)
    app = cozy.create_app(username=USERNAME, store=FakeStore(), workflows=["imggen"],
                          workflow_dir=str(tmp_path), subdomain="/cozy",
                          restart_cmd=restart_cmd)
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    return app.test_client()


def test_restart_disabled_when_unconfigured(tmp_path, monkeypatch):
    c = _restart_client(tmp_path, monkeypatch, None)
    _login(c)
    r = c.post("/cozy/api/restart-comfyui")
    assert r.status_code == 503
    # The button is hidden from the page when no restart command is configured.
    assert b'id="restart"' not in c.get("/cozy/").data


def test_restart_runs_configured_command(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(cozy.subprocess, "run",
                        lambda cmd, **kw: calls.append(cmd) or None)
    c = _restart_client(tmp_path, monkeypatch, ["systemctl", "restart", "comfyui.service"])
    _login(c)
    r = c.post("/cozy/api/restart-comfyui")
    assert r.status_code == 200 and r.get_json()["ok"] is True
    assert calls == [["systemctl", "restart", "comfyui.service"]]
    assert b'id="restart"' in c.get("/cozy/").data


def test_restart_reports_command_failure(tmp_path, monkeypatch):
    def boom(cmd, **kw):
        raise cozy.subprocess.CalledProcessError(1, cmd, stderr="unit not found")
    monkeypatch.setattr(cozy.subprocess, "run", boom)
    c = _restart_client(tmp_path, monkeypatch, ["systemctl", "restart", "comfyui.service"])
    _login(c)
    r = c.post("/cozy/api/restart-comfyui")
    assert r.status_code == 500
    assert r.get_json()["error"] == "unit not found"


def _flush_client(tmp_path, monkeypatch):
    monkeypatch.setattr(cozy, "_check_password", lambda pw: True)
    in_dir = tmp_path / "input"
    in_dir.mkdir()
    out_dir = tmp_path / "output"
    out_dir.mkdir()
    app = cozy.create_app(username=USERNAME, store=FakeStore(), workflows=["imggen"],
                          workflow_dir=str(tmp_path), subdomain="/cozy",
                          input_dir=str(in_dir), output_dir=str(out_dir))
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    c = app.test_client()
    c._in_dir, c._out_dir = in_dir, out_dir
    return c


def test_flush_button_always_present(tmp_path, monkeypatch):
    c = _flush_client(tmp_path, monkeypatch)
    _login(c)
    assert b'id="flush"' in c.get("/cozy/").data


def test_flush_runs_existing_scripts_only(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(cozy.subprocess, "run",
                        lambda cmd, **kw: calls.append((cmd, kw.get("cwd"))) or None)
    c = _flush_client(tmp_path, monkeypatch)
    _login(c)
    # Neither script exists yet: no-op, ran == 0.
    r = c.post("/cozy/api/flush")
    assert r.status_code == 200 and r.get_json() == {"ok": True, "ran": 0}
    assert calls == []
    # Only the input-dir script exists: run just that one.
    script = c._in_dir / ".flush.sh"
    script.write_text("#!/usr/bin/env bash\n")
    r = c.post("/cozy/api/flush")
    assert r.status_code == 200 and r.get_json()["ran"] == 1
    assert calls == [(["bash", str(script)], str(c._in_dir))]


def test_flush_reports_script_failure(tmp_path, monkeypatch):
    def boom(cmd, **kw):
        raise cozy.subprocess.CalledProcessError(1, cmd, stderr="disk full")
    c = _flush_client(tmp_path, monkeypatch)
    (c._out_dir / ".flush.sh").write_text("#!/usr/bin/env bash\n")
    monkeypatch.setattr(cozy.subprocess, "run", boom)
    _login(c)
    r = c.post("/cozy/api/flush")
    assert r.status_code == 500
    assert r.get_json()["error"] == "disk full"


class FakeWormhole:
    """In-memory stand-in for the wormhole module: dirs maps (host, path) ->
    entry lists, files maps (host, path) -> bytes. Unknown keys raise
    WormholeError like an unreachable host/missing file would."""
    WormholeError = wormhole_mod.WormholeError

    def __init__(self):
        self.dirs = {}
        self.files = {}
        self.deleted = []

    def home(self, host):
        return "/home/andrew"

    def list_dir(self, host, path):
        try:
            return self.dirs[(host, path)]
        except KeyError:
            raise self.WormholeError("cannot list " + path)

    def list_files(self, host, path, suffixes=None):
        names = [e["name"] for e in self.list_dir(host, path) if not e["is_dir"]]
        if suffixes:
            names = [n for n in names if n.lower().endswith(tuple(suffixes))]
        return sorted(names)

    def read_file(self, host, path, max_bytes=None):
        try:
            data = self.files[(host, path)]
        except KeyError:
            raise self.WormholeError("cannot read " + path)
        if max_bytes is not None and len(data) > max_bytes:
            raise self.WormholeError("too big")
        return data

    def write_file(self, host, path, data):
        self.files[(host, path)] = data

    def delete_file(self, host, path):
        if (host, path) not in self.files:
            raise self.WormholeError("cannot delete " + path)
        del self.files[(host, path)]
        self.deleted.append((host, path))


@pytest.fixture
def pdb_client(tmp_path, monkeypatch):
    monkeypatch.setattr(cozy, "_check_password", lambda pw: True)
    fake = FakeWormhole()
    monkeypatch.setattr(cozy, "wormhole", fake)
    store = FakeStore()
    app = cozy.create_app(username=USERNAME, store=store, workflows=["imggen"],
                          workflow_dir=str(tmp_path), subdomain="/cozy",
                          prompt_db_dir="/default/prompts")
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    c = app.test_client()
    c._store, c._wh = store, fake
    return c


def test_browse_defaults_to_home_and_lists(pdb_client):
    _login(pdb_client)
    pdb_client._wh.dirs[("box", "/home/andrew")] = [
        {"name": "prompts", "is_dir": True},
        {"name": "pic.png", "is_dir": False},
        {"name": "notes.txt", "is_dir": False},
    ]
    r = pdb_client.get("/cozy/api/browse?host=box")
    assert r.status_code == 200
    body = r.get_json()
    assert body["path"] == "/home/andrew" and body["dirs"] == ["prompts"]
    assert "files" not in body
    r = pdb_client.get("/cozy/api/browse?host=box&files=img")
    assert r.get_json()["files"] == ["pic.png"]


def test_browse_unreachable_host_502(pdb_client):
    _login(pdb_client)
    r = pdb_client.get("/cozy/api/browse?host=nope&path=/x")
    assert r.status_code == 502
    assert "cannot list" in r.get_json()["error"]


def test_pdb_select_validates_and_persists(pdb_client):
    _login(pdb_client)
    r = pdb_client.post("/cozy/api/pdb/select", json={"host": "box", "path": "/missing"})
    assert r.status_code == 502
    pdb_client._wh.dirs[("box", "/p")] = []
    r = pdb_client.post("/cozy/api/pdb/select", json={"host": "box", "path": "/p"})
    assert r.status_code == 200
    assert pdb_client._store.prompt_db == ("box", "/p")
    assert pdb_client.post("/cozy/api/pdb/select", json={"host": "box"}).status_code == 400


def test_pdb_prompt_crud_roundtrip(pdb_client):
    _login(pdb_client)
    # No DB selected: falls back to the --prompt-db-dir default (local host).
    # Hidden files are listed by wormhole (ls -a) but filtered from prompts
    # because their names would be rejected by the load/save endpoints.
    pdb_client._wh.dirs[("", "/default/prompts")] = [
        {"name": "castle.txt", "is_dir": False},
        {"name": ".secret.txt", "is_dir": False},
        {"name": "readme.md", "is_dir": False},
    ]
    body = pdb_client.get("/cozy/api/pdb/prompts").get_json()
    assert body["prompts"] == ["castle"]
    assert body["db"] == {"host": "", "path": "/default/prompts"}

    pdb_client._wh.files[("", "/default/prompts/castle.txt")] = b"a castle"
    assert pdb_client.get("/cozy/api/pdb/prompt?name=castle").get_json()["text"] == "a castle"

    r = pdb_client.post("/cozy/api/pdb/prompt", json={"name": "new one", "text": "hi"})
    assert r.status_code == 200
    assert pdb_client._wh.files[("", "/default/prompts/new one.txt")] == b"hi"

    assert pdb_client.post("/cozy/api/pdb/delete", json={"name": "castle"}).status_code == 200
    assert ("", "/default/prompts/castle.txt") in pdb_client._wh.deleted


def test_pdb_rejects_bad_names(pdb_client):
    _login(pdb_client)
    for bad in ("../etc/passwd", ".hidden", "a/b", ""):
        assert pdb_client.get("/cozy/api/pdb/prompt?name=" + bad).status_code == 400
        assert pdb_client.post("/cozy/api/pdb/prompt",
                               json={"name": bad, "text": "x"}).status_code == 400
        assert pdb_client.post("/cozy/api/pdb/delete",
                               json={"name": bad}).status_code == 400


def test_pdb_endpoints_require_login(pdb_client):
    for url in ("/cozy/api/browse", "/cozy/api/pdb/prompts"):
        assert pdb_client.get(url, follow_redirects=False).status_code in (301, 302, 401)


@pytest.fixture
def remote_edit_client(tmp_path, monkeypatch):
    monkeypatch.setattr(cozy, "_check_password", lambda pw: True)
    fake = FakeWormhole()
    monkeypatch.setattr(cozy, "wormhole", fake)
    # Staging now lives in queue_store.stage_remote_image (shared with the
    # queue), which imports wormhole itself — point the real module's read_file
    # at the fake so both the single-tab and queue paths stage identically.
    monkeypatch.setattr(wormhole_mod, "read_file", fake.read_file)
    store = FakeStore()
    in_dir = tmp_path / "input"
    in_dir.mkdir()
    (tmp_path / "imgedit.api.json").write_text("{}")
    app = cozy.create_app(username=USERNAME, store=store, workflows=["imgedit"],
                          workflow_dir=str(tmp_path), subdomain="/cozy",
                          input_dir=str(in_dir),
                          output_dir=str(tmp_path / "output"),
                          workflow_kinds={"imgedit": "edit"})
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    c = app.test_client()
    c._store, c._wh, c._in_dir = store, fake, in_dir
    return c


def test_remote_image_preview(remote_edit_client):
    _login(remote_edit_client)
    remote_edit_client._wh.files[("box", "/pics/cat.png")] = b"\x89PNGdata"
    r = remote_edit_client.get(
        "/cozy/api/remote-image?host=box&path=/pics/cat.png")
    assert r.status_code == 200
    assert r.data == b"\x89PNGdata" and r.mimetype == "image/png"
    assert remote_edit_client.get(
        "/cozy/api/remote-image?host=box&path=/pics/notes.txt").status_code == 404
    assert remote_edit_client.get(
        "/cozy/api/remote-image?host=box&path=/pics/gone.png").status_code == 502


def test_remote_image_preview_transcodes_heif(remote_edit_client, make_heic):
    # HEIF renders in Safari and nowhere else, so the preview endpoint hands
    # the browser a JPEG rather than the raw bytes it does for other formats.
    import io as _io

    from PIL import Image as _Image


    _login(remote_edit_client)
    remote_edit_client._wh.files[("box", "/pics/cat.heic")] = make_heic(48, 24)
    r = remote_edit_client.get(
        "/cozy/api/remote-image?host=box&path=/pics/cat.heic")
    assert r.status_code == 200 and r.mimetype == "image/jpeg"
    img = _Image.open(_io.BytesIO(r.data))
    assert img.format == "JPEG" and img.size == (48, 24)


def test_remote_image_preview_rejects_undecodable_heif(remote_edit_client):
    _login(remote_edit_client)
    remote_edit_client._wh.files[("box", "/pics/bad.heic")] = b"not a heic"
    r = remote_edit_client.get(
        "/cozy/api/remote-image?host=box&path=/pics/bad.heic")
    assert r.status_code == 502
    assert "cannot decode" in r.get_json()["error"]


def test_generate_stages_heif_as_png(remote_edit_client, make_heic):
    # End to end: a .heic picked over the wormhole reaches ComfyUI as a PNG,
    # under a .png name, with its pixels measured for the ETA history.
    import io as _io

    from PIL import Image as _Image


    _login(remote_edit_client)
    remote_edit_client._wh.files[("box", "/pics/cat.heic")] = make_heic(64, 32)
    r = remote_edit_client.post("/cozy/api/generate", json={
        "workflow": "imgedit", "prompt": "p", "width": 400, "height": 800,
        "remote_image": {"host": "box", "path": "/pics/cat.heic"}})
    assert r.status_code == 200, r.get_json()
    staged_image = remote_edit_client._store.started[4]
    assert staged_image.startswith("wormhole/box/")
    assert staged_image.endswith("-cat.png"), staged_image
    staged = remote_edit_client._in_dir / staged_image
    img = _Image.open(_io.BytesIO(staged.read_bytes()))
    assert img.format == "PNG" and img.size == (64, 32)
    # image_size reads the staged PNG, so ETA history is keyed correctly --
    # it has no HEIF parser and would have returned None on the original.
    assert remote_edit_client._store.started[5] == 64 * 32


def test_browse_lists_heif_among_images(remote_edit_client):
    _login(remote_edit_client)
    remote_edit_client._wh.dirs[("box", "/pics")] = [
        {"name": "cat.heic", "is_dir": False},
        {"name": "dog.png", "is_dir": False},
        {"name": "notes.txt", "is_dir": False},
    ]
    r = remote_edit_client.get("/cozy/api/browse?host=box&path=/pics&files=img")
    assert r.status_code == 200
    assert sorted(r.get_json()["files"]) == ["cat.heic", "dog.png"]


def test_generate_stages_remote_image(remote_edit_client):
    _login(remote_edit_client)
    remote_edit_client._wh.files[("box", "/pics/cat.png")] = b"\x89PNGdata"
    r = remote_edit_client.post("/cozy/api/generate", json={
        "workflow": "imgedit", "prompt": "make it cozy",
        "remote_image": {"host": "box", "path": "/pics/cat.png"}})
    assert r.status_code == 200
    started_image = remote_edit_client._store.started[4]
    assert started_image.startswith("wormhole/box/")
    assert started_image.endswith("-cat.png")
    staged = remote_edit_client._in_dir / started_image
    assert staged.read_bytes() == b"\x89PNGdata"
    # No filter argument: generate must not disturb what the picker remembered.
    assert remote_edit_client._store.image_src == ("box", "/pics", None)


def test_generate_remote_image_failures(remote_edit_client):
    _login(remote_edit_client)
    r = remote_edit_client.post("/cozy/api/generate", json={
        "workflow": "imgedit", "prompt": "p",
        "remote_image": {"host": "box", "path": "/pics/gone.png"}})
    assert r.status_code == 502
    assert remote_edit_client._store.started is None
    r = remote_edit_client.post("/cozy/api/generate", json={
        "workflow": "imgedit", "prompt": "p",
        "remote_image": {"host": "box", "path": "/pics/notes.txt"}})
    assert r.status_code == 400


def test_flush_removes_staged_wormhole_files(tmp_path, monkeypatch):
    c = _flush_client(tmp_path, monkeypatch)
    staged = c._in_dir / "wormhole" / "box"
    staged.mkdir(parents=True)
    (staged / "aa11bb22-cat.png").write_bytes(b"x")
    _login(c)
    assert c.post("/cozy/api/flush").status_code == 200
    assert not (c._in_dir / "wormhole").exists()


def test_index_has_prompt_library_ui(client, monkeypatch):
    monkeypatch.setattr(cozy, "_check_password", lambda pw: True)
    _login(client)
    page = client.get("/cozy/").data
    for el_id in (b'id="pdb"', b'id="pdb-browse"', b'id="pdb-select"',
                  b'id="modal-backdrop"', b'id="modal-host"',
                  b'id="clear-text-btn"'):
        assert el_id in page


def test_index_has_basename_field(client, monkeypatch):
    monkeypatch.setattr(cozy, "_check_password", lambda pw: True)
    _login(client)
    page = client.get("/cozy/").data
    assert b'id="basename"' in page
    assert b'placeholder="(workflow default)"' in page


def test_index_has_remote_image_ui(edit_client):
    _login(edit_client)
    page = edit_client.get("/cozy/").data
    assert b'id="remote-image-btn"' in page
    assert b'id="remote-image-label"' in page


def test_index_has_crop_select_toggle(edit_client):
    """Crop selection is opt-in: the stage only reacts to pointer gestures once
    the toggle adds .selecting, so a stray tap on the preview does nothing."""
    _login(edit_client)
    page = edit_client.get("/cozy/").data
    assert b'id="crop-select"' in page
    assert b'id="crop-clear"' in page
    assert b'#preview-stage.selecting' in page


def test_status_includes_eta(client, monkeypatch):
    monkeypatch.setattr(cozy, "_check_password", lambda pw: True)
    _login(client)
    r = client.get("/cozy/api/status")
    assert r.status_code == 200
    assert "eta" in r.get_json()


def test_status_eta_nonnegative_or_null(client, monkeypatch):
    monkeypatch.setattr(cozy, "_check_password", lambda pw: True)
    _login(client)
    body = client.get("/cozy/api/status").get_json()
    assert body["eta"] is None or body["eta"] >= 0


@pytest.fixture
def queue_ctx(tmp_path, monkeypatch):
    monkeypatch.setattr(cozy, "_check_password", lambda pw: True)
    open(os.path.join(str(tmp_path), "imggen.api.json"), "w").write("{}")
    store = FakeStore(str(tmp_path))
    qs = queue_store.QueueStore(str(tmp_path))
    run_lock = runner.RunLock()

    class FakeSched:
        rest_gap = 30

        def __init__(self):
            self.started = False

        def start(self):
            if run_lock.busy():
                return False
            self.started = True
            return True

        def stop(self):
            self.started = False
            qs.set_halt("pause")

        def cancel(self, job_id):
            return qs.cancel_job(job_id)[0]

        def cancel_all(self):
            qs.cancel_all()

        def is_active(self):
            return qs.read().get("active", False)

    sched = FakeSched()
    app = cozy.create_app(username=USERNAME, store=store, workflows=["imggen", "imggen2"],
                          workflow_dir=str(tmp_path), subdomain="/cozy",
                          input_dir=str(tmp_path), output_dir=str(tmp_path),
                          workflow_kinds={"imggen": "generate"},
                          queue_store=qs, scheduler=sched)
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    return app.test_client(), qs, sched, run_lock


def test_queue_add_and_status(queue_ctx):
    c, qs, sched, run_lock = queue_ctx
    _login(c)
    r = c.post("/cozy/api/queue/add", json={"workflow": "imggen",
               "prompt": "p", "width": 400, "height": 800})
    assert r.status_code == 200 and "id" in r.get_json()
    s = c.get("/cozy/api/queue/status").get_json()
    assert len(s["jobs"]) == 1
    assert "total_eta" in s


def test_queue_add_carries_and_validates_basename(queue_ctx):
    c, qs, sched, run_lock = queue_ctx
    _login(c)
    r = c.post("/cozy/api/queue/add", json={"workflow": "imggen", "prompt": "p",
               "width": 400, "height": 800, "basename": "seaside"})
    assert r.status_code == 200
    assert qs.read()["jobs"][0]["basename"] == "seaside"
    # Surfaced in the pending list so queued jobs are tellable apart.
    assert c.get("/cozy/api/queue/status").get_json()["jobs"][0]["basename"] == "seaside"

    bad = c.post("/cozy/api/queue/add", json={"workflow": "imggen", "prompt": "p",
                 "width": 400, "height": 800, "basename": "a/b"})
    assert bad.status_code == 400
    assert len(qs.read()["jobs"]) == 1


def test_generate_blocked_when_queue_active(queue_ctx):
    c, qs, sched, run_lock = queue_ctx
    _login(c)
    qs.set_active(True)
    r = c.post("/cozy/api/generate", json={"workflow": "imggen",
               "prompt": "p", "width": 400, "height": 800})
    assert r.status_code == 409


def test_queue_start_conflict_when_busy(queue_ctx):
    c, qs, sched, run_lock = queue_ctx
    _login(c)
    assert run_lock.try_acquire() is True  # single job holds the GPU
    r = c.post("/cozy/api/queue/start")
    assert r.status_code == 409
    run_lock.release()


def test_queue_image_404_when_missing(queue_ctx):
    c, qs, sched, run_lock = queue_ctx
    _login(c)
    r = c.get("/cozy/api/queue/image?id=nope")
    assert r.status_code == 404


def test_queue_remove_and_clear(queue_ctx):
    c, qs, sched, run_lock = queue_ctx
    _login(c)
    jid = c.post("/cozy/api/queue/add", json={"workflow": "imggen",
                 "prompt": "p", "width": 400, "height": 800}).get_json()["id"]
    assert c.post("/cozy/api/queue/remove", json={"id": jid}).status_code == 200
    assert qs.read()["jobs"] == []
    assert c.post("/cozy/api/queue/clear").status_code == 200


def test_queue_cancel_removes_pending_and_404s_unknown(queue_ctx):
    c, qs, sched, run_lock = queue_ctx
    _login(c)
    jid = c.post("/cozy/api/queue/add", json={"workflow": "imggen",
                 "prompt": "p", "width": 400, "height": 800}).get_json()["id"]
    r = c.post("/cozy/api/queue/cancel", json={"id": jid})
    assert r.status_code == 200 and r.get_json()["state"] == "removed"
    assert qs.read()["jobs"] == []
    assert c.post("/cozy/api/queue/cancel", json={"id": jid}).status_code == 404


def test_queue_pause_and_cancel_all_report_distinct_states(queue_ctx):
    c, qs, sched, run_lock = queue_ctx
    _login(c)
    add = {"workflow": "imggen", "prompt": "p", "width": 400, "height": 800}
    c.post("/cozy/api/queue/add", json=add)
    assert c.get("/cozy/api/queue/status").get_json()["state"] == "idle"
    assert c.post("/cozy/api/queue/pause").status_code == 200
    s = c.get("/cozy/api/queue/status").get_json()
    assert s["state"] == "paused" and len(s["jobs"]) == 1
    # /stop stays an alias for pause.
    assert c.post("/cozy/api/queue/stop").status_code == 200
    assert c.post("/cozy/api/queue/cancel-all").status_code == 200
    s = c.get("/cozy/api/queue/status").get_json()
    assert s["state"] == "cancelled" and s["jobs"] == []
    assert [r["status"] for r in s["results"]] == ["cancelled"]


def test_queue_job_returns_definition_until_cleared(queue_ctx):
    c, qs, sched, run_lock = queue_ctx
    _login(c)
    jid = c.post("/cozy/api/queue/add", json={
        "workflow": "imggen", "prompt": "a cat", "width": 512, "height": 768,
        "basename": "cat"}).get_json()["id"]
    d = c.get("/cozy/api/queue/job?id=" + jid).get_json()
    assert (d["workflow"], d["prompt"], d["width"], d["height"], d["basename"]) == (
        "imggen", "a cat", 512, 768, "cat")
    c.post("/cozy/api/queue/cancel-all")
    assert c.get("/cozy/api/queue/job?id=" + jid).status_code == 200
    c.post("/cozy/api/queue/clear")
    assert c.get("/cozy/api/queue/job?id=" + jid).status_code == 404


def test_index_renders_with_queue_tabs(queue_ctx):
    c, qs, sched, run_lock = queue_ctx
    _login(c)
    r = c.get("/cozy/")
    assert r.status_code == 200
    body = r.get_data(as_text=True)
    assert 'id="tab-queue"' in body
    assert 'id="single-view"' in body
    assert 'id="q-add"' in body
    assert 'id="quick-queue"' in body
    assert 'id="q-state"' in body
    assert 'id="q-pause"' in body and 'id="q-cancel-all"' in body


def test_queue_image_is_cacheable(queue_ctx):
    # Per-job result files are immutable (unique id-based path); the endpoint
    # must let the browser cache them so the queue view's polling re-render
    # never re-fetches a finished thumbnail.
    c, qs, sched, run_lock = queue_ctx
    _login(c)
    jid = "a" * 32
    open(qs.image_path(jid), "wb").write(b"IMG")
    r = c.get("/cozy/api/queue/image?id=" + jid)
    assert r.status_code == 200
    assert "immutable" in r.headers.get("Cache-Control", "")


def test_queue_image_thumb(queue_ctx):
    c, qs, sched, run_lock = queue_ctx
    _login(c)
    jid = "a" * 32
    url = "/cozy/api/queue/image?id=" + jid
    assert c.get(url + "&thumb=1").status_code == 404
    Image.new("RGB", (1000, 2000)).save(qs.image_path(jid), "PNG")
    r = c.get(url + "&thumb=1")
    assert r.mimetype == "image/jpeg"
    assert "immutable" in r.headers["Cache-Control"]
    assert Image.open(io.BytesIO(r.data)).size == (360, 720)
    full = c.get(url)
    assert full.mimetype == "image/png"
    assert Image.open(io.BytesIO(full.data)).size == (1000, 2000)


def test_queue_image_thumb_falls_back_to_full_image(queue_ctx):
    c, qs, sched, run_lock = queue_ctx
    _login(c)
    jid = "a" * 32
    open(qs.image_path(jid), "wb").write(b"IMG")
    r = c.get("/cozy/api/queue/image?thumb=1&id=" + jid)
    assert r.status_code == 200 and r.data == b"IMG"
    assert r.headers["Cache-Control"] == "no-store"


def test_queue_gallery_loads_thumbs_and_opens_full_image(queue_ctx):
    c, qs, sched, run_lock = queue_ctx
    _login(c)
    body = c.get("/cozy/").get_data(as_text=True)
    assert 'img.src = url + "&thumb=1"' in body
    assert 'window.open(url, "_blank")' in body


def test_queue_results_use_stable_image_url(queue_ctx):
    # Result thumbnails must render incrementally (renderResults, only rebuilt
    # when the result set changes) and use a stable, non-cache-busted URL so
    # finished images persist across the 1s poll instead of reloading.
    c, qs, sched, run_lock = queue_ctx
    _login(c)
    body = c.get("/cozy/").get_data(as_text=True)
    assert "renderResults(" in body
    assert 'api/queue/image?id="' in body
    assert 'api/queue/image?id=" + encodeURIComponent(j.id) + "&t="' not in body


def test_known_hosts_datalist_populated_on_load(client, monkeypatch):
    # Both browser entry points share one #known-hosts datalist. It used to be
    # filled only when the prompt library <details> was first opened, so the
    # "Remote…" image picker offered no host history unless that panel happened
    # to have been opened first in the same page load.
    monkeypatch.setattr(cozy, "_check_password", lambda pw: True)
    _login(client)
    body = client.get("/cozy/").get_data(as_text=True)
    init = body[body.index("function init()"):]
    assert "renderKnownHosts();" in init[:init.index("})();")]
    toggle = body[body.index('pdbDetails.addEventListener("toggle"'):]
    assert "renderKnownHosts" not in toggle[:toggle.index("});")]


def test_image_picker_reopens_with_remembered_filter(client, monkeypatch):
    # The picker restores host, directory and filter together.
    monkeypatch.setattr(cozy, "_check_password", lambda pw: True)
    _login(client)
    body = client.get("/cozy/").get_data(as_text=True)
    assert "(IMAGE_SRC && IMAGE_SRC.filter) || \"\"" in body
    assert "modalFilter.value = startFilter || \"\";" in body
    assert "browser.onPick(modalHost.value.trim(), res, modalFilter.value);" in body


def test_image_src_remembered_on_selection(client, monkeypatch):
    # Picking a remote image persists its host + directory + active filter so
    # the picker reopens exactly there next time (until Clear resets it).
    monkeypatch.setattr(cozy, "_check_password", lambda pw: True)
    _login(client)
    r = client.post("/cozy/api/image-src",
                    json={"host": "box", "path": "/pics/cats", "filter": "tabby"})
    assert r.status_code == 200
    assert client._store.image_src == ("box", "/pics/cats", "tabby")
    # Omitting the filter records an empty one rather than failing.
    r = client.post("/cozy/api/image-src", json={"host": "box", "path": "/pics"})
    assert r.status_code == 200
    assert client._store.image_src == ("box", "/pics", "")


def _edit_client(tmp_path, monkeypatch, size=(200, 160)):
    """A logged-in client whose 'edit' workflow has one real PNG to select."""
    import io as _io

    from PIL import Image as _Image
    indir = tmp_path / "input"
    indir.mkdir()
    buf = _io.BytesIO()
    _Image.new("RGB", size, (10, 20, 30)).save(buf, "PNG")
    (indir / "a.png").write_bytes(buf.getvalue())
    open(os.path.join(str(tmp_path), "edit.api.json"), "w").write("{}")
    open(os.path.join(str(tmp_path), "imggen.api.json"), "w").write("{}")
    store = FakeStore()
    app = cozy.create_app(username=USERNAME, store=store, workflows=["edit", "imggen"],
                          workflow_dir=str(tmp_path), subdomain="/cozy",
                          input_dir=str(indir), output_dir=str(tmp_path / "out"),
                          workflow_kinds={"edit": "edit"})
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    c = app.test_client()
    c._store = store
    monkeypatch.setattr(cozy, "_check_password", lambda pw: True)
    _login(c)
    return c, indir


def test_rect_is_normalised_staged_and_drives_eta(tmp_path, monkeypatch):
    c, indir = _edit_client(tmp_path, monkeypatch)
    r = c.post("/cozy/api/generate", json={
        "workflow": "edit", "prompt": "x", "image": "a.png",
        "rect": {"x": 13, "y": 27, "w": 100, "h": 100}})
    assert r.status_code == 200
    st = c._store
    # Snapped: origin down, size up.
    assert st.started_rect == {"x": 8, "y": 24, "w": 104, "h": 104}
    # ETA is keyed on what the model actually sees, not the whole image.
    assert st.started[5] == 104 * 104
    # LoadImage points at the staged crop, and it exists at the rect's size.
    staged = st.started[4]
    assert staged.startswith("crop")
    from PIL import Image as _Image
    with _Image.open(str(indir / staged)) as im:
        assert im.size == (104, 104)
    # source_path is the ORIGINAL, which is what the composite needs.
    assert st.started_source.endswith("a.png")


def test_whole_image_rect_falls_back_to_no_rect(tmp_path, monkeypatch):
    c, _ = _edit_client(tmp_path, monkeypatch)
    r = c.post("/cozy/api/generate", json={
        "workflow": "edit", "prompt": "x", "image": "a.png",
        "rect": {"x": 0, "y": 0, "w": 200, "h": 160}})
    assert r.status_code == 200
    assert c._store.started_rect is None
    assert c._store.started[4] == "a.png"
    assert c._store.started[5] == 200 * 160


def test_malformed_rect_400(tmp_path, monkeypatch):
    c, _ = _edit_client(tmp_path, monkeypatch)
    r = c.post("/cozy/api/generate", json={
        "workflow": "edit", "prompt": "x", "image": "a.png",
        "rect": {"x": 0, "y": 0, "w": 0, "h": 10}})
    assert r.status_code == 400
    assert r.get_json()["error"] == "invalid crop region"


def test_rejected_request_leaves_no_staged_crop(tmp_path, monkeypatch):
    c, indir = _edit_client(tmp_path, monkeypatch)
    payload = {"workflow": "edit", "prompt": "x", "image": "a.png",
               "rect": {"x": 0, "y": 0, "w": 64, "h": 64}}
    assert c.post("/cozy/api/generate", json=payload).status_code == 200
    staged = os.listdir(str(indir / "crop"))
    assert len(staged) == 1
    # FakeStore now reports busy, so this one is rejected -- and must not add
    # a second orphaned crop.
    assert c.post("/cozy/api/generate", json=payload).status_code == 409
    assert os.listdir(str(indir / "crop")) == staged


def test_rect_ignored_for_generate_workflows(tmp_path, monkeypatch):
    c, _ = _edit_client(tmp_path, monkeypatch)
    r = c.post("/cozy/api/generate", json={
        "workflow": "imggen", "prompt": "x", "width": 400, "height": 800,
        "rect": {"x": 0, "y": 0, "w": 64, "h": 64}})
    assert r.status_code == 200
    assert c._store.started_rect is None


def test_image_kind_crop(tmp_path, monkeypatch):
    monkeypatch.setattr(cozy, "_check_password", lambda pw: True)
    store = FakeStore()
    store.image_path = str(tmp_path / "output.png")
    store.crop_image_path = str(tmp_path / "output-crop.png")
    open(store.image_path, "wb").write(b"PRIMARY")
    app = cozy.create_app(username=USERNAME, store=store, workflows=["imggen"],
                          workflow_dir=str(tmp_path), subdomain="/cozy")
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    c = app.test_client()
    _login(c)
    # Absent crop 404s...
    assert c.get("/cozy/api/image?kind=crop").status_code == 404
    open(store.crop_image_path, "wb").write(b"CROP")
    assert c.get("/cozy/api/image?kind=crop").data == b"CROP"
    # ...and an unknown kind degrades to the primary rather than erroring.
    assert c.get("/cozy/api/image?kind=bogus").data == b"PRIMARY"
    assert c.get("/cozy/api/image").data == b"PRIMARY"


def test_status_reports_has_crop(tmp_path, monkeypatch):
    c, _ = _edit_client(tmp_path, monkeypatch)
    assert c.get("/cozy/api/status").get_json()["has_crop"] is False


def test_queue_image_kind_crop(tmp_path, monkeypatch):
    monkeypatch.setattr(cozy, "_check_password", lambda pw: True)
    qs = queue_store.QueueStore(str(tmp_path))
    sched = queue_store.Scheduler(
        qs, client=object(), workflow_dir=str(tmp_path), workflow_kinds={},
        input_dir=str(tmp_path), output_dir=str(tmp_path),
        run_lock=runner.RunLock(), rest_gap=0,
        execute=lambda *a, **k: b"X", sleep=lambda s: None,
        load_patch=lambda *a, **k: ({}, 400, 800))
    app = cozy.create_app(username=USERNAME, store=FakeStore(), workflows=["imggen"],
                          workflow_dir=str(tmp_path), subdomain="/cozy",
                          queue_store=qs, scheduler=sched)
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    c = app.test_client()
    _login(c)

    qs.add_job({"workflow": "imggen"})
    jid = qs.pop_next()["id"]
    open(qs.image_path(jid), "wb").write(b"COMPOSITE")
    qs.finish_current("success")

    # The crop does not exist until a cropped job produces one.
    assert c.get("/cozy/api/queue/image?id=%s&kind=crop" % jid).status_code == 404
    open(qs.crop_image_path(jid), "wb").write(b"RAWCROP")
    assert c.get("/cozy/api/queue/image?id=%s&kind=crop" % jid).data == b"RAWCROP"
    # No kind, and an unknown kind, both mean the primary composite.
    assert c.get("/cozy/api/queue/image?id=%s" % jid).data == b"COMPOSITE"
    assert c.get("/cozy/api/queue/image?id=%s&kind=bogus" % jid).data == b"COMPOSITE"
    assert c.get("/cozy/api/queue/image").status_code == 404


def test_queue_image_rejects_traversal(tmp_path, monkeypatch):
    monkeypatch.setattr(cozy, "_check_password", lambda pw: True)
    qs = queue_store.QueueStore(str(tmp_path))
    sched = queue_store.Scheduler(
        qs, client=object(), workflow_dir=str(tmp_path), workflow_kinds={},
        input_dir=str(tmp_path), output_dir=str(tmp_path),
        run_lock=runner.RunLock(), rest_gap=0,
        execute=lambda *a, **k: b"X", sleep=lambda s: None,
        load_patch=lambda *a, **k: ({}, 400, 800))
    app = cozy.create_app(username=USERNAME, store=FakeStore(), workflows=["imggen"],
                          workflow_dir=str(tmp_path), subdomain="/cozy",
                          queue_store=qs, scheduler=sched)
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    c = app.test_client()
    _login(c)
    open(os.path.join(str(tmp_path), "output.png"), "wb").write(b"SECRET")
    assert c.get("/cozy/api/queue/image?id=../output").status_code == 404
    assert c.get("/cozy/api/queue/image?id=notahexid").status_code == 404


def _upload(c, filename, data):
    import io as _io
    return c.post("/cozy/api/upload-image",
                  data={"file": (_io.BytesIO(data), filename)},
                  content_type="multipart/form-data")


def test_upload_puts_the_image_in_the_input_dir(remote_edit_client):
    _login(remote_edit_client)
    r = _upload(remote_edit_client, "cat.png", b"\x89PNGdata")
    assert r.status_code == 200, r.get_json()
    rel = r.get_json()["value"]
    assert rel == "cat.png"
    assert (remote_edit_client._in_dir / rel).read_bytes() == b"\x89PNGdata"
    # ...and it is immediately selectable in the picker.
    images = remote_edit_client.get("/cozy/api/input-images").get_json()["images"]
    assert {"value": "cat.png", "label": "cat.png", "source": "input"} in images


def test_upload_preserves_and_serves_webp(remote_edit_client):
    import io as _io

    from PIL import Image as _Image

    buf = _io.BytesIO()
    _Image.new("RGB", (7, 5), (10, 20, 30)).save(buf, format="WEBP")
    _login(remote_edit_client)
    r = _upload(remote_edit_client, "cat.WEBP", buf.getvalue())
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["value"] == "cat.webp"

    served = remote_edit_client.get("/cozy/api/input-image?name=cat.webp")
    assert served.status_code == 200
    assert served.mimetype == "image/webp"
    with _Image.open(_io.BytesIO(served.data)) as image:
        assert image.format == "WEBP" and image.size == (7, 5)


def test_upload_sanitises_the_filename(remote_edit_client):
    _login(remote_edit_client)
    rel = _upload(remote_edit_client, "../../etc/pass wd.png",
                  b"\x89PNGdata").get_json()["value"]
    assert rel == "pass_wd.png"
    assert (remote_edit_client._in_dir / rel).exists()
    # Nothing was created outside the input dir.
    assert not (remote_edit_client._in_dir.parent / "pass_wd.png").exists()


def test_upload_never_overwrites_an_existing_image(remote_edit_client):
    _login(remote_edit_client)
    first = _upload(remote_edit_client, "cat.png", b"FIRST").get_json()["value"]
    second = _upload(remote_edit_client, "cat.png", b"SECOND").get_json()["value"]
    assert first == "cat.png" and second == "cat_2.png"
    assert (remote_edit_client._in_dir / first).read_bytes() == b"FIRST"
    assert (remote_edit_client._in_dir / second).read_bytes() == b"SECOND"


def test_upload_converts_heif_to_png(remote_edit_client, make_heic):
    # ComfyUI cannot read HEIF, so an uploaded .heic must land as a PNG under
    # a .png name -- otherwise it would be offered in the picker and then fail
    # at generate time.
    import io as _io

    from PIL import Image as _Image

    _login(remote_edit_client)
    rel = _upload(remote_edit_client, "IMG_1.heic",
                  make_heic(40, 20)).get_json()["value"]
    assert rel == "IMG_1.png", rel
    img = _Image.open(_io.BytesIO((remote_edit_client._in_dir / rel).read_bytes()))
    assert img.format == "PNG" and img.size == (40, 20)


def test_upload_rejects_bad_input(remote_edit_client, make_heic):
    _login(remote_edit_client)
    assert _upload(remote_edit_client, "notes.txt", b"x").status_code == 400
    assert _upload(remote_edit_client, "clip.mp4", b"x").status_code == 400
    assert _upload(remote_edit_client, "cat.png", b"").status_code == 400
    assert remote_edit_client.post("/cozy/api/upload-image",
                                   data={}, content_type="multipart/form-data"
                                   ).status_code == 400
    # A .heic that is not really a HEIF fails with a decode message, not a 500.
    r = _upload(remote_edit_client, "bad.heic", b"not a heic")
    assert r.status_code == 400 and "cannot decode" in r.get_json()["error"]


def test_upload_requires_login(remote_edit_client):
    r = _upload(remote_edit_client, "cat.png", b"\x89PNGdata")
    assert r.status_code == 401


def test_oversize_upload_gets_json_not_an_html_error_page(remote_edit_client):
    # The uploader parses JSON; Flask's stock 413 body is HTML.
    _login(remote_edit_client)
    big = b"x" * (cozy._MAX_UPLOAD_BYTES + 1024)
    r = _upload(remote_edit_client, "big.png", big)
    assert r.status_code == 413
    assert "larger than" in r.get_json()["error"]


def test_index_has_upload_ui(edit_client):
    _login(edit_client)
    page = edit_client.get("/cozy/").data
    assert b'id="upload-image-btn"' in page
    assert b'id="upload-image-input"' in page
    assert b'accept="image/*"' in page


# --- input-size ceiling -----------------------------------------------------

def _noisy_png(size):
    """A PNG that does not compress, so budget tests are not vacuous."""
    import io as _io
    import random

    from PIL import Image as _Image
    rnd = random.Random(7)
    im = _Image.new("RGB", size)
    im.putdata([(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256))
                for _ in range(size[0] * size[1])])
    buf = _io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


def _fit_client(tmp_path, monkeypatch, max_bytes):
    """An edit client holding one large, incompressible PNG ('big.png') and one
    small one ('a.png'), under a caller-chosen budget."""
    indir = tmp_path / "input"
    indir.mkdir()
    (indir / "big.png").write_bytes(_noisy_png((600, 600)))
    (indir / "a.png").write_bytes(_noisy_png((64, 64)))
    open(os.path.join(str(tmp_path), "edit.api.json"), "w").write("{}")
    store = FakeStore()
    app = cozy.create_app(username=USERNAME, store=store, workflows=["edit"],
                          workflow_dir=str(tmp_path), subdomain="/cozy",
                          input_dir=str(indir), output_dir=str(tmp_path / "out"),
                          workflow_kinds={"edit": "edit"},
                          max_input_bytes=max_bytes)
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    c = app.test_client()
    c._store = store
    monkeypatch.setattr(cozy, "_check_password", lambda pw: True)
    _login(c)
    return c, indir


def test_oversize_whole_image_is_staged_under_fit(tmp_path, monkeypatch):
    c, indir = _fit_client(tmp_path, monkeypatch, 20 * 1024)
    r = c.post("/cozy/api/generate", json={
        "workflow": "edit", "prompt": "x", "image": "big.png"})
    assert r.status_code == 200
    staged = c._store.started[4]
    assert staged.startswith("fit" + os.sep)
    assert os.path.getsize(str(indir / staged)) <= 20 * 1024
    # It is a consumed intermediate, so the run path must be told to reap it.
    assert c._store.started_staged_path == os.path.join(str(indir), staged)
    assert c._store.started_fit["to"] != [600, 600]


def test_whole_image_within_budget_is_passed_through(tmp_path, monkeypatch):
    c, indir = _fit_client(tmp_path, monkeypatch, 1024 * 1024)
    r = c.post("/cozy/api/generate", json={
        "workflow": "edit", "prompt": "x", "image": "a.png"})
    assert r.status_code == 200
    assert c._store.started[4] == "a.png"
    assert c._store.started_staged_path is None
    assert c._store.started_fit is None
    assert not (indir / "fit").exists()


def test_oversize_crop_is_shrunk_and_recorded(tmp_path, monkeypatch):
    c, indir = _fit_client(tmp_path, monkeypatch, 20 * 1024)
    r = c.post("/cozy/api/generate", json={
        "workflow": "edit", "prompt": "x", "image": "big.png",
        "rect": {"x": 0, "y": 0, "w": 512, "h": 512}})
    assert r.status_code == 200
    st = c._store
    assert st.started_rect == {"x": 0, "y": 0, "w": 512, "h": 512}
    fit_info = st.started_fit
    assert fit_info["from"] == [512, 512]
    assert fit_info["to"][0] < 512
    assert 0 < fit_info["scale"] < 1
    staged = st.started[4]
    assert os.path.getsize(str(indir / staged)) <= 20 * 1024
    # ETA is keyed on what the model sees, which is now the resized crop.
    assert st.started[5] == fit_info["to"][0] * fit_info["to"][1]


def test_small_crop_of_a_large_image_is_not_resized(tmp_path, monkeypatch):
    c, _ = _fit_client(tmp_path, monkeypatch, 60 * 1024)
    r = c.post("/cozy/api/generate", json={
        "workflow": "edit", "prompt": "x", "image": "big.png",
        "rect": {"x": 0, "y": 0, "w": 64, "h": 64}})
    assert r.status_code == 200
    assert c._store.started_fit is None


def test_status_reports_fit(tmp_path, monkeypatch):
    c, _ = _edit_client(tmp_path, monkeypatch)
    c._store.state_fit = {"scale": 0.5, "from": [800, 600], "to": [400, 300]}
    assert c.get("/cozy/api/status").get_json()["fit"]["to"] == [400, 300]


def test_flush_removes_the_fit_subdir(tmp_path, monkeypatch):
    c, indir = _fit_client(tmp_path, monkeypatch, 20 * 1024)
    c.post("/cozy/api/generate", json={
        "workflow": "edit", "prompt": "x", "image": "big.png"})
    assert (indir / "fit").exists()
    assert c.post("/cozy/api/flush").status_code == 200
    assert not (indir / "fit").exists()


def test_input_fit_requires_login(tmp_path, monkeypatch):
    c, _ = _fit_client(tmp_path, monkeypatch, 20 * 1024)
    c.get("/cozy/logout")
    r = c.get("/cozy/api/input-fit?name=a.png", follow_redirects=False)
    assert r.status_code in (301, 302, 401)


def test_input_fit_reports_no_resize_for_a_small_image(tmp_path, monkeypatch):
    c, _ = _fit_client(tmp_path, monkeypatch, 1024 * 1024)
    d = c.get("/cozy/api/input-fit?name=a.png").get_json()
    assert d["resized"] is False
    assert d["from"] == [64, 64]
    assert d["to"] == [64, 64]
    assert d["limit"] == 1024 * 1024


def test_input_fit_reports_a_resize(tmp_path, monkeypatch):
    c, _ = _fit_client(tmp_path, monkeypatch, 20 * 1024)
    d = c.get("/cozy/api/input-fit?name=big.png").get_json()
    assert d["resized"] is True
    assert d["from"] == [600, 600]
    assert d["to"][0] < 600


def test_input_fit_measures_the_crop_not_the_source(tmp_path, monkeypatch):
    c, _ = _fit_client(tmp_path, monkeypatch, 60 * 1024)
    d = c.get("/cozy/api/input-fit?name=big.png&x=0&y=0&w=64&h=64").get_json()
    assert d["resized"] is False
    assert d["from"] == [64, 64]


def test_input_fit_reports_the_normalised_rect(tmp_path, monkeypatch):
    # 100 snaps up to 104, which is the size the run will actually crop.
    c, _ = _fit_client(tmp_path, monkeypatch, 1024 * 1024)
    d = c.get("/cozy/api/input-fit?name=big.png&x=13&y=27&w=100&h=100").get_json()
    assert d["from"] == [104, 104]


def test_input_fit_agrees_with_what_generate_stages(tmp_path, monkeypatch):
    # The whole point of the endpoint: its answer must be the run's answer.
    c, indir = _fit_client(tmp_path, monkeypatch, 20 * 1024)
    d = c.get("/cozy/api/input-fit?name=big.png&x=0&y=0&w=512&h=512").get_json()
    r = c.post("/cozy/api/generate", json={
        "workflow": "edit", "prompt": "x", "image": "big.png",
        "rect": {"x": 0, "y": 0, "w": 512, "h": 512}})
    assert r.status_code == 200
    assert c._store.started_fit["to"] == d["to"]


def test_input_fit_whole_image_rect_falls_back_to_the_whole_image(tmp_path, monkeypatch):
    # A rect covering everything normalises to None, the same as no rect at all.
    c, _ = _fit_client(tmp_path, monkeypatch, 20 * 1024)
    d = c.get("/cozy/api/input-fit?name=big.png&x=0&y=0&w=600&h=600").get_json()
    assert d["from"] == [600, 600]
    assert d["resized"] is True


def test_input_fit_unknown_name_404(tmp_path, monkeypatch):
    c, _ = _fit_client(tmp_path, monkeypatch, 20 * 1024)
    assert c.get("/cozy/api/input-fit?name=nope.png").status_code == 404


def test_input_fit_malformed_rect_400(tmp_path, monkeypatch):
    c, _ = _fit_client(tmp_path, monkeypatch, 20 * 1024)
    r = c.get("/cozy/api/input-fit?name=big.png&x=0&y=0&w=0&h=10")
    assert r.status_code == 400
    assert r.get_json()["error"] == "invalid crop region"


def test_index_has_fit_note_ui(tmp_path, monkeypatch):
    c, _ = _edit_client(tmp_path, monkeypatch)
    page = c.get("/cozy/").data
    assert b'id="fit-note"' in page
    assert b'id="fit-result"' in page
    assert b"api/input-fit" in page
    # The pre-flight is debounced, never fired straight from pointermove.
    assert b"scheduleFitNote" in page


def test_uploaded_heic_crop_is_held_to_the_ceiling(tmp_path, monkeypatch):
    """The bug this whole ceiling exists for, end to end.

    A phone HEIC is transcoded to PNG on upload (heif.py), which multiplies its
    byte size several-fold -- a compact .heic becomes a large .png in the input
    dir. Before the ceiling, a big selection out of that PNG was staged at full
    resolution, and the tall thin crops phone photos invite were the worst case.
    The staged file must now be within budget like any other input.
    """
    import io as _io

    from PIL import Image as _Image
    import pillow_heif

    pillow_heif.register_heif_opener()
    c, indir = _fit_client(tmp_path, monkeypatch, 20 * 1024)

    import random
    rnd = random.Random(3)
    im = _Image.new("RGB", (400, 900))
    im.putdata([(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256))
                for _ in range(400 * 900)])
    buf = _io.BytesIO()
    im.save(buf, format="HEIF", quality=90)

    rel = _upload(c, "IMG_0001.heic", buf.getvalue()).get_json()["value"]
    assert rel == "IMG_0001.png"
    # The transcode really is the size blow-up the ceiling has to absorb.
    assert os.path.getsize(str(indir / rel)) > 20 * 1024

    r = c.post("/cozy/api/generate", json={
        "workflow": "edit", "prompt": "x", "image": rel,
        "rect": {"x": 0, "y": 0, "w": 296, "h": 888}})
    assert r.status_code == 200, r.get_json()
    staged = c._store.started[4]
    assert os.path.getsize(str(indir / staged)) <= 20 * 1024
    fit_info = c._store.started_fit
    assert fit_info["from"] == [296, 888]
    assert fit_info["to"][0] < 296
    # The tall aspect ratio of the selection survives the shrink.
    assert abs(fit_info["to"][0] / fit_info["to"][1] - 296 / 888) < 0.02


def test_queue_status_drops_output_refs_whose_file_is_gone(queue_ctx):
    # Use output is only offered while the result's file is still in the
    # output dir; after a Flush removes it the ref must go too.
    c, qs, sched, run_lock = queue_ctx
    _login(c)
    out_dir = qs.state_dir  # queue_ctx shares tmp_path as the output dir
    for name in ("kept.png", "gone.png"):
        qs.add_job({"workflow": "imggen"})
        qs.pop_next()
        qs.finish_current("success", output_ref=name + " [output]")
    open(os.path.join(out_dir, "kept.png"), "wb").write(b"IMG")
    refs = [j["output_ref"] for j in c.get("/cozy/api/queue/status").get_json()["results"]]
    assert refs == ["kept.png [output]", None]


def test_several_regions_start_a_chain_with_nothing_staged(tmp_path, monkeypatch):
    c, indir = _edit_client(tmp_path, monkeypatch)
    r = c.post("/cozy/api/generate", json={
        "workflow": "edit", "prompt": "main", "image": "a.png",
        "regions": [{"x": 13, "y": 27, "w": 100, "h": 100, "prompt": "hat"},
                    {"x": 0, "y": 0, "w": 64, "h": 64}]})
    assert r.status_code == 200
    st = c._store
    assert st.started_regions == [
        {"x": 8, "y": 24, "w": 104, "h": 104, "prompt": "hat"},
        {"x": 0, "y": 0, "w": 64, "h": 64, "prompt": ""}]
    assert st.started_rect is None
    # The main prompt is what the page keeps; each pass picks its own.
    assert st.started[1] == "main"
    # Passes stage their own crops at run time: the source goes in untouched.
    assert st.started[4] == "a.png"
    assert not (indir / "crop").exists()
    assert st.started[5] == 104 * 104 + 64 * 64


def test_one_region_runs_as_a_plain_crop_with_its_prompt(tmp_path, monkeypatch):
    c, indir = _edit_client(tmp_path, monkeypatch)
    r = c.post("/cozy/api/generate", json={
        "workflow": "edit", "prompt": "main", "image": "a.png",
        "regions": [{"x": 13, "y": 27, "w": 100, "h": 100, "prompt": "hat"}]})
    assert r.status_code == 200
    st = c._store
    assert st.started_rect == {"x": 8, "y": 24, "w": 104, "h": 104}
    assert st.started_run_prompt == "hat"
    assert st.started[1] == "main"
    assert st.started[4].startswith("crop")


def test_malformed_regions_400(tmp_path, monkeypatch):
    c, _ = _edit_client(tmp_path, monkeypatch)
    r = c.post("/cozy/api/generate", json={
        "workflow": "edit", "prompt": "x", "image": "a.png",
        "regions": [{"x": 0, "y": 0}]})
    assert r.status_code == 400
    assert r.get_json()["error"] == "invalid regions"
    r = c.post("/cozy/api/generate", json={
        "workflow": "edit", "prompt": "x", "image": "a.png",
        "regions": [{"x": 0, "y": 0, "w": 0, "h": 8}]})
    assert r.status_code == 400


def test_queue_add_with_regions_keeps_them_in_the_definition(tmp_path, monkeypatch):
    monkeypatch.setattr(cozy, "_check_password", lambda pw: True)
    import io as _io

    from PIL import Image as _Image
    buf = _io.BytesIO()
    _Image.new("RGB", (200, 160), (10, 20, 30)).save(buf, "PNG")
    (tmp_path / "a.png").write_bytes(buf.getvalue())
    open(os.path.join(str(tmp_path), "edit.api.json"), "w").write("{}")
    qs = queue_store.QueueStore(str(tmp_path / "q"))
    sched = queue_store.Scheduler(
        qs, client=object(), workflow_dir=str(tmp_path), workflow_kinds={},
        input_dir=str(tmp_path), output_dir=str(tmp_path),
        run_lock=runner.RunLock(), rest_gap=0)
    app = cozy.create_app(username=USERNAME, store=FakeStore(), workflows=["edit"],
                          workflow_dir=str(tmp_path), subdomain="/cozy",
                          input_dir=str(tmp_path), output_dir=str(tmp_path),
                          workflow_kinds={"edit": "edit"},
                          queue_store=qs, scheduler=sched)
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    c = app.test_client()
    _login(c)
    regions = [{"x": 0, "y": 0, "w": 64, "h": 64, "prompt": "a"},
               {"x": 64, "y": 64, "w": 64, "h": 64, "prompt": ""}]
    jid = c.post("/cozy/api/queue/add", json={
        "workflow": "edit", "prompt": "p", "image": "a.png",
        "regions": regions}).get_json()["id"]
    assert c.get("/cozy/api/queue/job?id=" + jid).get_json()["regions"] == regions
    s = c.get("/cozy/api/queue/status").get_json()
    assert s["jobs"][0]["regions"] == 2
