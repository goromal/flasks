import hmac
import hashlib
import io
import os
import json
import logging
import sys
import argparse
import threading
import time
import flask
import flask_login
import flask_wtf
from wtforms import StringField, SubmitField
from werkzeug.security import check_password_hash
from random import shuffle
from datetime import timedelta
import cv2
from urllib.parse import quote
from imageops import (
    HEIF_EXTS,
    IMAGE_EXTS,
    open_upright,
)
from fileops import (
    IdentityConflictError,
    delete_subtree,
    files_under_path,
    files_at_path,
    join_stamp_path,
    move_subtree,
    parse_stamped,
    rename_to_path,
    replace_segment,
    split_stamp_path,
    stamp_tree,
    substamp_counts,
    unique_suffixed_name,
    validate_stamp_name,
    validate_stamp_path,
)
from mediaops import edit_and_stamp
from jobs import EditJobs
from views import ViewStore, view_files
import recents

# Video containers the server can surface and edit. MOV (QuickTime) is treated
# like MP4 -- ffmpeg/OpenCV handle either container, and it plays natively in
# Safari (the same browser assumption HEIC already relies on).
VIDEO_EXTS = (".mp4", ".mov")

# Extensions the server can surface and stamp: every editable image plus the
# supported video containers. Uploads are restricted to these so a freshly
# added file actually shows up in the stamping rotation.
UPLOAD_EXTS = IMAGE_EXTS + VIDEO_EXTS


def is_video(filename):
    return filename.lower().endswith(VIDEO_EXTS)


def media_type(filename):
    """Deck type for a stampable file, or None when the server can't show it."""
    lower = filename.lower()
    if lower.endswith(".png"):
        return "PNG"
    if lower.endswith((".jpg", ".jpeg")):
        return "JPG"
    if lower.endswith(".webp"):
        return "WEBP"
    if lower.endswith(HEIF_EXTS):
        return "HEIC"
    if lower.endswith(VIDEO_EXTS):
        return "MP4"
    return None

parser = argparse.ArgumentParser()
parser.add_argument("--port", action="store", type=int, default=5000, help="Port to run the server on")
parser.add_argument("--subdomain", action="store", type=str, default="/", help="Subdomain for a reverse proxy")
parser.add_argument("--data-dir", action="store", type=str, default="", help="Directory containing the stampable elements")
parser.add_argument("--secrets-file", action="store", type=str, required=True, help="Path to JSON file with username, secret_key and password_hash")
parser.add_argument("--state-dir", action="store", type=str, default=os.path.join(os.path.expanduser("~"), ".local", "state", "stampserver"), help="Directory for the persistent edit job queue and saved views")
args = parser.parse_args()


def _load_secrets(path):
    try:
        with open(path) as f:
            data = json.load(f)
    except OSError as e:
        sys.exit(f"stampserver: cannot read secrets file {path}: {e}")
    except json.JSONDecodeError as e:
        sys.exit(f"stampserver: invalid JSON in secrets file {path}: {e}")
    missing = [k for k in ("username", "secret_key", "password_hash") if not data.get(k)]
    if missing:
        sys.exit(f"stampserver: secrets file {path} missing keys: {', '.join(missing)}")
    return data


_secrets = _load_secrets(args.secrets_file)

urlroot = args.subdomain
if urlroot != "/":
    urlroot += "/"
url_for_prefix = args.subdomain.replace("/", "")
if len(url_for_prefix) > 0:
    url_for_prefix += "."

bp = flask.Blueprint("stamp", __name__, url_prefix=args.subdomain)


class SecretField(StringField):
    """Plain text password input that the login page script masks with dots
    (never type="password"), so browsers and password managers never offer to
    save it. Never echoes its value."""

    def _value(self):
        return ""


SECRET_FIELD_ATTRS = {
    "class": "secret",
    "autocomplete": "off",
    "autocapitalize": "off",
    "autocorrect": "off",
    "spellcheck": "false",
    "data-1p-ignore": "true",
    "data-lpignore": "true",
    "data-bwignore": "true",
    "data-form-type": "other",
}


class LoginForm(flask_wtf.FlaskForm):
    username = StringField("Username")
    password = SecretField("Password", render_kw=SECRET_FIELD_ATTRS)
    submit = SubmitField("Submit")

class User(flask_login.UserMixin):
    def check_password(self, password):
        return check_password_hash(_secrets["password_hash"], password)
    def get_id(self):
        return _secrets["username"]

user = User()

PWD = os.getcwd()
if args.data_dir[0] == '/':
    RES_DIR = args.data_dir
else:
    RES_DIR = os.path.join(PWD, args.data_dir)
# Remember where the symlink pointed at startup so the UI can reset back to it.
DEFAULT_TARGET = os.path.realpath(RES_DIR)

