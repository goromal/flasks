import os
import json
import logging
import sys
import argparse
import threading
from urllib.parse import quote
import flask
import pillow_heif
import flask_login
import flask_wtf
from wtforms import StringField, SubmitField
from werkzeug.security import generate_password_hash, check_password_hash
from datetime import timedelta
from pysorting import (
    ComparatorLeft,
    ComparatorResult,
    QuickSortState,
    persistStateToDisk,
    sortStateFromDisk,
    restfulQuickSort,
)
import rankops
import linksync
import mediacache

# HEIC/HEIF is not a built-in Pillow format; registering the plugin lets the
# thumbnailer open .heic the same way it opens .png.
pillow_heif.register_heif_opener()

UINT32_MAX = 0xffffffff
LOGNAME = "sort_state.log"
MAPNAME = "file_map.log"

parser = argparse.ArgumentParser()
parser.add_argument("--port", action="store", type=int, default=5000, help="Port to run the server on")
parser.add_argument("--subdomain", action="store", type=str, default="/rank", help="Subdomain for a reverse proxy")
parser.add_argument("--data-dir", action="store", type=str, default="", help="Directory containing the rankable elements")
parser.add_argument("--secrets-file", action="store", type=str, required=True, help="Path to JSON file with username, secret_key and password_hash")
args = parser.parse_args()


def _load_secrets(path):
    try:
        with open(path) as f:
            data = json.load(f)
    except OSError as e:
        sys.exit(f"rankserver: cannot read secrets file {path}: {e}")
    except json.JSONDecodeError as e:
        sys.exit(f"rankserver: invalid JSON in secrets file {path}: {e}")
    missing = [k for k in ("username", "secret_key", "password_hash") if not data.get(k)]
    if missing:
        sys.exit(f"rankserver: secrets file {path} missing keys: {', '.join(missing)}")
    return data


_secrets = _load_secrets(args.secrets_file)

urlroot = args.subdomain
if urlroot != "/":
    urlroot += "/"
url_for_prefix = args.subdomain.replace("/", "")
if len(url_for_prefix) > 0:
    url_for_prefix += "."

bp = flask.Blueprint("rank", __name__, url_prefix=args.subdomain)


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


def current_datadir():
    """Basename of the directory RES_DIR currently resolves to, read live.

    RES_DIR is a symlink that can be re-pointed out from under this long-lived
    process: the rankserver-setup oneshot resets it to defaultRankables on a
    deploy. Resolving it on every render (instead of caching a value snapshotted
    at import) keeps the displayed directory name matching the true target.
    """
    return os.path.basename(os.path.realpath(RES_DIR))


# Cache thumbnails inside the rankables directory itself. RES_DIR is the symlink
# path, so this always resolves into whatever directory is currently linked —
# each rankable directory keeps its own persistent cache, and re-pointing the
# symlink moves the cache with it. Hidden + a directory, so load()'s rankable
# scan of RES_DIR never picks it up.
THUMB_CACHE = os.path.join(RES_DIR, ".rankthumbs")
previews = mediacache.VideoPreviews(THUMB_CACHE)

IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".heic", ".heif")
VIDEO_EXTS = (".mp4", ".mov")
COMPARE_WIDTH = mediacache.COMPARE_WIDTH


def thumb_url(name, width):
    return "{}thumb/{}?w={}".format(urlroot, quote(name), width)


def video_url(name):
    """URL for a video's <video src>: its low-res preview once built, else the
    original. Decided once per page render, never mid-stream, so the Range
    requests of one playback all hit the same file."""
    src = os.path.join(RES_DIR, name)
    url = "{}media/{}".format(urlroot, quote(name))
    if previews.ready(src):
        try:
            url += "?preview=" + mediacache.source_key(src, "preview")[:12]
        except OSError:
            pass
    return url


def is_video(name):
    return name.lower().endswith(VIDEO_EXTS)


