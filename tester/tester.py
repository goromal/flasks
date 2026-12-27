import os
import json
import argparse
import sqlite3
import random
import re
import difflib
from datetime import datetime
import flask

import wormhole
import folio_source
import folio_fetch

parser = argparse.ArgumentParser()
parser.add_argument("--port", action="store", type=int, default=5757, help="Port to run the server on")
parser.add_argument("--subdomain", action="store", type=str, default="/tester", help="Subdomain for a reverse proxy")
parser.add_argument("--db-path", action="store", type=str, default="", help="Path to SQLite database")
parser.add_argument("--data-dir", action="store", type=str, default="", help="Data directory for uploads and DB")
args = parser.parse_args()

urlroot = args.subdomain
if urlroot != "/":
    urlroot += "/"
url_for_prefix = args.subdomain.replace("/", "").replace("-", "_")
if len(url_for_prefix) > 0:
    url_for_prefix += "."

bp = flask.Blueprint("tester", __name__, url_prefix=args.subdomain)

PWD = os.getcwd()
DATA_DIR = args.data_dir if (args.data_dir and args.data_dir.startswith("/")) else os.path.join(PWD, args.data_dir or "tester_data")
DB_PATH = args.db_path if (args.db_path and args.db_path.startswith("/")) else os.path.join(DATA_DIR, "tester.db")
FOLIO_CACHE_DIR = os.path.join(DATA_DIR, "folio_cache")

app = flask.Flask(__name__)


def _load_secret_key():
    key_file = os.path.join(DATA_DIR, ".secret_key")
    if os.path.exists(key_file):
        with open(key_file, "rb") as f:
            return f.read()
    os.makedirs(DATA_DIR, exist_ok=True)
    key = os.urandom(32)
    with open(key_file, "wb") as f:
        f.write(key)
    return key


app.secret_key = _load_secret_key()
# Cookies are shared by every app on the host, so the default name would clash.
app.config["SESSION_COOKIE_NAME"] = "tester_session"


# ── Database ──────────────────────────────────────────────────────────────────

def get_db():
    db = sqlite3.connect(DB_PATH)
    db.row_factory = sqlite3.Row
    return db


def init_db():
    os.makedirs(DATA_DIR, exist_ok=True)
    db = get_db()
    db.executescript("""
        CREATE TABLE IF NOT EXISTS exams (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            title           TEXT    NOT NULL,
            exam_type       TEXT    NOT NULL CHECK(exam_type IN ('rote','multiple_choice','short_answer')),
            created_at      TEXT    NOT NULL,
            source_material TEXT    NOT NULL DEFAULT '{}',
            content         TEXT    NOT NULL DEFAULT '{}'
        );
        CREATE TABLE IF NOT EXISTS results (
            id       INTEGER PRIMARY KEY AUTOINCREMENT,
            exam_id  INTEGER NOT NULL,
            taken_at TEXT    NOT NULL,
            score    REAL    NOT NULL,
            details  TEXT    NOT NULL DEFAULT '[]',
            FOREIGN KEY (exam_id) REFERENCES exams (id)
        );
        -- One saved in-progress attempt per exam; cleared when the exam is submitted.
        CREATE TABLE IF NOT EXISTS drafts (
            exam_id  INTEGER PRIMARY KEY,
            saved_at TEXT    NOT NULL,
            state    TEXT    NOT NULL DEFAULT '{}',
            FOREIGN KEY (exam_id) REFERENCES exams (id)
        );
        -- Shelves are many-to-many, like folio's library shelves.
        CREATE TABLE IF NOT EXISTS shelves (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            name       TEXT    NOT NULL UNIQUE COLLATE NOCASE,
            created_at TEXT    NOT NULL
        );
        CREATE TABLE IF NOT EXISTS exam_shelves (
            exam_id  INTEGER NOT NULL,
            shelf_id INTEGER NOT NULL,
            PRIMARY KEY (exam_id, shelf_id),
            FOREIGN KEY (exam_id) REFERENCES exams (id),
            FOREIGN KEY (shelf_id) REFERENCES shelves (id)
        );
    """)
    db.commit()
    db.close()


init_db()


# ── Helpers ───────────────────────────────────────────────────────────────────

def now_str():
    return datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC")


def fuzzy_score(a, b):
    return difflib.SequenceMatcher(None, a.lower().strip(), b.lower().strip()).ratio()


def chunk_text(text, delimiter):
    if delimiter == "sentence":
        chunks = re.split(r"(?<=[.!?])\s+", text.strip())
    elif delimiter == "paragraph":
        chunks = [p.strip() for p in text.split("\n\n") if p.strip()]
    else:  # line
        chunks = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return [c for c in chunks if c]


def fetch_url_content(url):
    import requests
    from bs4 import BeautifulSoup
    resp = requests.get(url, timeout=30)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    for tag in soup(["script", "style", "nav", "footer", "header"]):
        tag.decompose()
    return soup.get_text(separator="\n", strip=True)[:20000]


