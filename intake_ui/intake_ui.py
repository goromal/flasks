import argparse
import json
import os
import socket
import threading
import time
from email.mime.text import MIMEText
from email.utils import formatdate
from pathlib import Path

from flask import Flask, Blueprint, request, render_template

MAILDIR_PATH = "/var/mail/goromail"
DRAFT_PATH = "~/.local/state/intake_ui/draft.json"
DRAFT_FIELDS = ("msg", "prefix", "journal_date", "action")


def _write_to_maildir(text, maildir_path):
    new_dir = Path(maildir_path) / "new"
    new_dir.mkdir(parents=True, exist_ok=True)
    msg = MIMEText(text, "plain", "utf-8")
    msg["From"] = "andrew@localhost"
    msg["To"] = "goromail@localhost"
    msg["Subject"] = "Intake UI"
    msg["Date"] = formatdate()
    filename = f"{int(time.time())}.{os.getpid()}.{socket.gethostname()}"
    (new_dir / filename).write_bytes(msg.as_bytes())


def _load_categories(csv_path):
    categories = []
    try:
        with open(csv_path, "r") as f:
            for line in f:
                parts = line.strip().split(",", 1)
                if len(parts) == 2 and parts[0].strip():
                    categories.append(parts[0].strip())
    except FileNotFoundError:
        pass
    # The CSV is grouped by Notion page, which is meaningless to someone
    # scanning the dropdown; sort so keywords are findable by name.
    return sorted(categories, key=str.casefold)


# The draft lives on the server, not in the browser, so an in-progress message
# survives a dropped connection, a closed tab, or switching to another browser.
# One draft is shared by every client. "rev" is bumped on every write; a save
# must name the rev it was edited from, so a stale tab can't silently clobber
# newer work saved from somewhere else.
def _read_draft(draft_path):
    try:
        with open(draft_path, "r") as f:
            draft = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"rev": 0}
    return draft if isinstance(draft, dict) else {"rev": 0}


def _write_draft(draft_path, draft):
    path = Path(draft_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(draft))
    os.replace(tmp, path)


def create_app(subdomain="", maildir=None, categories_csv=None, draft_file=None):
    _maildir = maildir or MAILDIR_PATH
    _categories_csv = os.path.expanduser(
        categories_csv or "~/configs/goromail-categories.csv"
    )
    _draft_file = os.path.expanduser(draft_file or DRAFT_PATH)
    draft_lock = threading.Lock()

    app = Flask(__name__)
    bp = Blueprint("intake", __name__, url_prefix=subdomain)

    @bp.route("/", methods=["GET"])
    def index():
        categories = _load_categories(_categories_csv)
        return render_template("main.html", categories=categories, subdomain=subdomain)

    @bp.route("/submit", methods=["POST"])
    def submit():
        data = request.get_json(silent=True)
        if data is None:
            return {"error": "Invalid JSON"}, 400
        text = (data.get("text") or "").strip()
        if not text:
            return {"error": "text is required"}, 400
        try:
            _write_to_maildir(text, _maildir)
        except Exception as e:
            return {"error": str(e)}, 500
        # The message is safely queued, so the draft it came from is spent.
        # Clearing it here rather than trusting the client means a reload
        # can't resurrect a message that was already sent.
        with draft_lock:
            rev = _read_draft(_draft_file).get("rev", 0)
            try:
                _write_draft(_draft_file, {"rev": rev + 1})
                rev += 1
                cleared = True
            except OSError:
                cleared = False
        return {"ok": True, "rev": rev, "draft_cleared": cleared}

    @bp.route("/draft", methods=["GET"])
    def get_draft():
        with draft_lock:
            return _read_draft(_draft_file)

    # POST rather than PUT so navigator.sendBeacon can flush the draft as the
    # page is closed.
    @bp.route("/draft", methods=["POST"])
    def save_draft():
        data = request.get_json(silent=True, force=True)
        if not isinstance(data, dict):
            return {"error": "Invalid JSON"}, 400
        base_rev = data.get("base_rev")
        if not isinstance(base_rev, int):
            return {"error": "base_rev must be an integer"}, 400
        draft = {k: data[k] for k in DRAFT_FIELDS if k in data}
        with draft_lock:
            current = _read_draft(_draft_file)
            if base_rev != current.get("rev", 0):
                return {"error": "stale", "draft": current}, 409
            draft["rev"] = base_rev + 1
            try:
                _write_draft(_draft_file, draft)
            except OSError as e:
                return {"error": str(e)}, 500
        return {"ok": True, "rev": draft["rev"]}

    @bp.route("/categories", methods=["GET"])
    def categories():
        return {"categories": _load_categories(_categories_csv)}

    app.register_blueprint(bp)
    return app


def run():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=6161)
    parser.add_argument("--subdomain", type=str, default="/intake")
    parser.add_argument("--maildir", type=str, default=MAILDIR_PATH)
    parser.add_argument(
        "--categories-csv", type=str, default="~/configs/goromail-categories.csv"
    )
    parser.add_argument("--draft-file", type=str, default=DRAFT_PATH)
    args = parser.parse_args()

    app = create_app(
        subdomain=args.subdomain,
        maildir=args.maildir,
        categories_csv=args.categories_csv,
        draft_file=args.draft_file,
    )
    app.secret_key = os.urandom(24)
    app.run(host="0.0.0.0", port=args.port, debug=False)


if __name__ == "__main__":
    run()