def warm_previews(names, urgent):
    """Queue preview builds for the videos among `names`, in order."""
    previews.request([os.path.join(RES_DIR, n) for n in names if is_video(n)],
                     urgent=urgent)


def load_config():
    """Read rank_config.json from the active data dir. Returns (cfg, warning)."""
    path = os.path.join(RES_DIR, rankops.CONFIG_NAME)
    if not os.path.exists(path):
        return {"version": 1}, None
    try:
        with open(path) as f:
            return json.load(f), None
    except (OSError, json.JSONDecodeError) as e:
        # Report but never clobber a corrupt config file.
        return {"version": 1}, "rank_config.json unreadable ({}); watch disabled".format(e)


def save_config(cfg):
    path = os.path.join(RES_DIR, rankops.CONFIG_NAME)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cfg, f, indent=2)
    os.replace(tmp, path)


def source_top_names(path, count):
    with open(os.path.join(path, MAPNAME)) as f:
        file_map = [line.strip() for line in f if line.strip()]
    ok, state = sortStateFromDisk(os.path.join(path, LOGNAME))
    if not ok or not file_map:
        raise ValueError("ranking is incomplete or invalid")
    return rankops.top_names(state, file_map, count)


def sync_symlinks(cfg, dropped_source=None):
    """Mirror watched stamp files and ranked source selections into RES_DIR.

    Links into `dropped_source`, a directory that is no longer a rank source,
    are removed unless another selection still wants them."""
    warnings = linksync.sync_links(RES_DIR, rankops.get_watches(cfg))
    selections = []
    for source in rankops.get_rank_sources(cfg):
        path, count = source.get("rank_dir"), source.get("top_n")
        if not isinstance(path, str) or not path or type(count) is not int or count < 1:
            warnings.append("rank source config incomplete; sync skipped")
            continue
        try:
            selections.append((path, source_top_names(path, count)))
        except (OSError, ValueError) as e:
            warnings.append("rank source {} unavailable ({}); links kept".format(path, e))
    if dropped_source:
        selections.append((dropped_source, []))
    warnings += linksync.sync_rank_sources(RES_DIR, selections)
    return warnings


def state_to_dict(s):
    return {"sorted": s.sorted, "n": s.n, "arr": list(s.arr),
            "stack": list(s.stack), "top": s.top, "p": s.p, "i": s.i,
            "j": s.j, "l": s.l, "c": s.c}


def dict_to_state(d):
    s = QuickSortState()
    s.sorted = d["sorted"]; s.n = d["n"]; s.arr = list(d["arr"])
    s.stack = list(d["stack"]); s.top = d["top"]; s.p = d["p"]
    s.i = d["i"]; s.j = d["j"]; s.l = d["l"]; s.c = d["c"]
    return s


def comp_files(state, file_map):
    """(left, right) files of the comparison `state` is waiting on."""
    rightfile = file_map[state.arr[state.p]]
    if state.l == int(ComparatorLeft.I):
        leftfile = file_map[state.arr[state.i]]
    else:
        leftfile = file_map[state.arr[state.j]]
    return (leftfile, rightfile)


def sort_step(state, enum_int):
    """Apply one user choice, auto-answering self-comparisons with the pivot.

    Returns (ok, msg, new_state).
    """
    full_step = False
    max_iter = 50
    i = 0
    state.c = enum_int
    while not full_step and i < max_iter:
        res, state_out = restfulQuickSort(state)
        if not res:
            return (False, "RESTful sort step failed", state)
        state = state_out
        if state.sorted == 1:
            full_step = True
        elif state.p == (state.i if state.l == int(ComparatorLeft.I) else state.j):
            state.c = int(ComparatorResult.LEFT_EQUAL)
        else:
            full_step = True
        i += 1
    if not full_step:
        return (False, "RESTful sort timed out with incomplete steps", state)
    return (True, "", state)


# Written by stampserver; keep in lockstep with stampserver/recents.py.
STAMP_RECENTS_FILE = ".stamp_recents.json"