# Edits render in the background; every rename in RES_DIR holds FS_LOCK so a
# finishing job never races a request for a file name.
FS_LOCK = threading.RLock()
edit_jobs = EditJobs(os.path.join(args.state_dir, "jobs.json"), FS_LOCK)
view_store = ViewStore(os.path.join(args.state_dir, "views.json"))


def current_datadir():
    """Basename of the directory RES_DIR currently resolves to, read live.

    RES_DIR is a symlink that can be re-pointed out from under this long-lived
    process: the stampserver-setup oneshot resets it to defaultStampables on a
    deploy. Resolving it on every render (instead of caching a value snapshotted
    at import) keeps the displayed directory name matching the true target.
    """
    return os.path.basename(os.path.realpath(RES_DIR))

app = flask.Flask(__name__, static_url_path=args.subdomain, static_folder=RES_DIR)
app.secret_key = _secrets["secret_key"].encode()
# Cookies are shared by every app on the host, so the default name would clash.
app.config["SESSION_COOKIE_NAME"] = "stampserver_session"
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(minutes=20)
login_manager = flask_login.LoginManager()

class StampServer:
    STAMP = "asdfkl;ajsd;lkfj;ljkasdf"
    
    def __init__(self):
        self.reset()
        self.task_type = StampServer.STAMP

    def reset(self):
        self.filelist = []
        self.filedeck = ""

    def load(self):
        if not os.path.isdir(RES_DIR):
            return (False, f"Data directory non-existent or broken: {RES_DIR}")
        if self.task_type != StampServer.STAMP:
            self.reset()
            self.task_type = StampServer.STAMP
        if len(self.filelist) == 0:
            for file in os.listdir(RES_DIR):
                if file.startswith("stamped."):
                    continue
                if file.lower().endswith(".png"):
                    self.filelist.append((file.strip(), "PNG"))
                elif file.lower().endswith((".jpg", ".jpeg")):
                    self.filelist.append((file.strip(), "JPG"))
                elif file.lower().endswith(".webp"):
                    self.filelist.append((file.strip(), "WEBP"))
                elif file.lower().endswith(HEIF_EXTS):
                    self.filelist.append((file.strip(), "HEIC"))
                elif file.lower().endswith(VIDEO_EXTS):
                    self.filelist.append((file.strip(), "MP4"))
            shuffle(self.filelist)
        if len(self.filelist) == 0:
            return (False, f"Data directory devoid of stampable files!")
        return (True, "")

    def load_stamped(self, path):
        """Deck of files stamped with exactly `path` (sub-stamped files live in
        their own child decks)."""
        if not os.path.isdir(RES_DIR):
            return (False, f"Data directory non-existent or broken: {RES_DIR}")
        task = ("restamp", tuple(path))
        if self.task_type != task:
            self.reset()
            self.task_type = task
        if len(self.filelist) == 0:
            for file in files_at_path(os.listdir(RES_DIR), path):
                ftype = media_type(file)
                if ftype:
                    self.filelist.append((file.strip(), ftype))
            shuffle(self.filelist)
        if len(self.filelist) == 0:
            return (False, f"No files left stamped exactly '{join_stamp_path(path)}' (see sub-stamps below).")
        return (True, "")

    def load_view(self, name, paths):
        """Deck of every file at or under any of a saved view's stamp paths."""
        if not os.path.isdir(RES_DIR):
            return (False, f"Data directory non-existent or broken: {RES_DIR}")
        task = ("view", name, tuple(tuple(path) for path in paths))
        if self.task_type != task:
            self.reset()
            self.task_type = task
        if len(self.filelist) == 0:
            for file in view_files(os.listdir(RES_DIR), paths):
                ftype = media_type(file)
                if ftype:
                    self.filelist.append((file.strip(), ftype))
            shuffle(self.filelist)
        if len(self.filelist) == 0:
            return (False, f"No files left in view '{name}'.")
        return (True, "")
    
    def getfile(self):
        for file, ftype in self.filelist:
            self.filedeck = file
            return file, ftype, len(self.filelist)
    
    def getstamps(self):
        """The stamp index tree, each node carrying its restamp `url`."""
        def with_urls(nodes):
            for node in nodes:
                node["url"] = restamp_url(node["path"])
                with_urls(node["children"])
            return nodes
        listing = os.listdir(RES_DIR) if os.path.isdir(RES_DIR) else []
        return with_urls(stamp_tree(listing))

    def stamp(self, path, copy=False):
        if not self.filedeck:
            raise ValueError("The deck was reloaded; please try again.")
        rename_to_path(RES_DIR, self.filedeck, path, copy=copy)
        if not copy:
            self._drop_current()

    def _drop_current(self):
        self.filelist = [t for t in self.filelist if t[0] != self.filedeck]

    def _require_current_at(self, path):
        # The deck is server-global; refuse to rename a file that another tab
        # has already moved away from the page's stamp path.
        if not self.filedeck:
            raise ValueError("The deck was reloaded; please try again.")
        if parse_stamped(self.filedeck)[0] != path:
            raise ValueError(f"{self.filedeck} is no longer stamped '{join_stamp_path(path)}'; reloaded.")

    def skip(self):
        self._drop_current()

    def move_current(self, path, target_path):
        self._require_current_at(path)
        rename_to_path(RES_DIR, self.filedeck, target_path)
        self._drop_current()

    def move_all(self, path, new_path, copy=False):
        """Re-root the whole subtree under `path` at `new_path`. Returns
        skipped filenames."""
        if new_path == path:
            return []
        if copy:
            skipped = []
            for filename in sorted(os.listdir(RES_DIR)):
                file_path, _ = parse_stamped(filename)
                if file_path[:len(path)] != path or not os.path.isfile(os.path.join(RES_DIR, filename)):
                    continue
                try:
                    edit_and_stamp(RES_DIR, filename, new_path + file_path[len(path):], [], True)
                except (FileExistsError, FileNotFoundError):
                    skipped.append(filename)
            return skipped
        _, skipped = move_subtree(RES_DIR, os.listdir(RES_DIR), path, new_path)
        view_store.move_prefix(RES_DIR, path, new_path, keep_old=bool(skipped))
        if not skipped:
            _update_recents(recents.move_prefix, path, new_path)
        self.filelist = []
        return skipped

    def delete_all(self, path):
        """Permanently delete every file under `path`. Returns (deleted, failed)."""
        deleted, failed = delete_subtree(RES_DIR, os.listdir(RES_DIR), path)
        self.reset()
        return deleted, failed

    def edit_current(self, path, target_path, operations, copy=False, advance=False):
        self._require_current_at(path)
        if operations:
            # A kept original stays on screen; a replaced one is set aside
            # until its edit lands, so it leaves the deck now.
            edit_jobs.submit(RES_DIR, self.filedeck, target_path, operations, copy)
            if copy:
                flask.g.keep_original = True
            else:
                self._drop_current()
            return
        edit_and_stamp(RES_DIR, self.filedeck, target_path, operations, copy)
        if advance and not copy:
            self._drop_current()

    def substamp(self, path, segment):
        self._require_current_at(path)
        rename_to_path(RES_DIR, self.filedeck, path + [segment])
        self._drop_current()

    def unsubstamp(self, path):
        self._require_current_at(path)
        rename_to_path(RES_DIR, self.filedeck, path[:-1])
        self._drop_current()

