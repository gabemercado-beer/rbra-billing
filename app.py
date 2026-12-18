"""RBRA Billing, version 2: hosted web app.

Staff sign in; each resident opens their unit's page with a private link (no password).
Run locally:  python app.py   (http://localhost:5000)
Hosted:       waitress-serve --port=$PORT app:app   (see render.yaml)
"""
import csv
import io
import json
import os
import secrets
import sqlite3
import tempfile
import zipfile
from datetime import date, datetime, timedelta
from functools import wraps

from flask import (Flask, Response, abort, flash, g, jsonify, redirect, render_template, request, send_file,
                   send_from_directory, session, url_for)
from jinja2 import Undefined
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

import engine
import mailer
from db import (BASE_DIR, DATA_DIR, DB_PATH, ONLINE, PHOTO_DIR, SCAN_DIR, UNIT_ORDER, UNIT_SQL, UTIL_LABEL, UTIL_UNIT,
                UTILITIES, audit, connect, current_holder, get_settings, init_db, make_pay_ref,
                new_token, now_str, set_setting, setf)

app = Flask(__name__, root_path=BASE_DIR)
app.config["MAX_CONTENT_LENGTH"] = 25 * 1024 * 1024


def _secret_key():
    os.makedirs(DATA_DIR, exist_ok=True)
    p = os.path.join(DATA_DIR, "secret.key")
    if not os.path.exists(p):
        with open(p, "w") as f:
            f.write(secrets.token_hex(32))
    return open(p).read().strip()


app.secret_key = os.environ.get("RBRA_SECRET_KEY") or _secret_key()
if ONLINE:
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
    app.config.update(SESSION_COOKIE_SECURE=True, SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                      PERMANENT_SESSION_LIFETIME=timedelta(hours=12))
MIN_PASSWORD = 10 if ONLINE else 6
ROLES = {"admin": 3, "staff": 2, "reader": 1}
init_db()


@app.after_request
def security_headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    if request.path.startswith("/u/"):
        resp.headers["Referrer-Policy"] = "no-referrer"       # never leak a unit's private link
        resp.headers["X-Robots-Tag"] = "noindex, nofollow"
        resp.headers["Cache-Control"] = "private, no-store"
    else:
        resp.headers.setdefault("Referrer-Policy", "same-origin")
    if ONLINE:
        resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    return resp


# ---------------------------------------------------------------- helpers
def db():
    if "con" not in g:
        g.con = connect()
    return g.con


@app.teardown_appcontext
def close_db(exc):
    con = g.pop("con", None)
    if con is not None:
        con.close()


def current_user():
    uid = session.get("uid")
    if not uid:
        return None
    if "user" not in g:
        g.user = db().execute("SELECT * FROM users WHERE id=? AND active=1", (uid,)).fetchone()
    return g.user


def login_required(min_role="reader"):
    def deco(fn):
        @wraps(fn)
        def wrapper(*a, **kw):
            u = current_user()
            if not u:
                return redirect(url_for("login", next=request.path))
            if ROLES.get(u["role"], 0) < ROLES[min_role]:
                abort(403)
            return fn(*a, **kw)
        return wrapper
    return deco


def uname():
    u = current_user()
    return u["username"] if u else "system"


def fnum(v, default=None):
    if v is None:
        return default
    v = str(v).replace(",", "").replace("₱", "").strip()
    if v == "":
        return default
    try:
        return float(v)
    except ValueError:
        return default


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(24)
    return session["csrf"]


@app.before_request
def guard():
    if request.endpoint in ("static", "healthz"):
        return
    if request.method == "POST":
        sent = request.form.get("_csrf") or request.headers.get("X-CSRF")
        if not sent or sent != session.get("csrf"):
            abort(400, "This form has expired. Go back, reload the page and try again.")
    if request.endpoint not in ("setup",) and db().execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0:
        return redirect(url_for("setup"))


@app.template_filter("money")
def money(v):
    if isinstance(v, Undefined):
        return ""
    try:
        return f"{float(v or 0):,.2f}"
    except (TypeError, ValueError):
        return v


@app.template_filter("num")
def num(v, dd=2):
    if v is None or v == "" or isinstance(v, Undefined):
        return ""
    v = float(v)
    out = f"{v:,.{dd}f}" if v != int(v) else f"{v:,.0f}"
    return out.rstrip("0").rstrip(".") if "." in out else out


@app.template_filter("longdate")
def longdate(v):
    x = engine.d(v)
    return f"{x:%B} {x.day}, {x.year}" if x else ""


@app.template_filter("fromjson")
def fromjson(v):
    return json.loads(v) if v else None


def unit_label(u):
    return f"{u['building']} common areas" if u["kind"] == "common" else f"{u['building']} {u['unit_no']}"


app.jinja_env.globals["csrf"] = csrf_token


@app.context_processor
def inject():
    me = current_user()
    s = get_settings(db())
    open_reviews = db().execute("SELECT COUNT(*) FROM reviews WHERE status='open'").fetchone()[0] if me else 0
    return {"me": me, "S": s, "UTIL_LABEL": UTIL_LABEL, "UTIL_UNIT": UTIL_UNIT, "UTILITIES": UTILITIES, "ROLES": ROLES,
            "csrf": csrf_token, "unit_label": unit_label, "today": date.today().isoformat(), "open_reviews": open_reviews,
            "portal_link": lambda tok: mailer.portal_link(s, tok) if mailer.public_url(s) else url_for("portal", token=tok, _external=True)}


def get_unit(uid):
    u = db().execute(UNIT_SQL + " WHERE u.id=?", (uid,)).fetchone()
    if not u:
        abort(404)
    return u


def get_month(mid):
    m = engine.get_month(db(), mid)
    if not m:
        abort(404)
    return m


def save_upload(file, folder, prefix):
    if not file or not file.filename:
        return None
    ext = os.path.splitext(secure_filename(file.filename))[1].lower() or ".jpg"
    if ext not in (".jpg", ".jpeg", ".png", ".webp", ".heic", ".pdf"):
        raise ValueError("Upload a photo or a PDF.")
    sub = datetime.now().strftime("%Y-%m")
    os.makedirs(os.path.join(folder, sub), exist_ok=True)
    rel = f"{sub}/{prefix}-{datetime.now():%Y%m%d%H%M%S}-{secrets.token_hex(3)}{ext}"
    file.save(os.path.join(folder, rel))
    return rel


def flash_err(e):
    flash(str(e), "error")


# ---------------------------------------------------------------- auth
@app.route("/setup", methods=["GET", "POST"])
def setup():
    con = db()
    if con.execute("SELECT COUNT(*) FROM users").fetchone()[0] > 0:
        return redirect(url_for("login"))
    if request.method == "POST":
        u, p = request.form["username"].strip(), request.form["password"]
        if len(p) < MIN_PASSWORD or not u:
            flash(f"Choose a username and a password of at least {MIN_PASSWORD} characters.", "error")
        else:
            con.execute("INSERT INTO users(username, full_name, email, pw_hash, role) VALUES (?,?,?,?, 'admin')",
                        (u, request.form.get("full_name", ""), request.form.get("email", ""), generate_password_hash(p)))
            con.commit()
            flash("Administrator account created. Please sign in.", "ok")
            return redirect(url_for("login"))
    return render_template("setup.html")


def _recent_failures(username):
    since = (datetime.now() - timedelta(minutes=15)).strftime("%Y-%m-%d %H:%M:%S")
    return db().execute("SELECT COUNT(*) FROM login_failures WHERE (username=? OR ip=?) AND ts>=?",
                        (username, request.remote_addr or "?", since)).fetchone()[0]


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form["username"].strip()
        if _recent_failures(username) >= 5:
            flash("Too many wrong attempts. Try again in 15 minutes.", "error")
            return render_template("login.html"), 429
        row = db().execute("SELECT * FROM users WHERE username=? AND active=1", (username,)).fetchone()
        if row and check_password_hash(row["pw_hash"], request.form["password"]):
            db().execute("DELETE FROM login_failures WHERE username=?", (username,))
            db().commit()
            session.clear()
            session["uid"] = row["id"]
            session.permanent = True
            nxt = request.args.get("next") or "/"
            return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else "/")
        db().execute("INSERT INTO login_failures(username, ip, ts) VALUES (?,?,?)", (username, request.remote_addr or "?", now_str()))
        db().commit()
        flash("Wrong username or password.", "error")
    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/account", methods=["GET", "POST"])
