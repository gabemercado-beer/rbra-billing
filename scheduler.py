"""Automatic jobs. Runs inside the web app every 15 minutes; each job is done once per day or month
(recorded in jobs_done), so a restart never repeats a reminder.

  * opens the next billing month a day before its reading date, and emails the readers
  * estimates meters still unread two days after the reading date (staff can still enter the real reading)
  * sends a friendly reminder a few days before the due date, and an overdue notice after it
  * puts accounts more than 60 days overdue on the review list
  * sends queued emails
  * keeps a nightly copy of the database (last 14 days)
"""
import os
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta

import engine
import mailer
from db import DATA_DIR, DB_PATH, UNIT_SQL, audit, connect, get_settings, setf

MANILA = timedelta(hours=8)


def today_manila():
    return (datetime.utcnow() + MANILA).date()


def once(con, key):
    if con.execute("SELECT 1 FROM jobs_done WHERE key=?", (key,)).fetchone():
        return False
    con.execute("INSERT INTO jobs_done(key) VALUES (?)", (key,))
    return True


def run_jobs(con, today=None):
    today = today or today_manila()
    s = get_settings(con)
    done = []
    live = engine.d(s.get("go_live")) or today

    # 1. open the next month
    if not engine.open_month(con):
        code = engine.next_month_code(con, s)
        rd, _, _ = engine.month_dates(code, s)
        first = rd.year * 12 + rd.month >= (live.year * 12 + live.month) - 1
        if first and today >= rd - timedelta(days=1):
            engine.create_month(con, code, "system")
            done.append(f"opened {code}")
    m = engine.open_month(con)

    # 2. reading-day reminder for readers and staff
    if m and today >= engine.d(m["read_date"]) - timedelta(days=1) and once(con, f"readers:{m['code']}"):
        prog = engine.reading_progress(con, m)
        n = sum(v["total"] for v in prog.values())
        link = mailer.public_url(s) + "/read"
        for usr in con.execute("SELECT * FROM users WHERE active=1 AND role IN ('reader','staff','admin') AND COALESCE(email,'')!=''"):
            mailer.queue(con, usr["email"], f"Meter reading for {m['code']} on {m['read_date']}",
                         f"<p>Hi {usr['full_name'] or usr['username']},</p><p>{n} meters are due to be read on "
                         f"<b>{m['read_date']}</b> for the {m['code']} bills.</p><p><a href='{link}'>Open meter reading</a></p>",
                         f"{n} meters are due to be read on {m['read_date']} for the {m['code']} bills. {link}", "staff")
        done.append("reader reminder")

    # 3. estimate meters still unread two days after the reading date
    if m and today >= engine.d(m["read_date"]) + timedelta(days=2) and once(con, f"estimate:{m['code']}"):
        n = engine.estimate_missing(con, m)
        done.append(f"estimated {n}")

    # 4/5. reminders and overdue notices for the latest issued month
    last = con.execute("SELECT * FROM months WHERE status!='reading' ORDER BY code DESC LIMIT 1").fetchone()
    if last:
        due = engine.d(last["due_date"])
        before = due - timedelta(days=int(setf(s, "reminder_days_before_due", 3)))
        after = due + timedelta(days=int(setf(s, "penalty_grace_days", 0)) + 1)
        units = con.execute(UNIT_SQL + " WHERE u.kind='residential' AND u.active=1").fetchall()
        if before <= today < due and once(con, f"remind:{last['code']}"):
            for u in units:
                bal = engine.balance(con, u["id"])
                if bal > 0.005:
                    mailer.queue_reminder(con, u["id"], "before_due", bal, last["due_date"])
            done.append("due reminders")
        if today >= after and once(con, f"overdue:{last['code']}"):
            for u in units:
                bal = engine.balance(con, u["id"], today)
                unpaid_at_due = engine.balance(con, u["id"], due)
                if bal > 0.005 and unpaid_at_due > 0.005:
                    mailer.queue_reminder(con, u["id"], "overdue", bal, last["due_date"])
            done.append("overdue notices")

    # 6. long-overdue accounts on the review list (weekly)
    if once(con, f"overdue-review:{today.isocalendar()[0]}-{today.isocalendar()[1]}"):
        for o in engine.collections_overview(con, today)["owing"]:
            if o["days"] > 60 and not con.execute("SELECT 1 FROM reviews WHERE kind='overdue' AND unit_id=? AND status='open'",
                                                  (o["unit"]["id"],)).fetchone():
                con.execute("INSERT INTO reviews(kind, unit_id, detail) VALUES ('overdue', ?, ?)",
                            (o["unit"]["id"], f"{o['unit']['building']} {o['unit']['unit_no']} owes ₱{o['balance']:,.2f}, "
                                              f"unpaid since {o['oldest_due']} ({o['days']} days)."))
    if done:
        audit(con, "system", "jobs", ", ".join(done))
    con.commit()

    # 7. send email
    mailer.send_pending(con)

    # 8. nightly database copy
    if once(con, f"backup:{today}"):
        con.commit()
        backup_copy()
    con.commit()
    return done


def backup_copy():
    folder = os.path.join(DATA_DIR, "backups")
    os.makedirs(folder, exist_ok=True)
    dst_path = os.path.join(folder, f"rbra-{date.today():%Y%m%d}.db")
    src = sqlite3.connect(DB_PATH)
    dst = sqlite3.connect(dst_path)
    src.backup(dst)
    dst.close()
    src.close()
    files = sorted(f for f in os.listdir(folder) if f.startswith("rbra-") and f.endswith(".db"))
    for f in files[:-14]:
        os.remove(os.path.join(folder, f))


def _loop():
    time.sleep(20)
    while True:
        try:
            con = connect()
            run_jobs(con)
            con.close()
        except Exception as e:  # noqa: BLE001 - never let the scheduler die; the error goes in the audit log
            try:
                con = connect()
                audit(con, "system", "jobs.error", str(e)[:500])
                con.commit()
                con.close()
            except Exception:  # noqa: BLE001
                pass
        time.sleep(15 * 60)


def start():
    t = threading.Thread(target=_loop, name="rbra-jobs", daemon=True)
    t.start()
    return t