def get_api_key():
    key_path = os.path.expanduser("~/secrets/claude/api_key.txt")
    try:
        with open(key_path) as f:
            return f.read().strip()
    except OSError:
        raise RuntimeError(f"Claude API key not found at {key_path} — ensure the key file exists before using AI exam features")


def call_claude(prompt):
    import anthropic
    client = anthropic.Anthropic(api_key=get_api_key())
    message = client.messages.create(
        model="claude-opus-4-6",
        max_tokens=4096,
        messages=[{"role": "user", "content": prompt}],
    )
    return message.content[0].text


def extract_json_array(text):
    match = re.search(r"\[.*\]", text, re.DOTALL)
    if not match:
        raise ValueError("No JSON array found in API response")
    return json.loads(match.group())


# ── Routes ────────────────────────────────────────────────────────────────────

@bp.route("/")
def index():
    db = get_db()
    exams = db.execute("SELECT * FROM exams ORDER BY created_at DESC").fetchall()
    exam_list = []
    for e in exams:
        last = db.execute(
            "SELECT score, taken_at FROM results WHERE exam_id = ? ORDER BY taken_at DESC LIMIT 1",
            (e["id"],),
        ).fetchone()
        draft = db.execute("SELECT saved_at FROM drafts WHERE exam_id = ?", (e["id"],)).fetchone()
        exam_list.append({
            "id": e["id"],
            "title": e["title"],
            "exam_type": e["exam_type"],
            "created_at": e["created_at"],
            "last_score": round(last["score"] * 100) if last else None,
            "last_taken": last["taken_at"] if last else None,
            "draft_saved_at": draft["saved_at"] if draft else None,
            "shelf_ids": _exam_shelf_ids(db, e["id"]),
        })
    shelves = _list_shelves(db)
    db.close()
    return flask.render_template("index.html", urlroot=urlroot, exams=exam_list, shelves=shelves)


@bp.route("/create", methods=["GET", "POST"])
def create():
    if flask.request.method == "GET":
        return flask.render_template("create.html", urlroot=urlroot)

    exam_type = flask.request.form.get("exam_type", "")
    title = flask.request.form.get("title", "").strip()

    if not title:
        flask.flash("Title is required.")
        return flask.redirect(flask.url_for(url_for_prefix + "create"))

    if exam_type == "rote":
        return _create_rote(title)
    elif exam_type in ("multiple_choice", "short_answer"):
        return _create_ai_exam(title, exam_type)
    else:
        flask.flash("Invalid exam type.")
        return flask.redirect(flask.url_for(url_for_prefix + "create"))


# ── folio-sourced exams ─────────────────────────────────────────────────────

@bp.route("/create-folio", methods=["GET"])
def create_folio():
    return flask.render_template("create_folio.html", urlroot=urlroot)


@bp.route("/api/folio/browse", methods=["GET"])
def folio_browse():
    host = (flask.request.args.get("host") or "").strip()
    path = flask.request.args.get("path") or ""
    try:
        if not path:
            path = wormhole.home(host)
        entries = wormhole.list_dir(host, path)
    except wormhole.WormholeError as e:
        return flask.jsonify({"error": str(e)}), 502
    return flask.jsonify({
        "path": path,
        "dirs": [e["name"] for e in entries if e["is_dir"]],
        "files": [e["name"] for e in entries
                  if not e["is_dir"] and e["name"].lower().endswith(".db")],
    })


@bp.route("/api/folio/books", methods=["POST"])
def folio_books():
    data = flask.request.get_json(force=True, silent=True) or {}
    host = (data.get("host") or "").strip()
    path = (data.get("path") or "").strip()
    if not path:
        return flask.jsonify({"error": "path required"}), 400
    try:
        db_path = folio_fetch.fetch_db(host, path, FOLIO_CACHE_DIR)
    except wormhole.WormholeError as e:
        return flask.jsonify({"error": str(e)}), 502
    conn = folio_source.open_ro(db_path)
    try:
        return flask.jsonify({"books": folio_source.list_books(conn)})
    finally:
        conn.close()


@bp.route("/api/folio/chapters", methods=["POST"])
def folio_chapters():
    data = flask.request.get_json(force=True, silent=True) or {}
    host = (data.get("host") or "").strip()
    path = (data.get("path") or "").strip()
    book_id = data.get("book_id")
    if not path or book_id is None:
        return flask.jsonify({"error": "path and book_id required"}), 400
    db_path = folio_fetch.cache_path(host, path, FOLIO_CACHE_DIR)
    if not os.path.exists(db_path):
        try:
            db_path = folio_fetch.fetch_db(host, path, FOLIO_CACHE_DIR)
        except wormhole.WormholeError as e:
            return flask.jsonify({"error": str(e)}), 502
    conn = folio_source.open_ro(db_path)
    try:
        return flask.jsonify({"chapters": folio_source.list_chapters(conn, int(book_id))})
    finally:
        conn.close()


