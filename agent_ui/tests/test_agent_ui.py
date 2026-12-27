import json
import os
import subprocess
import sys

import pytest
from werkzeug.security import generate_password_hash

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from agent_ui import WorkspaceCommandError, create_app, parse_devrc

TEST_PASSWORD = "test-password"


class FakeSessions:
    def __init__(self):
        self.active = []
        self.started = []
        self.interrupted = []
        self.terminated = []
        self.renamed = []
        self.sent = []
        self.send_error = None

    def list(self, configured_workspaces, allowed_agents):
        workspaces = {workspace["name"] for workspace in configured_workspaces}
        return [
            dict(s, orphaned=s.get("orphaned", s["workspace"] not in workspaces
                                   or s["agent"] not in allowed_agents))
            for s in self.active
        ]

    def start(self, workspace, agent, label=""):
        self.started.append((workspace, agent))
        self.renamed.append(label)
        name = f"agent-ui-{workspace}--{agent}--0123abcd"
        self.active.append(
            {
                "name": name,
                "workspace": workspace,
                "agent": agent,
                "created": 1,
                "attached": 0,
                "label": label,
            }
        )
        return name

    def rename(self, name, label):
        self.renamed.append(label)
        for session in self.active:
            if session["name"] == name:
                session["label"] = label

    def interrupt(self, name):
        self.interrupted.append(name)

    def terminate(self, name):
        self.terminated.append(name)

    def send(self, name, text):
        if self.send_error:
            raise self.send_error
        self.sent.append((name, text))


class FakeWorkspaces:
    def __init__(self):
        self.actions = []

    def list(self):
        return [
            {
                "name": "ui",
                "sources": ["anixpkgs", "flasks"],
                "root": "/dev/ui",
                "exists": True,
            },
            {
                "name": "tasking",
                "sources": ["anixpkgs", "task-tools"],
                "root": "/dev/tasking",
                "exists": True,
            },
        ]

    def status(self, workspace):
        return {
            "name": workspace,
            "root": f"/dev/{workspace}",
            "sources": ["anixpkgs", "flasks"],
            "scripts": ["helper"],
            "repositories": [
                {
                    "name": "anixpkgs",
                    "path": f"/dev/{workspace}/sources/anixpkgs",
                    "present": True,
                    "configured": True,
                    "branch": "dev/example",
                    "head": "0123abcdef",
                    "clean": True,
                    "upstream": "origin/dev/example",
                    "ahead": 1,
                    "behind": 0,
                    "local": True,
                    "saved_branch": "dev/example",
                    "remote": "git@example/anixpkgs",
                }
            ],
        }

    def run(self, action, *args):
        self.actions.append((action, *args))
        return {"message": f"ran {action}"}


@pytest.fixture
def configured_app(tmp_path):
    devrc = tmp_path / "devrc"
    devrc.write_text(
        "dev_dir = ~/dev\n"
        "ui = anixpkgs flasks\n"
        "tasking = anixpkgs task-tools\n"
        "[anixpkgs] = git@example/repo\n"
        "<helper> = scripts/helper\n",
        encoding="utf-8",
    )
    secrets_file = tmp_path / "secrets.json"
    secrets_file.write_text(
        json.dumps(
            {
                "secret_key": "test-secret-key",
                "password_hash": generate_password_hash(TEST_PASSWORD),
            }
        ),
        encoding="utf-8",
    )
    manager = FakeSessions()
    workspace_manager = FakeWorkspaces()
    app = create_app(
        subdomain="/agents",
        devrc=str(devrc),
        agents=("claude", "codex"),
        secrets_file=str(secrets_file),
        secure_cookie=False,
        session_manager=manager,
        workspace_manager=workspace_manager,
    )
    app.config.update(TESTING=True)
    return app, manager, workspace_manager


def login(client, password=TEST_PASSWORD):
    return client.post("/agents/login", data={"password": password})