stampserver = StampServer()

def file_url(name, ftype):
    """URL the page's <img>/<video> should point at for a file in RES_DIR.

    Everything is served straight out of the static folder except HEIC, which
    only Safari can render -- that goes through /preview for a JPEG re-encode.
    Either way the filename stays the last path segment, which is what the
    page's JS reads back to name the file in the edit APIs.
    """
    prefix = urlroot + ("preview/" if ftype == "HEIC" else "")
    url = prefix + quote(name)
    try:
        return f"{url}?v={os.stat(os.path.join(RES_DIR, name)).st_mtime_ns}"
    except OSError:
        return url

def file_path(name):
    """Absolute on-disk path of a file in RES_DIR, for the page's Path toggle.

    Resolved through the stampables symlink so the copied path points at the
    real file rather than the server's symlink.
    """
    return os.path.join(os.path.realpath(RES_DIR), name)

@login_manager.user_loader
def load_user(user_id):
    global user
    if user_id == user.get_id():
        return user
    else:
        return None
      
@bp.route("/login", methods=["GET", "POST"])
def login():
    global user
    global url_for_prefix
    global urlroot
    if flask_login.current_user.is_authenticated:
        return flask.redirect(flask.url_for(url_for_prefix + 'index'))
    form = LoginForm()
    if form.validate_on_submit():
        if form.username.data == "admin":
            return flask.redirect("/grafana")
        if form.username.data != user.get_id() or not user.check_password(form.password.data):
            return flask.redirect(flask.url_for(url_for_prefix + "login"))
        flask_login.login_user(user, remember=False)
        flask.session.permanent = True
        # A new session starts with an empty job list: finished jobs are
        # purged, and jobs still running from an earlier session stay hidden.
        edit_jobs.clear_finished()
        flask.session["jobs_since"] = time.time()
        return flask.render_template(
            "index.html",
            urlroot=urlroot,
            err=False,
            msg="",
            file="https://github.com/goromal/anixdata/raw/master/data/media/scrape-tests/sample_640x360.mp4",
            ftype="MP4_EXT",
            root="zzz",
            nleft="?",
            datadir=current_datadir(),
            stamps=[]
        )
    return flask.render_template("login.html", title="Sign In", form=form)
      