@bp.route("/create-folio", methods=["POST"])
def create_folio_submit():
    form = flask.request.form
    exam_type = form.get("exam_type", "")
    title = form.get("title", "").strip()
    host = (form.get("host") or "").strip()
    path = (form.get("path") or "").strip()
    book_id = form.get("book_id", "")
    emphasis = form.get("emphasis", "").strip()
    include_chapter_text = form.get("include_chapter_text") == "on"
    chapter_ids = [int(c) for c in form.getlist("chapter_ids") if c.strip().isdigit()]
    try:
        num_q = max(1, min(30, int(form.get("num_questions", "10"))))
    except ValueError:
        num_q = 10

    if not title:
        flask.flash("Title is required.")
        return flask.redirect(flask.url_for(url_for_prefix + "create_folio"))
    if exam_type not in ("multiple_choice", "short_answer"):
        flask.flash("Invalid exam type.")
        return flask.redirect(flask.url_for(url_for_prefix + "create_folio"))
    if not path or not book_id:
        flask.flash("Select a folio database and a book.")
        return flask.redirect(flask.url_for(url_for_prefix + "create_folio"))

    try:
        db_path = folio_fetch.cache_path(host, path, FOLIO_CACHE_DIR)
        if not os.path.exists(db_path):
            db_path = folio_fetch.fetch_db(host, path, FOLIO_CACHE_DIR)
    except wormhole.WormholeError as e:
        flask.flash(f"Could not read folio database: {e}")
        return flask.redirect(flask.url_for(url_for_prefix + "create_folio"))

    conn = folio_source.open_ro(db_path)
    try:
        materials = folio_source.gather_study_materials(
            conn, int(book_id), chapter_ids=chapter_ids,
            include_block_text=include_chapter_text)
    finally:
        conn.close()
    source_texts = folio_source.compose_source_texts(materials)

    if not source_texts:
        flask.flash("This book/chapter selection has no study materials to build an exam from.")
        return flask.redirect(flask.url_for(url_for_prefix + "create_folio"))

    source_material = json.dumps({"folio": {
        "host": host, "db_path": path, "book_id": int(book_id),
        "book_title": materials["book"]["title"], "chapters": chapter_ids,
        "include_chapter_text": include_chapter_text}, "emphasis": emphasis})
    try:
        count = _generate_and_store_exam(
            title, exam_type, source_texts, [], num_q, emphasis, source_material)
    except Exception as exc:
        flask.flash(f"Error generating exam via AI: {exc}")
        return flask.redirect(flask.url_for(url_for_prefix + "create_folio"))

    flask.flash(f"Exam created from “{materials['book']['title']}” with {count} questions.")
    return flask.redirect(flask.url_for(url_for_prefix + "index"))


def _store_exam(title, exam_type, source_material, content):
    db = get_db()
    cur = db.execute(
        "INSERT INTO exams (title, exam_type, created_at, source_material, content) VALUES (?,?,?,?,?)",
        (title, exam_type, now_str(), source_material, json.dumps(content)),
    )
    exam_id = cur.lastrowid
    db.commit()
    db.close()
    return exam_id


def split_atoms(text):
    """Split rote text into atomic units: prefer lines, fall back to sentences
    if newlines were lost."""
    atoms = chunk_text(text, "line")
    if len(atoms) < 2:
        atoms = chunk_text(text, "sentence")
    return atoms


def _create_rote(title):
    text = flask.request.form.get("text", "").strip()

    if not text:
        flask.flash("Text is required for rote memorization exams.")
        return flask.redirect(flask.url_for(url_for_prefix + "create"))

    atoms = split_atoms(text)
    if len(atoms) < 2:
        flask.flash("Could not split text into at least 2 units. Try adding newlines between sections.")
        return flask.redirect(flask.url_for(url_for_prefix + "create"))

    _store_exam(title, "rote", "{}", {"full_text": text, "atoms": atoms})
    flask.flash(f"Rote exam created with {len(atoms)} units.")
    return flask.redirect(flask.url_for(url_for_prefix + "index"))