def csrf(client):
    response = client.get("/agents/")
    marker = b'name="_csrf" value="'
    return response.data.split(marker, 1)[1].split(b'"', 1)[0].decode()


def test_parse_devrc_returns_only_workspaces(tmp_path):
    devrc = tmp_path / "devrc"
    devrc.write_text(
        "dev_dir = /srv/dev\n"
        "data_dir = /srv/data\n"
        "alpha = one two\n"
        "[one] = git@example/one\n"
        "<script> = path/to/script\n"
        "unsafe/name = repo\n"
        "# ignored = repo\n",
        encoding="utf-8",
    )

    assert parse_devrc(devrc) == [
        {"name": "alpha", "sources": ["one", "two"], "root": "/srv/dev/alpha"}
    ]


def test_index_requires_login(configured_app):
    app, _, _ = configured_app
    response = app.test_client().get("/agents/")
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/agents/login")


def test_login_rejects_wrong_password(configured_app):
    app, _, _ = configured_app
    response = login(app.test_client(), "wrong")
    assert response.status_code == 401
    assert b"Invalid password" in response.data


def test_login_lists_workspaces_and_agents(configured_app):
    app, _, _ = configured_app
    client = app.test_client()
    assert login(client).status_code == 302
    response = client.get("/agents/")
    assert response.status_code == 200
    assert b"ui" in response.data
    assert b"tasking" in response.data
    assert b"claude" in response.data
    assert b"codex" in response.data


def test_auth_check_works_for_nginx_subrequest(configured_app):
    app, _, _ = configured_app
    client = app.test_client()
    assert client.get("/agents/auth-check").status_code == 401
    login(client)
    assert client.get("/agents/auth-check").status_code == 204


def test_start_session_redirects_to_terminal(configured_app):
    app, manager, _ = configured_app
    client = app.test_client()
    login(client)
    response = client.post(
        "/agents/sessions",
        data={"_csrf": csrf(client), "workspace": "ui", "agent": "codex"},
    )
    assert response.status_code == 302
    assert response.headers["Location"].endswith(
        "/agents/sessions/agent-ui-ui--codex--0123abcd/terminal"
    )
    assert manager.started == [("ui", "codex")]
    assert manager.renamed == [""]


def test_launch_form_syncs_saved_branches_by_default(configured_app):
    app, _, _ = configured_app
    client = app.test_client()
    login(client)
    page = client.get("/agents/").data
    assert b'<input type="checkbox" name="sync" value="1" checked>' in page


def test_start_session_syncs_saved_branches_first(configured_app):
    app, manager, workspace_manager = configured_app
    status = workspace_manager.status
    workspace_manager.status = lambda workspace: dict(
        status(workspace),
        repositories=status(workspace)["repositories"] + [
            {"name": "flasks", "present": True, "saved_branch": ""},
            {"name": "gone", "present": False, "saved_branch": "dev/x"},
        ],
    )
    started_at_sync = []
    run = workspace_manager.run
    workspace_manager.run = lambda *args: (started_at_sync.append(list(manager.started)), run(*args))[1]
    client = app.test_client()
    login(client)
    response = client.post(
        "/agents/sessions",
        data={"_csrf": csrf(client), "workspace": "ui", "agent": "claude", "sync": "1"},
    )
    assert response.headers["Location"].endswith("/terminal")
    assert workspace_manager.actions == [("sync", "ui", "anixpkgs")]
    assert started_at_sync == [[]]
    assert manager.started == [("ui", "claude")]


def test_start_session_without_sync_skips_it(configured_app):
    app, manager, workspace_manager = configured_app
    client = app.test_client()
    login(client)
    client.post(
        "/agents/sessions",
        data={"_csrf": csrf(client), "workspace": "ui", "agent": "claude"},
    )
    assert workspace_manager.actions == []
    assert manager.started == [("ui", "claude")]


