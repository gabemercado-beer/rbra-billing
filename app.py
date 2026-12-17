"""RBRA Utilities Billing - Flask web app.

Run:  python app.py            (serves on http://0.0.0.0:5000, reachable from phones on the same Wi-Fi)
"""
import csv
import io
import os
import secrets
import sqlite3
import tempfile
import zipfile
from datetime import date, datetime, timedelta
from functools import wraps

from flask import (Flask, Response, abort, flash, g, jsonify, redirect, render_template, request,
                   send_file, send_from_directory, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

import billing
from db import (ONLINE, UNIT_ORDER, UNIT_ORDER_U, building_names, ensure_building, BASE_DIR, DATA_DIR, DB_PATH, PHOTO_DIR, UTIL_LABEL, UTILITIES, audit, connect, get_settings,
                init_db, now_str, setf)

app = Flask(__name__, root_path=BASE_DIR, template_folder=os.path.join(BASE_DIR, "templates"),
            static_folder=os.path.join(BASE_DIR, "static"))
app.config["MAX_CONTENT_LENGTH"] = 20 * 1024 * 1024


def _secret_key():
    os.makedirs(DATA_DIR, exist_ok=True)
    p = os.path.join(DATA_DIR, "secret.key")
    if not os.path.exists(p):
        with open(p, "w") as f:
            f.write(secrets.token_hex(32))
    return open(p).read().strip()


app.secret_key = os.environ.get("RBRA_SECRET_KEY") or _secret_key()
if ONLINE:
    # behind the host's HTTPS proxy: trust its forwarded scheme/host, and only send cookies over HTTPS
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
    app.config.update(SESSION_COOKIE_SECURE=True, SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                      PERMANENT_SESSION_LIFETIME=timedelta(hours=12))
MIN_PASSWORD = 10 if ONLINE else 6
LOCKOUT_FAILS, LOCKOUT_MINUTES = 5, 15


@app.after_request
def security_headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    if ONLINE:
        resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    return resp
ROLES = {"admin": 3, "staff": 2, "reader": 1}


def lan_ip():
    """Best guess of this computer's address on the local network (no traffic is sent)."""
    import socket
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return None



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
    v = str(v).replace(",", "").strip()
    if v == "":
        return default
    try:
        return float(v)
    except ValueError:
        return default


@app.template_filter("money")
def money(v):
    try:
        return f"{float(v or 0):,.2f}"
    except (TypeError, ValueError):
        return v


@app.template_filter("num")
def num(v, d=2):
    if v is None or v == "":
        return ""
    v = float(v)
    return f"{v:,.0f}" if v == int(v) else f"{v:,.{d}f}"


@app.context_processor
def inject():
    s = get_settings(db()) if current_user() else {}
    return {"me": current_user(), "S": s, "UTIL_LABEL": UTIL_LABEL, "UTILITIES": UTILITIES,
            "ROLES": ROLES, "today": date.today().isoformat()}


def latest_open_period():
    return db().execute("SELECT * FROM periods WHERE status != 'finalized' ORDER BY code DESC LIMIT 1").fetchone()


def unit_label(u):
    return f"{u['building']}-{u['unit_no']}"


app.jinja_env.globals["unit_label"] = unit_label


# ---------------------------------------------------------------- auth
@app.before_request
def first_run():
    if request.endpoint in ("setup", "static", "healthz", "apple_icon", "favicon"):
        return
    if db().execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0:
        return redirect(url_for("setup"))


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
            con.execute("INSERT INTO users(username, full_name, pw_hash, role) VALUES (?,?,?, 'admin')",
                        (u, request.form.get("full_name", ""), generate_password_hash(p)))
            con.commit()
            flash("Administrator account created. Please sign in.", "ok")
            return redirect(url_for("login"))
    return render_template("setup.html")


def _client_ip():
    return request.remote_addr or "?"


def _recent_failures(username):
    since = (datetime.now() - timedelta(minutes=LOCKOUT_MINUTES)).strftime("%Y-%m-%d %H:%M:%S")
    return db().execute("SELECT COUNT(*) FROM login_failures WHERE (username=? OR ip=?) AND ts >= ?",
                        (username, _client_ip(), since)).fetchone()[0]


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form["username"].strip()
        if _recent_failures(username) >= LOCKOUT_FAILS:
            flash(f"Too many wrong attempts. Try again in {LOCKOUT_MINUTES} minutes.", "error")
            return render_template("login.html"), 429
        row = db().execute("SELECT * FROM users WHERE username=? AND active=1", (username,)).fetchone()
        if not (row and check_password_hash(row["pw_hash"], request.form["password"])):
            db().execute("INSERT INTO login_failures(username, ip, ts) VALUES (?,?,?)", (username, _client_ip(), now_str()))
            audit(db(), username or "?", "login.failed", _client_ip())
            db().commit()
        if row and check_password_hash(row["pw_hash"], request.form["password"]):
            db().execute("DELETE FROM login_failures WHERE username=?", (username,))
            db().commit()
            session.clear()
            session["uid"] = row["id"]
            session.permanent = True
            nxt = request.args.get("next") or "/"
            return redirect(nxt if nxt.startswith("/") else "/")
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
            db().execute("UPDATE users SET pw_hash=? WHERE id=?", (generate_password_hash(request.form["new"]), u["id"]))
            db().commit()
            flash("Password changed.", "ok")
    return render_template("account.html")


# ---------------------------------------------------------------- dashboard
@app.route("/")
@login_required()
def dashboard():
    con = db()
    period = latest_open_period()
    progress = {}
    n_units = con.execute("SELECT COUNT(*) FROM units WHERE active=1").fetchone()[0]
    if period:
        for ut in UTILITIES:
            metered = con.execute(f"SELECT COUNT(*) FROM units WHERE active=1 AND COALESCE({ut}_meter,'')!=''").fetchone()[0]
            done = con.execute(
                f"""SELECT COUNT(*) FROM readings r JOIN units u ON u.id=r.unit_id
                    WHERE r.period_id=? AND r.utility=? AND r.curr_value IS NOT NULL AND u.active=1
                    AND COALESCE(u.{ut}_meter,'')!=''""", (period["id"], ut)).fetchone()[0]
            progress[ut] = (done, metered)
    bals = billing.all_balances(con)
    receivable = sum(v for v in bals.values() if v > 0)
    with_balance = sum(1 for v in bals.values() if v > 0.009)
    month_start = date.today().replace(day=1).isoformat()
    collected = con.execute("SELECT COALESCE(SUM(amount),0) FROM payments WHERE voided=0 AND pay_date>=?",
                            (month_start,)).fetchone()[0]
    payables = con.execute(
        """SELECT pc.*, p.code FROM provider_charges pc JOIN periods p ON p.id=pc.period_id
           WHERE COALESCE(pc.paid_date,'')='' AND pc.amount>0 ORDER BY COALESCE(pc.due_date,'9999')""").fetchall()
    recent = con.execute(
        """SELECT p.*, u.building, u.unit_no FROM payments p JOIN units u ON u.id=p.unit_id
           WHERE p.voided=0 ORDER BY p.id DESC LIMIT 8""").fetchall()
    return render_template("dashboard.html", period=period, progress=progress, n_units=n_units,
                           receivable=receivable, with_balance=with_balance, collected=collected,
                           payables=payables, recent=recent)


# ---------------------------------------------------------------- units
@app.route("/units")
@login_required("staff")
def units():
    con = db()
    q = request.args.get("q", "").strip()
    b = request.args.get("building", "")
    show = request.args.get("show", "active")
    sql = "SELECT * FROM units WHERE 1=1"
    args = []
    if show == "active":
        sql += " AND active=1"
    if b:
        sql += " AND building=?"
        args.append(b)
    if q:
        sql += (" AND (unit_no LIKE ? OR resident_name LIKE ? OR elec_meter LIKE ? OR water_meter LIKE ?"
                " OR gas_meter LIKE ? OR covers LIKE ?)")
        args += [f"%{q}%"] * 6
    sql += f" ORDER BY {UNIT_ORDER}"
    rows = con.execute(sql, args).fetchall()
    buildings = building_names(con)
    bals = billing.all_balances(con)
    return render_template("units.html", rows=rows, buildings=buildings, bals=bals, q=q, b=b, show=show)


UNIT_FIELDS = ["building", "unit_no", "kind", "resident_name", "contact", "email",
               "elec_meter", "water_meter", "gas_meter", "elec_initial", "water_initial", "gas_initial",
               "deposit", "notes", "covers"]


def unit_values(src):
    vals = {}
    for f in UNIT_FIELDS:
        v = (src.get(f) or "").strip()
        if f.endswith("_initial") or f == "deposit":
            v = fnum(v, 0.0)
        if f == "kind":
            v = "common" if v.lower().startswith("c") else "residential"
        vals[f] = v
    return vals


@app.route("/units/new", methods=["GET", "POST"])
@app.route("/units/<int:uid>/edit", methods=["GET", "POST"])
@login_required("staff")
def unit_edit(uid=None):
    con = db()
    unit = con.execute("SELECT * FROM units WHERE id=?", (uid,)).fetchone() if uid else None
    if request.method == "POST":
        vals = unit_values(request.form)
        vals["active"] = 1 if request.form.get("active") else 0
        if not vals["building"] or not vals["unit_no"]:
            flash("Building and unit number are required.", "error")
            return render_template("unit_edit.html", unit=request.form, buildings=building_names(con))
        ensure_building(con, vals["building"])
        try:
            if unit:
                con.execute("UPDATE units SET " + ", ".join(f"{k}=?" for k in vals) + " WHERE id=?",
                            list(vals.values()) + [uid])
                audit(con, uname(), "unit.update", f"{vals['building']}-{vals['unit_no']}")
            else:
                cur = con.execute(f"INSERT INTO units({', '.join(vals)}) VALUES ({', '.join('?' * len(vals))})",
                                  list(vals.values()))
                uid = cur.lastrowid
                audit(con, uname(), "unit.create", f"{vals['building']}-{vals['unit_no']}")
            con.commit()
        except sqlite3.IntegrityError:
            flash("That building and unit number already exists.", "error")
            return render_template("unit_edit.html", unit=request.form, buildings=building_names(con))
        flash("Unit saved.", "ok")
        return redirect(url_for("unit_view", uid=uid))
    default = {"active": 1, "kind": "residential", "building": request.args.get("building", "")}
    return render_template("unit_edit.html", unit=unit or default, buildings=building_names(con),
                           common_buildings=[r[0] for r in con.execute("SELECT name FROM buildings WHERE is_common=1")])


@app.route("/units/<int:uid>")
@login_required("staff")
def unit_view(uid):
    con = db()
    unit = con.execute("SELECT * FROM units WHERE id=?", (uid,)).fetchone() or abort(404)
    led = billing.ledger(con, uid)
    open_items = billing.aging(con, uid)
    readings = con.execute(
        """SELECT r.*, p.code FROM readings r JOIN periods p ON p.id=r.period_id
           WHERE r.unit_id=? ORDER BY p.code DESC, r.utility LIMIT 60""", (uid,)).fetchall()
    bills = con.execute(
        """SELECT b.*, p.code, p.status FROM bills b JOIN periods p ON p.id=b.period_id
           WHERE b.unit_id=? ORDER BY p.code DESC""", (uid,)).fetchall()
    photos = con.execute(
        """SELECT ph.*, p.code FROM photos ph LEFT JOIN periods p ON p.id=ph.period_id
           WHERE ph.unit_id=? ORDER BY ph.taken_at DESC, ph.id DESC""", (uid,)).fetchall()
    return render_template("unit_view.html", unit=unit, ledger=led, open_items=open_items, photos=photos,
                           readings=readings, bills=bills, bal=billing.balance(con, uid))


@app.route("/units/<int:uid>/adjust", methods=["POST"])
@login_required("staff")
def unit_adjust(uid):
    amt = fnum(request.form.get("amount"))
    if not amt:
        flash("Enter a non-zero amount.", "error")
    else:
        if request.form.get("direction") == "credit":
            amt = -abs(amt)
        else:
            amt = abs(amt)
        db().execute("INSERT INTO adjustments(unit_id, adj_date, amount, reason, created_by) VALUES (?,?,?,?,?)",
                     (uid, request.form.get("adj_date") or date.today().isoformat(), amt,
                      request.form.get("reason", ""), uname()))
        audit(db(), uname(), "adjustment", f"unit {uid} {amt}")
        db().commit()
        flash("Adjustment recorded.", "ok")
    return redirect(url_for("unit_view", uid=uid))


def store_photo(file, unit, period_code, utility):
    """Save an uploaded image under data/photos/<month>/<utility>/ and return its relative path."""
    sub = os.path.join(period_code or "extra", utility or "general")
    os.makedirs(os.path.join(PHOTO_DIR, sub), exist_ok=True)
    fname = secure_filename(f"{unit['building']}-{unit['unit_no']}_{datetime.now():%Y%m%d%H%M%S%f}.jpg")
    file.save(os.path.join(PHOTO_DIR, sub, fname))
    return f"{sub}/{fname}".replace(os.sep, "/")


@app.route("/units/<int:uid>/photos", methods=["POST"])
@login_required()
def unit_photo_upload(uid):
    con = db()
    unit = con.execute("SELECT * FROM units WHERE id=?", (uid,)).fetchone() or abort(404)
    files = [f for f in request.files.getlist("photo") if f and f.filename]
    if not files:
        flash("Choose a photo first.", "error")
        return redirect(url_for("unit_view", uid=uid) + "#photos")
    ut = request.form.get("utility") or None
    per = latest_open_period()
    for f in files:
        rel = store_photo(f, unit, per["code"] if per else None, ut)
        con.execute("""INSERT INTO photos(unit_id, period_id, utility, path, caption, source, taken_by, taken_at)
                       VALUES (?,?,?,?,?, 'upload', ?, ?)""",
                    (uid, per["id"] if per else None, ut, rel, request.form.get("caption", ""), uname(), now_str()))
    audit(con, uname(), "photo.upload", f"{unit_label(unit)}: {len(files)}")
    con.commit()
    flash(f"{len(files)} photo(s) added to {unit_label(unit)}.", "ok")
    return redirect(url_for("unit_view", uid=uid) + "#photos")


@app.route("/units/import", methods=["GET", "POST"])
@login_required("admin")
def units_import():
    if request.method == "POST":
        f = request.files.get("file")
        if not f:
            flash("Choose a CSV file.", "error")
            return redirect(request.url)
        text = f.read().decode("utf-8-sig", errors="replace")
        reader = csv.DictReader(io.StringIO(text))
        con = db()
        added = updated = skipped = 0
        new_buildings = []
        for row in reader:
            row = {(k or "").strip().lower(): (v or "") for k, v in row.items()}
            vals = unit_values(row)
            if not vals["building"] or not vals["unit_no"]:
                skipped += 1
                continue
            if ensure_building(con, vals["building"]):
                new_buildings.append(vals["building"])
            ex = con.execute("SELECT id FROM units WHERE building=? AND unit_no=?",
                             (vals["building"], vals["unit_no"])).fetchone()
            if ex:
                upd = {k: v for k, v in vals.items() if k in row and row[k] != ""}
                if upd:
                    con.execute("UPDATE units SET " + ", ".join(f"{k}=?" for k in upd) + " WHERE id=?",
                                list(upd.values()) + [ex["id"]])
                updated += 1
            else:
                con.execute(f"INSERT INTO units({', '.join(vals)}) VALUES ({', '.join('?' * len(vals))})",
                            list(vals.values()))
                added += 1
        audit(con, uname(), "units.import", f"added {added}, updated {updated}")
        con.commit()
        flash(f"Import done: {added} added, {updated} updated, {skipped} skipped."
              + (f" New buildings added to the list: {', '.join(new_buildings)}." if new_buildings else ""), "ok")
        return redirect(url_for("units"))
    return render_template("units_import.html", fields=UNIT_FIELDS)


@app.route("/units/template.csv")
@login_required("staff")
def units_template():
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(UNIT_FIELDS)
    w.writerow(["Hamilton", "101", "residential", "Juan Dela Cruz", "0917xxxxxxx", "juan@example.com",
                "E-HAM101", "W-HAM101", "G-HAM101", "12345", "678", "90", "0", "", ""])
    w.writerow(["Hackett", "101-103", "residential", "Account billed for two units", "", "", "E-HAC101", "W-HAC101", "G-HAC101",
                "16359.3", "577", "61.57", "0", "", "101, 103"])
    w.writerow(["Common Areas", "Hamilton Hallway", "common", "Hamilton hallway lights", "", "", "E-HAMC1", "", "", "5000", "0", "0", "0", "", ""])
    return Response(out.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=units_template.csv"})


# ---------------------------------------------------------------- periods
def next_period_defaults():
    s = get_settings(db())
    last = db().execute("SELECT code FROM periods ORDER BY code DESC LIMIT 1").fetchone()
    if last:
        y, m = map(int, last["code"].split("-"))
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    else:
        t = date.today()
        y, m = (t.year, t.month)
    # Billing month M: readings on the reading day of month M-1, bill on bill day of M, due on due day of M
    py, pm = (y - 1, 12) if m == 1 else (y, m - 1)

    def mk(yy, mm, dd):
        dd = max(1, min(28, int(dd)))
        return date(yy, mm, dd).isoformat()
    return {"code": f"{y:04d}-{m:02d}", "reading_date": mk(py, pm, s.get("reading_day", 26)),
            "bill_date": mk(y, m, s.get("bill_day", 5)), "due_date": mk(y, m, s.get("due_day", 20))}


@app.route("/periods")
@login_required()
def periods():
    rows = db().execute(
        """SELECT p.*, (SELECT COUNT(*) FROM bills b WHERE b.period_id=p.id) AS nbills,
                  (SELECT COALESCE(SUM(current_charges+penalty),0) FROM bills b WHERE b.period_id=p.id) AS billed
           FROM periods p ORDER BY code DESC""").fetchall()
    return render_template("periods.html", rows=rows, defaults=next_period_defaults())


@app.route("/periods/new", methods=["POST"])
@login_required("staff")
def period_new():
    f = request.form
    try:
        datetime.strptime(f["code"], "%Y-%m")
    except ValueError:
        flash("Billing month must look like 2027-01.", "error")
        return redirect(url_for("periods"))
    try:
        cur = db().execute("INSERT INTO periods(code, reading_date, bill_date, due_date) VALUES (?,?,?,?)",
                           (f["code"], f.get("reading_date"), f.get("bill_date"), f.get("due_date")))
    except sqlite3.IntegrityError:
        flash("That billing month already exists.", "error")
        return redirect(url_for("periods"))
    pid = cur.lastrowid
    # posted rates carry over from the previous month
    prev = db().execute("SELECT elec_rate, water_rate, lpg_price, vat_pct FROM periods WHERE code < ? ORDER BY code DESC LIMIT 1",
                        (f["code"],)).fetchone()
    if prev:
        db().execute("UPDATE periods SET elec_rate=?, water_rate=?, lpg_price=?, vat_pct=? WHERE id=?",
                     (prev["elec_rate"], prev["water_rate"], prev["lpg_price"], prev["vat_pct"] or 0, pid))
    # pre-fill supplier lines from the memo's structure
    for ut, sup, desc, due in (("elec", "BENECO", "Monthly electricity bill (all sub-accounts)", 7),
                               ("water", "Brent School", "Fixed monthly water supply fee", None),
                               ("water", "BAWADI", "Monthly water charge", 23),
                               ("gas", "EchoGas", "LPG tank purchases, previous month", None)):
        amt = 50000 if sup == "Brent School" else 0
        y, m = map(int, f["code"].split("-"))
        dd = date(y, m, due).isoformat() if due else None
        db().execute("INSERT INTO provider_charges(period_id, utility, supplier, description, amount, due_date) VALUES (?,?,?,?,?,?)",
                     (pid, ut, sup, desc, amt, dd))
    audit(db(), uname(), "period.create", f["code"])
    db().commit()
    flash(f"Billing month {f['code']} created.", "ok")
    return redirect(url_for("period_view", pid=pid))


def get_period(pid):
    return db().execute("SELECT * FROM periods WHERE id=?", (pid,)).fetchone() or abort(404)


@app.route("/periods/<int:pid>")
@login_required()
def period_view(pid):
    con = db()
    p = get_period(pid)
    charges = con.execute("SELECT * FROM provider_charges WHERE period_id=? ORDER BY utility, id", (pid,)).fetchall()
    mains = {r["utility"]: r["consumption"] for r in con.execute("SELECT * FROM main_meters WHERE period_id=?", (pid,))}
    progress = {}
    for ut in UTILITIES:
        metered = con.execute(f"SELECT COUNT(*) FROM units WHERE active=1 AND COALESCE({ut}_meter,'')!=''").fetchone()[0]
        done = con.execute(
            f"""SELECT COUNT(*), COALESCE(SUM(r.consumption),0) FROM readings r JOIN units u ON u.id=r.unit_id
               WHERE r.period_id=? AND r.utility=? AND r.curr_value IS NOT NULL AND u.active=1
               AND COALESCE(u.{ut}_meter,'')!=''""", (pid, ut)).fetchone()
        progress[ut] = {"done": done[0], "metered": metered, "cons": done[1]}
    totals = con.execute(
        """SELECT COUNT(*) n, COALESCE(SUM(elec_amount),0) e, COALESCE(SUM(water_amount),0) w,
                  COALESCE(SUM(gas_amount),0) g, COALESCE(SUM(common_share),0) c,
                  COALESCE(SUM(current_charges),0) cur, COALESCE(SUM(penalty),0) pen, COALESCE(SUM(total_due),0) due
           FROM bills WHERE period_id=?""", (pid,)).fetchone()
    summary = session.pop(f"summary_{pid}", None)
    # reading route progress per building
    route = []
    for b in building_names(con):
        row = {"name": b}
        for ut in UTILITIES:
            m = con.execute(f"SELECT COUNT(*) FROM units WHERE active=1 AND building=? AND COALESCE({ut}_meter,'')!=''", (b,)).fetchone()[0]
            d = con.execute(f"""SELECT COUNT(*) FROM readings r JOIN units u ON u.id=r.unit_id WHERE r.period_id=? AND r.utility=?
                                AND r.curr_value IS NOT NULL AND u.active=1 AND u.building=? AND COALESCE(u.{ut}_meter,'')!=''""",
                            (pid, ut, b)).fetchone()[0]
            row[ut] = (d, m)
        if any(row[ut][1] for ut in UTILITIES):
            route.append(row)
    return render_template("period_view.html", p=p, charges=charges, mains=mains, progress=progress, route=route,
                           totals=totals, summary=summary)


@app.route("/periods/<int:pid>/charges", methods=["POST"])
@login_required("staff")
def period_charges(pid):
    con = db()
    p = get_period(pid)
    f = request.form
    for cid in f.getlist("cid"):
        if f.get(f"del_{cid}"):
            if p["status"] != "finalized":
                con.execute("DELETE FROM provider_charges WHERE id=? AND period_id=?", (cid, pid))
            continue
        fields = {"supplier": f.get(f"supplier_{cid}", ""), "description": f.get(f"desc_{cid}", ""),
                  "due_date": f.get(f"due_{cid}") or None, "paid_date": f.get(f"paid_{cid}") or None,
                  "paid_ref": f.get(f"ref_{cid}", "")}
        if p["status"] != "finalized":   # amounts lock after finalizing; payment status can still be updated
            fields["amount"] = fnum(f.get(f"amount_{cid}"), 0.0)
            fields["utility"] = f.get(f"utility_{cid}", "elec")
        con.execute("UPDATE provider_charges SET " + ", ".join(f"{k}=?" for k in fields) + " WHERE id=? AND period_id=?",
                    list(fields.values()) + [cid, pid])
    if p["status"] != "finalized":
        if f.get("new_amount") or f.get("new_supplier"):
            con.execute("INSERT INTO provider_charges(period_id, utility, supplier, description, amount, due_date) VALUES (?,?,?,?,?,?)",
                        (pid, f.get("new_utility", "elec"), f.get("new_supplier", ""), f.get("new_desc", ""),
                         fnum(f.get("new_amount"), 0.0), f.get("new_due") or None))
        for ut in UTILITIES:
            v = fnum(f.get(f"main_{ut}"))
            con.execute("INSERT OR REPLACE INTO main_meters(period_id, utility, consumption) VALUES (?,?,?)", (pid, ut, v))
    audit(con, uname(), "period.charges", p["code"])
    con.commit()
    flash("Supplier bills saved.", "ok")
    return redirect(url_for("period_view", pid=pid))


@app.route("/periods/<int:pid>/rates", methods=["POST"])
@login_required("staff")
def period_rates(pid):
    p = get_period(pid)
    if p["status"] == "finalized" or p["imported"]:
        abort(400)
    f = request.form
    db().execute("UPDATE periods SET elec_rate=?, water_rate=?, lpg_price=?, vat_pct=? WHERE id=?",
                 (fnum(f.get("elec_rate")), fnum(f.get("water_rate")), fnum(f.get("lpg_price")),
                  fnum(f.get("vat_pct"), 0.0) or 0.0, pid))
    audit(db(), uname(), "period.rates", f"{p['code']}: elec {f.get('elec_rate')} water {f.get('water_rate')} "
                                         f"lpg {f.get('lpg_price')} vat {f.get('vat_pct')}")
    db().commit()
    flash("Rates saved. Recompute the bills to apply them.", "ok")
    return redirect(url_for("period_view", pid=pid))


@app.route("/periods/<int:pid>/dates", methods=["POST"])
@login_required("staff")
def period_dates(pid):
    p = get_period(pid)
    if p["status"] == "finalized":
        abort(400)
    db().execute("UPDATE periods SET reading_date=?, bill_date=?, due_date=? WHERE id=?",
                 (request.form.get("reading_date"), request.form.get("bill_date"), request.form.get("due_date"), pid))
    db().commit()
    flash("Dates saved.", "ok")
    return redirect(url_for("period_view", pid=pid))


@app.route("/periods/<int:pid>/compute", methods=["POST"])
@login_required("staff")
def period_compute(pid):
    con = db()
    try:
        summary = billing.compute_period(con, pid)
    except ValueError as e:
        flash(str(e), "error")
        return redirect(url_for("period_view", pid=pid))
    audit(con, uname(), "period.compute", get_period(pid)["code"])
    con.commit()
    session[f"summary_{pid}"] = summary
    flash(f"Computed {summary['totals']['count']} bills.", "ok")
    return redirect(url_for("period_view", pid=pid))


@app.route("/periods/<int:pid>/finalize", methods=["POST"])
@login_required("admin")
def period_finalize(pid):
    con = db()
    p = get_period(pid)
    if p["status"] != "computed":
        flash("Compute the bills first.", "error")
        return redirect(url_for("period_view", pid=pid))
    earlier = con.execute("SELECT code FROM periods WHERE code < ? AND status != 'finalized'", (p["code"],)).fetchone()
    if earlier:
        flash(f"Finalize {earlier['code']} first, months must be closed in order.", "error")
        return redirect(url_for("period_view", pid=pid))
    # recompute so balances/penalties reflect the latest payments, then lock
    billing.compute_period(con, pid)
    con.execute("UPDATE periods SET status='finalized', finalized_at=?, finalized_by=? WHERE id=?",
                (now_str(), uname(), pid))
    audit(con, uname(), "period.finalize", p["code"])
    con.commit()
    flash(f"{p['code']} finalized. Bills are issued and the month is archived (read-only).", "ok")
    return redirect(url_for("period_view", pid=pid))


@app.route("/periods/<int:pid>/reopen", methods=["POST"])
@login_required("admin")
def period_reopen(pid):
    con = db()
    p = get_period(pid)
    later = con.execute("SELECT code FROM periods WHERE code > ? AND status='finalized'", (p["code"],)).fetchone()
    if p["imported"]:
        flash("This month was imported from the old spreadsheets and stays as printed. "
              "Correct it with an adjustment on the account instead.", "error")
    elif later:
        flash("Only the most recent finalized month can be reopened.", "error")
    else:
        con.execute("UPDATE periods SET status='computed', finalized_at=NULL WHERE id=?", (pid,))
        audit(con, uname(), "period.reopen", f"{p['code']}: {request.form.get('reason', '')}")
        con.commit()
        flash(f"{p['code']} reopened for corrections.", "ok")
    return redirect(url_for("period_view", pid=pid))


# ---------------------------------------------------------------- readings (desk grid)
def reading_rows(pid, ut, building=""):
    con = db()
    p = get_period(pid)
    sql = f"SELECT * FROM units WHERE active=1 AND COALESCE({ut}_meter,'')!=''"
    args = []
    if building:
        sql += " AND building=?"
        args.append(building)
    units = con.execute(sql + f" ORDER BY {UNIT_ORDER}", args).fetchall()
    rmap = {r["unit_id"]: r for r in con.execute("SELECT * FROM readings WHERE period_id=? AND utility=?", (pid, ut))}
    out = []
    for u in units:
        r = rmap.get(u["id"])
        prev = r["prev_value"] if r and r["prev_value"] is not None else billing.previous_value(con, u, ut, p)
        out.append({"unit": u, "r": r, "prev": prev, "avg": billing.recent_average(con, u["id"], ut, p["code"])})
    return p, out


def save_reading(pid, unit, ut, curr, prev=None, photo=None, ocr_value=None, ocr_source=None, note=None):
    con = db()
    p = get_period(pid)
    if p["status"] == "finalized":
        raise ValueError("This month is finalized.")
    if prev is None:
        ex = con.execute("SELECT prev_value FROM readings WHERE period_id=? AND unit_id=? AND utility=?",
                         (pid, unit["id"], ut)).fetchone()
        prev = ex["prev_value"] if ex and ex["prev_value"] is not None else billing.previous_value(con, unit, ut, p)
    cons = None if curr is None else round(curr - (prev or 0), 3)
    ex = con.execute("SELECT * FROM readings WHERE period_id=? AND unit_id=? AND utility=?", (pid, unit["id"], ut)).fetchone()
    if ex:
        con.execute("""UPDATE readings SET prev_value=?, curr_value=?, consumption=?,
                       photo=COALESCE(?, photo), ocr_value=COALESCE(?, ocr_value), ocr_source=COALESCE(?, ocr_source),
                       note=COALESCE(?, note), read_by=?, read_at=? WHERE id=?""",
                    (prev, curr, cons, photo, ocr_value, ocr_source, note, uname(), now_str(), ex["id"]))
    else:
        con.execute("""INSERT INTO readings(period_id, unit_id, utility, prev_value, curr_value, consumption,
                       photo, ocr_value, ocr_source, note, read_by, read_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (pid, unit["id"], ut, prev, curr, cons, photo, ocr_value, ocr_source, note, uname(), now_str()))
    if p["status"] == "computed":
        con.execute("UPDATE periods SET status='open' WHERE id=?", (pid,))   # bills need recomputing
    return cons


@app.route("/periods/<int:pid>/readings", methods=["GET", "POST"])
@login_required()
def readings_grid(pid):
    ut = request.args.get("utility", "elec")
    if ut not in UTILITIES:
        abort(404)
    building = request.args.get("building", "")
    con = db()
    if request.method == "POST":
        n = 0
        try:
            for key, val in request.form.items():
                if not key.startswith("curr_"):
                    continue
                uid = int(key[5:])
                unit = con.execute("SELECT * FROM units WHERE id=?", (uid,)).fetchone()
                curr = fnum(val)
                prev = fnum(request.form.get(f"prev_{uid}"))
                ex = con.execute("SELECT curr_value, prev_value FROM readings WHERE period_id=? AND unit_id=? AND utility=?",
                                 (pid, uid, ut)).fetchone()
                if curr is None and not ex:
                    continue
                if ex and ex["curr_value"] == curr and ex["prev_value"] == prev:
                    continue
                save_reading(pid, unit, ut, curr, prev=prev)
                n += 1
        except ValueError as e:
            flash(str(e), "error")
            return redirect(request.url)
        audit(con, uname(), "readings.grid", f"period {pid} {ut}: {n} saved")
        con.commit()
        flash(f"{n} readings saved.", "ok")
        return redirect(request.url)
    p, rows = reading_rows(pid, ut, building)
    buildings = building_names(con)
    spike = setf(get_settings(con), "spike_factor", 3)
    return render_template("readings_grid.html", p=p, ut=ut, rows=rows, buildings=buildings,
                           building=building, spike=spike)


# ---------------------------------------------------------------- mobile capture
@app.route("/read", methods=["GET", "POST"])
@login_required()
def read():
    con = db()
    p = None
    if request.values.get("period"):
        p = get_period(int(request.values["period"]))
    else:
        p = latest_open_period()
    if not p:
        flash("Create a billing month first.", "error")
        return redirect(url_for("periods"))
    ut = request.values.get("utility", "elec")
    building = request.values.get("building", "")

    if request.method == "POST":
        uid = int(request.form["unit_id"])
        unit = con.execute("SELECT * FROM units WHERE id=?", (uid,)).fetchone() or abort(404)
        curr = fnum(request.form.get("value"))
        if curr is None:
            flash("Enter the meter reading.", "error")
            return redirect(url_for("read", period=p["id"], utility=ut, building=building, unit=uid))
        photo_rel = None
        f = request.files.get("photo")
        if f and f.filename:
            photo_rel = store_photo(f, unit, p["code"], ut)
        try:
            cons = save_reading(p["id"], unit, ut, curr, prev=fnum(request.form.get("prev")), photo=photo_rel,
                                ocr_value=request.form.get("ocr_value") or None,
                                ocr_source=request.form.get("ocr_source") or None,
                                note=request.form.get("note") or None)
        except ValueError as e:
            flash(str(e), "error")
            return redirect(url_for("read", period=p["id"], utility=ut, building=building))
        if photo_rel:
            con.execute("""INSERT INTO photos(unit_id, period_id, utility, reading_value, path, source, taken_by, taken_at)
                           VALUES (?,?,?,?,?, 'reading', ?, ?)""", (uid, p["id"], ut, curr, photo_rel, uname(), now_str()))
        audit(con, uname(), "reading.capture", f"{p['code']} {ut} {unit_label(unit)} = {curr}")
        con.commit()
        flash(f"Saved {unit_label(unit)}: {num(curr)} (used {num(cons)}).", "ok")
        return redirect(url_for("read", period=p["id"], utility=ut, building=building, next_after=uid))

    _, rows = reading_rows(p["id"], ut, building)
    done = [r for r in rows if r["r"] and r["r"]["curr_value"] is not None]
    pending = [r for r in rows if not (r["r"] and r["r"]["curr_value"] is not None)]
    sel = None
    if request.args.get("unit"):
        sel = next((r for r in rows if r["unit"]["id"] == int(request.args["unit"])), None)
    elif pending:
        after = request.args.get("next_after")
        if after:
            ids = [r["unit"]["id"] for r in rows]
            idx = ids.index(int(after)) if int(after) in ids else -1
            sel = next((r for r in rows[idx + 1:] if r in pending), pending[0])
        else:
            sel = pending[0]
    buildings = building_names(con)
    s = get_settings(con)
    ai_on = s.get("ai_ocr_enabled") == "1" and bool(s.get("anthropic_api_key") or os.environ.get("ANTHROPIC_API_KEY"))
    periods_open = con.execute("SELECT * FROM periods WHERE status!='finalized' ORDER BY code DESC").fetchall()
    last_photo = None
    if sel:
        last_photo = con.execute(
            """SELECT ph.*, pe.code FROM photos ph LEFT JOIN periods pe ON pe.id=ph.period_id
               WHERE ph.unit_id=? AND (ph.utility=? OR ph.utility IS NULL) ORDER BY ph.taken_at DESC LIMIT 1""",
            (sel["unit"]["id"], ut)).fetchone()
    return render_template("read.html", p=p, ut=ut, rows=rows, sel=sel, done=done, pending=pending, last_photo=last_photo,
                           buildings=buildings, building=building, ai_on=ai_on,
                           spike=setf(s, "spike_factor", 3), periods_open=periods_open)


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
    res = ai_reader.read_meter(f.read(), f.mimetype or "image/jpeg", UTIL_LABEL.get(request.form.get("utility"), "utility"),
                               previous=request.form.get("prev"), api_key=s.get("anthropic_api_key") or None,
                               model=s.get("ai_model") or "claude-opus-5-5")
    return jsonify(res)


@app.route("/photos/<path:rel>")
@login_required()
def photo(rel):
    return send_from_directory(PHOTO_DIR, rel)


# ---------------------------------------------------------------- bills
def _long_date(d):
    dt = billing.parse_date(d)
    return f"{dt.strftime('%B')} {dt.day}, {dt.year}" if dt else ""


def _short_date(d):
    dt = billing.parse_date(d)
    return f"{dt.strftime('%B')} {dt.day}" if dt else ""


def bill_context(bill_ids=None, period_id=None):
    """Everything a printed statement needs, in the layout of the statements used since 2018."""
    con = db()
    sql = """SELECT b.*, u.building, u.unit_no, u.covers, u.resident_name, u.kind, u.elec_meter, u.water_meter, u.gas_meter,
                    p.code, p.reading_date, p.bill_date, p.due_date, p.status, p.imported AS period_imported, p.vat_pct
             FROM bills b JOIN units u ON u.id=b.unit_id JOIN periods p ON p.id=b.period_id"""
    if bill_ids:
        rows = con.execute(sql + f" WHERE b.id IN ({','.join('?' * len(bill_ids))})", bill_ids).fetchall()
    else:
        rows = con.execute(sql + f" WHERE b.period_id=? ORDER BY {UNIT_ORDER_U}", (period_id,)).fetchall()
    out = []
    for b in rows:
        rd = {r["utility"]: r for r in con.execute("SELECT * FROM readings WHERE period_id=? AND unit_id=?",
                                                   (b["period_id"], b["unit_id"]))}
        last = con.execute(
            """SELECT b2.total_due, p2.bill_date, p2.reading_date FROM bills b2 JOIN periods p2 ON p2.id=b2.period_id
               WHERE b2.unit_id=? AND p2.code < ? ORDER BY p2.code DESC LIMIT 1""", (b["unit_id"], b["code"])).fetchone()
        prev_period = con.execute("SELECT reading_date FROM periods WHERE code < ? ORDER BY code DESC LIMIT 1",
                                  (b["code"],)).fetchone()
        since = last["bill_date"] if last and last["bill_date"] else "0000-00-00"
        until = b["bill_date"] or "9999-12-31"
        paid = con.execute("""SELECT COALESCE(SUM(amount),0) FROM payments WHERE unit_id=? AND voided=0
                              AND pay_date > ? AND pay_date <= ?""", (b["unit_id"], since, until)).fetchone()[0]
        last_total = billing.r2(last["total_due"]) if last else 0.0
        other = billing.r2(b["prev_balance"] - (last_total - paid))
        period_from = _short_date(prev_period["reading_date"]) if prev_period else ""
        period_to = _short_date(b["reading_date"])
        out.append({"b": b, "rd": rd, "last_total": last_total, "paid": billing.r2(paid), "other": other,
                    "utilities_total": billing.r2(b["current_charges"] - (b["vat_amount"] or 0)),
                    "period_text": f"{period_from} to {period_to}" if period_from and period_to else "",
                    "bill_date_text": _long_date(b["bill_date"]), "due_date_text": _long_date(b["due_date"])})
    return out


@app.route("/periods/<int:pid>/bills")
@login_required("staff")
def period_bills(pid):
    p = get_period(pid)
    building = request.args.get("building", "")
    sql = """SELECT b.*, u.building, u.unit_no, u.resident_name, u.kind FROM bills b JOIN units u ON u.id=b.unit_id
             WHERE b.period_id=?"""
    args = [pid]
    if building:
        sql += " AND u.building=?"
        args.append(building)
    rows = db().execute(sql + " ORDER BY " + UNIT_ORDER_U, args).fetchall()
    bals = billing.all_balances(db())
    by_building = db().execute(
        """SELECT u.building, COUNT(*) n, SUM(b.current_charges) cur, SUM(b.total_due) due FROM bills b
           JOIN units u ON u.id=b.unit_id WHERE b.period_id=? GROUP BY u.building ORDER BY bord(u.building)""",
        (pid,)).fetchall()
    return render_template("period_bills.html", p=p, rows=rows, bals=bals, building=building,
                           buildings=building_names(db()), by_building=by_building)


@app.route("/bills/<int:bid>")
@login_required("staff")
def bill_print(bid):
    items = bill_context(bill_ids=[bid])
    if not items:
        abort(404)
    return render_template("bill_print.html", items=items)


@app.route("/periods/<int:pid>/print")
@login_required("staff")
def period_print(pid):
    items = bill_context(period_id=pid)
    if request.args.get("building"):
        items = [i for i in items if i["b"]["building"] == request.args["building"]]
    if request.args.get("skip_common"):
        items = [i for i in items if i["b"]["kind"] != "common"]
    return render_template("bill_print.html", items=items)


# ---------------------------------------------------------------- payments
@app.route("/payments")
@login_required("staff")
def payments():
    con = db()
    f_from = request.args.get("from") or (date.today() - timedelta(days=31)).isoformat()
    f_to = request.args.get("to") or date.today().isoformat()
    rows = con.execute(
        """SELECT p.*, u.building, u.unit_no, u.resident_name FROM payments p JOIN units u ON u.id=p.unit_id
           WHERE p.pay_date BETWEEN ? AND ? ORDER BY p.pay_date DESC, p.id DESC""", (f_from, f_to)).fetchall()
    total = sum(r["amount"] for r in rows if not r["voided"])
    return render_template("payments.html", rows=rows, f_from=f_from, f_to=f_to, total=total)


@app.route("/payments/new", methods=["GET", "POST"])
@login_required("staff")
def payment_new():
    con = db()
    if request.method == "POST":
        uid = int(request.form["unit_id"])
        amt = fnum(request.form.get("amount"))
        if not amt or amt <= 0:
            flash("Enter a positive amount.", "error")
            return redirect(url_for("payment_new", unit=uid))
        cur = con.execute(
            """INSERT INTO payments(unit_id, pay_date, amount, method, reference, note, received_by)
               VALUES (?,?,?,?,?,?,?)""",
            (uid, request.form.get("pay_date") or date.today().isoformat(), amt, request.form.get("method"),
             request.form.get("reference"), request.form.get("note"), uname()))
        audit(con, uname(), "payment.create", f"unit {uid} {amt}")
        con.commit()
        flash(f"Payment of {money(amt)} recorded.", "ok")
        if request.form.get("then") == "receipt":
            return redirect(url_for("payment_receipt", pay_id=cur.lastrowid))
        return redirect(url_for("payment_new"))
    units = con.execute(f"SELECT * FROM units WHERE active=1 ORDER BY {UNIT_ORDER}").fetchall()
    bals = billing.all_balances(con)
    sel = int(request.args["unit"]) if request.args.get("unit") else None
    return render_template("payment_new.html", units=units, bals=bals, sel=sel)


@app.route("/payments/<int:pay_id>/void", methods=["POST"])
@login_required("admin")
def payment_void(pay_id):
    db().execute("UPDATE payments SET voided=1, void_reason=? WHERE id=?", (request.form.get("reason", ""), pay_id))
    audit(db(), uname(), "payment.void", f"{pay_id}: {request.form.get('reason', '')}")
    db().commit()
    flash("Payment voided.", "ok")
    return redirect(request.referrer or url_for("payments"))


@app.route("/payments/<int:pay_id>/receipt")
@login_required("staff")
def payment_receipt(pay_id):
    p = db().execute("""SELECT p.*, u.building, u.unit_no, u.resident_name FROM payments p JOIN units u ON u.id=p.unit_id
                        WHERE p.id=?""", (pay_id,)).fetchone() or abort(404)
    return render_template("receipt.html", p=p, bal=billing.balance(db(), p["unit_id"]))


# ---------------------------------------------------------------- reports
@app.route("/reports")
@login_required("staff")
def reports():
    con = db()
    building = request.args.get("building", "")
    if building:
        units = con.execute(f"SELECT * FROM units WHERE building=? ORDER BY {UNIT_ORDER}", (building,)).fetchall()
    else:
        units = con.execute(f"SELECT * FROM units ORDER BY {UNIT_ORDER}").fetchall()
    per_building = {}
    buckets = {"current": 0.0, "1-30": 0.0, "31-60": 0.0, "61-90": 0.0, "90+": 0.0}
    debtors = []
    for u in units:
        items = billing.aging(con, u["id"])
        if not items:
            continue
        row = {"u": u, "total": 0.0, "oldest": 0, "b": dict.fromkeys(buckets, 0.0)}
        for it in items:
            bk = billing.aging_bucket(it["days_overdue"])
            row["b"][bk] += it["outstanding"]
            buckets[bk] += it["outstanding"]
            row["total"] += it["outstanding"]
            row["oldest"] = max(row["oldest"], it["days_overdue"])
        debtors.append(row)
        pb = per_building.setdefault(u["building"], {"units": 0, "total": 0.0, "overdue": 0.0})
        pb["units"] += 1
        pb["total"] += row["total"]
        pb["overdue"] += row["total"] - row["b"]["current"]
    debtors.sort(key=lambda r: -r["total"])
    per_period = con.execute(
        """SELECT p.code, p.due_date, p.status, COUNT(b.id) n, COALESCE(SUM(b.elec_amount),0) e,
                  COALESCE(SUM(b.water_amount),0) w, COALESCE(SUM(b.gas_amount),0) g,
                  COALESCE(SUM(b.current_charges + b.penalty),0) billed,
                  (SELECT COALESCE(SUM(amount),0) FROM provider_charges pc WHERE pc.period_id=p.id) supplier
           FROM periods p LEFT JOIN bills b ON b.period_id=p.id GROUP BY p.id ORDER BY p.code DESC""").fetchall()
    monthly_collections = con.execute(
        """SELECT substr(pay_date,1,7) m, COUNT(*) n, SUM(amount) amt FROM payments WHERE voided=0
           GROUP BY m ORDER BY m DESC LIMIT 24""").fetchall()
    payables = con.execute(
        """SELECT pc.*, p.code FROM provider_charges pc JOIN periods p ON p.id=pc.period_id
           WHERE pc.amount>0 ORDER BY p.code DESC, pc.utility""").fetchall()
    order = building_names(con)
    per_building = sorted(per_building.items(), key=lambda kv: order.index(kv[0]) if kv[0] in order else 999)
    return render_template("reports.html", building=building, buildings=order, per_building=per_building, buckets=buckets, debtors=debtors, per_period=per_period,
                           monthly_collections=monthly_collections, payables=payables)


# ---------------------------------------------------------------- exports & backup
def csv_response(name, header, rows):
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(header)
    w.writerows(rows)
    return Response(out.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename={name}"})


@app.route("/export/<what>.csv")
@login_required("staff")
def export(what):
    con = db()
    queries = {
        "units": f"SELECT * FROM units ORDER BY {UNIT_ORDER}",
        "payments": """SELECT p.id, u.building, u.unit_no, p.pay_date, p.amount, p.method, p.reference, p.note,
                       p.received_by, p.voided, p.void_reason FROM payments p JOIN units u ON u.id=p.unit_id ORDER BY p.pay_date""",
        "readings": """SELECT pe.code, u.building, u.unit_no, r.utility, r.prev_value, r.curr_value, r.consumption,
                       r.ocr_value, r.ocr_source, r.photo, r.read_by, r.read_at, r.note
                       FROM readings r JOIN units u ON u.id=r.unit_id JOIN periods pe ON pe.id=r.period_id
                       ORDER BY pe.code, """ + UNIT_ORDER_U + ", r.utility",
        "bills": """SELECT pe.code, b.bill_no, u.building, u.unit_no, u.resident_name, b.elec_cons, b.elec_amount,
                    b.water_cons, b.water_amount, b.gas_cons, b.gas_amount, b.common_share, b.current_charges,
                    b.prev_balance, b.penalty, b.total_due, pe.status
                    FROM bills b JOIN units u ON u.id=b.unit_id JOIN periods pe ON pe.id=b.period_id
                    ORDER BY pe.code, """ + UNIT_ORDER_U,
        "balances": None,
    }
    if what not in queries:
        abort(404)
    if what == "balances":
        bals = billing.all_balances(con)
        rows = [(u["building"], u["unit_no"], u["resident_name"], bals.get(u["id"], 0))
                for u in con.execute(f"SELECT * FROM units ORDER BY {UNIT_ORDER}")]
        return csv_response("balances.csv", ["building", "unit_no", "resident", "balance"], rows)
    cur = con.execute(queries[what])
    pid = request.args.get("period")
    rows = cur.fetchall()
    if pid and what in ("bills", "readings"):
        code = get_period(int(pid))["code"]
        rows = [r for r in rows if r[0] == code]
    return csv_response(f"{what}.csv", [d[0] for d in cur.description], [tuple(r) for r in rows])


@app.route("/backup")
@login_required("admin")
def backup():
    tmpdir = tempfile.mkdtemp()
    snap = os.path.join(tmpdir, "rbra.db")
    src = sqlite3.connect(DB_PATH)
    dst = sqlite3.connect(snap)
    src.backup(dst)
    dst.close()
    src.close()
    zpath = os.path.join(tmpdir, f"rbra-backup-{datetime.now():%Y%m%d-%H%M}.zip")
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(snap, "rbra.db")
        if request.args.get("photos") == "1":
            for root, _, files in os.walk(PHOTO_DIR):
                for fn in files:
                    full = os.path.join(root, fn)
                    z.write(full, os.path.join("photos", os.path.relpath(full, PHOTO_DIR)))
    audit(db(), uname(), "backup", os.path.basename(zpath))
    db().commit()
    return send_file(zpath, as_attachment=True, download_name=os.path.basename(zpath))


# ---------------------------------------------------------------- settings & users
@app.route("/settings", methods=["GET", "POST"])
@login_required("admin")
def settings():
    con = db()
    if request.method == "POST":
        for k in request.form:
            if k.startswith("s_"):
                key = k[2:]
                if key == "anthropic_api_key" and request.form[k].strip() == "":
                    continue   # leave existing key unless a new one is typed
                con.execute("INSERT OR REPLACE INTO settings(key, value) VALUES (?,?)", (key, request.form[k].strip()))
        if request.form.get("clear_api_key"):
            con.execute("UPDATE settings SET value='' WHERE key='anthropic_api_key'")
        con.execute("INSERT OR REPLACE INTO settings(key, value) VALUES ('ai_ocr_enabled', ?)",
                    ("1" if request.form.get("ai_ocr_enabled") else "0",))
        audit(con, uname(), "settings.update")
        con.commit()
        flash("Settings saved.", "ok")
        return redirect(url_for("settings"))
    users = con.execute("SELECT * FROM users ORDER BY username").fetchall()
    blds = con.execute("""SELECT b.*, (SELECT COUNT(*) FROM units u WHERE u.building=b.name) n
                          FROM buildings b ORDER BY sort_order, name""").fetchall()
    log = con.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT 50").fetchall()
    hist = con.execute("""SELECT MIN(code) first, MAX(code) last, COUNT(*) n FROM periods WHERE imported=1""").fetchone()
    return render_template("settings.html", users=users, log=log, blds=blds, hist=hist)


@app.route("/import-history", methods=["POST"])
@login_required("admin")
def import_history():
    """Load the old spreadsheet history (accounts.json) from an upload, no command line needed."""
    import json as _json
    from tools.legacy.import_legacy import run_import, ImportRefused
    f = request.files.get("file")
    if not f or not f.filename:
        flash("Choose the accounts.json file first.", "error")
        return redirect(url_for("settings") + "#history")
    try:
        data = _json.load(f.stream)
    except (ValueError, UnicodeDecodeError):
        flash("That file could not be read. Upload accounts.json from the migration folder.", "error")
        return redirect(url_for("settings") + "#history")
    con = db()
    try:
        summary = run_import(con, data, replace=bool(request.form.get("replace")), user=uname())
    except ImportRefused as e:
        flash(str(e), "error")
        return redirect(url_for("settings") + "#history")
    flash(f"Old history imported: {summary}. Every account now opens at its last printed total due.", "ok")
    return redirect(url_for("settings") + "#history")


@app.route("/buildings", methods=["POST"])
@login_required("admin")
def buildings_save():
    con = db()
    f = request.form
    for bid in f.getlist("bid"):
        row = con.execute("SELECT * FROM buildings WHERE id=?", (bid,)).fetchone()
        if not row:
            continue
        if f.get(f"del_{bid}"):
            if con.execute("SELECT COUNT(*) FROM units WHERE building=?", (row["name"],)).fetchone()[0]:
                flash(f"{row['name']} still has units, so it was not removed.", "error")
            else:
                con.execute("DELETE FROM buildings WHERE id=?", (bid,))
            continue
        name = (f.get(f"name_{bid}") or "").strip() or row["name"]
        order = int(fnum(f.get(f"order_{bid}"), row["sort_order"]))
        common = 1 if f.get(f"common_{bid}") else 0
        if name != row["name"]:
            if con.execute("SELECT 1 FROM buildings WHERE name=? AND id!=?", (name, bid)).fetchone():
                flash(f"There is already a building called {name}.", "error")
                continue
            con.execute("UPDATE units SET building=? WHERE building=?", (name, row["name"]))
        con.execute("UPDATE buildings SET name=?, sort_order=?, is_common=? WHERE id=?", (name, order, common, bid))
    new = (f.get("new_name") or "").strip()
    if new:
        ensure_building(con, new)
    audit(con, uname(), "buildings.update")
    con.commit()
    flash("Buildings saved.", "ok")
    return redirect(url_for("settings") + "#buildings")


@app.route("/users", methods=["POST"])
@login_required("admin")
def users_save():
    con = db()
    f = request.form
    if f.get("action") == "add":
        if len(f.get("password", "")) < MIN_PASSWORD:
            flash(f"Password must be at least {MIN_PASSWORD} characters.", "error")
        else:
            try:
                con.execute("INSERT INTO users(username, full_name, pw_hash, role) VALUES (?,?,?,?)",
                            (f["username"].strip(), f.get("full_name", ""), generate_password_hash(f["password"]), f["role"]))
                flash("User added.", "ok")
            except sqlite3.IntegrityError:
                flash("Username already taken.", "error")
    elif f.get("action") == "toggle":
        uid = int(f["uid"])
        if uid == current_user()["id"]:
            flash("You cannot disable yourself.", "error")
        else:
            con.execute("UPDATE users SET active = 1 - active WHERE id=?", (uid,))
    elif f.get("action") == "reset":
        if len(f.get("password", "")) < MIN_PASSWORD:
            flash(f"Password must be at least {MIN_PASSWORD} characters.", "error")
        else:
            con.execute("UPDATE users SET pw_hash=? WHERE id=?", (generate_password_hash(f["password"]), int(f["uid"])))
            flash("Password reset.", "ok")
    audit(con, uname(), "users." + f.get("action", ""), f.get("username") or f.get("uid", ""))
    con.commit()
    return redirect(url_for("settings") + "#users")


# ---------------------------------------------------------------- phones
def phone_url():
    host = request.host.split(":")[0]
    port = request.host.split(":")[1] if ":" in request.host else "80"
    if host in ("localhost", "127.0.0.1", "::1"):
        ip = lan_ip()
        if ip:
            host = ip
    return f"http://{host}:{port}"


@app.route("/connect")
@login_required()
def connect_phone():
    import segno
    url = phone_url()
    svg = segno.make(url, error="m").svg_inline(scale=6, border=2)
    return render_template("connect.html", url=url, qr_svg=svg)


@app.route("/healthz")
def healthz():
    return jsonify({"app": "rbra-billing", "ok": True})


@app.route("/apple-touch-icon.png")
@app.route("/apple-touch-icon-precomposed.png")
def apple_icon():
    return send_from_directory(app.static_folder, "icon-180.png")


@app.route("/favicon.ico")
def favicon():
    return send_from_directory(app.static_folder, "icon-192.png")


@app.errorhandler(403)
def forbidden(e):
    return render_template("message.html", title="Not allowed", msg="Your account role cannot open this page."), 403


init_db()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    ip = lan_ip()
    print("\n  RBRA Billing is running. Keep this window open while you use it.")
    print(f"  On this computer:          http://localhost:{port}")
    if ip:
        print(f"  On phones (same Wi-Fi):    http://{ip}:{port}")
    print("  To stop: close this window or press Ctrl+C.\n")
    try:
        from waitress import serve
        serve(app, host="0.0.0.0", port=port, threads=8)
    except ImportError:
        app.run(host="0.0.0.0", port=port)