@login_required()
def account():
    if request.method == "POST":
        u = current_user()
        if not check_password_hash(u["pw_hash"], request.form["old"]):
            flash("Current password is wrong.", "error")
        elif len(request.form["new"]) < MIN_PASSWORD:
            flash(f"New password must be at least {MIN_PASSWORD} characters.", "error")
        else:
            db().execute("UPDATE users SET pw_hash=?, email=? WHERE id=?",
                         (generate_password_hash(request.form["new"]), request.form.get("email", u["email"]), u["id"]))
            db().commit()
            flash("Password changed.", "ok")
    return render_template("account.html")


# ---------------------------------------------------------------- dashboard
@app.route("/")
@login_required()
def dashboard():
    con = db()
    if ROLES[current_user()["role"]] < 2:
        return redirect(url_for("read"))
    s = get_settings(con)
    m = engine.open_month(con)
    prog = engine.reading_progress(con, m) if m else None
    last = con.execute("SELECT * FROM months WHERE status!='reading' ORDER BY code DESC LIMIT 1").fetchone()
    coll = engine.collections_overview(con)
    last_stats = None
    if last:
        billed, paid = engine.month_collections(con, last)
        summ = json.loads(last["summary"] or "{}")
        sup_due = con.execute("""SELECT COALESCE(SUM(amount),0) FROM supplier_bills WHERE month_id=? AND paid_on IS NULL""",
                              (last["id"],)).fetchone()[0]
        last_stats = {"m": last, "billed": billed, "paid": paid, "summary": summ, "supplier_unpaid": sup_due}
    reviews = con.execute("SELECT kind, COUNT(*) AS n FROM reviews WHERE status='open' GROUP BY kind").fetchall()
    loss = con.execute("""SELECT mo.code, mo.summary FROM months mo WHERE mo.status!='reading' ORDER BY mo.code DESC LIMIT 6""").fetchall()
    outbox = con.execute("SELECT status, COUNT(*) AS n FROM outbox GROUP BY status").fetchall()
    no_email = con.execute("""SELECT COUNT(*) FROM units u WHERE u.kind='residential' AND u.active=1 AND NOT EXISTS
                              (SELECT 1 FROM holders h WHERE h.unit_id=u.id AND COALESCE(h.email,'')!='' AND h.end_date IS NULL)""").fetchone()[0]
    return render_template("dashboard.html", m=m, prog=prog, coll=coll, last_stats=last_stats, reviews=reviews,
                           loss=[(r["code"], json.loads(r["summary"] or "{}")) for r in loss][::-1], outbox=dict(
                               (r["status"], r["n"]) for r in outbox), no_email=no_email, smtp=bool(mailer.smtp_config(s)),
                           bank_set=bool(s.get("bank_account_no")), penalty_set=float(s.get("penalty_pct") or 0) > 0,
                           water_blocks=con.execute("SELECT COUNT(*) FROM water_tariffs WHERE blocks NOT IN ('', '[]')").fetchone()[0] > 0)


# ---------------------------------------------------------------- months
@app.route("/months")
@login_required("staff")
def months():
    con = db()
    rows = con.execute("SELECT * FROM months ORDER BY code DESC").fetchall()
    nxt = engine.next_month_code(con, get_settings(con))
    return render_template("months.html", rows=rows, nxt=nxt)


@app.route("/months/new", methods=["POST"])
@login_required("staff")
def month_new():
    try:
        mid = engine.create_month(db(), request.form["code"].strip(), uname())
        db().commit()
        return redirect(url_for("month_view", mid=mid))
    except ValueError as e:
        flash_err(e)
        return redirect(url_for("months"))


@app.route("/months/<int:mid>")
@login_required("staff")
def month_view(mid):
    con = db()
    m = get_month(mid)
    s = get_settings(con)
    prog = engine.reading_progress(con, m)
    sup = con.execute("SELECT * FROM supplier_bills WHERE month_id=? ORDER BY utility, id", (mid,)).fetchall()
    prices = {r["key"]: r["value"] for r in con.execute("SELECT * FROM posted_prices WHERE month_id=?", (mid,))}
    mains = {r["utility"]: r["consumption"] for r in con.execute("SELECT * FROM main_meters WHERE month_id=?", (mid,))}
    res = engine.compute(con, mid) if m["status"] == "reading" else None
    flagged = con.execute("SELECT COUNT(*) FROM reviews WHERE month_id=? AND status='open'", (mid,)).fetchone()[0]
    bills = con.execute("""SELECT b.*, u.unit_no, bl.name AS building, u.kind FROM bills b JOIN units u ON u.id=b.unit_id
                           JOIN buildings bl ON bl.id=u.building_id WHERE b.month_id=? ORDER BY bl.sort_order, nat(u.unit_no)""",
                        (mid,)).fetchall()
    summary = json.loads(m["summary"]) if m["summary"] else (res["summary"] if res else None)
    return render_template("month.html", m=m, prog=prog, sup=sup, prices=prices, mains=mains, res=res, flagged=flagged,
                           bills=bills, summary=summary, elec_mode=s.get("elec_mode"), gas_mode=s.get("gas_mode"))


@app.route("/months/<int:mid>/supplier", methods=["POST"])
@login_required("staff")
def month_supplier(mid):
    con = db()
    m = get_month(mid)
    f = request.form
    try:
        if f.get("action") == "delete":
            if m["status"] != "reading":
                raise ValueError("Bills are issued; supplier bills can only be marked paid.")
            con.execute("DELETE FROM supplier_bills WHERE id=? AND month_id=?", (f["sid"], mid))
        elif f.get("action") == "paid":
            con.execute("UPDATE supplier_bills SET paid_on=?, paid_ref=? WHERE id=? AND month_id=?",
                        (f.get("paid_on") or date.today().isoformat(), f.get("paid_ref", ""), f["sid"], mid))
        else:
            if m["status"] != "reading":
                raise ValueError("Bills are issued; supplier bills can't be added.")
            amt = fnum(f.get("amount"))
            if amt is None:
                raise ValueError("Enter the bill's total amount.")
            scan = save_upload(request.files.get("scan"), SCAN_DIR, f"{m['code']}-{f['utility']}")
            con.execute("""INSERT INTO supplier_bills(month_id, utility, supplier, amount, quantity, scan, due_date, entered_by)
                           VALUES (?,?,?,?,?,?,?,?)""", (mid, f["utility"], f.get("supplier", ""), amt, fnum(f.get("quantity")),
                                                         scan, f.get("due_date") or None, uname()))
        audit(con, uname(), "supplier." + (f.get("action") or "add"), f"{m['code']} {f.get('utility', '')} {f.get('amount', '')}")
        con.commit()
    except ValueError as e:
        flash_err(e)
    return redirect(url_for("month_view", mid=mid) + "#supplier")


@app.route("/months/<int:mid>/prices", methods=["POST"])
@login_required("staff")
def month_prices(mid):
    con = db()
    m = get_month(mid)
    if m["status"] != "reading":
        flash("Bills are issued; prices are locked.", "error")
        return redirect(url_for("month_view", mid=mid))
    for key in ("elec_rate", "lpg_price"):
        if key in request.form:
            v = fnum(request.form.get(key))
            con.execute("INSERT OR REPLACE INTO posted_prices(month_id, key, value) VALUES (?,?,?)", (mid, key, v))
    for ut in UTILITIES:
        k = f"main_{ut}"
        if k in request.form:
            con.execute("INSERT OR REPLACE INTO main_meters(month_id, utility, consumption) VALUES (?,?,?)",
                        (mid, ut, fnum(request.form.get(k))))
    for k in ("read_date", "bill_date", "due_date"):
        if request.form.get(k):
            con.execute(f"UPDATE months SET {k}=? WHERE id=?", (request.form[k], mid))
    audit(con, uname(), "month.prices", m["code"])
    con.commit()
    flash("Saved.", "ok")
    return redirect(url_for("month_view", mid=mid))


@app.route("/months/<int:mid>/estimate", methods=["POST"])
@login_required("staff")
def month_estimate(mid):
    con = db()
    m = get_month(mid)
    try:
        if m["status"] != "reading":
            raise ValueError("Bills are issued.")
        n = engine.estimate_missing(con, m, uname())
        con.commit()
        flash(f"{n} meters estimated from their average use. A real reading entered before the bills go out replaces the estimate.", "ok")
    except ValueError as e:
        flash_err(e)
    return redirect(url_for("month_view", mid=mid))