def test_failed_sync_does_not_start_session(configured_app):
    app, manager, workspace_manager = configured_app

    def failing_run(action, *args):
        raise WorkspaceCommandError("merge conflict")

    workspace_manager.run = failing_run
    client = app.test_client()
    login(client)
    response = client.post(
        "/agents/sessions",
        data={"_csrf": csrf(client), "workspace": "ui", "agent": "claude", "sync": "1"},
    )
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/agents/")
    assert manager.started == []
    page = client.get("/agents/").data
    assert b"anixpkgs: merge conflict" in page
    assert b"claude was not started" in page


def test_start_session_with_name_shows_it(configured_app):
    app, manager, _ = configured_app
    client = app.test_client()
    login(client)
    client.post(
        "/agents/sessions",
        data={
            "_csrf": csrf(client), "workspace": "ui", "agent": "claude",
            "label": "  Fix\tlogin\x1b  bug  ",
        },
    )
    assert manager.renamed == ["Fix login bug"]
    assert b"Fix login bug" in client.get("/agents/").data
    terminal = client.get("/agents/sessions/agent-ui-ui--claude--0123abcd/terminal")
    assert b"<title>Fix login bug</title>" in terminal.data


def test_rename_session(configured_app):
    app, manager, _ = configured_app
    client = app.test_client()
    login(client)
    token = csrf(client)
    client.post(
        "/agents/sessions", data={"_csrf": token, "workspace": "ui", "agent": "codex"}
    )
    name = "agent-ui-ui--codex--0123abcd"
    response = client.post(
        f"/agents/sessions/{name}/rename", data={"_csrf": token, "label": "x" * 200}
    )
    assert response.status_code == 302
    assert manager.renamed[-1] == "x" * 80
    assert client.post(
        f"/agents/sessions/{name}/rename", data={"label": "nope"}
    ).status_code == 403
    assert client.post(
        "/agents/sessions/agent-ui-ui--codex--deadbeef/rename",
        data={"_csrf": token, "label": "nope"},
    ).status_code == 404


def test_session_controls_do_not_ask_for_confirmation(configured_app):
    app, manager, _ = configured_app
    client = app.test_client()
    login(client)
    manager.start("ui", "claude")
    assert b"confirm(" not in client.get("/agents/").data
    workspace = client.get("/agents/workspaces/ui").data
    assert b"confirm(" not in workspace
    assert b'id="sync-all"' in workspace
    assert b'class="sync-form"' in workspace


@pytest.mark.parametrize(
    ("workspace", "agent"),
    [("unknown", "claude"), ("ui", "shell"), ("../../tmp", "codex")],
)
def test_start_session_rejects_unconfigured_values(configured_app, workspace, agent):
    app, manager, _ = configured_app
    client = app.test_client()
    login(client)
    response = client.post(
        "/agents/sessions",
        data={"_csrf": csrf(client), "workspace": workspace, "agent": agent},
    )
    assert response.status_code == 400
    assert manager.started == []


def test_mutations_require_csrf(configured_app):
    app, manager, _ = configured_app
    client = app.test_client()
    login(client)
    response = client.post(
        "/agents/sessions", data={"workspace": "ui", "agent": "claude"}
    )
    assert response.status_code == 403
    assert manager.started == []


def test_existing_session_actions(configured_app):
    app, manager, _ = configured_app
    name = "agent-ui-ui--claude--0123abcd"
    manager.active = [
        {
            "name": name,
            "workspace": "ui",
            "agent": "claude",
            "created": 1,
            "attached": 0,
        }
    ]
    client = app.test_client()
    login(client)
    csrf_token = csrf(client)

    assert (
        client.post(
            f"/agents/sessions/{name}/interrupt", data={"_csrf": csrf_token}
        ).status_code
        == 302
    )
    assert (
        client.post(
            f"/agents/sessions/{name}/terminate", data={"_csrf": csrf_token}
        ).status_code
        == 302
    )
    assert manager.interrupted == [name]
    assert manager.terminated == [name]