app = flask.Flask(__name__, static_url_path=args.subdomain, static_folder=RES_DIR)
app.secret_key = _secrets["secret_key"].encode()
# Cookies are shared by every app on the host, so the default name would clash.
app.config["SESSION_COOKIE_NAME"] = "rankserver_session"
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(minutes=20)
app.jinja_env.globals.update(thumb_url=thumb_url, video_url=video_url,
                             compare_width=COMPARE_WIDTH,
                             list_width=mediacache.LIST_WIDTH,
                             lightbox_width=mediacache.LIGHTBOX_WIDTH)
login_manager = flask_login.LoginManager()

class RankServer:
    def __init__(self):
        self.logfilename = None
        self.mapfilename = None
        self.file_map = []
        self.state = None
        self.rank_list = []
        self.rev_rank_list = []
        self.config = {"version": 1}
        self.insertions = {"queue": [], "active": None}
        self.warnings = []

    def load(self):
        self.warnings = []
        if not os.path.isdir(RES_DIR):
            return (False, f"Data directory non-existent or broken: {RES_DIR}")
        cfg, cfg_warn = load_config()
        self.config = cfg
        if cfg_warn:
            self.warnings.append(cfg_warn)
        self.warnings += sync_symlinks(cfg)
        raw_ins = cfg.get("insertions") or {}
        self.insertions = {"queue": list(raw_ins.get("queue", [])),
                           "active": raw_ins.get("active")}
        files = [f.strip() for f in os.listdir(RES_DIR) if rankops.is_rankable(f)]
        if len(files) == 0:
            return (False, "Data directory has no rankable files (.txt|.png|.jpg|.webp|.heic|.mp4|.mov)")
        self.mapfilename = os.path.join(RES_DIR, MAPNAME)
        self.logfilename = os.path.join(RES_DIR, LOGNAME)
        if not os.path.exists(self.mapfilename) or not os.path.exists(self.logfilename):
            # Fresh init: everything currently present becomes the settled set.
            self.file_map = files
            if self.insertions["queue"] or self.insertions["active"]:
                self.insertions = {"queue": [], "active": None}
                cfg["insertions"] = self.insertions
                save_config(cfg)
            self.state = QuickSortState()
            self.state.n = len(self.file_map)
            self.state.arr = [i for i in range(self.state.n)]
            self.state.stack = [0 for _ in range(self.state.n)]
            self.submitChoice(0)
        else:
            self.file_map = []
            with open(self.mapfilename, "r") as mapfile:
                for file in mapfile:
                    if len(file.strip()) > 0:
                        self.file_map.append(file.strip())
            if len(self.file_map) == 0:
                return (False, "Empty file map in provided data dir")
            res, self.state = sortStateFromDisk(self.logfilename)
            if not res:
                return (False, "Sort state loading from file failed")
            d, fmap, ins, result = rankops.reconcile(
                state_to_dict(self.state), self.file_map, set(files),
                self.insertions)
            if result["reset_all"]:
                os.remove(self.mapfilename)
                os.remove(self.logfilename)
                cfg["insertions"] = {"queue": [], "active": None}
                save_config(cfg)
                # The recursive load() resets self.warnings; keep this pass's
                # sync/config warnings visible alongside the fresh init's.
                carried = self.warnings
                res = self.load()
                self.warnings = carried + self.warnings
                return res
            if result["changed"]:
                ok, msg = rankops.validate_state(d, fmap)
                if not ok:
                    return (False,
                            "Sort state reconciliation failed ({}); on-disk "
                            "state left untouched. Delete {} and {} in the "
                            "data dir to reset the ranking.".format(
                                msg, LOGNAME, MAPNAME))
                self.state = dict_to_state(d)
                self.file_map = fmap
                sres, smsg = self.save()
                if not sres:
                    return (False, smsg)
                if result["partitions_restarted"]:
                    self.warnings.append(
                        "Removed file(s) overlapped the comparison in progress; "
                        "the current round was restarted")
            if ins != self.insertions:
                cfg["insertions"] = ins
                save_config(cfg)
            self.insertions = ins
        self.rank_list = []
        for idx in self.state.arr:
            self.rank_list.append(self.file_map[idx])
        self.rev_rank_list = self.rank_list[::-1]
        return (True, "")
    
    def resetRanking(self):
        """Discard all sort progress and pending placements.

        The next load() finds no map/log and fresh-inits over every rankable
        file present, so sorted and queued items alike start unsorted.
        """
        for name in (MAPNAME, LOGNAME):
            try:
                os.remove(os.path.join(RES_DIR, name))
            except FileNotFoundError:
                pass
            except OSError as e:
                return (False, "reset failed removing {}: {}".format(name, e))
        self.insertions = {"queue": [], "active": None}
        self.config["insertions"] = self.insertions
        save_config(self.config)
        return (True, "")
    
    def sortingComplete(self):
        return self.state.sorted == 1
    
    def getRankList(self):
        return self.rev_rank_list

    def unsortedRemaining(self):
        return rankops.unsorted_remaining(state_to_dict(self.state))

    def getCompFiles(self):
        return comp_files(self.state, self.file_map)

    def submitChoice(self, enum_int):
        res, msg, self.state = sort_step(self.state, enum_int)
        return (res, msg)

    def predictedCompFiles(self):
        """Files the next comparison may show, whichever side is chosen now.

        Simulated on copies, so nothing is saved. Only covers the next step
        within the current quicksort or placement; a placement that finishes
        hands over to the next queued file, which is not predicted.
        """
        out = []
        if self.insertionActive():
            for prefer_new in (True, False):
                b = rankops.insertion_step(self.insertions["active"], prefer_new)
                if not rankops.insertion_done(b):
                    out += [b["file"], self.file_map[self.state.arr[rankops.insertion_mid(b)]]]
        elif not self.sortingComplete():
            for choice in (ComparatorResult.LEFT_GREATER, ComparatorResult.LEFT_LESS):
                res, _, sim = sort_step(dict_to_state(state_to_dict(self.state)), int(choice))
                if res and sim.sorted != 1:
                    out += list(comp_files(sim, self.file_map))
        seen = set()
        return [f for f in out if not (f in seen or seen.add(f))]

    def save(self):
        with open(self.mapfilename, "w") as mapfile:
            for file in self.file_map:
                mapfile.write(f"{file}\n")
        if not persistStateToDisk(self.logfilename, self.state):
            return (False, "Failed to persist sort state to disk")
        return (True, "")

    def insertionPending(self):
        return bool(self.insertions.get("queue") or self.insertions.get("active"))

    def insertionActive(self):
        return self.insertions.get("active") is not None

    def activateNextInsertion(self):
        ins = self.insertions
        fname = ins["queue"].pop(0)
        ins["active"] = {"file": fname, "lo": 0, "hi": self.state.n}
        self.config["insertions"] = ins
        save_config(self.config)

    def insertionCompFiles(self):
        a = self.insertions["active"]
        mid = rankops.insertion_mid(a)
        return (a["file"], self.file_map[self.state.arr[mid]])

    def startReadjudication(self, fname):
        if self.insertionPending():
            return (False, "Finish pending placements before re-adjudicating an item")
        try:
            d, fmap, active = rankops.readjudication_start(
                state_to_dict(self.state), self.file_map, fname)
        except ValueError as e:
            return (False, str(e))
        self.state = dict_to_state(d)
        self.file_map = fmap
        self.insertions["active"] = active
        sres, smsg = self.save()
        if not sres:
            return (False, "re-adjudication save failed: {}".format(smsg))
        self.config["insertions"] = self.insertions
        save_config(self.config)
        return (True, "")

    def submitInsertionChoice(self, prefer_new):
        a = self.insertions["active"]
        b = rankops.insertion_step(a, prefer_new)
        a["lo"], a["hi"] = b["lo"], b["hi"]
        if rankops.insertion_done(a):
            d, fmap = rankops.insertion_complete(
                state_to_dict(self.state), self.file_map, a["file"], a["lo"])
            self.state = dict_to_state(d)
            self.file_map = fmap
            sres, smsg = self.save()
            if not sres:
                # Persist nothing: the next load() re-reads the old on-disk
                # state and the unchanged config, so this tap is simply asked
                # again instead of silently re-queueing or double-inserting.
                return (False, "insertion save failed: {}".format(smsg))
            self.insertions["active"] = None
        self.config["insertions"] = self.insertions
        save_config(self.config)
        return (True, "")