@app.route("/months/<int:mid>/preview")
@login_required("staff")
def month_preview(mid):
    con = db()
    m = get_month(mid)
    if m["status"] != "reading":
        return redirect(url_for("month_view", mid=mid))
    res = engine.compute(con, mid)
    return render_template("preview.html", m=m, res=res)


@app.route("/months/<int:mid>/issue", methods=["POST"])
@login_required("admin")
def month_issue(mid):
    con = db()
    try:
        ids = engine.issue_month(con, mid, uname())
        queued = sum(1 for bid in ids if mailer.queue_bill(con, bid))
        con.commit()
        sent, failed, waiting = mailer.send_pending(con)
        msg = f"{len(ids)} bills issued and the month is locked. {queued} emails queued"
        msg += ", waiting for the email settings." if waiting else f", {sent} sent" + (f", {failed} failed." if failed else ".")
        if len(ids) > queued:
            msg += f" {len(ids) - queued} units have no email address yet; print those bills from the month page."
        flash(msg, "ok")
    except ValueError as e:
        flash_err(e)
    return redirect(url_for("month_view", mid=mid))


@app.route("/months/<int:mid>/resend", methods=["POST"])
@login_required("staff")
def month_resend(mid):
    con = db()
    ids = [r["id"] for r in con.execute("""SELECT id FROM bills WHERE month_id=? AND emailed_at IS NULL AND id NOT IN
                                             (SELECT bill_id FROM outbox WHERE bill_id IS NOT NULL AND status!='sent')""", (mid,))]
    if request.form.get("bill"):
        ids = [int(request.form["bill"])]
    n = sum(1 for bid in ids if mailer.queue_bill(con, bid))
    con.commit()
    mailer.send_pending(con)
    flash(f"{n} bill emails queued.", "ok")
    return redirect(request.referrer or url_for("month_view", mid=mid))


@app.route("/months/<int:mid>/print")
@login_required("staff")
def month_print(mid):
    con = db()
    m = get_month(mid)
    which = request.args.get("which", "all")
    q = "SELECT id FROM bills WHERE month_id=?"
    if which == "noemail":
        q += " AND COALESCE(holder_email,'')=''"
    bills = [bill_context(r["id"]) for r in con.execute(q, (mid,))]
    return render_template("bills_print.html", bills=bills, m=m)


@app.route("/months/<int:mid>/readings", methods=["GET", "POST"])
@login_required("staff")
def month_readings(mid):
    """Table entry: every meter of the month on one page (for typing readings from photos on a computer)."""
    con = db()
    m = get_month(mid)
    ut = request.values.get("utility", "elec")
    if request.method == "POST":
        if m["status"] != "reading":
            flash("Bills are issued; readings are locked.", "error")
        else:
            n = 0
            for k, v in request.form.items():
                if k.startswith("v_") and v.strip():
                    val = fnum(v)
                    if val is None:
                        continue
                    meter_id = int(k[2:])
                    old = con.execute("SELECT value, estimated FROM readings WHERE month_id=? AND meter_id=?", (mid, meter_id)).fetchone()
                    if old and old["value"] == val and not old["estimated"]:
                        continue
                    engine.record_reading(con, m, meter_id, val, uname())
                    n += 1
            con.commit()
            flash(f"{n} readings saved. Odd ones went to the review list.", "ok")
        return redirect(url_for("month_readings", mid=mid, utility=ut))
    meters = [x for x in engine.meters_for_month(con, m) if x["utility"] == ut]
    reads = {r["meter_id"]: r for r in con.execute("SELECT * FROM readings WHERE month_id=?", (mid,))}
    rows = [{"m": x, "r": reads.get(x["id"]), "prev": engine.previous_value(con, x, m["code"])} for x in meters]
    return render_template("readings.html", m=m, ut=ut, rows=rows)


# ---------------------------------------------------------------- meter reading on a phone
@app.route("/read", methods=["GET", "POST"])
@login_required()
def read():
    con = db()
    s = get_settings(con)
    m = engine.open_month(con)
    if not m:
        return render_template("read.html", m=None)
    ut = request.values.get("utility", "elec")
    building = request.values.get("building", "")
    if request.method == "POST":
        try:
            val = fnum(request.form.get("value"))
            if val is None:
                raise ValueError("Enter the reading.")
            photo = save_upload(request.files.get("photo"), PHOTO_DIR, f"{m['code']}-{ut}-{request.form['meter_id']}")
            r = engine.record_reading(con, m, int(request.form["meter_id"]), val, uname(), photo=photo,
                                      ocr_value=request.form.get("ocr_value") or None, note=request.form.get("note") or None)
            con.commit()
            if r["status"] == "flagged":
                flash("Saved, and sent to the review list because it looks unusual.", "error")
            else:
                flash("Saved.", "ok")
        except ValueError as e:
            flash_err(e)
        return redirect(url_for("read", utility=ut, building=building))
    meters = [x for x in engine.meters_for_month(con, m) if x["utility"] == ut and (not building or x["building"] == building)]
    reads = {r["meter_id"]: r for r in con.execute("SELECT * FROM readings WHERE month_id=?", (m["id"],))}
    sel_id = request.args.get("meter", type=int)
    pending = [x for x in meters if x["id"] not in reads or reads[x["id"]]["estimated"]]
    sel = next((x for x in meters if x["id"] == sel_id), None) or (pending[0] if pending else None)
    ctx = None
    if sel:
        prev = engine.previous_value(con, sel, m["code"])
        avg = engine.average_use(con, sel["id"], m["code"], setf(s, "estimate_months", 3))
        last_photo = con.execute("""SELECT r.photo, mo.code FROM readings r JOIN months mo ON mo.id=r.month_id
                                    WHERE r.meter_id=? AND r.photo IS NOT NULL ORDER BY mo.code DESC LIMIT 1""", (sel["id"],)).fetchone()
        h = current_holder(con, sel["unit_id"])
        ctx = {"m": sel, "prev": prev, "avg": avg, "r": reads.get(sel["id"]), "last_photo": last_photo,
               "holder": h["name"] if h else ""}
    buildings = [r["name"] for r in con.execute("""SELECT DISTINCT b.name, b.sort_order FROM buildings b JOIN units u ON u.building_id=b.id
                                                   ORDER BY b.sort_order""")]
    return render_template("read.html", m=m, ut=ut, building=building, meters=meters, reads=reads, sel=ctx, pending=pending,
                           buildings=buildings, spike=setf(s, "spike_factor", 3), ai_on=s.get("ai_ocr_enabled") == "1")


@app.route("/api/ai-read", methods=["POST"])
@login_required()
def api_ai_read():
    s = get_settings(db())
    if s.get("ai_ocr_enabled") != "1":
        return jsonify({"ok": False, "error": "AI reading is turned off in Settings."})
    f = request.files.get("photo")
    if not f:
        return jsonify({"ok": False, "error": "No photo"})
    import ai_reader
    return jsonify(ai_reader.read_meter(f.read(), f.mimetype or "image/jpeg", UTIL_LABEL.get(request.form.get("utility"), "utility"),
                                        previous=request.form.get("prev"), model=s.get("ai_model") or "claude-opus-5-5"))


@app.route("/photos/<path:rel>")
@login_required()
def photo(rel):
    return send_from_directory(PHOTO_DIR, rel)


@app.route("/scans/<path:rel>")
@login_required("staff")
def scan(rel):
    return send_from_directory(SCAN_DIR, rel)