def test_unknown_session_cannot_be_controlled(configured_app):
    app, manager, _ = configured_app
    client = app.test_client()
    login(client)
    response = client.post(
        "/agents/sessions/agent-ui-ui--claude--deadbeef/terminate",
        data={"_csrf": csrf(client)},
    )
    assert response.status_code == 404
    assert manager.terminated == []


def test_workspace_pages_show_status(configured_app):
    app, _, _ = configured_app
    client = app.test_client()
    login(client)

    listing = client.get("/agents/workspaces/")
    assert listing.status_code == 200
    assert b"tasking" in listing.data

    detail = client.get("/agents/workspaces/ui")
    assert detail.status_code == 200
    assert b"dev/example" in detail.data
    assert b"helper" in detail.data
    assert b"not in devrc" not in detail.data


def test_workspace_page_flags_repository_missing_from_devrc(configured_app):
    app, _, workspaces = configured_app
    client = app.test_client()
    login(client)
    status = workspaces.status("ui")
    status["repositories"][0]["configured"] = False
    workspaces.status = lambda workspace: status
    assert b"not in devrc" in client.get("/agents/workspaces/ui").data


def test_workspace_action_invokes_devshellctl(configured_app):
    app, _, workspaces = configured_app
    client = app.test_client()
    login(client)
    response = client.post(
        "/agents/workspaces/ui/actions",
        data={
            "_csrf": csrf(client),
            "action": "branch-create",
            "repository": "anixpkgs",
            "branch": "dev/new",
        },
    )
    assert response.status_code == 302
    assert workspaces.actions == [("branch-create", "ui", "anixpkgs", "dev/new")]


def test_workspace_nuke_passes_branch_through(configured_app):
    app, _, workspaces = configured_app
    client = app.test_client()
    login(client)
    response = client.post(
        "/agents/workspaces/ui/actions",
        data={
            "_csrf": csrf(client),
            "action": "nuke",
            "repository": "anixpkgs",
            "branch": "",
        },
    )
    assert response.status_code == 302
    assert workspaces.actions == [("nuke", "ui", "anixpkgs", "")]


def test_workspace_action_returns_json_for_background_requests(configured_app):
    app, _, workspaces = configured_app
    client = app.test_client()
    login(client)
    response = client.post(
        "/agents/workspaces/ui/actions",
        data={
            "_csrf": csrf(client),
            "action": "checkout",
            "repository": "anixpkgs",
            "branch": "dev/new",
        },
        headers={"Accept": "application/json"},
    )
    assert response.status_code == 200
    assert response.get_json() == {"ok": True, "message": "ran checkout"}
    assert workspaces.actions == [("checkout", "ui", "anixpkgs", "dev/new")]
    # The result was returned directly, not left behind as a flash message.
    assert b"ran checkout" not in client.get("/agents/workspaces/ui").data


def test_workspace_action_json_reports_failures(configured_app):
    app, _, workspaces = configured_app

    def fail(action, *args):
        raise WorkspaceCommandError("clone failed")

    workspaces.run = fail
    client = app.test_client()
    login(client)
    response = client.post(
        "/agents/workspaces/ui/actions",
        data={"_csrf": csrf(client), "action": "sync", "repository": "anixpkgs"},
        headers={"Accept": "application/json"},
    )
    assert response.status_code == 502
    assert response.get_json() == {"ok": False, "message": "clone failed"}


def test_workspace_page_marks_repos_for_background_actions(configured_app):
    app, _, _ = configured_app
    client = app.test_client()
    login(client)
    detail = client.get("/agents/workspaces/ui").data
    assert b'data-repo="anixpkgs"' in detail
    assert b'class="spinner"' in detail


def test_dirty_repository_keeps_actions_enabled(configured_app):
    app, _, workspaces = configured_app
    dirty = workspaces.status("ui")
    dirty["repositories"][0]["clean"] = False
    workspaces.status = lambda workspace: dirty
    client = app.test_client()
    login(client)

    response = client.get("/agents/workspaces/ui")

    assert response.status_code == 200
    assert b" disabled>" not in response.data  # no grayed-out button markup
    assert b'value="nuke"' in response.data