rankserver = RankServer()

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
        next = flask.request.args.get('next')
        return flask.redirect(next or flask.url_for(url_for_prefix + 'intro'))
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
    global rankserver
    global urlroot
    post_err = ""
    if flask.request.method == "POST":
        if "reset_rankings" in flask.request.form:
            rres, rmsg = rankserver.resetRanking()
            if not rres:
                post_err = rmsg
        elif "readjudicate" in flask.request.form:
            rres, rmsg = rankserver.startReadjudication(
                flask.request.form["readjudicate"])
            if not rres:
                post_err = rmsg
        elif rankserver.insertionActive():
            ires, imsg = rankserver.submitInsertionChoice(
                "choose_l" in flask.request.form)
            if not ires:
                post_err = imsg
        elif rankserver.sortingComplete():
            # Nothing to answer (e.g. a resubmitted choice after the final
            # comparison); just re-render.
            pass
        else:
            if "choose_l" in flask.request.form:
                rankserver.submitChoice(int(ComparatorResult.LEFT_GREATER))
            else:
                rankserver.submitChoice(int(ComparatorResult.LEFT_LESS))
            rankserver.save()

    res, msg = rankserver.load()
    if post_err:
        # load() rebuilt self.warnings; re-attach the POST-time failure.
        rankserver.warnings.append(post_err)
    warn = " | ".join(rankserver.warnings)
    if not res:
        return flask.render_template("index.html", urlroot=urlroot, intro=False,
                                     datadir=current_datadir(), res_dir=os.path.realpath(RES_DIR), err=True, done=False,
                                     msg=msg, rlist=[], l="", r="", warn=warn,
                                     progress_note="")
    rlist = rankserver.getRankList()
    if rankserver.sortingComplete():
        if rankserver.insertionPending():
            if not rankserver.insertionActive():
                rankserver.activateNextInsertion()
            l, r = rankserver.insertionCompFiles()
            note = "Binary-search placement — {} more in queue".format(
                len(rankserver.insertions["queue"]))
            return render_compare(l, r, rlist, warn, note)
        return flask.render_template("index.html", urlroot=urlroot, intro=False,
                                     datadir=current_datadir(), res_dir=os.path.realpath(RES_DIR), err=False, done=True,
                                     msg="", rlist=rlist, l="", r="", warn=warn,
                                     progress_note="")
    l, r = rankserver.getCompFiles()
    remaining = rankserver.unsortedRemaining()
    note = "Sorting — {} item{} still unsorted".format(
        remaining, "" if remaining == 1 else "s")
    return render_compare(l, r, rlist, warn, note)


