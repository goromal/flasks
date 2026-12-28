"""Repo-rooted agent sessions for the Assistant UI.

Ported from budget_ui's companion, with one difference: every session runs in the
same fixed checkout (second-brain) instead of a throwaway dir, so spawning creates
no directories and killing a session never touches files. The session command
(anixpkgs agent-companion.nix) clones/pulls the repo before launching the agent.
A single shared password (Agent UI's secrets file) gates the API, and writes need
the HMAC-derived CSRF token. ttyd + nginx (anixpkgs) serve the terminal itself.
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import subprocess

from flask import Blueprint, Response, abort, jsonify, request
from werkzeug.security import check_password_hash

SOCKET = "assistant-agent"
COOKIE = "assistant_agent_session"
SAFE_AGENT = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_-]*$")
TITLE_MAX = 80
SESSION_RE = re.compile(
    r"^assistant-agent--(?P<agent>[A-Za-z0-9_][A-Za-z0-9_-]*)--(?P<id>[0-9a-f]{8})$"
)
MAX_SEND_BYTES = 64 * 1024
# The send route's own request-size cap: scoped here (not a global Flask
# MAX_CONTENT_LENGTH) so it doesn't also clamp unrelated routes like the CSV
# upload.
MAX_SEND_REQUEST_BYTES = 1 << 20
AGENT_ID_RE = re.compile(r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$")


def load_secrets(path):
    with open(os.path.expanduser(path), encoding="utf-8") as handle:
        data = json.load(handle)
    if not data.get("secret_key") or not data.get("password_hash"):
        raise ValueError(f"agent secrets file {path} missing secret_key/password_hash")
    return data["secret_key"].encode(), data["password_hash"]


class AgentAuth:
    def __init__(self, secret_key, password_hash):
        self.password_hash = password_hash
        self.csrf_token = hmac.new(secret_key, b"csrf", hashlib.sha256).hexdigest()
        self.cookie_value = hmac.new(secret_key, b"authenticated", hashlib.sha256).hexdigest()

    def check_password(self, password):
        return bool(password) and check_password_hash(self.password_hash, password)

    def is_authenticated(self, cookie):
        return bool(cookie) and hmac.compare_digest(cookie, self.cookie_value)


class RepoSessions:
    def __init__(self, agents, repo_dir, tmux_bin="tmux", config=None,
                 session_command="assistant-agent-session", send_command="agent-send"):
        self.agents = tuple(a for a in agents if SAFE_AGENT.fullmatch(a))
        self.repo_dir = os.path.abspath(os.path.expanduser(repo_dir))
        self.tmux_bin = tmux_bin
        self.config = config
        self.session_command = session_command
        self.send_command = send_command

    def _base(self):
        return [self.tmux_bin, "-L", SOCKET]

    def list(self):
        try:
            result = subprocess.run(
                self._base() + [
                    "list-sessions", "-F",
                    "#{session_name}\t#{session_created}\t#{session_attached}\t#{@title}"
                    "\t#{@parent}\t#{@fork_state}",
                ],
                check=False, capture_output=True, text=True, timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            return []
        if result.returncode != 0:
            return []
        rows = []
        for line in result.stdout.splitlines():
            parts = line.split("\t")
            try:
                name, created, attached = parts[:3]
                created_i, attached_i = int(created), int(attached)
            except ValueError:
                continue
            title = parts[3] if len(parts) > 3 else ""
            parent = parts[4] if len(parts) > 4 else ""
            fork_state = parts[5] if len(parts) > 5 else ""
            match = SESSION_RE.fullmatch(name)
            if not match or match.group("agent") not in self.agents:
                continue
            rows.append({"name": name, "agent": match.group("agent"),
                         "created": created_i, "attached": attached_i, "title": title,
                         "parent": parent, "fork_state": fork_state})
        return sorted(rows, key=lambda r: r["created"], reverse=True)

    def spawn(self, agent, fork_id=None, parent=None, topic=None):
        if agent not in self.agents:
            raise ValueError("unconfigured agent")
        name = f"{SOCKET}--{agent}--{secrets.token_hex(4)}"
        command = self._base()
        if self.config:
            command += ["-f", self.config]
        command += ["new-session", "-d", "-s", name]
        if fork_id:
            prompt = (
                "This is a side exploration of the inherited conversation. Focus on the topic "
                "below; do not continue unrelated tasks from the parent. Discuss and explain "
                "by default; only change files or take external actions if I explicitly ask "
                "in this exploration. Topic:\n\n" + topic
            )
            command += ["-e", "AGENT_FORK_ID=" + fork_id,
                        "-e", tmux_arg("AGENT_FORK_PROMPT=" + prompt),
                        "-e", "AGENT_FORK_PARENT=" + parent,
                        "-e", tmux_arg("AGENT_FORK_TITLE=" + clean_title(topic))]
        command += [self.session_command, self.repo_dir, agent]
        subprocess.run(command, check=True, timeout=10)
        return name

    def fork(self, name, topic):
        self._check_name(name)
        if not isinstance(topic, str) or not topic.strip() or len(topic.encode("utf-8")) > 8192:
            raise ValueError("Enter a topic of at most 8 KiB.")
        source = next((s for s in self.list() if s["name"] == name), None)
        if source is None:
            raise FileNotFoundError("The parent conversation has ended.")
        if source.get("parent") or source.get("fork_state") == "starting":
            raise ValueError("Start explorations from the main conversation.")
        path = os.path.expanduser(f"~/.local/state/agent-sessions/{SOCKET}/{name}.json")
        try:
            with open(path, encoding="utf-8") as handle:
                record = json.load(handle)
        except (OSError, ValueError):
            raise RuntimeError("The conversation ID is not available yet. Try again shortly.")
        agent_id = record.get("agent_id", "")
        if (record.get("name") != name or record.get("agent") != source["agent"]
                or not isinstance(agent_id, str) or not AGENT_ID_RE.fullmatch(agent_id)):
            raise RuntimeError("The conversation ID is not available yet. Try again shortly.")
        return self.spawn(source["agent"], agent_id, name, topic.strip())

    def keep(self, name):
        self._check_name(name)
        subprocess.run(self._base() + ["set-option", "-u", "-t", name, "@parent"],
                       check=True, timeout=10)

    def _check_name(self, name):
        match = SESSION_RE.fullmatch(name)
        if not match or match.group("agent") not in self.agents:
            raise ValueError("invalid session name")

    def rename(self, name, title):
        """Store a display title as a tmux user option, so it lives exactly as long as
        the session. An empty title clears it (the UI falls back to agent + id)."""
        self._check_name(name)
        title = clean_title(title)
        command = self._base() + ["set-option", "-t", name]
        command += ["@title", tmux_arg(title)] if title else ["-u", "@title"]
        subprocess.run(command, check=True, timeout=10)
        return title

    def send(self, name, text):
        """Type text into the session as one bracketed paste, then Enter (via
        anixpkgs' agent-send, shared with Agent UI)."""
        self._check_name(name)
        subprocess.run(
            [self.send_command, "-L", SOCKET, name],
            input=text, encoding="utf-8", check=True, timeout=10,
        )

    def kill(self, name):
        self._check_name(name)
        # The checkout is shared and durable: never remove anything here.
        subprocess.run(self._base() + ["kill-session", "-t", name], check=False, timeout=10)
        forget_restore_record(SOCKET, name)


def forget_restore_record(socket, name):
    """Drop the record anixpkgs' agent-session-run keeps so a reboot can bring
    the session back (~/.local/state/agent-sessions/<socket>/<name>.json): a
    session the user killed must stay dead."""
    path = os.path.join(
        os.path.expanduser("~"), ".local", "state", "agent-sessions", socket, f"{name}.json"
    )
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


def tmux_arg(text):
    """tmux reads a trailing ";" on any argument as a command separator."""
    return text[:-1] + "\\;" if text.endswith(";") else text


def clean_title(title):
    """Collapse whitespace (tabs/newlines would break list parsing) and drop control chars."""
    title = "".join(ch for ch in str(title) if ch.isprintable() or ch.isspace())
    return " ".join(title.split())[:TITLE_MAX]


def repo_status(repo_dir, git_bin="git"):
    """Local view of the checkout (no fetch): branch, ahead/behind upstream, dirty count."""
    if not os.path.isdir(os.path.join(repo_dir, ".git")):
        return {"present": False}

    def git(*args):
        return subprocess.run([git_bin, "-C", repo_dir, *args], check=False,
                              capture_output=True, text=True, timeout=10)

    try:
        status = git("status", "--porcelain=v2", "--branch")
        last = git("log", "-1", "--format=%h%x09%s%x09%cr")
    except (OSError, subprocess.SubprocessError):
        return {"present": True, "error": "git failed"}
    if status.returncode != 0:
        return {"present": True, "error": status.stdout.strip() or "git status failed"}
    out = {"present": True, "branch": None, "upstream": False,
           "ahead": None, "behind": None, "dirty": 0, "last": None}
    for line in status.stdout.splitlines():
        if line.startswith("# branch.head "):
            out["branch"] = line.split(" ", 2)[2]
        elif line.startswith("# branch.upstream "):
            out["upstream"] = True
        elif line.startswith("# branch.ab "):
            ahead, behind = line.split(" ")[2:4]
            out["ahead"], out["behind"] = int(ahead), -int(behind)
        elif line and not line.startswith("#"):
            out["dirty"] += 1
    if out["upstream"] and out["ahead"] is None:
        out["ahead"] = out["behind"] = 0
    if last.returncode == 0 and last.stdout.strip():
        short, subject, when = (last.stdout.rstrip("\n").split("\t") + ["", ""])[:3]
        out["last"] = {"hash": short, "subject": subject, "when": when}
    return out


def create_agent_blueprint(auth, sessions, url_prefix, cookie_path, status,
                           secure_cookie=True):
    bp = Blueprint("assistant_agent", __name__, url_prefix=url_prefix)

    def require_auth():
        if not auth.is_authenticated(request.cookies.get(COOKIE)):
            abort(401)

    def require_csrf():
        if not hmac.compare_digest(request.headers.get("X-CSRF-Token", ""), auth.csrf_token):
            abort(403)

    @bp.post("/login")
    def login():
        body = request.get_json(silent=True) or {}
        if not auth.check_password(str(body.get("password", ""))):
            abort(401)
        response = jsonify({"csrf": auth.csrf_token, "agents": list(sessions.agents)})
        response.set_cookie(COOKIE, auth.cookie_value, httponly=True, secure=secure_cookie,
                            samesite="Strict", path=cookie_path)
        return response

    @bp.get("/auth-check")
    def auth_check():
        require_auth()
        return Response(status=204)

    @bp.get("/config")
    def config():
        require_auth()
        return jsonify({"agents": list(sessions.agents), "csrf": auth.csrf_token})

    @bp.get("/status")
    def repo():
        require_auth()
        return jsonify(status())

    @bp.get("/sessions")
    def list_sessions():
        require_auth()
        return jsonify(sessions.list())

    @bp.post("/sessions")
    def spawn_session():
        require_auth()
        require_csrf()
        body = request.get_json(silent=True) or {}
        try:
            name = sessions.spawn(str(body.get("agent", "")))
        except ValueError:
            abort(400)
        return jsonify({"name": name})

    @bp.put("/sessions/<name>/title")
    def rename_session(name):
        require_auth()
        require_csrf()
        body = request.get_json(silent=True) or {}
        try:
            title = sessions.rename(name, body.get("title", ""))
        except ValueError:
            abort(400)
        except (OSError, subprocess.SubprocessError):
            abort(404)
        return jsonify({"title": title})

    @bp.post("/sessions/<name>/fork")
    def fork_session(name):
        require_auth()
        require_csrf()
        if (request.content_length or 0) > MAX_SEND_REQUEST_BYTES:
            abort(413)
        body = request.get_json(silent=True)
        try:
            child = sessions.fork(name, body.get("topic") if isinstance(body, dict) else None)
        except ValueError as error:
            return jsonify({"error": str(error)}), 400
        except FileNotFoundError as error:
            return jsonify({"error": str(error)}), 404
        except RuntimeError as error:
            return jsonify({"error": str(error)}), 409
        except (OSError, subprocess.SubprocessError):
            return jsonify({"error": "Could not start the exploration."}), 500
        return jsonify({"name": child})

    @bp.post("/sessions/<name>/keep")
    def keep_session(name):
        require_auth()
        require_csrf()
        try:
            sessions.keep(name)
        except ValueError:
            abort(400)
        except (OSError, subprocess.SubprocessError):
            abort(404)
        return Response(status=204)

    @bp.delete("/sessions/<name>")
    def kill_session(name):
        require_auth()
        require_csrf()
        try:
            sessions.kill(name)
        except ValueError:
            abort(400)
        return Response(status=204)

    @bp.post("/sessions/<name>/send")
    def send_to_session(name):
        require_auth()
        require_csrf()
        if (request.content_length or 0) > MAX_SEND_REQUEST_BYTES:
            abort(413)
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            body = {}
        text = body.get("text", "")
        if not isinstance(text, str):
            text = ""
        text = text.replace("\r\n", "\n")
        match = SESSION_RE.fullmatch(name)
        if not match or match.group("agent") not in sessions.agents:
            abort(400)
        if not any(row["name"] == name for row in sessions.list()):
            abort(404)
        if len(text.encode("utf-8")) > MAX_SEND_BYTES:
            abort(413)
        try:
            sessions.send(name, text)
        except (ValueError, OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
            abort(500)
        return Response(status=204)

    return bp