def _generate_and_store_exam(title, exam_type, source_texts, topics, num_q, emphasis, source_material):
    """Compose the prompt from source_texts (+ optional topics), generate the
    exam via Claude, and store it. Returns the number of questions. Raises on
    Claude/JSON failure (callers flash + redirect)."""
    combined = "\n\n".join(source_texts)[:40000]
    emphasis_block = f"\n\nPoints of emphasis:\n{emphasis}" if emphasis else ""
    topics_block = ("Topics to draw on from your own knowledge:\n"
                    + "\n".join(f"- {t}" for t in topics)) if topics else ""

    if source_texts and topics:
        material_section = f"Source material:\n{combined}\n\n{topics_block}"
    elif source_texts:
        material_section = f"Source material:\n{combined}"
    else:
        material_section = topics_block

    if exam_type == "multiple_choice":
        prompt = (
            f"You are a quiz master. Create exactly {num_q} multiple choice questions based on the following. "
            f"For topic-based questions, draw on your own knowledge.\n\n{material_section}{emphasis_block}\n\n"
            f"Return ONLY a valid JSON array, no other text:\n"
            f'[{{"question":"...","options":["a","b","c","d"],"correct":0}}]\n\n'
            f'"correct" is the 0-based index of the correct option.'
        )
    else:  # short_answer
        prompt = (
            f"You are a quiz master. Create exactly {num_q} short answer questions based on the following. "
            f"For topic-based questions, draw on your own knowledge.\n\n{material_section}{emphasis_block}\n\n"
            f'Return ONLY a valid JSON array of question strings, no other text:\n["question 1","question 2",...]'
        )

    response = call_claude(prompt)
    questions = extract_json_array(response)
    _store_exam(title, exam_type, source_material, {"questions": questions})
    return len(questions)


def _create_ai_exam(title, exam_type):
    urls = [u.strip() for u in flask.request.form.get("urls", "").splitlines() if u.strip()]
    emphasis = flask.request.form.get("emphasis", "").strip()
    try:
        num_q = max(1, min(30, int(flask.request.form.get("num_questions", "10"))))
    except ValueError:
        num_q = 10

    source_texts = []
    for url in urls:
        try:
            source_texts.append(f"[Source: {url}]\n{fetch_url_content(url)}")
        except Exception as exc:
            flask.flash(f"Could not fetch {url}: {exc}")

    for f in flask.request.files.getlist("files"):
        if f and f.filename:
            try:
                source_texts.append(f"[File: {f.filename}]\n{f.read().decode('utf-8', errors='replace')[:20000]}")
            except Exception as exc:
                flask.flash(f"Could not read {f.filename}: {exc}")

    pasted = flask.request.form.get("pasted_text", "").strip()
    if pasted:
        source_texts.append(f"[Pasted text]\n{pasted[:20000]}")

    topics = [t.strip() for t in flask.request.form.get("topics", "").splitlines() if t.strip()]

    if not source_texts and not topics:
        flask.flash("No source material provided (URLs, files, pasted text, or topics required).")
        return flask.redirect(flask.url_for(url_for_prefix + "create"))

    source_material = json.dumps({"urls": urls, "emphasis": emphasis})
    try:
        count = _generate_and_store_exam(
            title, exam_type, source_texts, topics, num_q, emphasis, source_material)
    except Exception as exc:
        flask.flash(f"Error generating exam via AI: {exc}")
        return flask.redirect(flask.url_for(url_for_prefix + "create"))

    flask.flash(f"Exam created with {count} questions.")
    return flask.redirect(flask.url_for(url_for_prefix + "index"))


@bp.route("/exam/<int:exam_id>/delete", methods=["POST"])
def delete_exam(exam_id):
    db = get_db()
    db.execute("DELETE FROM results WHERE exam_id = ?", (exam_id,))
    db.execute("DELETE FROM drafts WHERE exam_id = ?", (exam_id,))
    db.execute("DELETE FROM exam_shelves WHERE exam_id = ?", (exam_id,))
    db.execute("DELETE FROM exams WHERE id = ?", (exam_id,))
    db.commit()
    db.close()
    flask.flash("Exam deleted.")
    return flask.redirect(flask.url_for(url_for_prefix + "index"))


@bp.route("/exam/<int:exam_id>/take")
def take_exam(exam_id):
    db = get_db()
    exam = db.execute("SELECT * FROM exams WHERE id = ?", (exam_id,)).fetchone()
    db.close()
    if not exam:
        flask.flash("Exam not found.")
        return flask.redirect(flask.url_for(url_for_prefix + "index"))

    exam = dict(exam)
    content = json.loads(exam["content"])
    draft = _get_draft(exam_id)

    if exam["exam_type"] == "rote":
        atoms = content.get("atoms") or content.get("chunks", [])
        return flask.render_template(
            "take_rote.html",
            urlroot=urlroot,
            exam=exam,
            draft=draft,
            atoms_json=json.dumps(atoms),
            atom_count=len(atoms),
        )
    elif exam["exam_type"] == "multiple_choice":
        return flask.render_template(
            "take_mc.html",
            urlroot=urlroot,
            exam=exam,
            draft=draft,
            questions=content["questions"],
        )
    else:  # short_answer
        return flask.render_template(
            "take_sa.html",
            urlroot=urlroot,
            exam=exam,
            draft=draft,
            questions=content["questions"],
        )


# ── Saved progress ────────────────────────────────────────────────────────────
# A draft is the take page's form state ({"fields": {name: value}, "chunk_size": n}),
# stored opaquely and handed back to the same page to restore.