def render_compare(l, r, rlist, warn, note):
    # Whatever the user picks, the next comparison is one of two predictable
    # pairs: have the browser prefetch their stills and start their video
    # previews now, behind the current pair's.
    upcoming = [f for f in rankserver.predictedCompFiles() if f not in (l, r)]
    warm_previews([l, r] + upcoming, urgent=True)
    # Then every other video, best-ranked first, so later comparisons find
    # their previews already built.
    warm_previews(rlist + rankserver.insertions["queue"], urgent=False)
    prefetch = [thumb_url(f, COMPARE_WIDTH) for f in upcoming
                if not f.lower().endswith(".txt")]
    return flask.render_template("index.html", urlroot=urlroot, intro=False,
                                 datadir=current_datadir(), res_dir=os.path.realpath(RES_DIR), err=False, done=False,
                                 msg="", rlist=rlist, l=l, r=r, warn=warn,
                                 progress_note=note, prefetch=prefetch)

@bp.route("/intro", methods=["GET"])
@flask_login.login_required
def intro():
    global urlroot
    return flask.render_template("index.html", urlroot=urlroot, intro=True, datadir=current_datadir(), res_dir=os.path.realpath(RES_DIR), err=False, done=False, msg="", rlist=[], l="", r="", warn="", progress_note="")

