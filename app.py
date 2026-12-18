"""BruteForce: a small single-user Flask app.

Tap an activity, check the numbers (pre-filled from last time), tap Save.
The date and time are recorded automatically.

Run for development:
    BRUTEFORCE_INSECURE_COOKIES=1 flask --app app run --debug
Set your password once:
    flask --app app set-password
"""
import csv
import io
import os
import secrets
import sqlite3
import time
from datetime import datetime, timedelta
from functools import wraps
from zoneinfo import ZoneInfo

import click
from flask import (Flask, Response, abort, flash, g, redirect, render_template,
                   request, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("BRUTEFORCE_DATA_DIR", os.path.join(BASE_DIR, "data"))
DB_PATH = os.path.join(DATA_DIR, "bruteforce.db")
PAGE_SIZE = 40

# Timestamps are stored as local wall-clock time. Set APP_TZ (e.g.
# "America/Halifax") if your server clock is not in your own time zone.
TZ = ZoneInfo(os.environ["APP_TZ"]) if os.environ.get("APP_TZ") else None

os.makedirs(DATA_DIR, mode=0o700, exist_ok=True)


def load_secret_key():
    path = os.path.join(DATA_DIR, "secret_key")
    if not os.path.exists(path):
        fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(secrets.token_hex(32))
    with open(path) as fh:
        return fh.read().strip()


app = Flask(__name__)
app.config.update(
    SECRET_KEY=load_secret_key(),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    # Cookies are HTTPS-only unless you explicitly relax this for local testing.
    SESSION_COOKIE_SECURE=os.environ.get("BRUTEFORCE_INSECURE_COOKIES") != "1",
    PERMANENT_SESSION_LIFETIME=timedelta(days=60),
)

if os.environ.get("BRUTEFORCE_PROXY") == "1":
    # Behind nginx/Apache: trust one proxy hop for client IP and scheme.
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)