@bp.route("/logout")
@flask_login.login_required
def logout():
    global url_for_prefix
    flask_login.logout_user()
    return flask.redirect(flask.url_for(url_for_prefix + "login"))

@bp.route("/", methods=["GET","POST"])
@flask_login.login_required
def index():
    global args
    global stampserver
    global urlroot
    if flask.request.method == "POST":
        with FS_LOCK:
            _handle_stamp_post()
    res, msg = stampserver.load()
    stamps = stampserver.getstamps()
    listing = _listing()
    page = dict(root="", stamps=stamps, views=views_index(listing), stamp_paths=stamp_paths(listing),
                recent_stamps=[join_stamp_path(p) for p in recents.top(RES_DIR)])
    if not res:
        return _render(err=True, msg=msg, file="", ftype="", nleft="?", **page)
    file, ftype, numleft = stampserver.getfile()
    return _render(err=False, msg="", file=file_url(file, ftype), filepath=file_path(file), ftype=ftype, nleft=str(numleft), **page)

def _listing():
    return os.listdir(RES_DIR) if os.path.isdir(RES_DIR) else []

def _render(**context):
    return flask.render_template("index.html", urlroot=urlroot, datadir=current_datadir(), **context)

def stamp_paths(listing):
    """Every navigable stamp path in depth-first index order, for the
    stamp picker and the view editor."""
    def flatten(nodes):
        for node in nodes:
            if "" in node["path"]:
                continue
            yield dict(path=join_stamp_path(node["path"]), count=node["count"], depth=len(node["path"]) - 1)
            yield from flatten(node["children"])
    return list(flatten(stamp_tree(listing)))

def _update_recents(update, *paths):
    """Update the directory's stamp history. The files are already stamped by
    now, so failing to write it is reported without undoing or hiding that."""
    try:
        update(RES_DIR, *paths)
    except OSError as e:
        flask.flash(f"Stamped, but the recent stamps couldn't be saved: {e.strerror}")

def _handle_stamp_post():
    text = flask.request.form["text"]
    try:
        edits = _form_edits(flask.request.form)
        result = None
        valid = True
        if text.strip():
            ok, result = _form_stamp(flask.request.form)
            if not ok:
                flask.flash(result)
                valid = False
        copy = flask.request.form.get('preserve_originals') == 'on'
        if valid and (result or edits or copy):
            if edits:
                stampserver.edit_current([], result or [], edits, copy=copy, advance=bool(result))
            elif result:
                stampserver.stamp(result, copy=copy)
            elif copy:
                stampserver.edit_current([], [], [], copy=True)
            if result:
                _update_recents(recents.record, result)
    except IdentityConflictError as e:
        flask.flash(_identity_conflict_message(e))
    except FileExistsError as e:
        flask.flash(f"{e.args[0]} already exists; nothing was renamed.")
    except (ValueError, OSError, RuntimeError, KeyError, TypeError) as e:
        flask.flash(str(e))

def stamp_token(path):
    """An opaque URL token for stamp path `path`: a truncated HMAC keyed by the
    app secret, so stamp names stay out of URLs, history and proxy logs."""
    digest = hmac.new(app.secret_key, b"restamp-url\0" + join_stamp_path(path).encode(), hashlib.sha256)
    return digest.hexdigest()[:16]


def restamp_url(path):
    return urlroot + "restamp/" + stamp_token(path)


def _known_stamp_paths(listing):
    """Every stamp path in the index tree, the legacy empty stamp included."""
    def flatten(nodes):
        for node in nodes:
            yield node["path"]
            yield from flatten(node["children"])
    return list(flatten(stamp_tree(listing)))


def resolve_stamp_token(token, listing):
    """The stamp path in `listing` whose token is `token`, or None once no
    file is stamped at or under it anymore."""
    for path in _known_stamp_paths(listing):
        if hmac.compare_digest(stamp_token(path), token):
            return path
    return None


def _surviving_stamp_url(path, listing):
    """Restamp URL of `path`, or of its nearest ancestor that still has files,
    or the index when none does."""
    for depth in range(len(path), 0, -1):
        if files_under_path(listing, path[:depth]):
            return restamp_url(path[:depth])
    return urlroot


def _stale_stamp_redirect():
    flask.flash("That stamp no longer has any files.")
    return flask.redirect(urlroot)


def delete_confirm_phrase(path):
    """What the user must type to confirm deleting everything under `path`."""
    return join_stamp_path(path) or "(empty)"


def _identity_conflict_message(e):
    new_name, existing = e.args
    return (f"Can't rename to {new_name}: {existing} has the same file name under "
            "the same root stamp, and rankserver couldn't tell them apart. "
            "Nothing was renamed.")


def _form_absolute(form):
    return form.get("path_mode") == "absolute"