def test_workspace_actions_require_known_workspace_and_csrf(configured_app):
    app, _, workspaces = configured_app
    client = app.test_client()
    login(client)
    assert (
        client.post(
            "/agents/workspaces/ui/actions",
            data={"action": "push", "repository": "anixpkgs"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/agents/workspaces/unknown/actions",
            data={"_csrf": csrf(client), "action": "push", "repository": "anixpkgs"},
        ).status_code
        == 404
    )
    assert workspaces.actions == []


def test_workspace_shell_uses_persistent_terminal(configured_app):
    app, sessions, _ = configured_app
    client = app.test_client()
    login(client)
    response = client.post("/agents/workspaces/ui/shell", data={"_csrf": csrf(client)})
    assert response.status_code == 302
    assert response.headers["Location"].endswith(
        "/agents/sessions/agent-ui-ui--shell--0123abcd/terminal"
    )
    assert sessions.started == [("ui", "shell")]


def test_terminal_page_has_agents_navigation_and_embeds_ttyd(configured_app):
    app, sessions, _ = configured_app
    client = app.test_client()
    login(client)
    name = sessions.start("ui", "claude")
    token = csrf(client)

    response = client.get(f"/agents/sessions/{name}/terminal")

    assert response.status_code == 200
    assert b'class="agents-link" href="/agents/"' in response.data
    assert f"/agents/terminal/?arg={name}".encode() in response.data
    # Key bar + touch controls come from the inlined shared agent_terminal.js.
    assert b"window.AgentTerminal = " in response.data
    assert b'AgentTerminal.mount(document.getElementById("term")' in response.data
    for label in (b"'Select'", b"'Copy'", b"'Open URL'", b"'Paste'", b"'Ctrl'", b"'Shift'"):
        assert label in response.data
    assert b"term.select(" in response.data
    assert b"'touchstart'" in response.data
    assert b"term.getSelection()" in response.data
    assert b"term.paste(text)" in response.data
    assert b"startMomentum" in response.data
    assert b"enterCopyMode" not in response.data
    # The controls at the bottom stay above the phone keyboard.
    assert b"AgentTerminal.keepAboveKeyboard(document.body)" in response.data
    assert b'id="composer"' in response.data
    assert b"AgentComposer.mount(" in response.data
    assert b"agent-composer__send" in response.data
    assert f"/agents/sessions/{name}/send".encode() in response.data
    assert b"agent-ui-draft:" in response.data
    assert token.encode() in response.data


@pytest.mark.parametrize("shared", ["agent_composer.js", "agent_terminal.js"])
def test_shared_js_is_safe_for_jinja_include(shared):
    # terminal.html does `{% include "<shared>.js" %}` inside a <script> tag,
    # so Jinja parses the file as a template: it must never contain Jinja
    # delimiters or a literal "</script" that would break the include or let
    # the file's own content terminate the tag early. In the source tree each
    # is a symlink into shared/; packaged builds replace it with a copy, so
    # only the content is checked.
    path = os.path.join(os.path.dirname(__file__), "..", "templates", shared)
    with open(path, encoding="utf-8") as handle:
        content = handle.read()
    for forbidden in ("{{", "{%", "{#", "</script"):
        assert forbidden not in content, forbidden


def test_session_name_accepts_any_configured_agent_shape():
    # The regex must not pin the agent to claude|codex|shell.
    from agent_ui import SESSION_NAME
    assert SESSION_NAME.fullmatch("agent-ui-ui--gemini--0123abcd")
    assert SESSION_NAME.fullmatch("agent-ui-ui--claude--0123abcd")
    # Shape guards still hold: no spaces, no slashes.
    assert not SESSION_NAME.fullmatch("agent-ui-ui--bad agent--0123abcd")
    assert not SESSION_NAME.fullmatch("agent-ui-ui--codex--nothex01")


def test_agents_are_not_hardcoded_to_claude_codex(tmp_path):
    devrc = tmp_path / "devrc"
    devrc.write_text("dev_dir = ~/dev\nui = anixpkgs\n", encoding="utf-8")
    secrets_file = tmp_path / "secrets.json"
    secrets_file.write_text(
        json.dumps({
            "secret_key": "k",
            "password_hash": generate_password_hash(TEST_PASSWORD),
        }),
        encoding="utf-8",
    )
    manager = FakeSessions()
    app = create_app(
        subdomain="/agents", devrc=str(devrc), agents=("gemini",),
        secrets_file=str(secrets_file), secure_cookie=False,
        session_manager=manager, workspace_manager=FakeWorkspaces(),
    )
    app.config.update(TESTING=True)
    client = app.test_client()
    login(client)
    ok = client.post("/agents/sessions",
                     data={"_csrf": csrf(client), "workspace": "ui", "agent": "gemini"})
    assert ok.status_code == 302
    assert manager.started == [("ui", "gemini")]
    # An agent NOT in the configured list is rejected.
    bad = client.post("/agents/sessions",
                      data={"_csrf": csrf(client), "workspace": "ui", "agent": "codex"})
    assert bad.status_code == 400


def test_tmux_socket_and_config_prefix_commands(monkeypatch):
    from agent_ui import TmuxSessions

    calls = []

    class Result:
        returncode = 0
        stdout = ""

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return Result()

    monkeypatch.setattr(subprocess, "run", fake_run)
    sessions = TmuxSessions(
        tmux_bin="tmux", socket="agent-ui", config="/nix/store/x-tmux.conf"
    )
    sessions.list([], ("claude",))
    assert calls[-1][:3] == ["tmux", "-L", "agent-ui"]
    assert "-f" not in calls[-1]

    sessions.start("ui", "claude")
    start_cmd = calls[-1]
    assert start_cmd[:3] == ["tmux", "-L", "agent-ui"]
    assert start_cmd[3:5] == ["-f", "/nix/store/x-tmux.conf"]
    assert "new-session" in start_cmd

    name = "agent-ui-ui--claude--0123abcd"
    sessions.interrupt(name)
    assert calls[-1][:3] == ["tmux", "-L", "agent-ui"]
    assert calls[-1][3] == "send-keys"
    sessions.terminate(name)
    assert calls[-1][:3] == ["tmux", "-L", "agent-ui"]
    assert calls[-1][3] == "kill-session"


def test_tmux_defaults_emit_plain_commands(monkeypatch):
    from agent_ui import TmuxSessions

    calls = []

    class Result:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return Result()

    monkeypatch.setattr(subprocess, "run", fake_run)
    sessions = TmuxSessions(tmux_bin="tmux")

    sessions.list([], ("claude",))
    assert calls[-1] == [
        "tmux", "list-sessions", "-F",
        "#{session_name}\t#{session_created}\t#{session_attached}"
        "\t#{@agent_ui_label}",
    ]

    name = "agent-ui-ui--claude--0123abcd"
    sessions.interrupt(name)
    assert calls[-1] == ["tmux", "send-keys", "-t", name, "C-c"]
    sessions.terminate(name)
    assert calls[-1] == ["tmux", "kill-session", "-t", name]


def test_tmux_labels_are_session_options(monkeypatch):
    from agent_ui import TmuxSessions

    calls = []

    class Result:
        returncode = 0
        stdout = (
            "agent-ui-ui--claude--0123abcd\t5\t1\tFix login\tbug\n"
            "agent-ui-ui--codex--89abcdef\t4\t0\t\n"
        )

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return Result()

    monkeypatch.setattr(subprocess, "run", fake_run)
    sessions = TmuxSessions(tmux_bin="tmux")

    listed = sessions.list([{"name": "ui"}], ("claude", "codex"))
    assert [session["label"] for session in listed] == ["Fix login\tbug", ""]

    name = sessions.start("ui", "claude", "Fix login")
    assert calls[-1] == ["tmux", "set-option", "-t", name, "@agent_ui_label", "Fix login"]
    sessions.start("ui", "claude")
    assert "new-session" in calls[-1]

    sessions.rename(name, "")
    assert calls[-1] == ["tmux", "set-option", "-t", name, "-u", "@agent_ui_label"]
    with pytest.raises(ValueError):
        sessions.rename("not-ours", "x")


def test_workspace_summary_marks_active_sessions(configured_app):
    app, manager, _ = configured_app
    client = app.test_client()
    login(client)
    assert b'class="live"' not in client.get("/agents/workspaces/").data

    manager.start("ui", "claude")
    manager.start("ui", "codex")
    manager.active.append({
        "name": "agent-ui-tasking--shell--0123abcd", "workspace": "tasking",
        "agent": "shell", "created": 1, "attached": 0, "label": "",
    })
    page = client.get("/agents/workspaces/").data.decode()
    ui_card = page.split('href="/agents/workspaces/ui"', 1)[1].split("</a>", 1)[0]
    tasking_card = page.split('href="/agents/workspaces/tasking"', 1)[1].split("</a>", 1)[0]
    assert 'title="2 active sessions"' in ui_card
    # Plain shells count as activity too.
    assert 'title="1 active session"' in tasking_card


def test_workspace_page_shows_repository_without_commits(configured_app):
    app, _, workspace_manager = configured_app
    status = workspace_manager.status

    def unborn(workspace):
        detail = status(workspace)
        detail["repositories"][0].update(head="", upstream=None, clean=False)
        return detail

    workspace_manager.status = unborn
    client = app.test_client()
    login(client)
    response = client.get("/agents/workspaces/ui")
    assert response.status_code == 200
    assert b"no commits" in response.data


def test_unconfigured_workspace_sessions_are_listed_as_orphaned(monkeypatch):
    from agent_ui import TmuxSessions

    class Result:
        returncode = 0
        stdout = (
            "agent-ui-ui--claude--0123abcd\t5\t1\t\n"
            "agent-ui-gone--codex--89abcdef\t4\t0\told work\n"
            "unrelated\t3\t0\t\n"
        )

    monkeypatch.setattr(subprocess, "run", lambda cmd, **kwargs: Result())
    listed = TmuxSessions(tmux_bin="tmux").list([{"name": "ui"}], ("claude", "codex"))
    assert [(s["name"], s["orphaned"]) for s in listed] == [
        ("agent-ui-ui--claude--0123abcd", False),
        ("agent-ui-gone--codex--89abcdef", True),
    ]


def test_orphaned_session_is_shown_and_terminable(configured_app):
    app, manager, _ = configured_app
    name = "agent-ui-gone--codex--0123abcd"
    manager.active = [{
        "name": name, "workspace": "gone", "agent": "codex",
        "created": 1, "attached": 0, "label": "", "orphaned": True,
    }]
    client = app.test_client()
    login(client)
    assert b"no longer configured" in client.get("/agents/").data
    response = client.post(
        f"/agents/sessions/{name}/terminate", data={"_csrf": csrf(client)}
    )
    assert response.status_code == 302
    assert manager.terminated == [name]


def test_terminate_forgets_restore_record(monkeypatch, tmp_path):
    from agent_ui import TmuxSessions

    monkeypatch.setenv("HOME", str(tmp_path))
    name = "agent-ui-ui--claude--0123abcd"
    record = tmp_path / ".local/state/agent-sessions/agent-ui" / f"{name}.json"
    record.parent.mkdir(parents=True)
    record.write_text("{}")
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kwargs: None)
    sessions = TmuxSessions(tmux_bin="tmux", socket="agent-ui")
    sessions.terminate(name)
    assert not record.exists()
    sessions.terminate(name)  # already gone: still fine