@bp.route("/api/rankables-info", methods=["GET"])
@flask_login.login_required
def rankables_info():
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

@bp.route("/api/set-rankables-dir", methods=["POST"])
@flask_login.login_required
def set_rankables_dir():
    data = flask.request.get_json()
    new_target = data.get('path')
    if not new_target:
        return flask.jsonify({'success': False, 'error': 'Missing path parameter'}), 400
    new_target = os.path.normpath(new_target)
    if not os.path.isdir(new_target):
        return flask.jsonify({'success': False, 'error': 'Path is not a directory'}), 400
    if not os.path.islink(RES_DIR):
        return flask.jsonify({'success': False, 'error': 'Rankables path is not a symlink; cannot reroute'}), 400
    try:
        os.unlink(RES_DIR)
        os.symlink(new_target, RES_DIR)
        return flask.jsonify({'success': True, 'real_path': new_target})
    except Exception as e:
        return flask.jsonify({'success': False, 'error': str(e)}), 500

def _count_owned_links(stamp_dir, tag):
    return linksync.count_owned_links(RES_DIR, stamp_dir, tag)


def _set_watches(cfg, watches):
    """Store the normalized watch list, retiring the legacy single-watch key."""
    if watches:
        cfg["watches"] = watches
    else:
        cfg.pop("watches", None)
    cfg.pop("watch", None)


@bp.route("/api/watch-config", methods=["GET"])
@flask_login.login_required
def watch_config():
    cfg, err = load_config()
    watches = [{"stamp_dir": w.get("stamp_dir", ""),
                "stamp_tag": w.get("stamp_tag", ""),
                "linked_count": _count_owned_links(w.get("stamp_dir", ""),
                                                   w.get("stamp_tag", ""))}
               for w in rankops.get_watches(cfg)]
    ins = cfg.get("insertions") or {}
    queue_len = len(ins.get("queue", [])) + (1 if ins.get("active") else 0)
    return flask.jsonify({"watches": watches, "queue_len": queue_len,
                          "error": err})


@bp.route("/api/set-watch-config", methods=["POST"])
@flask_login.login_required
def set_watch_config():
    data = flask.request.get_json(silent=True) or {}
    # Guard the raw value: normpath("") is "." (the server CWD), which would
    # slip past an isdir check.
    raw_dir = data.get("stamp_dir") or ""
    tag = (data.get("stamp_tag") or "").strip()
    if not raw_dir:
        return flask.jsonify({"success": False, "error": "Missing stamp path"}), 400
    stamp_dir = os.path.normpath(raw_dir)
    if not os.path.isdir(stamp_dir):
        return flask.jsonify({"success": False, "error": "Stamp path is not a directory"}), 400
    if not tag:
        return flask.jsonify({"success": False, "error": "Missing stamp tag"}), 400
    if not rankops.valid_tag(tag):
        return flask.jsonify({"success": False, "error": "Invalid stamp path"}), 400
    cfg, _ = load_config()
    watches = rankops.get_watches(cfg)
    entry = {"stamp_dir": stamp_dir, "stamp_tag": tag}
    if entry not in watches:
        watches.append(entry)
    _set_watches(cfg, watches)
    cfg.setdefault("insertions", {"queue": [], "active": None})
    save_config(cfg)
    warnings = sync_symlinks(cfg)
    return flask.jsonify({"success": True,
                          "linked_count": _count_owned_links(stamp_dir, tag),
                          "warnings": warnings})