# --------------------------------------------------------------------------
# Database
# --------------------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS activities (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    position INTEGER NOT NULL DEFAULT 0,
    archived INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS fields (
    id INTEGER PRIMARY KEY,
    activity_id INTEGER NOT NULL REFERENCES activities(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    unit TEXT NOT NULL DEFAULT '',
    position INTEGER NOT NULL DEFAULT 0,
    totals INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS entries (
    id INTEGER PRIMARY KEY,
    activity_id INTEGER NOT NULL REFERENCES activities(id) ON DELETE CASCADE,
    logged_at TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS entry_values (
    entry_id INTEGER NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    field_id INTEGER NOT NULL REFERENCES fields(id) ON DELETE CASCADE,
    value REAL NOT NULL,
    PRIMARY KEY (entry_id, field_id)
);
CREATE INDEX IF NOT EXISTS idx_entries_logged ON entries(logged_at DESC);
"""

# Starter activities: (name, [(field, unit[, add_up_in_totals]), ...]).
# Edit freely in the app.
SEED = [
    ("Run", [("Distance", "km"), ("Time", "min")]),
    ("Walk", [("Distance", "km"), ("Time", "min")]),
    ("Bike", [("Distance", "km"), ("Time", "min")]),
    ("Squats", [("Sets", ""), ("Reps", ""), ("Weight", "kg", 0)]),
    ("Push-ups", [("Sets", ""), ("Reps", "")]),
    ("Plank", [("Time", "sec")]),
]


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    db = sqlite3.connect(DB_PATH)
    db.executescript(SCHEMA)
    columns = [r[1] for r in db.execute("PRAGMA table_info(fields)")]
    if "totals" not in columns:  # database from an earlier version
        db.execute("ALTER TABLE fields ADD COLUMN totals INTEGER NOT NULL DEFAULT 1")
    if db.execute("SELECT COUNT(*) FROM activities").fetchone()[0] == 0:
        for pos, (name, fields) in enumerate(SEED):
            cur = db.execute(
                "INSERT INTO activities (name, position) VALUES (?, ?)", (name, pos))
            for fpos, (fname, unit, *rest) in enumerate(fields):
                db.execute(
                    "INSERT INTO fields (activity_id, name, unit, position, totals) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (cur.lastrowid, fname, unit, fpos, rest[0] if rest else 1))
    db.commit()
    db.close()
    os.chmod(DB_PATH, 0o600)


init_db()


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
def now():
    return datetime.now(TZ).replace(second=0, microsecond=0, tzinfo=None)


def num(value):
    """5.0 -> '5', 5.25 -> '5.25'"""
    if value is None:
        return ""
    return f"{value:.6f}".rstrip("0").rstrip(".")


def total_num(value):
    """1280.0 -> '1,280', 5.25 -> '5.25'"""
    return f"{value:,.2f}".rstrip("0").rstrip(".")


def all_time_totals(db):
    """Per-activity day counts and sums, plus an overall summary."""
    counts = {r["activity_id"]: r for r in db.execute(
        """SELECT activity_id, COUNT(*) AS entries,
                  COUNT(DISTINCT substr(logged_at, 1, 10)) AS days
           FROM entries GROUP BY activity_id""")}
    sums = {}
    for r in db.execute(
            """SELECT f.activity_id, f.name, f.unit, SUM(v.value) AS total
               FROM entry_values v JOIN fields f ON f.id = v.field_id
               WHERE f.totals = 1
               GROUP BY f.id ORDER BY f.position, f.id"""):
        label = r["unit"] or r["name"].lower()
        sums.setdefault(r["activity_id"], []).append(f"{total_num(r['total'])} {label}")
    rows = []
    for a in db.execute("SELECT id, name FROM activities ORDER BY archived, position, id"):
        c = counts.get(a["id"])
        if c:
            rows.append({"name": a["name"], "days": c["days"],
                         "sums": " · ".join(sums.get(a["id"], []))})
    days, first = db.execute(
        "SELECT COUNT(DISTINCT substr(logged_at, 1, 10)), MIN(logged_at) FROM entries").fetchone()
    since = datetime.fromisoformat(first).strftime("%b %-d, %Y") if first else ""
    return {"rows": rows, "days": days, "since": since}


def parse_number(text):
    text = (text or "").strip().replace(",", ".")
    if not text:
        return None
    try:
        value = float(text)
    except ValueError:
        return None
    return value if value == value and abs(value) < 1e9 else None


def parse_when(text):
    """Blank means 'right now'. Returns None if the text is not a valid time."""
    text = (text or "").strip()
    if not text:
        return now()
    try:
        return datetime.strptime(text[:16], "%Y-%m-%dT%H:%M")
    except ValueError:
        return None


def when_label(logged_at):
    dt = datetime.fromisoformat(logged_at)
    days = (now().date() - dt.date()).days
    if days == 0:
        return "today"
    if days == 1:
        return "yesterday"
    if 1 < days < 14:
        return f"{days} days ago"
    return dt.strftime("%b %-d")


def summarize(values):
    """'5.2 km · 31 min', or '3 sets' when a measurement has no unit."""
    parts = []
    for v in values:
        label = v["unit"] if v["unit"] else v["name"].lower()
        parts.append(f"{num(v['value'])} {label}")
    return " · ".join(parts)


def entry_values(db, entry_id):
    return db.execute(
        """SELECT f.id AS field_id, f.name, f.unit, v.value
           FROM entry_values v JOIN fields f ON f.id = v.field_id
           WHERE v.entry_id = ? ORDER BY f.position, f.id""", (entry_id,)).fetchall()


def load_entries(db, where="", args=(), limit=None, offset=0):
    sql = f"""SELECT e.id, e.logged_at, e.note, a.id AS activity_id, a.name AS activity
              FROM entries e JOIN activities a ON a.id = e.activity_id
              {where} ORDER BY e.logged_at DESC, e.id DESC"""
    if limit is not None:
        sql += f" LIMIT {int(limit)} OFFSET {int(offset)}"
    result = []
    for row in db.execute(sql, args).fetchall():
        item = dict(row)
        item["summary"] = summarize(entry_values(db, row["id"]))
        item["time"] = row["logged_at"][11:16]
        item["date"] = row["logged_at"][:10]
        result.append(item)
    return result


def last_entry(db, activity_id):
    found = load_entries(db, "WHERE e.activity_id = ?", (activity_id,), limit=1)
    if not found:
        return None
    entry = found[0]
    entry["when"] = when_label(entry["logged_at"])
    return entry


def get_activity_or_404(db, activity_id):
    row = db.execute("SELECT * FROM activities WHERE id = ?", (activity_id,)).fetchone()
    if row is None:
        abort(404)
    return row


def get_fields(db, activity_id):
    return db.execute(
        "SELECT * FROM fields WHERE activity_id = ? ORDER BY position, id",
        (activity_id,)).fetchall()


def reorder(db, table, item_id, direction, scope_col=None, scope_val=None):
    """Move one row up or down within its list, then renumber positions."""
    where = f"WHERE {scope_col} = ?" if scope_col else ""
    args = (scope_val,) if scope_col else ()
    ids = [r["id"] for r in db.execute(
        f"SELECT id FROM {table} {where} ORDER BY position, id", args)]
    if item_id not in ids:
        return
    i = ids.index(item_id)
    j = i - 1 if direction == "up" else i + 1
    if 0 <= j < len(ids):
        ids[i], ids[j] = ids[j], ids[i]
    for pos, _id in enumerate(ids):
        db.execute(f"UPDATE {table} SET position = ? WHERE id = ?", (pos, _id))


def read_values(fields):
    """Collect numbers typed into the form, keyed by field id."""
    values = {}
    for f in fields:
        raw = request.form.get(f"f{f['id']}", "")
        number = parse_number(raw)
        if number is not None:
            values[f["id"]] = number
    return values


# --------------------------------------------------------------------------
# Auth, CSRF, templating glue
# --------------------------------------------------------------------------
_attempts = {}  # client ip -> recent failed-login timestamps


def too_many_attempts(ip):
    recent = [t for t in _attempts.get(ip, []) if time.time() - t < 900]
    _attempts[ip] = recent
    return len(recent) >= 5


def safe_next(target):
    if target and target.startswith("/") and not target.startswith("//"):
        return target
    return url_for("home")


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("authed"):
            return redirect(url_for("login", next=request.full_path.rstrip("?")))
        return view(*args, **kwargs)
    return wrapped


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(32)
    return session["csrf"]


app.jinja_env.globals["csrf_token"] = csrf_token
app.jinja_env.filters["num"] = num


@app.before_request
def check_csrf():
    if request.method == "POST":
        sent = request.form.get("csrf_token", "").encode()
        expected = session.get("csrf", "").encode()
        if not expected or not secrets.compare_digest(sent, expected):
            abort(400, "Your session expired. Go back, reload the page and try again.")


@app.after_request
def security_headers(resp):
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "same-origin"
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.cli.command("set-password")
def set_password_command():
    """Set (or change) the login password."""
    password = click.prompt("New password", hide_input=True, confirmation_prompt=True)
    if len(password) < 10:
        raise click.ClickException("Use at least 10 characters.")
    db = sqlite3.connect(DB_PATH)
    db.execute("INSERT INTO settings (key, value) VALUES ('password_hash', ?) "
               "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
               (generate_password_hash(password),))
    db.commit()
    db.close()
    click.echo("Password saved.")


@app.route("/login", methods=["GET", "POST"])
def login():
    db = get_db()
    row = db.execute("SELECT value FROM settings WHERE key = 'password_hash'").fetchone()
    if request.method == "POST":
        ip = request.remote_addr or "unknown"
        if row is None:
            flash("No password is set yet. Run: flask --app app set-password", "error")
        elif too_many_attempts(ip):
            flash("Too many attempts. Wait 15 minutes and try again.", "error")
        elif check_password_hash(row["value"], request.form.get("password", "")):
            session.clear()
            session["authed"] = True
            session.permanent = True
            return redirect(safe_next(request.form.get("next")))
        else:
            _attempts.setdefault(ip, []).append(time.time())
            flash("That password is not right.", "error")
    return render_template("login.html", next=request.values.get("next", ""))


@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# --------------------------------------------------------------------------
# Logging a workout (the part you will use every day)
# --------------------------------------------------------------------------
@app.route("/")
@login_required
def home():
    db = get_db()
    activities = []
    for a in db.execute("SELECT * FROM activities WHERE archived = 0 ORDER BY position, id"):
        item = dict(a)
        item["last"] = last_entry(db, a["id"])
        activities.append(item)
    today = load_entries(db, "WHERE e.logged_at >= ?", (now().strftime("%Y-%m-%d"),))
    return render_template("home.html", activities=activities, today=today,
                           totals=all_time_totals(db))


@app.route("/log/<int:activity_id>", methods=["GET", "POST"])
@login_required
def log(activity_id):
    db = get_db()
    activity = get_activity_or_404(db, activity_id)
    fields = get_fields(db, activity_id)
    last = last_entry(db, activity_id)
    # Pre-fill with the previous entry so a repeat workout is one tap.
    prefill = {}
    if last:
        prefill = {v["field_id"]: num(v["value"]) for v in entry_values(db, last["id"])}

    if request.method == "POST":
        values = read_values(fields)
        when = parse_when(request.form.get("when"))
        if when is None:
            flash("That date and time is not valid.", "error")
        elif not values:
            flash("Enter at least one number.", "error")
        else:
            cur = db.execute(
                "INSERT INTO entries (activity_id, logged_at, note) VALUES (?, ?, ?)",
                (activity_id, when.strftime("%Y-%m-%dT%H:%M"),
                 request.form.get("note", "").strip()[:500]))
            db.executemany(
                "INSERT INTO entry_values (entry_id, field_id, value) VALUES (?, ?, ?)",
                [(cur.lastrowid, fid, val) for fid, val in values.items()])
            db.commit()
            flash(f"Saved {activity['name']}.", "ok")
            if request.form.get("again") == "1":
                return redirect(url_for("log", activity_id=activity_id))
            return redirect(url_for("home"))
        prefill = {f["id"]: request.form.get(f"f{f['id']}", "") for f in fields}

    return render_template("log.html", activity=activity, fields=fields,
                           prefill=prefill, last=last)


# --------------------------------------------------------------------------
# History, edit, delete, export
# --------------------------------------------------------------------------
@app.route("/history")
@login_required
def history():
    db = get_db()
    activity_id = request.args.get("activity", type=int)
    page = max(request.args.get("page", 1, type=int), 1)
    where, args = ("WHERE e.activity_id = ?", (activity_id,)) if activity_id else ("", ())
    rows = load_entries(db, where, args, limit=PAGE_SIZE + 1, offset=(page - 1) * PAGE_SIZE)
    has_more = len(rows) > PAGE_SIZE
    rows = rows[:PAGE_SIZE]
    days = []
    for row in rows:
        if not days or days[-1]["date"] != row["date"]:
            label = datetime.fromisoformat(row["date"]).strftime("%A, %B %-d")
            days.append({"date": row["date"], "label": label, "entries": []})
        days[-1]["entries"].append(row)
    activities = db.execute("SELECT id, name FROM activities ORDER BY position, id").fetchall()
    return render_template("history.html", days=days, activities=activities,
                           selected=activity_id, page=page, has_more=has_more)


@app.route("/entry/<int:entry_id>", methods=["GET", "POST"])
@login_required
def entry_edit(entry_id):
    db = get_db()
    found = load_entries(db, "WHERE e.id = ?", (entry_id,))
    if not found:
        abort(404)
    entry = found[0]
    fields = get_fields(db, entry["activity_id"])
    prefill = {v["field_id"]: num(v["value"]) for v in entry_values(db, entry_id)}

    if request.method == "POST":
        values = read_values(fields)
        when = parse_when(request.form.get("when"))
        if when is None:
            flash("That date and time is not valid.", "error")
        elif not values:
            flash("Enter at least one number, or delete the entry.", "error")
        else:
            db.execute("UPDATE entries SET logged_at = ?, note = ? WHERE id = ?",
                       (when.strftime("%Y-%m-%dT%H:%M"),
                        request.form.get("note", "").strip()[:500], entry_id))
            db.execute("DELETE FROM entry_values WHERE entry_id = ?", (entry_id,))
            db.executemany(
                "INSERT INTO entry_values (entry_id, field_id, value) VALUES (?, ?, ?)",
                [(entry_id, fid, val) for fid, val in values.items()])
            db.commit()
            flash("Changes saved.", "ok")
            return redirect(url_for("history"))
        prefill = {f["id"]: request.form.get(f"f{f['id']}", "") for f in fields}

    return render_template("entry_edit.html", entry=entry, fields=fields, prefill=prefill)


@app.post("/entry/<int:entry_id>/delete")
@login_required
def entry_delete(entry_id):
    db = get_db()
    db.execute("DELETE FROM entries WHERE id = ?", (entry_id,))
    db.commit()
    flash("Entry deleted.", "ok")
    return redirect(url_for("history"))


@app.route("/export.csv")
@login_required
def export_csv():
    """One row per measurement, which pivots easily in Excel."""
    db = get_db()
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["logged_at", "activity", "measurement", "unit", "value", "note"])
    rows = db.execute(
        """SELECT e.logged_at, a.name AS activity, f.name AS measurement, f.unit,
                  v.value, e.note
           FROM entry_values v
           JOIN entries e ON e.id = v.entry_id
           JOIN activities a ON a.id = e.activity_id
           JOIN fields f ON f.id = v.field_id
           ORDER BY e.logged_at, e.id, f.position, f.id""")
    for r in rows:
        writer.writerow([r["logged_at"], r["activity"], r["measurement"], r["unit"],
                         num(r["value"]), r["note"]])
    return Response(out.getvalue(), mimetype="text/csv", headers={
        "Content-Disposition": "attachment; filename=bruteforce.csv"})


# --------------------------------------------------------------------------
# Managing activities and their measurements
# --------------------------------------------------------------------------
@app.route("/activities")
@login_required
def activities():
    db = get_db()
    rows = db.execute("SELECT * FROM activities ORDER BY archived, position, id").fetchall()
    return render_template("activities.html", activities=rows)


@app.post("/activities/new")
@login_required
def activity_new():
    db = get_db()
    name = request.form.get("name", "").strip()[:60]
    if not name:
        flash("Give the activity a name.", "error")
        return redirect(url_for("activities"))
    try:
        pos = db.execute("SELECT COALESCE(MAX(position), -1) + 1 FROM activities").fetchone()[0]
        cur = db.execute("INSERT INTO activities (name, position) VALUES (?, ?)", (name, pos))
        db.commit()
    except sqlite3.IntegrityError:
        flash(f"You already have an activity called {name}.", "error")
        return redirect(url_for("activities"))
    flash(f"Added {name}. Now add what you want to measure.", "ok")
    return redirect(url_for("activity_manage", activity_id=cur.lastrowid))


@app.get("/activities/<int:activity_id>")
@login_required
def activity_manage(activity_id):
    db = get_db()
    activity = get_activity_or_404(db, activity_id)
    count = db.execute("SELECT COUNT(*) FROM entries WHERE activity_id = ?",
                       (activity_id,)).fetchone()[0]
    return render_template("activity_manage.html", activity=activity,
                           fields=get_fields(db, activity_id), entry_count=count)


@app.post("/activities/<int:activity_id>/rename")
@login_required
def activity_rename(activity_id):
    db = get_db()
    get_activity_or_404(db, activity_id)
    name = request.form.get("name", "").strip()[:60]
    if not name:
        flash("The name cannot be empty.", "error")
    else:
        try:
            db.execute("UPDATE activities SET name = ? WHERE id = ?", (name, activity_id))
            db.commit()
            flash("Name updated.", "ok")
        except sqlite3.IntegrityError:
            flash(f"You already have an activity called {name}.", "error")
    return redirect(url_for("activity_manage", activity_id=activity_id))


@app.post("/activities/<int:activity_id>/move")
@login_required
def activity_move(activity_id):
    db = get_db()
    reorder(db, "activities", activity_id, request.form.get("dir", "down"))
    db.commit()
    return redirect(url_for("activities"))


@app.post("/activities/<int:activity_id>/archive")
@login_required
def activity_archive(activity_id):
    db = get_db()
    activity = get_activity_or_404(db, activity_id)
    db.execute("UPDATE activities SET archived = ? WHERE id = ?",
               (0 if activity["archived"] else 1, activity_id))
    db.commit()
    flash("Restored." if activity["archived"] else "Hidden from the log screen. Your history is kept.", "ok")
    return redirect(url_for("activities"))


@app.post("/activities/<int:activity_id>/delete")
@login_required
def activity_delete(activity_id):
    db = get_db()
    activity = get_activity_or_404(db, activity_id)
    db.execute("DELETE FROM activities WHERE id = ?", (activity_id,))
    db.commit()
    flash(f"Deleted {activity['name']} and its history.", "ok")
    return redirect(url_for("activities"))


@app.post("/activities/<int:activity_id>/fields/new")
@login_required
def field_new(activity_id):
    db = get_db()
    get_activity_or_404(db, activity_id)
    name = request.form.get("name", "").strip()[:40]
    unit = request.form.get("unit", "").strip()[:12]
    if not name:
        flash("Give the measurement a name, like Distance or Reps.", "error")
    else:
        pos = db.execute("SELECT COALESCE(MAX(position), -1) + 1 FROM fields WHERE activity_id = ?",
                         (activity_id,)).fetchone()[0]
        db.execute("INSERT INTO fields (activity_id, name, unit, position, totals) "
                   "VALUES (?, ?, ?, ?, ?)",
                   (activity_id, name, unit, pos, 1 if request.form.get("totals") else 0))
        db.commit()
        flash(f"Added {name}.", "ok")
    return redirect(url_for("activity_manage", activity_id=activity_id))


def get_field_or_404(db, field_id):
    row = db.execute("SELECT * FROM fields WHERE id = ?", (field_id,)).fetchone()
    if row is None:
        abort(404)
    return row


@app.post("/fields/<int:field_id>/update")
@login_required
def field_update(field_id):
    db = get_db()
    field = get_field_or_404(db, field_id)
    name = request.form.get("name", "").strip()[:40]
    unit = request.form.get("unit", "").strip()[:12]
    if not name:
        flash("The measurement needs a name.", "error")
    else:
        db.execute("UPDATE fields SET name = ?, unit = ?, totals = ? WHERE id = ?",
                   (name, unit, 1 if request.form.get("totals") else 0, field_id))
        db.commit()
        flash("Measurement updated.", "ok")
    return redirect(url_for("activity_manage", activity_id=field["activity_id"]))


@app.post("/fields/<int:field_id>/move")
@login_required
def field_move(field_id):
    db = get_db()
    field = get_field_or_404(db, field_id)
    reorder(db, "fields", field_id, request.form.get("dir", "down"),
            "activity_id", field["activity_id"])
    db.commit()
    return redirect(url_for("activity_manage", activity_id=field["activity_id"]))


@app.post("/fields/<int:field_id>/delete")
@login_required
def field_delete(field_id):
    db = get_db()
    field = get_field_or_404(db, field_id)
    db.execute("DELETE FROM fields WHERE id = ?", (field_id,))
    db.commit()
    flash(f"Removed {field['name']}.", "ok")
    return redirect(url_for("activity_manage", activity_id=field["activity_id"]))


@app.template_filter("when")
def when_filter(logged_at):
    return when_label(logged_at)


if __name__ == "__main__":
    app.run(debug=True)
