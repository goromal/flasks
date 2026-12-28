import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from flask import Flask
from werkzeug.security import generate_password_hash

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from agent_companion import (  # noqa: E402
    COOKIE, SESSION_RE, AgentAuth, RepoSessions, create_agent_blueprint, load_secrets,
    repo_status,
)

_real_run = subprocess.run


class _Result:
    def __init__(self, stdout="", returncode=0):
        self.stdout = stdout
        self.returncode = returncode


class RepoSessionsTest(unittest.TestCase):
    def setUp(self):
        self.repo = tempfile.mkdtemp()
        with open(os.path.join(self.repo, "sentinel.md"), "w") as handle:
            handle.write("keep me\n")
        self.calls = []

    def tearDown(self):
        subprocess.run = _real_run

    def _fake_run(self, result=None):
        def run(cmd, **kwargs):
            self.calls.append(list(cmd))
            return result or _Result()
        return run

    def _mgr(self, config="/nix/store/x.conf"):
        return RepoSessions(
            agents=("claude", "codex"), repo_dir=self.repo, tmux_bin="tmux",
            config=config, session_command="assistant-agent-session",
        )

    def test_spawn_runs_in_repo_without_creating_dirs(self):
        subprocess.run = self._fake_run()
        before = sorted(os.listdir(self.repo))
        name = self._mgr().spawn("claude")
        self.assertTrue(SESSION_RE.fullmatch(name))
        self.assertTrue(name.startswith("assistant-agent--claude--"))
        cmd = self.calls[-1]
        self.assertEqual(cmd[:5], ["tmux", "-L", "assistant-agent", "-f", "/nix/store/x.conf"])
        self.assertEqual(cmd[5:9], ["new-session", "-d", "-s", name])
        self.assertEqual(cmd[-3:], ["assistant-agent-session", self.repo, "claude"])
        self.assertEqual(sorted(os.listdir(self.repo)), before)

    def test_spawn_works_before_repo_exists(self):
        # The session command clones the repo; the backend must not require it.
        subprocess.run = self._fake_run()
        mgr = RepoSessions(agents=("claude",), repo_dir=os.path.join(self.repo, "absent"),
                           session_command="cmd")
        mgr.spawn("claude")
        self.assertFalse(os.path.exists(os.path.join(self.repo, "absent")))

    def test_spawn_without_config_omits_f_flag(self):
        subprocess.run = self._fake_run()
        self._mgr(config=None).spawn("claude")
        self.assertNotIn("-f", self.calls[-1])

    def test_spawn_rejects_unconfigured_agent(self):
        subprocess.run = self._fake_run()
        with self.assertRaises(ValueError):
            self._mgr().spawn("gemini")
        self.assertEqual(self.calls, [])

    def test_list_filters_and_parses(self):
        out = (
            "assistant-agent--claude--0123abcd\t111\t1\tWeekly triage\t\t\n"
            "assistant-agent--codex--89abcdef\t222\t0\n"
            "assistant-agent--gemini--0123abcd\t333\t0\n"
            "budget-agent--claude--0123abcd\t444\t0\n"
            "garbage\n"
        )
        subprocess.run = self._fake_run(_Result(stdout=out))
        rows = self._mgr().list()
        self.assertEqual([r["name"] for r in rows],
                         ["assistant-agent--codex--89abcdef", "assistant-agent--claude--0123abcd"])
        self.assertEqual(rows[1], {"name": "assistant-agent--claude--0123abcd", "agent": "claude",
                                   "created": 111, "attached": 1, "title": "Weekly triage", "parent": "", "fork_state": ""})
        self.assertEqual(rows[0]["title"], "")

    def test_fork_uses_matching_native_id_and_keeps_prompt_one_argument(self):
        mgr = self._mgr()
        name = "assistant-agent--codex--0123abcd"
        agent_id = "12345678-1234-1234-1234-123456789abc"
        source = {"name": name, "agent": "codex", "parent": ""}
        record = {"name": name, "agent": "codex", "agent_id": agent_id}
        subprocess.run = self._fake_run()
        with mock.patch.object(mgr, "list", return_value=[source]), \
                mock.patch("builtins.open", mock.mock_open(read_data=json.dumps(record))):
            child = mgr.fork(name, 'Cost\n$(touch /tmp/no) "quoted"')
        cmd = self.calls[-1]
        self.assertNotEqual(child, name)
        self.assertIn("AGENT_FORK_ID=" + agent_id, cmd)
        self.assertIn("AGENT_FORK_PARENT=" + name, cmd)
        self.assertTrue(any(arg.endswith('Cost\n$(touch /tmp/no) "quoted"') for arg in cmd))
        self.assertEqual(cmd[-3:], ["assistant-agent-session", self.repo, "codex"])

    def test_fork_rejects_missing_nested_or_untracked_source(self):
        mgr = self._mgr()
        name = "assistant-agent--claude--0123abcd"
        subprocess.run = self._fake_run()
        with mock.patch.object(mgr, "list", return_value=[]):
            with self.assertRaises(FileNotFoundError):
                mgr.fork(name, "topic")
        source = {"name": name, "agent": "claude", "parent": "parent"}
        with mock.patch.object(mgr, "list", return_value=[source]):
            with self.assertRaises(ValueError):
                mgr.fork(name, "topic")
            source["parent"] = ""
            for record in ({}, {"name": name, "agent": "codex", "agent_id": "wrong"}):
                with mock.patch("builtins.open", mock.mock_open(read_data=json.dumps(record))):
                    with self.assertRaises(RuntimeError):
                        mgr.fork(name, "topic")
        self.assertEqual(self.calls, [])

    def test_fork_validates_topic_before_launch(self):
        subprocess.run = self._fake_run()
        for topic in (None, [], "", "  ", "é" * 4097):
            with self.assertRaises(ValueError):
                self._mgr().fork("assistant-agent--claude--0123abcd", topic)
        self.assertEqual(self.calls, [])

    def test_list_exposes_parent_and_launch_status(self):
        subprocess.run = self._fake_run(_Result(stdout=
            "assistant-agent--claude--0123abcd\t1\t0\tCosts\tassistant-agent--claude--deadbeef\tstarting\n"))
        row = self._mgr().list()[0]
        self.assertEqual(row["parent"], "assistant-agent--claude--deadbeef")
        self.assertEqual(row["fork_state"], "starting")

    def test_keep_removes_only_parent_link(self):
        subprocess.run = self._fake_run()
        name = "assistant-agent--claude--0123abcd"
        self._mgr().keep(name)
        self.assertEqual(self.calls[-1][-5:], ["set-option", "-u", "-t", name, "@parent"])

    def test_list_returns_empty_on_nonzero_returncode(self):
        subprocess.run = self._fake_run(_Result(returncode=1))
        self.assertEqual(self._mgr().list(), [])

    def test_kill_only_kills_tmux_session(self):
        subprocess.run = self._fake_run()
        mgr = self._mgr()
        name = mgr.spawn("codex")
        mgr.kill(name)
        self.assertIn(["tmux", "-L", "assistant-agent", "kill-session", "-t", name], self.calls)
        with open(os.path.join(self.repo, "sentinel.md")) as handle:
            self.assertEqual(handle.read(), "keep me\n")

    def test_kill_forgets_restore_record(self):
        subprocess.run = self._fake_run()
        mgr = self._mgr()
        name = mgr.spawn("codex")
        with tempfile.TemporaryDirectory() as home, \
                mock.patch.dict(os.environ, {"HOME": home}):
            record = os.path.join(home, ".local", "state", "agent-sessions",
                                  "assistant-agent", name + ".json")
            os.makedirs(os.path.dirname(record))
            with open(record, "w") as handle:
                handle.write("{}")
            mgr.kill(name)
            self.assertFalse(os.path.exists(record))
            mgr.kill(name)  # no record left: still fine

    def test_rename_sets_and_clears_tmux_title(self):
        subprocess.run = self._fake_run()
        mgr = self._mgr()
        name = mgr.spawn("claude")
        self.assertEqual(mgr.rename(name, "  Weekly\n\ttriage\x07 "), "Weekly triage")
        self.assertEqual(self.calls[-1], ["tmux", "-L", "assistant-agent", "set-option", "-t",
                                          name, "@title", "Weekly triage"])
        self.assertEqual(mgr.rename(name, "   "), "")
        self.assertEqual(self.calls[-1], ["tmux", "-L", "assistant-agent", "set-option", "-t",
                                          name, "-u", "@title"])
        self.assertEqual(len(mgr.rename(name, "x" * 500)), 80)
        # tmux would drop a bare trailing ";" as a command separator.
        self.assertEqual(mgr.rename(name, "Triage;"), "Triage;")
        self.assertEqual(self.calls[-1][-1], "Triage\\;")

    def test_rename_rejects_bad_names(self):
        subprocess.run = self._fake_run()
        with self.assertRaises(ValueError):
            self._mgr().rename("budget-agent--claude--0123abcd", "x")
        self.assertEqual(self.calls, [])

    def test_kill_rejects_bad_and_foreign_names(self):
        subprocess.run = self._fake_run()
        mgr = self._mgr()
        for bad in ("../../etc/passwd", "assistant-agent--gemini--0123abcd",
                    "budget-agent--claude--0123abcd"):
            with self.assertRaises(ValueError):
                mgr.kill(bad)
        self.assertEqual(self.calls, [])

    def test_send_pipes_text_to_send_command(self):
        subprocess.run = self._fake_run()
        mgr = RepoSessions(
            agents=("claude", "codex"), repo_dir=self.repo, tmux_bin="tmux",
            config=None, session_command="assistant-agent-session",
            send_command="/x/agent-send",
        )
        name = "assistant-agent--claude--0123abcd"
        mgr.send(name, "hi")
        self.assertEqual(self.calls[-1], ["/x/agent-send", "-L", "assistant-agent", name])

    def test_send_rejects_bad_name_before_running(self):
        subprocess.run = self._fake_run()
        mgr = self._mgr()
        with self.assertRaises(ValueError):
            mgr.send("../../etc/passwd", "hi")
        self.assertEqual(self.calls, [])