@bp.route("/api/clear-watch-config", methods=["POST"])
@flask_login.login_required
def clear_watch_config():
    data = flask.request.get_json(silent=True) or {}
    cfg, _ = load_config()
    watches = rankops.get_watches(cfg)
    if data.get("stamp_dir") and data.get("stamp_tag"):
        target = {"stamp_dir": data["stamp_dir"], "stamp_tag": data["stamp_tag"]}
        watches = [w for w in watches if w != target]
    else:
        watches = []
    _set_watches(cfg, watches)
    save_config(cfg)
    return flask.jsonify({"success": True})


@bp.route("/api/rank-sources", methods=["GET"])
@flask_login.login_required
def rank_sources():
    cfg, err = load_config()
    return flask.jsonify({"sources": rankops.get_rank_sources(cfg), "error": err})


@bp.route("/api/rank-sources", methods=["POST"])
@flask_login.login_required
def add_rank_source():
    data = flask.request.get_json(silent=True) or {}
    raw_path = data.get("rank_dir")
    count = data.get("top_n")
    replaces = data.get("replaces")  # rank_dir of the source being edited
    if not isinstance(raw_path, str) or not raw_path:
        return flask.jsonify({"success": False, "error": "Missing rank directory"}), 400
    path = os.path.realpath(raw_path)
    if path == os.path.realpath(RES_DIR) or not os.path.isdir(path):
        return flask.jsonify({"success": False, "error": "Choose another rank directory"}), 400
    if type(count) is not int or count < 1:
        return flask.jsonify({"success": False, "error": "Top N must be a positive integer"}), 400
    try:
        source_top_names(path, count)
    except (OSError, ValueError) as e:
        return flask.jsonify({"success": False, "error": "Source ranking unavailable: {}".format(e)}), 400
    cfg, _ = load_config()
    try:
        cfg["rank_sources"] = rankops.put_rank_source(
            rankops.get_rank_sources(cfg), {"rank_dir": path, "top_n": count}, replaces)
    except ValueError as e:
        return flask.jsonify({"success": False, "error": str(e)}), 400
    save_config(cfg)
    dropped = replaces if replaces != path else None
    return flask.jsonify({"success": True, "warnings": sync_symlinks(cfg, dropped)})


@bp.route("/api/rank-sources", methods=["DELETE"])
@flask_login.login_required
def remove_rank_source():
    data = flask.request.get_json(silent=True) or {}
    cfg, _ = load_config()
    cfg["rank_sources"] = [s for s in rankops.get_rank_sources(cfg)
                           if s.get("rank_dir") != data.get("rank_dir")]
    save_config(cfg)
    return flask.jsonify({"success": True})


@bp.route("/api/list-stamps", methods=["POST"])
@flask_login.login_required
def list_stamps():
    data = flask.request.get_json(silent=True) or {}
    raw_path = data.get("path") or ""
    if not raw_path:
        return flask.jsonify({"error": "Missing path"}), 400
    path = os.path.normpath(raw_path)
    try:
        # A list, not an object: jsonify sorts object keys, which would
        # scramble scan_stamps' tree order.
        return flask.jsonify({"tags": list(rankops.scan_stamps(os.listdir(path)).items())})
    except PermissionError:
        return flask.jsonify({"error": "Permission denied"}), 403
    except (FileNotFoundError, NotADirectoryError):
        return flask.jsonify({"error": "Path not found"}), 404


@bp.route("/api/make-dir", methods=["POST"])
@flask_login.login_required
def make_dir():
    data = flask.request.get_json(silent=True) or {}
    path = data.get("path")
    name = (data.get("name") or "").strip()
    if (not path or not name or "/" in name or "\\" in name
            or "\x00" in name or name in (".", "..")):
        return flask.jsonify({"success": False, "error": "Invalid path or name"}), 400
    target = os.path.join(os.path.normpath(path), name)
    try:
        os.mkdir(target)
        return flask.jsonify({"success": True, "path": target})
    except OSError as e:
        return flask.jsonify({"success": False, "error": str(e)}), 500