def _form_stamp(form):
    """The stamp text as ``(True, path)`` -- one segment normally, or the
    whole '/'-joined path when the stamp picker chose an absolute path -- or
    ``(False, message)``."""
    text = form.get("text", "")
    if _form_absolute(form):
        return validate_stamp_path(text)
    ok, result = validate_stamp_name(text)
    return (ok, [result] if ok else result)


def _form_edits(form):
    try:
        edits = json.loads(form.get('edits') or '[]')
    except json.JSONDecodeError as error:
        raise ValueError('Invalid edit list') from error
    if not isinstance(edits, list):
        raise ValueError('Invalid edit list')
    return edits


def _handle_restamp_post(path, in_view=False):
    """Apply the stamp form to the current file, stamped `path`. In a view
    `path` is the current file's own stamp and there's no restamp-all."""
    form = flask.request.form
    # Auto-play submits the form without a button, so no action means restamp.
    action = form.get("action", "restamp")
    text = form.get("text", "")
    copy = form.get("preserve_originals") == "on"
    apply_all = form.get("apply_all") == "on" and not in_view
    try:
        if action == "unsubstamp":
            if len(path) > 1:
                stampserver.unsubstamp(path)
            return
        edits = _form_edits(form)
        if text.strip() == "" and not edits:
            if form.get("action") == "restamp" and copy and not apply_all:
                stampserver.edit_current(path, path, [], copy=True)
                return
            stampserver.skip()
            return
        if text.strip():
            ok, stamp = _form_stamp(form)
            if not ok:
                flask.flash(stamp)
                return
        else:
            stamp = None
        if action == "substamp" and stamp and _form_absolute(form):
            flask.flash("Add Sub-stamp takes a single name, not an absolute stamp path.")
            return
        # Restamp replaces the last segment, or the whole path when the stamp
        # picker chose an absolute one.
        if stamp is None:
            target_path = path
        elif _form_absolute(form):
            target_path = stamp
        else:
            target_path = replace_segment(path, len(path) - 1, stamp[0])
        if edits:
            if apply_all:
                flask.flash("Apply edits to the current file, or restamp all files without edits.")
                return
            if action == "substamp":
                if stamp is None or "" in path:
                    flask.flash("A sub-stamp name is required to add a sub-stamp.")
                    return
                target_path = path + stamp
            stampserver.edit_current(path, target_path, edits, copy=copy, advance=bool(stamp))
            return
        if action == "substamp":
            if "" in path:
                flask.flash("Sub-stamps aren't supported under the (empty) stamp; restamp it first.")
                return
            stampserver.substamp(path, stamp[0])
        elif apply_all:
            skipped = stampserver.move_all(path, target_path, copy=copy)
            if skipped:
                flask.flash("Skipped (name already taken under the target stamp): " + ", ".join(skipped))
        elif copy:
            stampserver.edit_current(path, target_path, [], copy=True)
        else:
            stampserver.move_current(path, target_path)
    except IdentityConflictError as e:
        flask.flash(_identity_conflict_message(e))
    except FileExistsError as e:
        flask.flash(f"{e.args[0]} already exists; nothing was renamed.")
    except (ValueError, OSError, RuntimeError, KeyError, TypeError) as e:
        stampserver.reset()
        flask.flash(str(e))


@bp.route("/restamp/", methods=["GET","POST"])
@bp.route("/restamp/<path:stamp>", methods=["GET","POST"])
@flask_login.login_required
def stamped(stamp=""):
    global args
    global stampserver
    global urlroot
    listing = _listing()
    path = resolve_stamp_token(stamp, listing)
    if path is None:
        # Pre-token bookmarks name the stamp path itself; move them onto the
        # token URL so the name doesn't linger in the address bar.
        legacy = split_stamp_path(stamp)
        if legacy in _known_stamp_paths(listing):
            return flask.redirect(restamp_url(legacy))
        return _stale_stamp_redirect()
    if flask.request.method == "POST":
        with FS_LOCK:
            _handle_restamp_post(path)
        # Restamping a stamp's last file retires its token; land on the
        # nearest stamp that still exists instead of a dead URL.
        if not files_under_path(_listing(), path):
            return flask.redirect(_surviving_stamp_url(path, _listing()))
    res, msg = stampserver.load_stamped(path)
    root = restamp_url(path)[len(urlroot):]
    listing = _listing()
    # The legacy empty stamp isn't a navigable path segment, so it has no
    # child sub-stamps to list.
    substamps = [] if "" in path else [
        (child, count, restamp_url(path + [child]))
        for child, count in substamp_counts(listing, path).items()
    ]
    tree = dict(
        stamp_path=path,
        subtree_count=len(files_under_path(listing, path)),
        delete_phrase=delete_confirm_phrase(path),
        delete_url=urlroot + "delete-stamp/" + stamp_token(path),
        crumbs=[(segment or "(empty)", restamp_url(path[:i + 1])) for i, segment in enumerate(path)],
        substamps=substamps,
        stamp_paths=stamp_paths(listing),
    )
    if not res:
        return _render(err=True, msg=msg, file="", ftype="", root=root, nleft="?", stamps=[], **tree)
    got = stampserver.getfile()
    if got is None:
        return _render(err=True, msg="The deck was reloaded; please try again.", file="", ftype="", root=root, nleft="?", stamps=[], **tree)
    file, ftype, numleft = got
    return _render(err=False, msg="", file=file_url(file, ftype), filepath=file_path(file), ftype=ftype, root=root, nleft=str(numleft), stamps=[], **tree)


