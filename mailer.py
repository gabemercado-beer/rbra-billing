"""Email: every message goes into the outbox first, then is sent over SMTP.

The mail server is
  entered in Settings › Email, or (taking priority) the host variables
  RBRA_SMTP_HOST, RBRA_SMTP_PORT (587), RBRA_SMTP_USER, RBRA_SMTP_PASSWORD, RBRA_SMTP_FROM
Until they are set, messages wait in the outbox (Settings > Email shows them) and nothing is lost.
"""
import json
import os
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr

from jinja2 import Environment, FileSystemLoader, select_autoescape

from db import BASE_DIR, UNIT_SQL, UTIL_LABEL, get_settings, now_str

env = Environment(loader=FileSystemLoader(os.path.join(BASE_DIR, "templates", "email")),
                  autoescape=select_autoescape(["html"]))
env.filters["money"] = lambda v: f"{float(v or 0):,.2f}"
env.filters["num"] = lambda v, dd=2: "" if v is None else (f"{float(v):,.0f}" if float(v) == int(float(v)) else f"{float(v):,.{dd}f}")


def smtp_config(s=None):
    """Email server: the host's environment variables win; otherwise what was entered in Settings › Email."""
    if os.environ.get("RBRA_SMTP_HOST"):
        g = lambda k: os.environ.get("RBRA_SMTP_" + k.upper()) or ""
        source = "host"
    else:
        s = s or {}
        g = lambda k: (s.get("smtp_" + k) or "").strip()
        source = "settings"
    host = g("host")
    if not host:
        return None
    try:
        port = int(g("port") or 587)
    except ValueError:
        port = 587
    return {"host": host, "port": port, "user": g("user"), "password": g("password"),
            "from": g("from") or g("user"), "source": source}