# ---------------------------------------------------------------- review list
@app.route("/reviews")
@login_required("staff")
def reviews():
    con = db()
    show = request.args.get("show", "open")
    rows = con.execute("""SELECT rv.*, mo.code FROM reviews rv LEFT JOIN months mo ON mo.id=rv.month_id
                          WHERE rv.status=? ORDER BY rv.id DESC LIMIT 300""", (show,)).fetchall()
    items = []
    for rv in rows:
        it = {"rv": rv}
        if rv["reading_id"]:
            r = con.execute("SELECT * FROM readings WHERE id=?", (rv["reading_id"],)).fetchone()
            it["reading"] = r
            if r:
                it["last_photo"] = con.execute("""SELECT r.photo, mo.code FROM readings r JOIN months mo ON mo.id=r.month_id
                    WHERE r.meter_id=? AND r.id!=? AND r.photo IS NOT NULL ORDER BY mo.code DESC LIMIT 1""",
                                               (r["meter_id"], r["id"])).fetchone()
        if rv["bank_line_id"]:
            it["bank"] = con.execute("SELECT * FROM bank_lines WHERE id=?", (rv["bank_line_id"],)).fetchone()
        if rv["dispute_id"]:
            it["dispute"] = con.execute("SELECT * FROM disputes WHERE id=?", (rv["dispute_id"],)).fetchone()
        if rv["unit_id"]:
            it["unit"] = con.execute(UNIT_SQL + " WHERE u.id=?", (rv["unit_id"],)).fetchone()
        items.append(it)
    units = con.execute(UNIT_SQL + " WHERE u.kind='residential' ORDER BY " + UNIT_ORDER).fetchall()
    return render_template("reviews.html", items=items, units=units, show=show)


@app.route("/reviews/<int:rid>", methods=["POST"])
@login_required("staff")
def review_act(rid):
    con = db()
    rv = con.execute("SELECT * FROM reviews WHERE id=?", (rid,)).fetchone()
    if not rv:
        abort(404)
    f = request.form
    act = f.get("action")
    try:
        if act == "accept":
            engine.accept_reading(con, rv["reading_id"], uname(), f.get("note", ""))
        elif act == "correct":
            m = get_month(rv["month_id"])
            val = fnum(f.get("value"))
            if val is None:
                raise ValueError("Enter the corrected reading.")
            engine.record_reading(con, m, rv["meter_id"], val, uname(), note=f.get("note") or "corrected on review",
                                  accept=bool(f.get("confirm")))
        elif act == "replace":
            m = get_month(rv["month_id"])
            r = con.execute("SELECT * FROM readings WHERE id=?", (rv["reading_id"],)).fetchone()
            final = fnum(f.get("final"), r["prev_value"])
            new_val = fnum(f.get("new_value"), r["value"])
            engine.replace_meter(con, m, rv["meter_id"], final, fnum(f.get("new_start"), 0), new_val, f.get("serial", ""), uname())
        elif act == "assign":
            engine.assign_bank_line(con, rv["bank_line_id"], int(f["unit_id"]), uname())
            p = con.execute("SELECT id FROM payments WHERE bank_line_id=? AND voided=0", (rv["bank_line_id"],)).fetchone()
            if p:
                mailer.queue_receipt(con, p["id"])
        elif act == "ignore":
            con.execute("UPDATE bank_lines SET status='ignored' WHERE id=?", (rv["bank_line_id"],))
            resolve(con, rid, "not a unit payment: " + (f.get("note") or ""))
        elif act == "reply":
            if not f.get("reply"):
                raise ValueError("Write a reply.")
            con.execute("UPDATE disputes SET reply=?, status='answered', answered_at=?, answered_by=? WHERE id=?",
                        (f["reply"], now_str(), uname(), rv["dispute_id"]))
            mailer.queue_dispute_reply(con, rv["dispute_id"])
            resolve(con, rid, "answered")
        elif act == "resolve":
            resolve(con, rid, f.get("note") or "done")
        audit(con, uname(), f"review.{act}", str(rid))
        con.commit()
        mailer.send_pending(con)
        flash("Done.", "ok")
    except (ValueError, KeyError) as e:
        con.rollback()
        flash_err(e)
    return redirect(url_for("reviews"))


def resolve(con, rid, note):
    con.execute("UPDATE reviews SET status='resolved', resolution=?, resolved_by=?, resolved_at=? WHERE id=?",
                (note, uname(), now_str(), rid))


# ---------------------------------------------------------------- units
@app.route("/units")
@login_required("staff")
def units():
    con = db()
    q = request.args.get("q", "").strip().lower()
    rows = con.execute(UNIT_SQL + " ORDER BY u.active DESC, " + UNIT_ORDER).fetchall()
    bals = engine.all_balances(con)
    out = []
    for u in rows:
        h = current_holder(con, u["id"])
        if q and q not in f"{unit_label(u)} {h['name'] if h else ''} {u['pay_ref'] or ''}".lower():
            continue
        out.append({"u": u, "h": h, "bal": bals.get(u["id"], 0.0)})
    return render_template("units.html", rows=out, q=q)


@app.route("/units/new", methods=["GET", "POST"])
@login_required("staff")
def unit_new():
    con = db()
    if request.method == "POST":
        f = request.form
        try:
            uid = con.execute("INSERT INTO units(building_id, unit_no, kind, portal_token) VALUES (?,?,?,?)",
                              (int(f["building_id"]), f["unit_no"].strip(), f.get("kind", "residential"), new_token())).lastrowid
            if f.get("kind", "residential") == "residential":
                con.execute("UPDATE units SET pay_ref=? WHERE id=?", (make_pay_ref(con, uid), uid))
            start = f.get("start_date") or date.today().isoformat()
            if f.get("name"):
                con.execute("INSERT INTO holders(unit_id, name, email, phone, start_date) VALUES (?,?,?,?,?)",
                            (uid, f["name"].strip(), f.get("email", "").strip(), f.get("phone", "").strip(), start))
            for ut in UTILITIES:
                if f.get(f"has_{ut}"):
                    con.execute("INSERT INTO meters(unit_id, utility, serial, installed_on, start_reading) VALUES (?,?,?,?,?)",
                                (uid, ut, f.get(f"serial_{ut}") or None, start, fnum(f.get(f"start_{ut}"), 0)))
            audit(con, uname(), "unit.add", f"{uid}")
            con.commit()
            return redirect(url_for("unit_view", uid=uid))
        except sqlite3.IntegrityError:
            flash("That unit already exists in that building.", "error")
    buildings = con.execute("SELECT * FROM buildings ORDER BY sort_order").fetchall()
    return render_template("unit_new.html", buildings=buildings)


@app.route("/units/<int:uid>")
@login_required("staff")
def unit_view(uid):
    con = db()
    u = get_unit(uid)
    holders = con.execute("SELECT * FROM holders WHERE unit_id=? ORDER BY start_date DESC, id DESC", (uid,)).fetchall()
    meters = con.execute("SELECT * FROM meters WHERE unit_id=? ORDER BY removed_on IS NOT NULL, utility, installed_on", (uid,)).fetchall()
    ledger = engine.ledger_rows(con, uid)
    bills = con.execute("SELECT b.*, mo.code FROM bills b JOIN months mo ON mo.id=b.month_id WHERE b.unit_id=? ORDER BY mo.code DESC", (uid,)).fetchall()
    readings = con.execute("""SELECT r.*, mo.code, m.utility FROM readings r JOIN meters m ON m.id=r.meter_id JOIN months mo ON mo.id=r.month_id
                              WHERE m.unit_id=? ORDER BY mo.code DESC, m.utility""", (uid,)).fetchall()
    history = con.execute("SELECT period, data FROM history WHERE unit_id=? ORDER BY period DESC", (uid,)).fetchall()
    disputes = con.execute("SELECT * FROM disputes WHERE unit_id=? ORDER BY id DESC", (uid,)).fetchall()
    bal, oldest, buckets = engine.aging(con, uid)
    return render_template("unit.html", u=u, holders=holders, meters=meters, ledger=ledger, bills=bills, readings=readings,
                           history=[(h["period"], json.loads(h["data"])) for h in history], disputes=disputes, bal=bal,
                           oldest=oldest, usage=engine.usage_history(con, uid))


@app.route("/units/<int:uid>/holder", methods=["POST"])
@login_required("staff")
def unit_holder(uid):
    con = db()
    f = request.form
    try:
        if f.get("action") == "edit":
            con.execute("UPDATE holders SET name=?, email=?, phone=? WHERE id=? AND unit_id=?",
                        (f["name"].strip(), f.get("email", "").strip(), f.get("phone", "").strip(), f["hid"], uid))
        else:
            start = f.get("start_date") or date.today().isoformat()
            if not f.get("name"):
                raise ValueError("Enter the new account holder's name.")
            end = (date.fromisoformat(start) - timedelta(days=1)).isoformat()
            con.execute("UPDATE holders SET end_date=? WHERE unit_id=? AND (end_date IS NULL OR end_date>=?)", (end, uid, start))
            con.execute("INSERT INTO holders(unit_id, name, email, phone, start_date) VALUES (?,?,?,?,?)",
                        (uid, f["name"].strip(), f.get("email", "").strip(), f.get("phone", "").strip(), start))
            if f.get("new_link"):
                con.execute("UPDATE units SET portal_token=? WHERE id=?", (new_token(), uid))
        audit(con, uname(), "holder." + (f.get("action") or "new"), f"unit {uid}: {f.get('name')}")
        con.commit()
        flash("Saved.", "ok")
    except ValueError as e:
        flash_err(e)
    return redirect(url_for("unit_view", uid=uid))