SEND_NAME = "agent-ui-ui--claude--0123abcd"


def _send_app(configured_app):
    app, manager, _ = configured_app
    manager.active = [
        {"name": SEND_NAME, "workspace": "ui", "agent": "claude",
         "created": 1, "attached": 0}
    ]
    client = app.test_client()
    login(client)
    return client, manager, csrf(client)


def test_send_pastes_text_into_session(configured_app):
    client, manager, token = _send_app(configured_app)
    response = client.post(
        f"/agents/sessions/{SEND_NAME}/send",
        data={"_csrf": token, "text": "fix it\r\nplease"},
    )
    assert response.status_code == 204
    assert manager.sent == [(SEND_NAME, "fix it\nplease")]


def test_send_empty_text_just_presses_enter(configured_app):
    client, manager, token = _send_app(configured_app)
    response = client.post(
        f"/agents/sessions/{SEND_NAME}/send", data={"_csrf": token, "text": ""}
    )
    assert response.status_code == 204
    assert manager.sent == [(SEND_NAME, "")]


def test_send_requires_csrf(configured_app):
    client, manager, _ = _send_app(configured_app)
    response = client.post(f"/agents/sessions/{SEND_NAME}/send", data={"text": "hi"})
    assert response.status_code == 403
    assert manager.sent == []