def _get_draft(exam_id):
    db = get_db()
    row = db.execute("SELECT saved_at, state FROM drafts WHERE exam_id = ?", (exam_id,)).fetchone()
    db.close()
    if not row:
        return None
    return {"saved_at": row["saved_at"], "state": json.loads(row["state"])}


def _clear_draft(exam_id):
    db = get_db()
    db.execute("DELETE FROM drafts WHERE exam_id = ?", (exam_id,))
    db.commit()
    db.close()


@bp.route("/exam/<int:exam_id>/progress", methods=["GET"])
def get_progress(exam_id):
    _api_exam(exam_id)
    return flask.jsonify({"draft": _get_draft(exam_id)})


@bp.route("/exam/<int:exam_id>/progress", methods=["PUT"])
def save_progress(exam_id):
    _api_exam(exam_id)
    state = flask.request.get_json(silent=True)
    if not isinstance(state, dict):
        raise ApiError("JSON object body required")
    saved_at = now_str()
    db = get_db()
    db.execute(
        "INSERT INTO drafts (exam_id, saved_at, state) VALUES (?,?,?) "
        "ON CONFLICT(exam_id) DO UPDATE SET saved_at = excluded.saved_at, state = excluded.state",
        (exam_id, saved_at, json.dumps(state)),
    )
    db.commit()
    db.close()
    return flask.jsonify({"saved_at": saved_at})


@bp.route("/exam/<int:exam_id>/progress", methods=["DELETE"])
def discard_progress(exam_id):
    _clear_draft(exam_id)
    return flask.jsonify({"ok": True})


# ── Shelves ───────────────────────────────────────────────────────────────────

def _list_shelves(db):
    rows = db.execute(
        "SELECT s.id, s.name, COUNT(es.exam_id) AS exam_count FROM shelves s "
        "LEFT JOIN exam_shelves es ON es.shelf_id = s.id "
        "GROUP BY s.id ORDER BY s.name COLLATE NOCASE").fetchall()
    return [dict(r) for r in rows]


def _exam_shelf_ids(db, exam_id):
    return [r["shelf_id"] for r in db.execute(
        "SELECT shelf_id FROM exam_shelves WHERE exam_id = ? ORDER BY shelf_id", (exam_id,))]


def _shelf_name(data):
    name = (data.get("name") or "").strip() if isinstance(data, dict) else ""
    if not name:
        raise ApiError("name required")
    return name


@bp.route("/shelves", methods=["GET"])
def list_shelves():
    db = get_db()
    shelves = _list_shelves(db)
    db.close()
    return flask.jsonify({"shelves": shelves})


@bp.route("/shelves", methods=["POST"])
def create_shelf():
    name = _shelf_name(flask.request.get_json(silent=True))
    db = get_db()
    try:
        cur = db.execute("INSERT INTO shelves (name, created_at) VALUES (?,?)", (name, now_str()))
        db.commit()
    except sqlite3.IntegrityError:
        raise ApiError("A shelf with that name already exists.", 409)
    finally:
        db.close()
    return flask.jsonify({"id": cur.lastrowid, "name": name, "exam_count": 0}), 201


@bp.route("/shelves/<int:shelf_id>", methods=["PATCH"])
def rename_shelf(shelf_id):
    name = _shelf_name(flask.request.get_json(silent=True))
    db = get_db()
    try:
        cur = db.execute("UPDATE shelves SET name = ? WHERE id = ?", (name, shelf_id))
        db.commit()
    except sqlite3.IntegrityError:
        raise ApiError("A shelf with that name already exists.", 409)
    finally:
        db.close()
    if cur.rowcount == 0:
        raise ApiError("shelf not found", 404)
    return flask.jsonify({"id": shelf_id, "name": name})


@bp.route("/shelves/<int:shelf_id>", methods=["DELETE"])
def delete_shelf(shelf_id):
    db = get_db()
    db.execute("DELETE FROM exam_shelves WHERE shelf_id = ?", (shelf_id,))
    db.execute("DELETE FROM shelves WHERE id = ?", (shelf_id,))
    db.commit()
    db.close()
    return flask.jsonify({"ok": True})


@bp.route("/exam/<int:exam_id>/shelves", methods=["PUT"])
def set_exam_shelves(exam_id):
    _api_exam(exam_id)
    data = flask.request.get_json(silent=True)
    ids = data.get("shelf_ids") if isinstance(data, dict) else None
    if not (isinstance(ids, list) and all(type(i) is int for i in ids)):
        raise ApiError("shelf_ids must be a list of integers")
    db = get_db()
    known = {r["id"] for r in db.execute("SELECT id FROM shelves")}
    if not set(ids) <= known:
        db.close()
        raise ApiError("unknown shelf id", 404)
    db.execute("DELETE FROM exam_shelves WHERE exam_id = ?", (exam_id,))
    db.executemany("INSERT INTO exam_shelves (exam_id, shelf_id) VALUES (?,?)",
                   [(exam_id, i) for i in set(ids)])
    db.commit()
    shelf_ids = _exam_shelf_ids(db, exam_id)
    db.close()
    return flask.jsonify({"shelf_ids": shelf_ids})