@app.route("/units/<int:uid>/link", methods=["POST"])
@login_required("staff")
def unit_link(uid):
    con = db()
    u = get_unit(uid)
    if request.form.get("action") == "regenerate":
        con.execute("UPDATE units SET portal_token=? WHERE id=?", (new_token(), uid))
        audit(con, uname(), "unit.link.regenerate", str(uid))
        flash("A new private link was made. The old link no longer works.", "ok")
    elif request.form.get("action") == "email":
        h = current_holder(con, uid)
        if not h or not h["email"]:
            flash("Add an email address for the account holder first.", "error")
        else:
            s = get_settings(con)
            u = get_unit(uid)
            link = mailer.portal_link(s, u["portal_token"])
            mailer.queue(con, h["email"], f"Your private RBRA page for {unit_label(u)}",
                         render_template("email/link.html", u=u, h=h, link=link),
                         f"Hi {h['name']},\n\nYour unit's private page, with your bills, usage and payments: {link}\n\n"
                         f"Keep this link private: anyone with it can see your unit's bills.\n", "link", uid)
            flash("The link is on its way by email.", "ok")
    con.commit()
    mailer.send_pending(con)
    return redirect(url_for("unit_view", uid=uid))


@app.route("/units/<int:uid>/correction", methods=["POST"])
@login_required("admin")
def unit_correction(uid):
    con = db()
    try:
        amt = fnum(request.form.get("amount"))
        if not amt:
            raise ValueError("Enter an amount (positive adds a charge, negative gives a credit).")
        engine.add_correction(con, uid, amt, request.form.get("reason", "").strip(), uname(), request.form.get("date"))
        con.commit()
        flash("Correction added. It shows on the account and on the resident's page with its reason.", "ok")
    except ValueError as e:
        flash_err(e)
    return redirect(url_for("unit_view", uid=uid))


@app.route("/units/<int:uid>/meter", methods=["POST"])
@login_required("staff")
def unit_meter(uid):
    con = db()
    f = request.form
    if f.get("action") == "serial":
        con.execute("UPDATE meters SET serial=? WHERE id=? AND unit_id=?", (f.get("serial") or None, f["mid"], uid))
    elif f.get("action") == "start":
        if con.execute("SELECT 1 FROM readings WHERE meter_id=?", (f["mid"],)).fetchone():
            flash("This meter already has readings in the new system; its starting reading is fixed. Use the review list to correct a reading.", "error")
            return redirect(url_for("unit_view", uid=uid))
        con.execute("UPDATE meters SET start_reading=? WHERE id=? AND unit_id=?", (fnum(f.get("start"), 0), f["mid"], uid))
    else:
        con.execute("INSERT INTO meters(unit_id, utility, serial, installed_on, start_reading) VALUES (?,?,?,?,?)",
                    (uid, f["utility"], f.get("serial") or None, f.get("installed_on") or date.today().isoformat(), fnum(f.get("start"), 0)))
    audit(con, uname(), "meter." + (f.get("action") or "add"), f"unit {uid}")
    con.commit()
    flash("Saved.", "ok")
    return redirect(url_for("unit_view", uid=uid))


@app.route("/units/contacts", methods=["GET", "POST"])
@login_required("staff")
def units_contacts():
    """Upload email addresses and phone numbers for many units at once (CSV: building, unit, name, email, phone)."""
    con = db()
    if request.method == "POST":
        f = request.files.get("file")
        if not f:
            flash("Choose a CSV file.", "error")
            return redirect(url_for("units_contacts"))
        text = f.read().decode("utf-8-sig", errors="replace")
        rd = csv.DictReader(io.StringIO(text))
        n = miss = 0
        for row in rd:
            row = {k.strip().lower(): (v or "").strip() for k, v in row.items() if k}
            u = con.execute(UNIT_SQL + " WHERE lower(b.name)=? AND lower(u.unit_no)=?",
                            (row.get("building", "").lower(), row.get("unit", "").lower())).fetchone()
            if not u:
                miss += 1
                continue
            h = current_holder(con, u["id"])
            if h and (not row.get("name") or row["name"].lower() == h["name"].lower()):
                con.execute("UPDATE holders SET email=COALESCE(NULLIF(?,''), email), phone=COALESCE(NULLIF(?,''), phone) WHERE id=?",
                            (row.get("email", ""), row.get("phone", ""), h["id"]))
            else:
                con.execute("UPDATE holders SET end_date=? WHERE unit_id=? AND end_date IS NULL",
                            ((date.today() - timedelta(days=1)).isoformat(), u["id"]))
                con.execute("INSERT INTO holders(unit_id, name, email, phone, start_date) VALUES (?,?,?,?,?)",
                            (u["id"], row.get("name") or "(name)", row.get("email", ""), row.get("phone", ""), date.today().isoformat()))
            n += 1
        audit(con, uname(), "contacts.import", f"{n} updated, {miss} not found")
        con.commit()
        flash(f"{n} units updated." + (f" {miss} rows didn't match a building and unit." if miss else ""), "ok" if not miss else "error")
        return redirect(url_for("units"))
    return render_template("contacts.html")


@app.route("/units/contacts.csv")
@login_required("staff")
def units_contacts_csv():
    con = db()
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["building", "unit", "name", "email", "phone", "payment reference", "private link"])
    s = get_settings(con)
    for u in con.execute(UNIT_SQL + " WHERE u.kind='residential' AND u.active=1 ORDER BY " + UNIT_ORDER):
        h = current_holder(con, u["id"])
        w.writerow([u["building"], u["unit_no"], h["name"] if h else "", h["email"] if h else "", h["phone"] if h else "",
                    u["pay_ref"], mailer.portal_link(s, u["portal_token"])])
    return Response(out.getvalue(), mimetype="text/csv", headers={"Content-Disposition": "attachment; filename=rbra-contacts.csv"})


# ---------------------------------------------------------------- bills (printable, shared with the resident page)
def bill_context(bill_id):
    con = db()
    b = con.execute("SELECT b.*, mo.code, mo.read_date, mo.bill_date FROM bills b JOIN months mo ON mo.id=b.month_id WHERE b.id=?",
                    (bill_id,)).fetchone()
    if not b:
        abort(404)
    u = get_unit(b["unit_id"])
    m = get_month(b["month_id"])
    payments = con.execute("""SELECT * FROM payments WHERE unit_id=? AND voided=0 AND pay_date>? AND pay_date<=?
                              ORDER BY pay_date""",
                           (b["unit_id"], prev_bill_date(con, b), b["bill_date"])).fetchall()
    others = con.execute("""SELECT * FROM ledger WHERE unit_id=? AND kind IN ('correction','void') AND entry_date>? AND entry_date<=?""",
                         (b["unit_id"], prev_bill_date(con, b), b["bill_date"])).fetchall()
    last_due = con.execute("""SELECT total_due FROM bills WHERE unit_id=? AND id!=? AND month_id IN
                              (SELECT id FROM months WHERE code<?) ORDER BY id DESC LIMIT 1""", (b["unit_id"], b["id"], b["code"])).fetchone()
    summ = json.loads(m["summary"] or "{}")
    return {"b": b, "u": u, "lines": json.loads(b["lines"]), "payments": payments, "others": others,
            "last_total": last_due["total_due"] if last_due else 0.0, "summary": summ}


def prev_bill_date(con, b):
    r = con.execute("""SELECT mo.bill_date FROM months mo WHERE mo.code<? AND mo.status!='reading' ORDER BY mo.code DESC LIMIT 1""",
                    (b["code"],)).fetchone()
    return r["bill_date"] if r else "0000-00-00"


@app.route("/bills/<int:bid>")
@login_required("staff")
def bill_view(bid):
    return render_template("bills_print.html", bills=[bill_context(bid)], m=None)