def test_send_unknown_session_is_404(configured_app):
    client, manager, token = _send_app(configured_app)
    response = client.post(
        "/agents/sessions/agent-ui-ui--claude--deadbeef/send",
        data={"_csrf": token, "text": "hi"},
    )
    assert response.status_code == 404
    assert manager.sent == []


def test_send_rejects_oversized_text(configured_app):
    client, manager, token = _send_app(configured_app)
    response = client.post(
        f"/agents/sessions/{SEND_NAME}/send",
        data={"_csrf": token, "text": "é" * (32 * 1024 + 1)},
    )
    assert response.status_code == 413
    assert manager.sent == []


def test_send_rejects_request_over_max_content_length(configured_app):
    client, manager, token = _send_app(configured_app)
    response = client.post(
        f"/agents/sessions/{SEND_NAME}/send",
        data={"_csrf": token, "text": "x" * (2 * 1024 * 1024)},
    )
    assert response.status_code == 413
    assert manager.sent == []


def test_send_failure_is_500(configured_app):
    client, manager, token = _send_app(configured_app)
    manager.send_error = subprocess.CalledProcessError(1, ["agent-send"])
    response = client.post(
        f"/agents/sessions/{SEND_NAME}/send", data={"_csrf": token, "text": "hi"}
    )
    assert response.status_code == 500