def _git(cwd, *args):
    _real_run(["git", "-C", cwd, *args], check=True, capture_output=True,
              env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                   "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})


class RepoStatusTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.origin = os.path.join(self.tmp, "origin.git")
        self.clone = os.path.join(self.tmp, "clone")
        _real_run(["git", "init", "-q", "--bare", "-b", "main", self.origin], check=True)
        _real_run(["git", "clone", "-q", self.origin, self.clone], check=True,
                  capture_output=True)
        _git(self.clone, "checkout", "-q", "-b", "main")
        with open(os.path.join(self.clone, "a.md"), "w") as handle:
            handle.write("a\n")
        _git(self.clone, "add", "a.md")
        _git(self.clone, "commit", "-q", "-m", "first note")
        _git(self.clone, "push", "-q", "-u", "origin", "main")

    def test_missing_repo(self):
        self.assertEqual(repo_status(os.path.join(self.tmp, "nope")), {"present": False})

    def test_clean_and_synced(self):
        status = repo_status(self.clone)
        self.assertEqual(status["present"], True)
        self.assertEqual(status["branch"], "main")
        self.assertEqual((status["ahead"], status["behind"], status["dirty"]), (0, 0, 0))
        self.assertTrue(status["upstream"])
        self.assertEqual(status["last"]["subject"], "first note")
        self.assertRegex(status["last"]["hash"], r"^[0-9a-f]{7,}$")

    def test_dirty_and_ahead(self):
        with open(os.path.join(self.clone, "a.md"), "a") as handle:
            handle.write("more\n")
        with open(os.path.join(self.clone, "b.md"), "w") as handle:
            handle.write("b\n")
        status = repo_status(self.clone)
        self.assertEqual(status["dirty"], 2)
        _git(self.clone, "add", "a.md", "b.md")
        _git(self.clone, "commit", "-q", "-m", "second")
        status = repo_status(self.clone)
        self.assertEqual((status["ahead"], status["dirty"]), (1, 0))

    def test_no_upstream(self):
        _git(self.clone, "checkout", "-q", "-b", "local-only")
        status = repo_status(self.clone)
        self.assertEqual(status["branch"], "local-only")
        self.assertFalse(status["upstream"])
        self.assertIsNone(status["ahead"])


class FakeSessions:
    def __init__(self):
        self.agents = ("claude", "codex")
        self.active = []
        self.killed = []
        self.titles = {}
        self.sent = []
        self.send_error = None

    def list(self):
        return list(self.active)

    def spawn(self, agent):
        if agent not in self.agents:
            raise ValueError("bad agent")
        name = f"assistant-agent--{agent}--0123abcd"
        self.active.append({"name": name, "agent": agent, "created": 1, "attached": 0})
        return name

    def rename(self, name, title):
        if not SESSION_RE.fullmatch(name):
            raise ValueError("bad name")
        self.titles[name] = title.strip()
        return self.titles[name]

    def kill(self, name):
        if not SESSION_RE.fullmatch(name):
            raise ValueError("bad name")
        self.killed.append(name)

    def send(self, name, text):
        if self.send_error:
            raise self.send_error
        self.sent.append((name, text))


def _client(status=None):
    tmp = tempfile.NamedTemporaryFile(suffix=".json", mode="w", delete=False)
    json.dump({"secret_key": "k", "password_hash": generate_password_hash("pw")}, tmp)
    tmp.close()
    key, pwhash = load_secrets(tmp.name)
    sessions = FakeSessions()
    app = Flask(__name__)
    app.register_blueprint(create_agent_blueprint(
        AgentAuth(key, pwhash), sessions, url_prefix="/assistant/agent",
        cookie_path="/assistant/", secure_cookie=False,
        status=status or (lambda: {"present": False}),
    ))
    return app.test_client(), sessions


class AgentApiTest(unittest.TestCase):
    def test_auth_gate(self):
        client, _ = _client()
        for path in ("auth-check", "sessions", "config", "status"):
            self.assertEqual(client.get(f"/assistant/agent/{path}").status_code, 401, path)
        self.assertEqual(
            client.post("/assistant/agent/login", json={"password": "wrong"}).status_code, 401)
        ok = client.post("/assistant/agent/login", json={"password": "pw"})
        self.assertEqual(ok.status_code, 200)
        self.assertIn(COOKIE, ok.headers["Set-Cookie"])
        self.assertIn("Path=/assistant/", ok.headers["Set-Cookie"])
        self.assertEqual(client.get("/assistant/agent/auth-check").status_code, 204)

    def test_status_endpoint(self):
        client, _ = _client(status=lambda: {"present": True, "branch": "main"})
        client.post("/assistant/agent/login", json={"password": "pw"})
        self.assertEqual(client.get("/assistant/agent/status").get_json(),
                         {"present": True, "branch": "main"})

    def test_config_spawn_kill_with_csrf(self):
        client, sessions = _client()
        csrf = client.post("/assistant/agent/login", json={"password": "pw"}).get_json()["csrf"]
        self.assertEqual(client.get("/assistant/agent/config").get_json()["agents"],
                         ["claude", "codex"])
        self.assertEqual(
            client.post("/assistant/agent/sessions", json={"agent": "claude"}).status_code, 403)
        hdr = {"X-CSRF-Token": csrf}
        spawned = client.post("/assistant/agent/sessions", json={"agent": "claude"}, headers=hdr)
        self.assertEqual(spawned.status_code, 200)
        name = spawned.get_json()["name"]
        self.assertEqual([s["name"] for s in client.get("/assistant/agent/sessions").get_json()],
                         [name])
        self.assertEqual(
            client.post("/assistant/agent/sessions", json={"agent": "gemini"},
                        headers=hdr).status_code, 400)
        title_url = f"/assistant/agent/sessions/{name}/title"
        self.assertEqual(client.put(title_url, json={"title": "Plan"}).status_code, 403)
        renamed = client.put(title_url, json={"title": " Plan "}, headers=hdr)
        self.assertEqual((renamed.status_code, renamed.get_json()), (200, {"title": "Plan"}))
        self.assertEqual(sessions.titles[name], "Plan")
        self.assertEqual(client.put("/assistant/agent/sessions/nope/title", json={"title": "x"},
                                    headers=hdr).status_code, 400)
        self.assertEqual(client.delete(f"/assistant/agent/sessions/{name}").status_code, 403)
        self.assertEqual(
            client.delete(f"/assistant/agent/sessions/{name}", headers=hdr).status_code, 204)
        self.assertEqual(sessions.killed, [name])
        self.assertEqual(
            client.delete("/assistant/agent/sessions/nope", headers=hdr).status_code, 400)


SEND_NAME = "assistant-agent--claude--0123abcd"


def _send_client():
    client, sessions = _client()
    csrf = client.post("/assistant/agent/login", json={"password": "pw"}).get_json()["csrf"]
    sessions.active = [{"name": SEND_NAME, "agent": "claude", "created": 1, "attached": 0}]
    return client, sessions, csrf


class AgentSendRouteTest(unittest.TestCase):
    def test_send_pastes_text_into_session(self):
        client, sessions, csrf = _send_client()
        r = client.post(f"/assistant/agent/sessions/{SEND_NAME}/send",
                         json={"text": "a\r\nb"}, headers={"X-CSRF-Token": csrf})
        self.assertEqual(r.status_code, 204)
        self.assertEqual(sessions.sent, [(SEND_NAME, "a\nb")])

    def test_send_empty_text_just_presses_enter(self):
        client, sessions, csrf = _send_client()
        r = client.post(f"/assistant/agent/sessions/{SEND_NAME}/send",
                         json={}, headers={"X-CSRF-Token": csrf})
        self.assertEqual(r.status_code, 204)
        self.assertEqual(sessions.sent, [(SEND_NAME, "")])

    def test_send_non_object_json_is_empty_text(self):
        client, sessions, csrf = _send_client()
        r = client.post(f"/assistant/agent/sessions/{SEND_NAME}/send",
                         json=["not", "an", "object"], headers={"X-CSRF-Token": csrf})
        self.assertEqual(r.status_code, 204)
        self.assertEqual(sessions.sent, [(SEND_NAME, "")])

    def test_send_requires_auth(self):
        client, sessions = _client()
        sessions.active = [{"name": SEND_NAME, "agent": "claude", "created": 1, "attached": 0}]
        r = client.post(f"/assistant/agent/sessions/{SEND_NAME}/send", json={"text": "hi"})
        self.assertEqual(r.status_code, 401)
        self.assertEqual(sessions.sent, [])

    def test_send_requires_csrf(self):
        client, sessions, _csrf = _send_client()
        r = client.post(f"/assistant/agent/sessions/{SEND_NAME}/send", json={"text": "hi"})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(sessions.sent, [])

    def test_send_rejects_invalid_name(self):
        client, sessions, csrf = _send_client()
        r = client.post("/assistant/agent/sessions/not-a-session/send",
                         json={"text": "hi"}, headers={"X-CSRF-Token": csrf})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(sessions.sent, [])

    def test_send_unknown_session_is_404(self):
        client, sessions, csrf = _send_client()
        r = client.post("/assistant/agent/sessions/assistant-agent--claude--deadbeef/send",
                         json={"text": "hi"}, headers={"X-CSRF-Token": csrf})
        self.assertEqual(r.status_code, 404)
        self.assertEqual(sessions.sent, [])

    def test_send_rejects_oversized_text(self):
        client, sessions, csrf = _send_client()
        r = client.post(f"/assistant/agent/sessions/{SEND_NAME}/send",
                         json={"text": "é" * (32 * 1024 + 1)}, headers={"X-CSRF-Token": csrf})
        self.assertEqual(r.status_code, 413)
        self.assertEqual(sessions.sent, [])

    def test_send_rejects_request_over_1mib_with_no_app_max_content_length(self):
        # The test app (built by _client()) sets no Flask MAX_CONTENT_LENGTH:
        # the cap below comes solely from the route's own content_length check.
        client, sessions, csrf = _send_client()
        r = client.post(f"/assistant/agent/sessions/{SEND_NAME}/send",
                         json={"text": "x" * (1024 * 1024 + 100)}, headers={"X-CSRF-Token": csrf})
        self.assertEqual(r.status_code, 413)
        self.assertEqual(sessions.sent, [])

    def test_send_failure_is_500(self):
        client, sessions, csrf = _send_client()
        sessions.send_error = subprocess.CalledProcessError(1, ["agent-send"])
        r = client.post(f"/assistant/agent/sessions/{SEND_NAME}/send",
                         json={"text": "hi"}, headers={"X-CSRF-Token": csrf})
        self.assertEqual(r.status_code, 500)

    def test_send_timeout_is_500(self):
        client, sessions, csrf = _send_client()
        sessions.send_error = subprocess.TimeoutExpired(["agent-send"], 10)
        r = client.post(f"/assistant/agent/sessions/{SEND_NAME}/send",
                         json={"text": "hi"}, headers={"X-CSRF-Token": csrf})
        self.assertEqual(r.status_code, 500)


class ExplorationRouteTest(unittest.TestCase):
    def test_fork_auth_csrf_and_success(self):
        client, sessions = _client()
        url = f"/assistant/agent/sessions/{SEND_NAME}/fork"
        with mock.patch.object(sessions, "fork", create=True, return_value="child") as fork:
            self.assertEqual(client.post(url, json={"topic": "Costs"}).status_code, 401)
            csrf = client.post("/assistant/agent/login", json={"password": "pw"}).get_json()["csrf"]
            self.assertEqual(client.post(url, json={"topic": "Costs"}).status_code, 403)
            fork.assert_not_called()
            response = client.post(url, json={"topic": "Costs"}, headers={"X-CSRF-Token": csrf})
            self.assertEqual(response.get_json(), {"name": "child"})
            fork.assert_called_once_with(SEND_NAME, "Costs")

    def test_fork_errors_never_report_success(self):
        client, sessions, csrf = _send_client()
        url = f"/assistant/agent/sessions/{SEND_NAME}/fork"
        for error, status in [(ValueError("invalid"), 400), (FileNotFoundError("gone"), 404),
                              (RuntimeError("not ready"), 409), (OSError("failed"), 500)]:
            with mock.patch.object(sessions, "fork", create=True, side_effect=error):
                response = client.post(url, json={"topic": "Costs"}, headers={"X-CSRF-Token": csrf})
                self.assertEqual(response.status_code, status)
                self.assertIn("error", response.get_json())

    def test_keep_requires_csrf(self):
        client, sessions, csrf = _send_client()
        url = f"/assistant/agent/sessions/{SEND_NAME}/keep"
        with mock.patch.object(sessions, "keep", create=True) as keep:
            self.assertEqual(client.post(url).status_code, 403)
            keep.assert_not_called()
            self.assertEqual(client.post(url, headers={"X-CSRF-Token": csrf}).status_code, 204)
            keep.assert_called_once_with(SEND_NAME)


class AgentComposerStaticTest(unittest.TestCase):
    def test_served_with_js_content(self):
        # Mirrors assistant_ui.py's custom_static route: the shared composer is
        # installed (symlinked, for now) at assistant_ui/static/agent_composer.js,
        # which is the default Flask static_folder next to assistant_ui.py.
        static_dir = os.path.join(os.path.dirname(__file__), "..", "static")
        app = Flask(__name__, static_folder=static_dir)

        @app.route("/assistant/static/<path:filename>")
        def custom_static(filename):
            return app.send_static_file(filename)

        client = app.test_client()
        r = client.get("/assistant/static/agent_composer.js")
        self.assertEqual(r.status_code, 200)
        self.assertIn(b"AgentComposer", r.data)
        r = client.get("/assistant/static/agent_terminal.js")
        self.assertEqual(r.status_code, 200)
        self.assertIn(b"window.AgentTerminal = ", r.data)
        r = client.get("/assistant/static/agent_secret.js")
        self.assertEqual(r.status_code, 200)
        self.assertIn(b"window.AgentSecret = ", r.data)


if __name__ == "__main__":
    unittest.main()