# ---------------------------------------------------------------- payments
@app.route("/payments")
@login_required("staff")
def payments():
    con = db()
    rows = con.execute("""SELECT p.*, u.unit_no, b.name AS building FROM payments p JOIN units u ON u.id=p.unit_id
                          JOIN buildings b ON b.id=u.building_id ORDER BY p.pay_date DESC, p.id DESC LIMIT 300""").fetchall()
    unmatched = con.execute("SELECT COUNT(*) FROM bank_lines WHERE status='unmatched'").fetchone()[0]
    return render_template("payments.html", rows=rows, unmatched=unmatched)


@app.route("/payments/new", methods=["GET", "POST"])
@login_required("staff")
def payment_new():
    con = db()
    if request.method == "POST":
        f = request.form
        try:
            pid = engine.record_payment(con, int(f["unit_id"]), f.get("pay_date"), fnum(f.get("amount")), uname(),
                                        method=f.get("method", ""), reference=f.get("reference", ""), payer=f.get("payer", ""),
                                        note=f.get("note", ""))
            mailer.queue_receipt(con, pid)
            con.commit()
            mailer.send_pending(con)
            flash("Payment recorded and receipt issued.", "ok")
            return redirect(url_for("payment_receipt", pid=pid))
        except (ValueError, KeyError) as e:
            flash_err(e)
    units = con.execute(UNIT_SQL + " WHERE u.kind='residential' AND u.active=1 ORDER BY " + UNIT_ORDER).fetchall()
    bals = engine.all_balances(con)
    return render_template("payment_new.html", units=units, bals=bals, pre=request.args.get("unit", type=int))


@app.route("/payments/upload", methods=["GET", "POST"])
@login_required("staff")
def payment_upload():
    con = db()
    if request.method == "POST":
        f = request.files.get("file")
        try:
            if not f or not f.filename:
                raise ValueError("Choose the bank's CSV export.")
            lines = engine.parse_bank_csv(f.read().decode("utf-8-sig", errors="replace"))
            res = engine.import_bank_lines(con, lines, secure_filename(f.filename), uname())
            for pid in res["matched"]:
                mailer.queue_receipt(con, pid)
            con.commit()
            mailer.send_pending(con)
            flash(f"{len(lines)} money-in lines read: {len(res['matched'])} matched to units and receipted, "
                  f"{res['unmatched']} sent to the review list, {res['duplicate']} already imported before.", "ok")
            return redirect(url_for("payments"))
        except ValueError as e:
            flash_err(e)
    return render_template("payment_upload.html")


@app.route("/payments/<int:pid>/void", methods=["POST"])
@login_required("admin")
def payment_void(pid):
    con = db()
    try:
        engine.void_payment(con, pid, request.form.get("reason", "").strip(), uname())
        con.commit()
        flash("Payment voided. A reversing line was added to the account.", "ok")
    except ValueError as e:
        flash_err(e)
    return redirect(url_for("payments"))


@app.route("/payments/<int:pid>/receipt")
@login_required("staff")
def payment_receipt(pid):
    con = db()
    p = con.execute("SELECT * FROM payments WHERE id=?", (pid,)).fetchone()
    if not p:
        abort(404)
    u = get_unit(p["unit_id"])
    return render_template("receipt.html", p=p, u=u, h=current_holder(con, u["id"]), bal=engine.balance(con, u["id"]))


# ---------------------------------------------------------------- reports
@app.route("/reports")
@login_required("staff")
def reports():
    con = db()
    coll = engine.collections_overview(con)
    months_rows = con.execute("SELECT * FROM months WHERE status!='reading' ORDER BY code DESC LIMIT 24").fetchall()
    per_month = []
    for m in months_rows:
        billed, _ = engine.month_collections(con, m)
        paid = -con.execute("""SELECT COALESCE(SUM(l.amount),0) FROM ledger l WHERE l.kind IN ('payment','void') AND l.entry_date>=?
                               AND l.entry_date<COALESCE((SELECT MIN(bill_date) FROM months WHERE code>?),'9999')""",
                            (m["bill_date"], m["code"])).fetchone()[0]
        sup = con.execute("SELECT utility, SUM(amount) AS a, SUM(CASE WHEN paid_on IS NULL THEN amount ELSE 0 END) AS unpaid FROM supplier_bills WHERE month_id=? GROUP BY utility",
                          (m["id"],)).fetchall()
        per_month.append({"m": m, "billed": billed, "paid": engine.r2(paid), "summary": json.loads(m["summary"] or "{}"),
                          "supplier": {r["utility"]: (r["a"], r["unpaid"]) for r in sup}})
    return render_template("reports.html", coll=coll, per_month=per_month)


@app.route("/export/<what>.csv")
@login_required("staff")
def export(what):
    con = db()
    out = io.StringIO()
    w = csv.writer(out)
    if what == "ledger":
        w.writerow(["date", "building", "unit", "kind", "amount", "memo", "by"])
        for r in con.execute("""SELECT l.*, u.unit_no, b.name AS building FROM ledger l JOIN units u ON u.id=l.unit_id
                                JOIN buildings b ON b.id=u.building_id ORDER BY l.entry_date, l.id"""):
            w.writerow([r["entry_date"], r["building"], r["unit_no"], r["kind"], f"{r['amount']:.2f}", r["memo"], r["created_by"]])
    elif what == "balances":
        w.writerow(["building", "unit", "holder", "balance", "unpaid since"])
        for o in engine.collections_overview(con)["owing"]:
            h = current_holder(con, o["unit"]["id"])
            w.writerow([o["unit"]["building"], o["unit"]["unit_no"], h["name"] if h else "", f"{o['balance']:.2f}", o["oldest_due"]])
    elif what == "readings":
        w.writerow(["month", "building", "unit", "utility", "previous", "current", "use", "estimated", "status", "read by", "read at"])
        for r in con.execute("""SELECT r.*, mo.code, m.utility, u.unit_no, b.name AS building FROM readings r JOIN meters m ON m.id=r.meter_id
                                JOIN units u ON u.id=m.unit_id JOIN buildings b ON b.id=u.building_id JOIN months mo ON mo.id=r.month_id
                                ORDER BY mo.code, b.sort_order, nat(u.unit_no), m.utility"""):
            w.writerow([r["code"], r["building"], r["unit_no"], r["utility"], r["prev_value"], r["value"], r["consumption"],
                        r["estimated"], r["status"], r["read_by"], r["read_at"]])
    else:
        abort(404)
    return Response(out.getvalue(), mimetype="text/csv", headers={"Content-Disposition": f"attachment; filename=rbra-{what}.csv"})


# ---------------------------------------------------------------- settings
SETTING_KEYS = ["assoc_name", "assoc_address", "assoc_email", "public_url", "read_day", "bill_day", "due_day", "bank_name",
                "bank_account_name", "bank_account_no", "bank_branch", "payment_note", "elec_mode", "gas_mode", "gas_factor_a",
                "gas_factor_b", "penalty_pct", "penalty_grace_days", "spike_factor", "estimate_months",
                "reminder_days_before_due", "statement_note", "ai_ocr_enabled", "ai_model",
                "smtp_host", "smtp_port", "smtp_user", "smtp_from"]


@app.route("/settings", methods=["GET", "POST"])
@login_required("admin")
def settings():
    con = db()
    if request.method == "POST":
        for k in SETTING_KEYS:
            if k in request.form:
                set_setting(con, k, request.form[k].strip())
        if request.form.get("smtp_password"):
            set_setting(con, "smtp_password", request.form["smtp_password"].strip())
        if request.form.get("smtp_clear"):
            for k in ("smtp_host", "smtp_port", "smtp_user", "smtp_from", "smtp_password"):
                set_setting(con, k, "")
        if "ai_ocr_enabled_box" in request.form or request.form.get("_section") == "rules":
            set_setting(con, "ai_ocr_enabled", "1" if request.form.get("ai_ocr_enabled_box") else "0")
        audit(con, uname(), "settings.save", request.form.get("_section", ""))
        con.commit()
        flash("Settings saved.", "ok")
        return redirect(url_for("settings") + "#" + request.form.get("_section", ""))
    tariffs = con.execute("SELECT * FROM water_tariffs ORDER BY effective_from DESC").fetchall()
    users = con.execute("SELECT * FROM users ORDER BY username").fetchall()
    outbox = con.execute("SELECT * FROM outbox ORDER BY id DESC LIMIT 30").fetchall()
    counts = dict((r["status"], r["n"]) for r in con.execute("SELECT status, COUNT(*) AS n FROM outbox GROUP BY status"))
    log = con.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT 60").fetchall()
    n_units = con.execute("SELECT COUNT(*) FROM units").fetchone()[0]
    buildings = con.execute("SELECT * FROM buildings ORDER BY sort_order").fetchall()
    return render_template("settings.html", tariffs=tariffs, users=users, outbox=outbox, counts=counts, log=log,
                           smtp=mailer.smtp_config(get_settings(con)), n_units=n_units, buildings=buildings,
                           public=mailer.public_url(get_settings(con)))