@bp.route("/exam/<int:exam_id>/passage")
def view_passage(exam_id):
    db = get_db()
    exam = db.execute("SELECT * FROM exams WHERE id = ?", (exam_id,)).fetchone()
    db.close()
    if not exam:
        flask.flash("Exam not found.")
        return flask.redirect(flask.url_for(url_for_prefix + "index"))
    exam = dict(exam)
    content = json.loads(exam["content"])
    atoms = content.get("atoms") or content.get("chunks", [])
    return flask.render_template(
        "passage.html",
        urlroot=urlroot,
        exam=exam,
        atoms=atoms,
    )


@bp.route("/exam/<int:exam_id>/submit", methods=["POST"])
def submit_exam(exam_id):
    db = get_db()
    exam = db.execute("SELECT * FROM exams WHERE id = ?", (exam_id,)).fetchone()
    db.close()
    if not exam:
        flask.flash("Exam not found.")
        return flask.redirect(flask.url_for(url_for_prefix + "index"))

    exam = dict(exam)
    content = json.loads(exam["content"])

    if exam["exam_type"] == "rote":
        result_id = _grade_rote(exam_id, content)
    elif exam["exam_type"] == "multiple_choice":
        result_id = _grade_mc(exam_id, content)
    else:
        result_id = _grade_sa(exam_id, content)

    if result_id is None:
        return flask.redirect(flask.url_for(url_for_prefix + "take_exam", exam_id=exam_id))

    _clear_draft(exam_id)
    return flask.redirect(flask.url_for(url_for_prefix + "result", result_id=result_id))


def _store_result(exam_id, overall, details):
    db = get_db()
    cur = db.execute(
        "INSERT INTO results (exam_id, taken_at, score, details) VALUES (?,?,?,?)",
        (exam_id, now_str(), overall, json.dumps(details)),
    )
    result_id = cur.lastrowid
    db.commit()
    db.close()
    return result_id


def grade_rote(exam_id, content, chunk_size, blank_indices, answers):
    """Fuzzy-grade answers[i] against the chunk at blank_indices[i]."""
    atoms = content.get("atoms") or content.get("chunks", [])
    # Re-derive chunks the same way the client did
    chunks = [" ".join(atoms[i:i + chunk_size]) for i in range(0, len(atoms), chunk_size)]
    THRESHOLD = 0.80

    details = []
    correct_count = 0
    for idx, user_answer in zip(blank_indices, answers):
        if not (isinstance(idx, int) and 0 <= idx < len(chunks)):
            continue
        actual = chunks[idx]
        score = fuzzy_score(actual, user_answer)
        is_correct = score >= THRESHOLD
        if is_correct:
            correct_count += 1
        details.append({
            "chunk_index": idx,
            "chunk": actual,
            "user_answer": user_answer,
            "score": round(score, 3),
            "correct": is_correct,
        })

    overall = correct_count / len(details) if details else 0.0
    return _store_result(exam_id, overall, details)


def grade_mc(exam_id, content, answers):
    """answers[i] is the chosen 0-based option index for question i (-1 = unanswered)."""
    questions = content["questions"]
    details = []
    correct_count = 0
    for i, q in enumerate(questions):
        user_idx = answers[i] if i < len(answers) else -1
        is_correct = user_idx == q["correct"]
        if is_correct:
            correct_count += 1
        details.append({
            "question": q["question"],
            "options": q["options"],
            "correct": q["correct"],
            "user_answer": user_idx,
            "is_correct": is_correct,
        })

    overall = correct_count / len(questions) if questions else 0.0
    return _store_result(exam_id, overall, details)


def grade_sa(exam_id, content, answers, grades=None):
    """Grade short answers via Claude, or record caller-supplied grades
    ([{"score": 0.0-1.0, "justification": "..."}], one per question) as-is.
    Raises on Claude/JSON failure."""
    questions = content["questions"]
    answers = [answers[i] if i < len(answers) else "" for i in range(len(questions))]

    if grades is not None:
        details = [{
            "question": q,
            "user_answer": a,
            "score": float(g.get("score", 0)),
            "justification": g.get("justification", ""),
        } for q, a, g in zip(questions, answers, grades)]
    else:
        qa_text = "\n".join(
            f"Q{i+1}: {q}\nA{i+1}: {a}" for i, (q, a) in enumerate(zip(questions, answers))
        )
        prompt = (
            f"You are a teacher grading a short answer exam. Grade each student answer.\n\n"
            f"Questions and student answers:\n{qa_text}\n\n"
            f"Return ONLY a valid JSON array, no other text:\n"
            f'[{{"question":"...","user_answer":"...","score":0.8,"justification":"..."}}]\n\n'
            f'"score" is a float 0.0–1.0. Be fair but accurate.'
        )
        details = extract_json_array(call_claude(prompt))

    overall = sum(d.get("score", 0) for d in details) / len(details) if details else 0.0
    return _store_result(exam_id, overall, details)