def public_url(s):
    url = (s.get("public_url") or os.environ.get("RBRA_PUBLIC_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").rstrip("/")
    return url


def portal_link(s, token):
    base = public_url(s)
    return f"{base}/u/{token}" if base else f"/u/{token}"


def queue(con, to, subject, html, text, kind, unit_id=None, bill_id=None):
    if not to:
        return None
    return con.execute("""INSERT INTO outbox(to_email, subject, body_html, body_text, kind, unit_id, bill_id)
                          VALUES (?,?,?,?,?,?,?)""", (to, subject, html, text, kind, unit_id, bill_id)).lastrowid


def _ctx(con, unit_id):
    s = get_settings(con)
    u = con.execute(UNIT_SQL + " WHERE u.id=?", (unit_id,)).fetchone()
    return s, u, portal_link(s, u["portal_token"])


def queue_bill(con, bill_id):
    b = con.execute("SELECT b.*, mo.code FROM bills b JOIN months mo ON mo.id=b.month_id WHERE b.id=?", (bill_id,)).fetchone()
    to = b["holder_email"]
    if not to:   # the email was added after the bill was issued: use the current holder's
        from db import current_holder
        h = current_holder(con, b["unit_id"])
        to = h["email"] if h and h["email"] else None
        if not to:
            return None
        con.execute("UPDATE bills SET holder_email=? WHERE id=?", (to, bill_id))
    s, u, link = _ctx(con, b["unit_id"])
    lines = json.loads(b["lines"])
    data = dict(S=s, u=u, b=b, lines=lines, link=link, UTIL_LABEL=UTIL_LABEL)
    subject = f"Your RBRA bill for {b['code']}: ₱{b['total_due']:,.2f} due {b['due_date']}"
    return queue(con, to, subject, env.get_template("bill.html").render(**data),
                 env.get_template("bill.txt").render(**data), "bill", b["unit_id"], bill_id)


def queue_receipt(con, payment_id):
    p = con.execute("SELECT * FROM payments WHERE id=?", (payment_id,)).fetchone()
    from db import current_holder
    h = current_holder(con, p["unit_id"])
    if not h or not h["email"]:
        return None
    s, u, link = _ctx(con, p["unit_id"])
    from engine import balance
    data = dict(S=s, u=u, p=p, link=link, balance=balance(con, p["unit_id"]), name=h["name"])
    return queue(con, h["email"], f"Receipt {p['receipt_no']}: payment of ₱{p['amount']:,.2f} received",
                 env.get_template("receipt.html").render(**data), env.get_template("receipt.txt").render(**data),
                 "receipt", p["unit_id"])


def queue_reminder(con, unit_id, kind, amount, due_date):
    """kind: before_due (friendly reminder) | overdue (notice after the due date)"""
    from db import current_holder
    h = current_holder(con, unit_id)
    if not h or not h["email"]:
        return None
    s, u, link = _ctx(con, unit_id)
    data = dict(S=s, u=u, link=link, amount=amount, due=due_date, name=h["name"], kind=kind)
    subject = (f"Reminder: ₱{amount:,.2f} due on {due_date}" if kind == "before_due"
               else f"Overdue: ₱{amount:,.2f} was due on {due_date}")
    return queue(con, h["email"], subject, env.get_template("reminder.html").render(**data),
                 env.get_template("reminder.txt").render(**data), kind, unit_id)


def queue_dispute_reply(con, dispute_id):
    dsp = con.execute("SELECT * FROM disputes WHERE id=?", (dispute_id,)).fetchone()
    from db import current_holder
    h = current_holder(con, dsp["unit_id"])
    to = (dsp["contact"] if dsp["contact"] and "@" in dsp["contact"] else None) or (h["email"] if h else None)
    if not to:
        return None
    s, u, link = _ctx(con, dsp["unit_id"])
    data = dict(S=s, u=u, link=link, dsp=dsp)
    return queue(con, to, "Reply to your question about your RBRA bill", env.get_template("dispute.html").render(**data),
                 env.get_template("dispute.txt").render(**data), "dispute", dsp["unit_id"])


def send_pending(con, limit=200):
    """Send queued messages. Returns (sent, failed, waiting_for_config)."""
    cfg = smtp_config(get_settings(con))
    rows = con.execute("SELECT * FROM outbox WHERE status='queued' OR (status='failed' AND tries<5) ORDER BY id LIMIT ?",
                       (limit,)).fetchall()
    if not rows:
        return 0, 0, False
    if not cfg:
        return 0, 0, True
    s = get_settings(con)
    sent = failed = 0
    try:
        ctx = ssl.create_default_context()
        if cfg["port"] == 465:
            server = smtplib.SMTP_SSL(cfg["host"], cfg["port"], context=ctx, timeout=30)
        else:
            server = smtplib.SMTP(cfg["host"], cfg["port"], timeout=30)
            server.starttls(context=ctx)
        if cfg["user"]:
            server.login(cfg["user"], cfg["password"])
    except Exception as e:  # noqa: BLE001 - report any connection problem on the outbox rows
        for r in rows:
            con.execute("UPDATE outbox SET status='failed', error=?, tries=tries+1 WHERE id=?", (f"connect: {e}"[:300], r["id"]))
        con.commit()
        return 0, len(rows), False
    with server:
        for r in rows:
            msg = EmailMessage()
            msg["Subject"] = r["subject"]
            msg["From"] = formataddr((s.get("assoc_name") or "RBRA", cfg["from"]))
            msg["To"] = r["to_email"]
            if s.get("assoc_email"):
                msg["Reply-To"] = s["assoc_email"]
            msg.set_content(r["body_text"] or "Please view this message in an email app that shows HTML.")
            msg.add_alternative(r["body_html"], subtype="html")
            try:
                server.send_message(msg)
                con.execute("UPDATE outbox SET status='sent', sent_at=?, error=NULL, tries=tries+1 WHERE id=?", (now_str(), r["id"]))
                if r["bill_id"]:
                    con.execute("UPDATE bills SET emailed_at=? WHERE id=?", (now_str(), r["bill_id"]))
                sent += 1
            except Exception as e:  # noqa: BLE001
                con.execute("UPDATE outbox SET status='failed', error=?, tries=tries+1 WHERE id=?", (str(e)[:300], r["id"]))
                failed += 1
            con.commit()
    return sent, failed, False