@app.route("/settings/tariff", methods=["POST"])
@login_required("admin")
def settings_tariff():
    con = db()
    f = request.form
    try:
        if f.get("action") == "delete":
            if con.execute("SELECT COUNT(*) FROM water_tariffs").fetchone()[0] <= 1:
                raise ValueError("Keep at least one water tariff.")
            con.execute("DELETE FROM water_tariffs WHERE id=?", (f["tid"],))
        else:
            blocks = []
            for i in range(8):
                upto, rate = f.get(f"upto_{i}", "").strip(), fnum(f.get(f"rate_{i}"))
                if rate is None:
                    continue
                blocks.append([fnum(upto) if upto else None, rate])
            if any(b[0] is None for b in blocks[:-1]):
                raise ValueError("Only the last block can be open-ended (no 'up to' value).")
            min_charge = fnum(f.get("min_charge"))
            if min_charge is None or not f.get("effective_from"):
                raise ValueError("Enter the date it takes effect and the minimum charge.")
            con.execute("""INSERT INTO water_tariffs(effective_from, min_cu, min_charge, blocks, note) VALUES (?,?,?,?,?)
                           ON CONFLICT(effective_from) DO UPDATE SET min_cu=excluded.min_cu, min_charge=excluded.min_charge,
                           blocks=excluded.blocks, note=excluded.note""",
                        (f["effective_from"], fnum(f.get("min_cu"), 10), min_charge, json.dumps(blocks), f.get("note", "")))
        audit(con, uname(), "tariff." + (f.get("action") or "save"), f.get("effective_from", ""))
        con.commit()
        flash("Water tariff saved. Bills dated from its start use it; issued bills keep the rates they were made with.", "ok")
    except ValueError as e:
        flash_err(e)
    return redirect(url_for("settings") + "#water")


@app.route("/settings/users", methods=["POST"])
@login_required("admin")
def settings_users():
    con = db()
    f = request.form
    if f.get("action") == "add":
        if len(f.get("password", "")) < MIN_PASSWORD or not f.get("username"):
            flash(f"Username and a password of at least {MIN_PASSWORD} characters are needed.", "error")
        else:
            try:
                con.execute("INSERT INTO users(username, full_name, email, pw_hash, role) VALUES (?,?,?,?,?)",
                            (f["username"].strip(), f.get("full_name", ""), f.get("email", ""), generate_password_hash(f["password"]),
                             f.get("role", "reader")))
                flash("User added.", "ok")
            except sqlite3.IntegrityError:
                flash("That username is taken.", "error")
    elif f.get("action") == "update":
        uid = int(f["uid"])
        if uid == current_user()["id"] and (f.get("role") != "admin" or not f.get("active")):
            flash("You can't remove your own administrator access.", "error")
        else:
            con.execute("UPDATE users SET role=?, active=?, email=? WHERE id=?", (f.get("role"), 1 if f.get("active") else 0, f.get("email", ""), uid))
            if f.get("password"):
                con.execute("UPDATE users SET pw_hash=? WHERE id=?", (generate_password_hash(f["password"]), uid))
            flash("User updated.", "ok")
    audit(con, uname(), "users." + (f.get("action") or ""), f.get("username", f.get("uid", "")))
    con.commit()
    return redirect(url_for("settings") + "#users")


@app.route("/settings/buildings", methods=["POST"])
@login_required("admin")
def settings_buildings():
    con = db()
    f = request.form
    try:
        if f.get("action") == "add":
            con.execute("INSERT INTO buildings(name, code, sort_order) VALUES (?,?,?)",
                        (f["name"].strip(), f["code"].strip().upper(),
                         con.execute("SELECT COALESCE(MAX(sort_order),0)+10 FROM buildings").fetchone()[0]))
        else:
            con.execute("UPDATE buildings SET name=?, sort_order=? WHERE id=?", (f["name"].strip(), int(f.get("sort_order") or 0), f["bid"]))
        con.commit()
        flash("Saved.", "ok")
    except (sqlite3.IntegrityError, ValueError) as e:
        flash_err(f"Couldn't save: {e}")
    return redirect(url_for("settings") + "#buildings")


@app.route("/settings/email", methods=["POST"])
@login_required("admin")
def settings_email():
    con = db()
    if request.form.get("action") == "test":
        to = request.form.get("to") or current_user()["email"]
        if not to:
            flash("Enter an address to send the test to.", "error")
            return redirect(url_for("settings") + "#email")
        mailer.queue(con, to, "RBRA Billing test email", "<p>Email from RBRA Billing works.</p>", "Email from RBRA Billing works.", "test")
        con.commit()
    sent, failed, waiting = mailer.send_pending(con)
    flash("Email isn't set up yet (Settings › Email); messages are waiting in the outbox." if waiting
          else f"{sent} sent, {failed} failed.", "ok" if not failed and not waiting else "error")
    return redirect(url_for("settings") + "#email")


@app.route("/settings/import", methods=["POST"])
@login_required("admin")
def settings_import():
    import importer
    con = db()
    f = request.files.get("file")
    try:
        if not f or not f.filename:
            raise ValueError("Choose accounts.json.")
        stats = importer.import_accounts(con, json.loads(f.read().decode("utf-8")), uname())
        con.commit()
        flash(f"Set up {stats['units']} units ({stats['new_units']} new), {stats['meters']} meters with their starting readings, "
              f"and {stats['history']} old statements as history. Every account starts at ₱0.", "ok")
    except (ValueError, KeyError, json.JSONDecodeError) as e:
        flash_err(f"Couldn't read that file: {e}")
    return redirect(url_for("settings") + "#import")


@app.route("/backup")
@login_required("admin")
def backup():
    tmpdir = tempfile.mkdtemp()
    snap = os.path.join(tmpdir, "rbra.db")
    src, dst = sqlite3.connect(DB_PATH), sqlite3.connect(snap)
    src.backup(dst)
    dst.close()
    src.close()
    zpath = os.path.join(tmpdir, f"rbra-backup-{datetime.now():%Y%m%d-%H%M}.zip")
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(snap, "rbra.db")
        if request.args.get("files") == "1":
            for folder, name in ((PHOTO_DIR, "photos"), (SCAN_DIR, "scans")):
                for root, _, files in os.walk(folder):
                    for fn in files:
                        full = os.path.join(root, fn)
                        z.write(full, os.path.join(name, os.path.relpath(full, folder)))
    audit(db(), uname(), "backup", os.path.basename(zpath))
    db().commit()
    return send_file(zpath, as_attachment=True, download_name=os.path.basename(zpath))


# ---------------------------------------------------------------- the resident's private page
def portal_unit(token):
    if not token or len(token) < 16:
        abort(404)
    u = db().execute(UNIT_SQL + " WHERE u.portal_token=? AND u.kind='residential'", (token,)).fetchone()
    if not u:
        abort(404)
    return u