def view_url(name):
    return urlroot + "view/" + quote(name, safe="")


def views_index(listing):
    """Saved views for the index page, with their current file counts."""
    return [
        dict(name=name, url=view_url(name), count=len(view_files(listing, paths)),
             paths=[join_stamp_path(p) for p in paths])
        for name, paths in view_store.all(RES_DIR).items()
    ]


@bp.route("/view/<name>", methods=["GET", "POST"])
@flask_login.login_required
def view(name):
    """A restamp deck combining every file at or under a saved view's stamp
    paths. Actions apply to each file's own stamp path."""
    paths = view_store.get(RES_DIR, name)
    if paths is None:
        flask.flash(f"No view named \u201c{name}\u201d.")
        return flask.redirect(urlroot)
    if flask.request.method == "POST":
        file_stamp = split_stamp_path(flask.request.form.get("file_stamp", ""))
        with FS_LOCK:
            if any(file_stamp[:len(p)] == p for p in paths):
                _handle_restamp_post(file_stamp, in_view=True)
            else:
                stampserver.reset()
                flask.flash("The deck was reloaded; please try again.")
    res, msg = stampserver.load_view(name, paths)
    listing = _listing()
    page = dict(
        root=view_url(name)[len(urlroot):], stamps=[],
        view_name=name, view_paths=[join_stamp_path(p) for p in paths],
        view_count=len(view_files(listing, paths)),
    )
    got = stampserver.getfile() if res else None
    if got is None:
        return _render(err=True, msg=msg if not res else "The deck was reloaded; please try again.",
                       file="", ftype="", nleft="?", stamp_paths=stamp_paths(listing), **page)
    file, ftype, numleft = got
    file_stamp = parse_stamped(file)[0]
    return _render(err=False, msg="", file=file_url(file, ftype), filepath=file_path(file), ftype=ftype,
                   nleft=str(numleft), stamp_path=file_stamp, file_stamp=join_stamp_path(file_stamp),
                   stamp_paths=stamp_paths(listing), **page)


@bp.route("/views/save", methods=["POST"])
@flask_login.login_required
def save_view():
    """Create a view, or update the one named in `original`."""
    form = flask.request.form
    original = form.get("original") or None
    paths = []
    for text in form.getlist("paths"):
        ok, path = validate_stamp_path(text)
        if ok:
            paths.append(path)
    try:
        name = view_store.save(RES_DIR, form.get("name", ""), paths, original=original)
    except ValueError as e:
        flask.flash(str(e))
        return flask.redirect(view_url(original) if original else urlroot)
    return flask.redirect(view_url(name))


@bp.route("/views/delete", methods=["POST"])
@flask_login.login_required
def delete_view():
    name = flask.request.form.get("original", "")
    view_store.delete(RES_DIR, name)
    flask.flash(f"Deleted view \u201c{name}\u201d; its files are untouched.")
    return flask.redirect(urlroot)

@bp.route("/delete-stamp/", methods=["POST"])
@bp.route("/delete-stamp/<path:stamp>", methods=["POST"])
@flask_login.login_required
def delete_stamp(stamp=""):
    """Permanently delete every file stamped `stamp` (sub-stamps included).

    The form must echo the stamp path back in its `confirm` field, so a stray
    or replayed POST can't wipe a category.
    """
    path = resolve_stamp_token(stamp, _listing())
    if path is None:
        return _stale_stamp_redirect()
    if flask.request.form.get("confirm", "").strip() != delete_confirm_phrase(path):
        flask.flash(f"Type \u201c{delete_confirm_phrase(path)}\u201d exactly to confirm deletion; nothing was deleted.")
        return flask.redirect(restamp_url(path))
    try:
        with FS_LOCK:
            deleted, failed = stampserver.delete_all(path)
    except (ValueError, OSError) as e:
        flask.flash(str(e))
        return flask.redirect(restamp_url(path))
    msg = f"Deleted {len(deleted)} file(s) stamped \u201c{delete_confirm_phrase(path)}\u201d."
    if failed:
        msg += " Could not delete: " + ", ".join(failed)
    # The page only shows the first flashed message.
    flask.flash(msg)
    return flask.redirect(_surviving_stamp_url(path[:-1], _listing()))