def _grade_rote(exam_id, content):
    try:
        chunk_size = max(1, int(flask.request.form.get("chunk_size", "1")))
    except ValueError:
        chunk_size = 1
    try:
        blank_indices = json.loads(flask.request.form.get("blank_indices", "[]"))
    except (json.JSONDecodeError, ValueError):
        blank_indices = []
    answers = [flask.request.form.get(f"answer_{i}", "").strip() for i in range(len(blank_indices))]
    return grade_rote(exam_id, content, chunk_size, blank_indices, answers)


def _grade_mc(exam_id, content):
    answers = []
    for i in range(len(content["questions"])):
        raw = flask.request.form.get(f"answer_{i}")
        answers.append(int(raw) if raw is not None else -1)
    return grade_mc(exam_id, content, answers)


def _grade_sa(exam_id, content):
    answers = [flask.request.form.get(f"answer_{i}", "").strip() for i in range(len(content["questions"]))]
    try:
        return grade_sa(exam_id, content, answers)
    except Exception as exc:
        flask.flash(f"Error grading exam via AI: {exc}")
        return None


@bp.route("/exam/<int:exam_id>/results")
def exam_results(exam_id):
    db = get_db()
    exam = db.execute("SELECT * FROM exams WHERE id = ?", (exam_id,)).fetchone()
    if not exam:
        db.close()
        flask.flash("Exam not found.")
        return flask.redirect(flask.url_for(url_for_prefix + "index"))
    results = db.execute(
        "SELECT id, taken_at, score FROM results WHERE exam_id = ? ORDER BY taken_at DESC",
        (exam_id,),
    ).fetchall()
    db.close()
    return flask.render_template(
        "results.html",
        urlroot=urlroot,
        exam=dict(exam),
        results=[dict(r) for r in results],
    )


@bp.route("/result/<int:result_id>")
def result(result_id):
    db = get_db()
    res = db.execute("SELECT * FROM results WHERE id = ?", (result_id,)).fetchone()
    if not res:
        db.close()
        flask.flash("Result not found.")
        return flask.redirect(flask.url_for(url_for_prefix + "index"))
    res = dict(res)
    exam = dict(db.execute("SELECT * FROM exams WHERE id = ?", (res["exam_id"],)).fetchone())
    db.close()
    details = json.loads(res["details"])
    return flask.render_template(
        "result.html",
        urlroot=urlroot,
        exam=exam,
        result=res,
        details=details,
        score_pct=round(res["score"] * 100),
    )


# ── Agent API ─────────────────────────────────────────────────────────────────
# JSON backdoor for agents: create exams from caller-supplied content (no AI
# generation) and submit answers directly, bypassing the HTML take/submit flow.

class ApiError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


@bp.errorhandler(ApiError)
def _api_error(exc):
    return flask.jsonify({"error": str(exc)}), exc.status


def _api_exam(exam_id):
    db = get_db()
    exam = db.execute("SELECT * FROM exams WHERE id = ?", (exam_id,)).fetchone()
    db.close()
    if not exam:
        raise ApiError("exam not found", 404)
    exam = dict(exam)
    exam["source_material"] = json.loads(exam["source_material"])
    exam["content"] = json.loads(exam["content"])
    return exam


def _api_result(result_id):
    db = get_db()
    res = db.execute("SELECT * FROM results WHERE id = ?", (result_id,)).fetchone()
    db.close()
    if not res:
        raise ApiError("result not found", 404)
    res = dict(res)
    res["details"] = json.loads(res["details"])
    return res


def _api_rote_content(data):
    atoms = data.get("atoms")
    if atoms is not None:
        if not (isinstance(atoms, list) and all(isinstance(a, str) and a.strip() for a in atoms)):
            raise ApiError("atoms must be a list of non-empty strings")
        atoms = [a.strip() for a in atoms]
        text = "\n".join(atoms)
    else:
        text = (data.get("text") or "").strip()
        if not text:
            raise ApiError("rote exams require text or atoms")
        atoms = split_atoms(text)
    if len(atoms) < 2:
        raise ApiError("rote exams need at least 2 units")
    return {"full_text": text, "atoms": atoms}