def test_send_timeout_is_500(configured_app):
    client, manager, token = _send_app(configured_app)
    manager.send_error = subprocess.TimeoutExpired(["agent-send"], 10)
    response = client.post(
        f"/agents/sessions/{SEND_NAME}/send", data={"_csrf": token, "text": "hi"}
    )
    assert response.status_code == 500


def test_send_requires_login(configured_app):
    app, manager, _ = configured_app
    response = app.test_client().post(
        f"/agents/sessions/{SEND_NAME}/send", data={"text": "hi"}
    )
    assert response.status_code == 302
    assert manager.sent == []


def test_tmux_send_pipes_text_to_send_command(monkeypatch):
    from agent_ui import TmuxSessions

    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((list(cmd), kwargs))

    monkeypatch.setattr(subprocess, "run", fake_run)
    TmuxSessions(socket="agent-ui", send_command="/x/agent-send").send(SEND_NAME, "hi")
    assert calls[-1] == (
        ["/x/agent-send", "-L", "agent-ui", SEND_NAME],
        {"input": "hi", "encoding": "utf-8", "check": True, "timeout": 10},
    )

    TmuxSessions(send_command="/x/agent-send").send(SEND_NAME, "")
    assert calls[-1][0] == ["/x/agent-send", "-L", "default", SEND_NAME]

    with pytest.raises(ValueError):
        TmuxSessions().send("not-a-session", "hi")
    assert len(calls) == 2