@bp.route("/zzz", methods=["GET","POST"])
@flask_login.login_required
def zzz():
    global urlroot
    return flask.render_template(
        "index.html",
        urlroot=urlroot,
        err=False,
        msg="",
        file="https://github.com/goromal/anixdata/raw/master/data/media/scrape-tests/sample_640x360.mp4",
        ftype="MP4_EXT",
        root="zzz",
        nleft="?",
        datadir=current_datadir(),
        stamps=[]
    )

@bp.route("/preview/<path:filename>", methods=["GET"])
@flask_login.login_required
def preview(filename):
    # HEIC/HEIF renders in Safari and nowhere else, so hand the browser a JPEG
    # re-encode at the *original* pixel dimensions: crop and white-rect
    # coordinates are measured against the displayed raster and then applied to
    # the file by Pillow, so the two must line up pixel for pixel. Both sides
    # decode with open_upright, and EXIF is deliberately dropped -- an
    # orientation tag in the preview would make the browser rotate it a second
    # time, out of step with the pixels the server edits.
    safe = os.path.basename(filename)
    if safe != filename or not safe.lower().endswith(HEIF_EXTS):
        flask.abort(404)
    src = os.path.join(RES_DIR, safe)
    if not os.path.isfile(src):
        flask.abort(404)
    buf = io.BytesIO()
    try:
        open_upright(src).convert("RGB").save(buf, format="JPEG", quality=90)
    except Exception:
        flask.abort(404)
    buf.seek(0)
    # No caching: the edit APIs rewrite the file in place under this same URL.
    return flask.send_file(buf, mimetype="image/jpeg", max_age=0)

@bp.route("/api/stampables-info", methods=["GET"])
@flask_login.login_required
def stampables_info():
    is_link = os.path.islink(RES_DIR)
    realpath = os.path.realpath(RES_DIR)
    return flask.jsonify({
        'is_symlink': is_link,
        'symlink_path': RES_DIR,
        'real_path': realpath,
        'default_path': DEFAULT_TARGET
    })

@bp.route("/api/list-dirs", methods=["POST"])
@flask_login.login_required
def list_dirs():
    data = flask.request.get_json()
    path = os.path.normpath(data.get('path', '/'))
    try:
        entries = os.listdir(path)
        dirs = sorted([e for e in entries if os.path.isdir(os.path.join(path, e)) and not e.startswith('.')])
        hidden_dirs = sorted([e for e in entries if os.path.isdir(os.path.join(path, e)) and e.startswith('.')])
        parent = os.path.dirname(path) if path != '/' else None
        return flask.jsonify({'path': path, 'parent': parent, 'dirs': dirs + hidden_dirs})
    except PermissionError:
        return flask.jsonify({'error': 'Permission denied'}), 403
    except FileNotFoundError:
        return flask.jsonify({'error': 'Path not found'}), 404

@bp.route("/api/set-stampables-dir", methods=["POST"])
@flask_login.login_required
def set_stampables_dir():
    data = flask.request.get_json()
    new_target = data.get('path')
    if not new_target:
        return flask.jsonify({'success': False, 'error': 'Missing path parameter'}), 400
    new_target = os.path.normpath(new_target)
    if not os.path.isdir(new_target):
        return flask.jsonify({'success': False, 'error': 'Path is not a directory'}), 400
    if not os.path.islink(RES_DIR):
        return flask.jsonify({'success': False, 'error': 'Stampables path is not a symlink; cannot reroute'}), 400
    try:
        os.unlink(RES_DIR)
        os.symlink(new_target, RES_DIR)
        return flask.jsonify({'success': True, 'real_path': new_target})
    except Exception as e:
        return flask.jsonify({'success': False, 'error': str(e)}), 500

@bp.route("/api/upload", methods=["POST"])
@flask_login.login_required
def upload_media():
    """Save uploaded image/video files into the stampables directory.

    Accepts a multipart form with one or more files under the "files" field.
    Each file must have a recognised extension (see UPLOAD_EXTS) and a plain
    basename -- anything with a path separator or a reserved 'stamped.' prefix
    is rejected so an upload can never escape RES_DIR or masquerade as an
    already-stamped file. Colliding names get a numeric suffix rather than
    overwriting an existing file.
    """
    files = flask.request.files.getlist("files")
    if not files:
        return flask.jsonify({'success': False, 'error': 'No files provided'}), 400
    if not os.path.isdir(RES_DIR):
        return flask.jsonify({'success': False, 'error': f'Data directory non-existent or broken: {RES_DIR}'}), 500

    uploaded = []
    errors = []
    for f in files:
        raw = f.filename or ""
        safe = os.path.basename(raw)
        if not safe or safe in (".", "..") or safe != raw:
            errors.append(f"{raw or '(unnamed)'}: invalid filename")
            continue
        if not safe.lower().endswith(UPLOAD_EXTS):
            errors.append(f"{safe}: unsupported file type")
            continue
        if safe.startswith("stamped."):
            errors.append(f"{safe}: filename may not start with 'stamped.'")
            continue

        base, ext = os.path.splitext(safe)
        dest_name = safe
        counter = 1
        while os.path.exists(os.path.join(RES_DIR, dest_name)):
            counter += 1
            dest_name = f"{base}_{counter}{ext}"
        try:
            f.save(os.path.join(RES_DIR, dest_name))
            uploaded.append(dest_name)
        except Exception as e:
            errors.append(f"{safe}: {e}")

    if not uploaded:
        return flask.jsonify({'success': False, 'error': '; '.join(errors) or 'No files uploaded', 'errors': errors}), 400

    # Drop the cached, shuffled file list so the newly uploaded files are picked
    # up the next time the page loads.
    stampserver.reset()
    return flask.jsonify({'success': True, 'uploaded': uploaded, 'errors': errors})