def _media_src(filename, exts):
    """Absolute path of rankable `filename` if it is a plain name with one of
    `exts` that exists in RES_DIR; otherwise 404."""
    safe = os.path.basename(filename)
    if safe != filename or not safe.lower().endswith(exts):
        flask.abort(404)
    src = os.path.join(RES_DIR, safe)
    if not os.path.isfile(src):
        flask.abort(404)
    return src


@bp.route("/thumb/<path:filename>", methods=["GET"])
@flask_login.login_required
def thumb(filename):
    # Downscaled, disk-cached stand-in: a Pillow downscale for still images,
    # the first frame (via ffmpeg) for videos. The comparison cards, the ranked
    # list and the lightbox all show these instead of full-resolution files,
    # and the list can show many video posters as cheap lazy <img>s without a
    # per-item <video> decoder (which mobile browsers cap in number). Encoding
    # to JPEG/PNG also means HEIC works in browsers that cannot decode it
    # natively (everything but Safari).
    lower = filename.lower()
    native_mime = ("image/png" if lower.endswith(".png")
                   else "image/jpeg" if lower.endswith((".jpg", ".jpeg"))
                   else "image/webp" if lower.endswith(".webp")
                   else None)
    src = _media_src(filename, IMAGE_EXTS + VIDEO_EXTS)
    is_video = lower.endswith(VIDEO_EXTS)
    try:
        w = int(flask.request.args.get("w", 240))
    except (TypeError, ValueError):
        w = 240
    w = max(16, min(w, 2000))
    try:
        cached = mediacache.thumb(THUMB_CACHE, src, w, is_video)
    except Exception:
        # Fall back to the original on any cache/decode/encode failure -- but
        # only for formats the browser renders itself. A HEIC served raw would
        # just be a broken image, and a video has no still fallback.
        if native_mime is None:
            flask.abort(404)
        return flask.send_file(src, mimetype=native_mime, max_age=86400)
    mime = "image/png" if cached.endswith(".png") else "image/jpeg"
    return flask.send_file(cached, mimetype=mime, max_age=86400)


@bp.route("/media/<path:filename>", methods=["GET"])
@flask_login.login_required
def media(filename):
    # Serve a rankable video behind the same login gate as thumbnails. send_file
    # honours Range requests (conditional=True) so the browser can seek/stream
    # without downloading the whole file up front. ?preview=1 asks for the
    # low-res preview; the page only asks for it once it exists (see
    # video_url), but fall back to the original if it has since been pruned.
    src = _media_src(filename, VIDEO_EXTS)
    if flask.request.args.get("preview"):
        ready = previews.ready(src)
        if ready:
            return flask.send_file(ready, mimetype="video/mp4", max_age=86400,
                                   conditional=True)
    mime = "video/quicktime" if src.lower().endswith(".mov") else "video/mp4"
    return flask.send_file(src, mimetype=mime, max_age=86400, conditional=True)

@app.before_request
def hide_recent_stamps():
    """The media directory is served as static files without a login; the stamp
    history stored in it must not be."""
    filename = (flask.request.view_args or {}).get("filename", "")
    if flask.request.endpoint == "static" and os.path.basename(os.path.normpath(filename)).startswith(STAMP_RECENTS_FILE):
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
    # Clear thumbnails/previews left behind by edited, removed or superseded
    # files (including PNG thumbnails from before THUMB_VERSION 2).
    threading.Thread(target=mediacache.prune, args=(THUMB_CACHE,), daemon=True).start()
    app.register_blueprint(bp)
    login_manager.init_app(app)
    login_manager.login_view = "rank.login"
    quiet_logs()
    app.run(host="0.0.0.0", port=args.port)

if __name__ == "__main__":
    run()