def _api_mc_content(data):
    questions = data.get("questions")
    if not (isinstance(questions, list) and questions):
        raise ApiError("multiple_choice exams require a non-empty questions list")
    for i, q in enumerate(questions):
        ok = (isinstance(q, dict) and isinstance(q.get("question"), str)
              and isinstance(q.get("options"), list) and len(q["options"]) >= 2
              and all(isinstance(o, str) for o in q["options"])
              and type(q.get("correct")) is int and 0 <= q["correct"] < len(q["options"]))
        if not ok:
            raise ApiError(f'questions[{i}] must be {{"question": str, "options": [str, ...] (2+), '
                           f'"correct": 0-based index}}')
    return {"questions": [{"question": q["question"], "options": q["options"],
                           "correct": q["correct"]} for q in questions]}


def _api_sa_content(data):
    questions = data.get("questions")
    if not (isinstance(questions, list) and questions
            and all(isinstance(q, str) and q.strip() for q in questions)):
        raise ApiError("short_answer exams require a non-empty list of question strings")
    return {"questions": [q.strip() for q in questions]}


_API_CONTENT = {
    "rote": _api_rote_content,
    "multiple_choice": _api_mc_content,
    "short_answer": _api_sa_content,
}


@bp.route("/api/exams", methods=["GET"])
def api_list_exams():
    db = get_db()
    exams = db.execute(
        "SELECT id, title, exam_type, created_at FROM exams ORDER BY created_at DESC").fetchall()
    db.close()
    return flask.jsonify({"exams": [dict(e) for e in exams]})


@bp.route("/api/exams", methods=["POST"])
def api_create_exam():
    data = flask.request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ApiError("JSON object body required")
    title = (data.get("title") or "").strip()
    exam_type = data.get("exam_type", "")
    if not title:
        raise ApiError("title required")
    if exam_type not in _API_CONTENT:
        raise ApiError(f"exam_type must be one of {sorted(_API_CONTENT)}")
    content = _API_CONTENT[exam_type](data)
    source_material = data.get("source_material", {})
    if not isinstance(source_material, dict):
        raise ApiError("source_material must be an object")
    source_material = dict(source_material, created_via="api")
    exam_id = _store_exam(title, exam_type, json.dumps(source_material), content)
    return flask.jsonify(_api_exam(exam_id)), 201


@bp.route("/api/exams/<int:exam_id>", methods=["GET"])
def api_get_exam(exam_id):
    return flask.jsonify(_api_exam(exam_id))


@bp.route("/api/exams/<int:exam_id>/submit", methods=["POST"])
def api_submit_exam(exam_id):
    exam = _api_exam(exam_id)
    content = exam["content"]
    data = flask.request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ApiError("JSON object body required")
    answers = data.get("answers")
    if not isinstance(answers, list):
        raise ApiError("answers list required")

    if exam["exam_type"] == "rote":
        chunk_size = data.get("chunk_size", 1)
        if type(chunk_size) is not int or chunk_size < 1:
            raise ApiError("chunk_size must be a positive integer")
        atoms = content.get("atoms") or content.get("chunks", [])
        n_chunks = -(-len(atoms) // chunk_size)
        if not all(isinstance(a, dict) and type(a.get("chunk_index")) is int
                   and 0 <= a["chunk_index"] < n_chunks and isinstance(a.get("answer"), str)
                   for a in answers) or not answers:
            raise ApiError(f'answers must be a non-empty list of {{"chunk_index": 0..{n_chunks - 1}, '
                           f'"answer": str}} (chunks of {chunk_size} atom(s))')
        result_id = grade_rote(exam_id, content, chunk_size,
                               [a["chunk_index"] for a in answers],
                               [a["answer"].strip() for a in answers])

    elif exam["exam_type"] == "multiple_choice":
        n = len(content["questions"])
        if len(answers) != n or not all(a is None or type(a) is int for a in answers):
            raise ApiError(f"answers must be {n} option indices (null = unanswered)")
        result_id = grade_mc(exam_id, content, [-1 if a is None else a for a in answers])

    else:  # short_answer
        n = len(content["questions"])
        if len(answers) != n or not all(isinstance(a, str) for a in answers):
            raise ApiError(f"answers must be {n} strings")
        grades = data.get("grades")
        if grades is not None and not (
                isinstance(grades, list) and len(grades) == n
                and all(isinstance(g, dict) and isinstance(g.get("score"), (int, float))
                        and not isinstance(g["score"], bool) and 0 <= g["score"] <= 1
                        for g in grades)):
            raise ApiError(f'grades must be {n} objects {{"score": 0.0-1.0, "justification": str}}')
        try:
            result_id = grade_sa(exam_id, content, [a.strip() for a in answers], grades)
        except Exception as exc:
            raise ApiError(f"AI grading failed: {exc}", 502)

    _clear_draft(exam_id)
    return flask.jsonify(_api_result(result_id)), 201


@bp.route("/api/results/<int:result_id>", methods=["GET"])
def api_get_result(result_id):
    return flask.jsonify(_api_result(result_id))


def run():
    global args
    app.register_blueprint(bp)
    app.run(host="0.0.0.0", port=args.port)


if __name__ == "__main__":
    run()