@bp.route("/api/save-screenshot", methods=["POST"])
@flask_login.login_required
def save_screenshot_api():
    try:
        data = flask.request.get_json()
        filename = data.get('filename')
        timestamp = data.get('timestamp')

        if not filename or timestamp is None:
            return flask.jsonify({'success': False, 'error': 'Missing filename or timestamp parameter'}), 400

        # Construct full file path
        file_path = os.path.join(RES_DIR, filename)

        # Validate file exists and is a video
        if not os.path.exists(file_path):
            return flask.jsonify({'success': False, 'error': f'File not found: {filename}'}), 404

        if not (is_video(filename) or filename.lower().endswith('.webm')):
            return flask.jsonify({'success': False, 'error': 'Only MP4, MOV, and WEBM files can have screenshots taken'}), 400

        # Open video with OpenCV
        cap = cv2.VideoCapture(file_path)

        if not cap.isOpened():
            return flask.jsonify({'success': False, 'error': 'Could not open video file'}), 500

        # Get video duration to validate timestamp
        fps = cap.get(cv2.CAP_PROP_FPS)
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        duration = total_frames / fps if fps > 0 else 0

        if timestamp < 0 or timestamp > duration:
            cap.release()
            return flask.jsonify({'success': False, 'error': f'Timestamp {timestamp}s is outside video duration (0-{duration:.2f}s)'}), 400

        # Seek to the specified timestamp
        cap.set(cv2.CAP_PROP_POS_MSEC, timestamp * 1000)

        # Read the frame
        ret, frame = cap.read()
        cap.release()

        if not ret:
            return flask.jsonify({'success': False, 'error': 'Could not read frame at specified timestamp'}), 500

        # Preserves the stamp prefix and avoids both a plain name collision and
        # a rankserver identity_key collision (e.g. re-screenshotting the same
        # timestamp after sub-stamping the video).
        new_filename = unique_suffixed_name(
            RES_DIR, os.path.splitext(filename)[0] + ".png", f"_screenshot_{timestamp:.2f}", separator="_")
        new_file_path = os.path.join(RES_DIR, new_filename)

        # Save frame as PNG
        cv2.imwrite(new_file_path, frame)

        return flask.jsonify({'success': True, 'new_filename': new_filename})

    except Exception as e:
        return flask.jsonify({'success': False, 'error': str(e)}), 500

@bp.route("/api/jobs", methods=["GET"])
@flask_login.login_required
def list_jobs():
    return flask.jsonify({'jobs': edit_jobs.snapshot(_jobs_since())})

@bp.route("/api/jobs/clear", methods=["POST"])
@flask_login.login_required
def clear_jobs():
    edit_jobs.clear_finished()
    return flask.jsonify({'jobs': edit_jobs.snapshot(_jobs_since())})

def _jobs_since():
    return flask.session.get("jobs_since", 0)

@app.before_request
def hide_recent_stamps():
    """The media directory is served as static files without a login; the stamp
    history stored in it must not be."""
    filename = (flask.request.view_args or {}).get("filename", "")
    if flask.request.endpoint == "static" and os.path.basename(os.path.normpath(filename)).startswith(recents.RECENTS_FILE):
        flask.abort(404)

@app.before_request
def refresh_session():
    flask.session.permanent = True
    flask.session.modified = True

def quiet_logs():
    """Log warnings and errors only. Request lines (INFO) would put media file
    names in the journal, and Flask prints its startup banner unconditionally."""
    logging.getLogger("werkzeug").setLevel(logging.WARNING)
    flask.cli.show_server_banner = lambda *args: None

def run():
    global args
    global url_for_prefix
    app.register_blueprint(bp)
    login_manager.init_app(app)
    login_manager.login_view = url_for_prefix + "login"
    edit_jobs.start()
    quiet_logs()
    app.run(host="0.0.0.0", port=args.port)

if __name__ == "__main__":
    run()