@app.route("/u/<token>")
def portal(token):
    con = db()
    u = portal_unit(token)
    h = current_holder(con, u["id"])
    bills = con.execute("SELECT b.*, mo.code FROM bills b JOIN months mo ON mo.id=b.month_id WHERE b.unit_id=? ORDER BY mo.code DESC",
                        (u["id"],)).fetchall()
    latest = bill_context(bills[0]["id"]) if bills else None
    pays = con.execute("SELECT * FROM payments WHERE unit_id=? AND voided=0 ORDER BY pay_date DESC", (u["id"],)).fetchall()
    ledger = engine.ledger_rows(con, u["id"])
    history = con.execute("SELECT period, data FROM history WHERE unit_id=? ORDER BY period DESC", (u["id"],)).fetchall()
    disputes = con.execute("SELECT * FROM disputes WHERE unit_id=? ORDER BY id DESC", (u["id"],)).fetchall()
    photos = {}
    if latest:
        for r in con.execute("""SELECT r.id, m.utility FROM readings r JOIN meters m ON m.id=r.meter_id
                                WHERE m.unit_id=? AND r.month_id=? AND r.photo IS NOT NULL""", (u["id"], latest["b"]["month_id"])):
            photos[r["utility"]] = r["id"]
    return render_template("portal.html", u=u, h=h, bills=bills, latest=latest, pays=pays, ledger=ledger,
                           bal=engine.balance(con, u["id"]), usage=engine.usage_history(con, u["id"]),
                           history=[(x["period"], json.loads(x["data"])) for x in history], disputes=disputes, photos=photos,
                           token=token)


@app.route("/u/<token>/bill/<int:bid>")
def portal_bill(token, bid):
    u = portal_unit(token)
    ctx = bill_context(bid)
    if ctx["b"]["unit_id"] != u["id"]:
        abort(404)
    return render_template("bills_print.html", bills=[ctx], m=None, portal=True, token=token)


@app.route("/u/<token>/receipt/<int:pid>")
def portal_receipt(token, pid):
    con = db()
    u = portal_unit(token)
    p = con.execute("SELECT * FROM payments WHERE id=? AND unit_id=?", (pid, u["id"])).fetchone()
    if not p:
        abort(404)
    return render_template("receipt.html", p=p, u=u, h=current_holder(con, u["id"]), bal=engine.balance(con, u["id"]), portal=True)


@app.route("/u/<token>/photo/<int:rid>")
def portal_photo(token, rid):
    u = portal_unit(token)
    r = db().execute("SELECT r.photo FROM readings r JOIN meters m ON m.id=r.meter_id WHERE r.id=? AND m.unit_id=?",
                     (rid, u["id"])).fetchone()
    if not r or not r["photo"]:
        abort(404)
    return send_from_directory(PHOTO_DIR, r["photo"])


@app.route("/u/<token>/question", methods=["POST"])
def portal_question(token):
    con = db()
    u = portal_unit(token)
    msg = (request.form.get("message") or "").strip()
    if len(msg) < 5:
        flash("Please write your question.", "error")
        return redirect(url_for("portal", token=token) + "#question")
    if con.execute("SELECT COUNT(*) FROM disputes WHERE unit_id=? AND created_at>=datetime('now','-1 day')", (u["id"],)).fetchone()[0] >= 5:
        flash("You've sent several questions today. The office will reply soon.", "error")
        return redirect(url_for("portal", token=token))
    bid = request.form.get("bill_id", type=int)
    did = con.execute("INSERT INTO disputes(unit_id, bill_id, message, contact) VALUES (?,?,?,?)",
                      (u["id"], bid, msg[:3000], (request.form.get("contact") or "")[:200])).lastrowid
    con.execute("INSERT INTO reviews(kind, unit_id, dispute_id, detail) VALUES ('dispute', ?, ?, ?)",
                (u["id"], did, f"{unit_label(u)} asks: {msg[:200]}"))
    con.commit()
    flash("Thank you. Your question was sent to the office; the reply will appear here and by email.", "ok")
    return redirect(url_for("portal", token=token) + "#question")


# ---------------------------------------------------------------- misc
# ---------------------------------------------------------------- phones
@app.route("/phones")
@login_required()
def phones():
    import segno
    base = mailer.public_url(get_settings(db())) or request.host_url.rstrip("/")
    url = base + url_for("read")
    svg = segno.make(url, error="m").svg_inline(scale=6, border=2)
    return render_template("phones.html", url=url, qr_svg=svg)


# ---------------------------------------------------------------- old records (read-only)
HIST_SUMS = ("elec_cons", "water_cons", "gas_cons", "current", "payment", "total_due")


def _hist_rows(con, where="", args=()):
    rows = con.execute(f"""SELECT h.period, h.data, u.id AS unit_id, u.unit_no, u.kind, b.name AS building, b.sort_order
                           FROM history h JOIN units u ON u.id=h.unit_id JOIN buildings b ON b.id=u.building_id {where}
                           ORDER BY h.period DESC, b.sort_order, nat(u.unit_no)""", args).fetchall()
    return [dict(r, st=json.loads(r["data"])) for r in rows]


@app.route("/old")
@login_required("staff")
def old_records():
    con = db()
    q = (request.args.get("q") or "").strip()
    periods = {}
    for r in _hist_rows(con):
        p = periods.setdefault(r["period"], {"period": r["period"], "n": 0, **{k: 0.0 for k in HIST_SUMS}})
        p["n"] += 1
        for k in HIST_SUMS:
            p[k] += float(r["st"].get(k) or 0)
    found = []
    if q:
        ql = q.lower()
        units = con.execute(f"{UNIT_SQL} WHERE EXISTS (SELECT 1 FROM history h WHERE h.unit_id=u.id) ORDER BY {UNIT_ORDER}").fetchall()
        for u in units:
            names = " ".join(json.loads(h["data"]).get("name") or "" for h in
                             con.execute("SELECT data FROM history WHERE unit_id=?", (u["id"],)))
            if ql in f"{u['building']} {u['unit_no']} {u['bcode']}-{u['unit_no']}".lower() or ql in names.lower():
                found.append(u)
    return render_template("old.html", periods=sorted(periods.values(), key=lambda p: p["period"], reverse=True),
                           q=q, found=found, go_live=get_settings(con).get("go_live"))


@app.route("/old/<period>")
@login_required("staff")
def old_period(period):
    con = db()
    rows = _hist_rows(con, "WHERE h.period=?", (period,))
    if not rows:
        abort(404)
    tot = {k: sum(float(r["st"].get(k) or 0) for r in rows) for k in HIST_SUMS}
    allp = [r[0] for r in con.execute("SELECT DISTINCT period FROM history ORDER BY period")]
    i = allp.index(period)
    return render_template("old_period.html", period=period, rows=rows, tot=tot,
                           prev=allp[i - 1] if i > 0 else None, next=allp[i + 1] if i + 1 < len(allp) else None)


@app.route("/old/unit/<int:uid>")
@login_required("staff")
def old_unit(uid):
    con = db()
    u = con.execute(f"{UNIT_SQL} WHERE u.id=?", (uid,)).fetchone()
    if not u:
        abort(404)
    rows = _hist_rows(con, "WHERE h.unit_id=?", (uid,))
    names = con.execute("SELECT name, start_date, end_date FROM holders WHERE unit_id=? ORDER BY start_date", (uid,)).fetchall()
    return render_template("old_unit.html", u=u, rows=rows, names=names, usage=engine.usage_history(con, uid),
                           tot={k: sum(float(r["st"].get(k) or 0) for r in rows) for k in HIST_SUMS})


@app.route("/old/unit/<int:uid>/<period>")
@login_required("staff")
def old_statement(uid, period):
    con = db()
    u = con.execute(f"{UNIT_SQL} WHERE u.id=?", (uid,)).fetchone()
    h = con.execute("SELECT data FROM history WHERE unit_id=? AND period=?", (uid, period)).fetchone()
    if not u or not h:
        abort(404)
    allp = [r[0] for r in con.execute("SELECT period FROM history WHERE unit_id=? ORDER BY period", (uid,))]
    i = allp.index(period)
    return render_template("old_statement.html", u=u, period=period, st=json.loads(h["data"]),
                           prev=allp[i - 1] if i > 0 else None, next=allp[i + 1] if i + 1 < len(allp) else None)


@app.route("/healthz")
def healthz():
    return "ok"


@app.route("/favicon.ico")
def favicon():
    return send_from_directory(os.path.join(BASE_DIR, "static"), "icon-192.png")


@app.errorhandler(403)
def forbidden(e):
    return render_template("message.html", title="Not allowed", text="Your account can't open this page."), 403


@app.errorhandler(404)
def not_found(e):
    return render_template("message.html", title="Not found", text="This page doesn't exist. If you used a private unit link, ask the RBRA office for a new one."), 404


@app.errorhandler(400)
def bad_request(e):
    return render_template("message.html", title="Please try again", text=getattr(e, "description", "") or "Something was wrong with that request."), 400


if os.environ.get("RBRA_SCHEDULER", "1") != "0":
    import scheduler
    scheduler.start()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=False)
