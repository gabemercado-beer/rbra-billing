"""End-to-end checks on made-up data (no resident data in the repository).

Run:  RBRA_DATA_DIR=$(mktemp -d) RBRA_SCHEDULER=0 python tests.py
"""
import datetime as dt
import io
import json
import os
import re
import smtplib
import sys

assert os.environ.get("RBRA_DATA_DIR"), "set RBRA_DATA_DIR to an empty temporary folder"
os.environ["RBRA_SCHEDULER"] = "0"

import app as A  # noqa: E402
import db  # noqa: E402
import engine  # noqa: E402
import mailer  # noqa: E402
import scheduler  # noqa: E402

SENT = []


class FakeSMTP:
    def __init__(self, *a, **k): pass
    def starttls(self, **k): pass
    def login(self, u, p): pass
    def send_message(self, msg): SENT.append(msg)
    def __enter__(self): return self
    def __exit__(self, *a): pass


smtplib.SMTP = FakeSMTP
c = A.app.test_client()
fails = []


def ok(cond, what):
    print(("ok   " if cond else "FAIL ") + what)
    if not cond:
        fails.append(what)


def tok(html):
    return re.search(r'name="_csrf" value="([^"]+)"', html).group(1)


def get(p, code=200):
    r = c.get(p)
    if r.status_code != code:
        print(r.get_data(as_text=True)[:3000])
        sys.exit(f"GET {p} -> {r.status_code}, expected {code}")
    return r


def post(p, data, page=None, **kw):
    data = dict(data, _csrf=tok(get(page or p).get_data(as_text=True)))
    r = c.post(p, data=data, follow_redirects=True, **kw)
    if r.status_code >= 400:
        print(r.get_data(as_text=True)[:3000])
        sys.exit(f"POST {p} -> {r.status_code}")
    return r


def flashes(r):
    return " | ".join(re.findall(r'class="flash [^"]*">([^<]*)', r.get_data(as_text=True)))


# ---------- the made-up old data: 6 units in 2 buildings + one common area
def stmt(period, e, w, g):
    return {"period": period, "name": "X", "elec_prev": e - 200, "elec_curr": e, "elec_cons": 200, "water_prev": w - 8,
            "water_curr": w, "water_cons": 8, "gas_prev": g - 1, "gas_curr": g, "gas_cons": 1, "current": 3000, "total_due": 3000}


accounts = []
for i, (b, n) in enumerate([("Forbes", "101"), ("Forbes", "102"), ("Forbes", "305"), ("Forbes", "305A"), ("Ogilby", "201"), ("Ogilby", "202")]):
    accounts.append({"building": b, "unit_no": n, "kind": "residential", "active": True, "utilities": ["elec", "water", "gas"],
                     "name_history": [["2020-01", f"OLD OWNER {i}"], ["2024-05", f"Holder {i}"]],
                     "statements": [stmt(f"2026-{m:02d}", 1000 + 200 * m + i, 100 + 8 * m, 10 + m) for m in range(1, 13)]})
accounts.append({"building": "Ogilby", "unit_no": "Common areas", "kind": "common", "active": True, "utilities": ["elec"],
                 "name_history": [["2026-03", "RBRA"]], "statements": [stmt("2026-12", 5000, 0, 0)]})
accounts.append({"building": "Forbes", "unit_no": "999", "kind": "residential", "active": False, "statements": []})

# ---------- setup, sign-in, CSRF
r = c.post("/setup", data={"username": "admin", "password": "secret12"})
ok(r.status_code == 400, "a form without its CSRF token is refused")
post("/setup", {"username": "admin", "password": "secret12", "email": "admin@example.com"})
post("/login", {"username": "admin", "password": "secret12"})
d0 = get("/").get_data(as_text=True)
ok("Still to set up" in d0 and "Settings › Water tariff" in d0, "admin signs in; the overview asks for the BWD rates above 10 cu.m.")

r = post("/settings/import", {"file": (io.BytesIO(json.dumps({"accounts": accounts}).encode()), "accounts.json")},
         page="/settings", content_type="multipart/form-data")
ok("Set up 7 units (7 new)" in flashes(r), "old data creates 7 units and skips the inactive account")
con = db.connect()
ok(con.execute("SELECT COUNT(*) FROM ledger").fetchone()[0] == 0, "every account opens at zero")
m101 = con.execute("SELECT m.* FROM meters m JOIN units u ON u.id=m.unit_id WHERE u.unit_no='101' AND m.utility='elec'").fetchone()
ok(m101["start_reading"] == 1000 + 200 * 12 + 0, "starting reading = last current reading on the old bills")
ok(con.execute("SELECT name FROM holders WHERE unit_id=? AND end_date IS NULL", (m101["unit_id"],)).fetchone()[0] == "Holder 0",
   "current holder is the latest name; older names are dated history")
refs = {r["unit_no"]: r["pay_ref"] for r in con.execute("SELECT unit_no, pay_ref FROM units")}
ok(refs["305"] == "FOR-305" and refs["305A"] == "FOR-305A" and refs["Common areas"] is None, "payment references per unit, none for common areas")
r = post("/settings/import", {"file": (io.BytesIO(json.dumps({"accounts": accounts}).encode()), "accounts.json")},
         page="/settings", content_type="multipart/form-data")
ok("(0 new)" in flashes(r), "importing again does not duplicate units")

# ---------- water tariff
t = {"min_cu": 10, "min_charge": 518.0, "blocks": json.dumps([[20, 60.0], [30, 70.0], [None, 80.0]])}
ok(engine.water_charge(t, 4)[0] == 518.0, "water: 4 cu.m. pays the minimum")
ok(engine.water_charge(t, 10)[0] == 518.0, "water: 10 cu.m. pays the minimum")
ok(engine.water_charge(t, 25)[0] == 518 + 600 + 350, "water: 25 cu.m. = minimum + 10 at 60 + 5 at 70")
ok(engine.water_charge(t, 35)[0] == 518 + 600 + 700 + 400, "water: 35 cu.m. reaches the open-ended block")
post("/settings/tariff", {"effective_from": "2026-01-01", "min_cu": "10", "min_charge": "518", "upto_0": "20", "rate_0": "60",
                          "upto_1": "", "rate_1": "75"}, page="/settings")
ok(json.loads(con.execute("SELECT blocks FROM water_tariffs").fetchone()[0]) == [[20, 60], [None, 75]], "tariff saved from Settings")

# ---------- contacts and settings
d = get("/").get_data(as_text=True)
ok("Settings › Water tariff" not in d and "Settings › Email" in d and "penalty is 0%" in d and "Settings › Payments" in d
   and "Upload emails and phones" in d, "the overview lists what's still missing, and drops the water rates once entered")
csvtxt = "building,unit,name,email,phone\n" + "\n".join(
    f"{b},{n},,u{n.lower()}@example.com," for b, n in [("Forbes", "101"), ("Forbes", "102"), ("Forbes", "305"), ("Forbes", "305A"), ("Ogilby", "201")])
r = post("/units/contacts", {"file": (io.BytesIO(csvtxt.encode()), "c.csv")}, page="/units/contacts", content_type="multipart/form-data")
ok("5 units updated" in flashes(r), "emails uploaded from a CSV")
post("/settings", {"_section": "rules", "elec_mode": "prorate", "gas_mode": "posted", "gas_factor_a": "2", "gas_factor_b": "3",
                   "penalty_pct": "10", "penalty_grace_days": "0", "reminder_days_before_due": "3", "read_day": "26", "bill_day": "5",
                   "due_day": "20", "spike_factor": "3", "estimate_months": "3", "statement_note": "Check your bill."}, page="/settings")
post("/settings", {"_section": "bank", "bank_name": "Test Bank", "bank_account_name": "RBRA", "bank_account_no": "000-111",
                   "bank_branch": "", "payment_note": "Quote your reference."}, page="/settings")

# ---------- month 1 opens by itself on 25 Dec
os.environ.pop("RBRA_SMTP_HOST", None)
post("/settings", {"_section": "email", "smtp_host": "smtp.test", "smtp_port": "587", "smtp_user": "bills@example.com",
                   "smtp_password": "secret-pw", "smtp_from": ""}, page="/settings")
d = get("/").get_data(as_text=True)
todo = re.findall(r"<li>([^<]*)", d.split("Still to set up")[1].split("</ul>")[0]) if "Still to set up" in d else []
ok(todo == ["1 unit has no email address for its account holder. "], "once entered, only the unit without an email is left on the to-do list")
ok(mailer.smtp_config(db.get_settings(con)) == {"host": "smtp.test", "port": 587, "user": "bills@example.com", "password": "secret-pw",
                                             "from": "bills@example.com", "source": "settings"}, "email server entered in Settings is used")
st = get("/settings").get_data(as_text=True)
ok("secret-pw" not in st and "Email is set up" in st, "the saved email password is never shown back")
post("/settings", {"_section": "email", "smtp_host": "smtp.test", "smtp_port": "587", "smtp_user": "bills@example.com",
                   "smtp_password": "", "smtp_from": "RBRA <bills@example.com>"}, page="/settings")
ok(db.get_settings(con)["smtp_password"] == "secret-pw", "an empty password field keeps the saved one")
scheduler.run_jobs(con, dt.date(2026, 12, 24))
ok(engine.open_month(con) is None, "no month before the day before reading day")
scheduler.run_jobs(con, dt.date(2026, 12, 25))
m = engine.open_month(con)
ok(m and m["code"] == "2027-01" and m["read_date"] == "2026-12-26", "2027-01 opens on 25 Dec, reading 26 Dec")
ok(any("Meter reading for 2027-01" in s["Subject"] for s in SENT), "readers get a reminder email")

# readings: normal, low, spike; one left unread
meters = engine.meters_for_month(con, m)
ok(len(meters) == 6 * 3 + 1, "18 unit meters + 1 common-area meter")
by = {(x["unit_no"], x["utility"]): x for x in meters}
page = f"/months/{m['id']}/readings?utility=elec"
vals = {"101": 3400 + 210, "102": 3401 + 190, "305": 3402 - 50, "305A": 3403 + 1500, "201": 3404 + 205, "Common areas": 5000 + 300}
post(f"/months/{m['id']}/readings", {"utility": "elec", **{f"v_{by[(u, 'elec')]['id']}": v for u, v in vals.items()}}, page=page)
for ut, base, inc in (("water", 196, 12), ("gas", 22, 1.2)):
    data = {"utility": ut}
    for i, u in enumerate(["101", "102", "305", "305A", "201"]):
        data[f"v_{by[(u, ut)]['id']}"] = base + inc - (5 if (u == "101" and ut == "water") else 0)
    post(f"/months/{m['id']}/readings", data, page=f"/months/{m['id']}/readings?utility={ut}")
open_rv = con.execute("SELECT kind, COUNT(*) FROM reviews WHERE status='open' GROUP BY kind").fetchall()
kinds = dict((r[0], r[1]) for r in open_rv)
ok(kinds.get("reading_low") == 1 and kinds.get("reading_high") == 1, "a lower reading and a 7x spike go to the review list")
res = engine.compute(con, m["id"])
ok(any("review list" in b for b in res["blockers"]), "bills can't be issued while readings are on the review list")
ok(any("BENECO" in b for b in res["blockers"]), "bills can't be issued without the BENECO bill")

# review: spike confirmed, low reading = meter replaced
for rv in con.execute("SELECT * FROM reviews WHERE status='open'").fetchall():
    if rv["kind"] == "reading_high":
        post(f"/reviews/{rv['id']}", {"action": "accept", "note": "renovation"}, page="/reviews")
    else:
        post(f"/reviews/{rv['id']}", {"action": "replace", "final": "3452", "new_start": "0", "new_value": "160", "serial": "N-1"}, page="/reviews")
ok(con.execute("SELECT COUNT(*) FROM reviews WHERE status='open'").fetchone()[0] == 0, "review list cleared")

# unread meters estimated two days after the reading date (Ogilby 202 has no readings; average from the old bills)
scheduler.run_jobs(con, dt.date(2026, 12, 28))
est = con.execute("SELECT * FROM readings WHERE estimated=1 AND meter_id=?", (by[("202", "elec")]["id"],)).fetchone()
ok(est and abs(est["consumption"] - 200) < 0.01, "unread meter estimated from its average use on the old bills")

post(f"/months/{m['id']}/supplier", {"utility": "elec", "supplier": "BENECO", "amount": "20000", "quantity": "1500"}, page=f"/months/{m['id']}")
post(f"/months/{m['id']}/prices", {"lpg_price": "100", "main_elec": "1500"}, page=f"/months/{m['id']}")
res = engine.compute(con, m["id"])
ok(not res["blockers"], "nothing blocks once readings, BENECO bill and LPG price are in")
row305 = next(r for r in res["units"] if r["unit"]["unit_no"] == "305")
el = next(ln for ln in row305["lines"] if ln["utility"] == "elec")
ok(len(el["meters"]) == 2 and abs(el["use"] - (50 + 160)) < 0.001, "replaced meter: old final use + new meter use")
ok(abs(res["summary"]["checks"]["elec"]["billed"] - 20000) < 1, "electricity bills add up to the BENECO bill")
common = next(r for r in res["units"] if r["kind"] == "common")
ok(common["total_due"] == 0 and common["current"] > 0, "common areas are calculated but carried by the association")
w101 = next(ln for ln in next(r for r in res["units"] if r["unit"]["unit_no"] == "101")["lines"] if ln["utility"] == "water")
ok(w101["use"] == 7 and w101["amount"] == 518, "7 cu.m. of water pays the BWD minimum")
w102 = next(ln for ln in next(r for r in res["units"] if r["unit"]["unit_no"] == "102")["lines"] if ln["utility"] == "water")
ok(w102["use"] == 12 and w102["amount"] == 518 + 120, "12 cu.m. = minimum + 2 at 60")
g = next(ln for ln in row305["lines"] if ln["utility"] == "gas")
ok(abs(g["rate"] - 600) < 1e-9, "gas rate = factor A x factor B x LPG price")

r = post(f"/months/{m['id']}/issue", {}, page=f"/months/{m['id']}")
ok("6 bills issued" in flashes(r) and "5 emails queued" in flashes(r), "6 consolidated bills issued, 5 emailed")
bills = con.execute("SELECT * FROM bills").fetchall()
ok(len({b["bill_no"] for b in bills}) == 6, "bill numbers are unique")
ok(all(len(json.loads(b["lines"])) == 3 for b in bills), "each bill holds electricity, water and gas")
r = post(f"/months/{m['id']}/prices", {"lpg_price": "1"}, page=f"/months/{m['id']}")
ok("locked" in flashes(r), "an issued month is locked")
bill_mail = [s for s in SENT if "bill for 2027-01" in s["Subject"]]
ok(len(bill_mail) == 5 and any("FOR-101" in s.get_body(("plain",)).get_content() for s in bill_mail), "bill emails sent with the payment reference")

# ---------- resident page
u101 = con.execute("SELECT * FROM units WHERE unit_no='101'").fetchone()
html = get(f"/u/{u101['portal_token']}").get_data(as_text=True)
ok("FOR-101" in html and "Test Bank" in html and "Latest bill: 2027-01" in html, "resident page shows the bill, reference and bank")
other = con.execute("SELECT id FROM bills WHERE unit_id!=? LIMIT 1", (u101["id"],)).fetchone()[0]
get(f"/u/{u101['portal_token']}/bill/{other}", 404)
get("/u/AAAAAAAAAAAAAAAAAAAAAAAA", 404)
ok(get(f"/u/{u101['portal_token']}").headers.get("Referrer-Policy") == "no-referrer", "private link is never sent as a referrer")
cpage = c.get(f"/u/{u101['portal_token']}")
r = c.post(f"/u/{u101['portal_token']}/question", data={"_csrf": tok(cpage.get_data(as_text=True)), "message": "Why 518 for water?"},
           follow_redirects=True)
ok(con.execute("SELECT COUNT(*) FROM reviews WHERE kind='dispute' AND status='open'").fetchone()[0] == 1, "a resident's question lands on the review list")

# ---------- payments
b101 = con.execute("SELECT * FROM bills WHERE unit_id=?", (u101["id"],)).fetchone()
u305 = con.execute("SELECT * FROM units WHERE unit_no='305'").fetchone()
u305a = con.execute("SELECT * FROM units WHERE unit_no='305A'").fetchone()
bank = ("Date,Description,Debit,Credit\n"
        f"01/10/2027,TRANSFER FROM J CRUZ REF FOR 101,,\"{b101['total_due']:,.2f}\"\n"
        f"2027-01-11,GCash for305A,,500.00\n"
        "2027-01-12,no reference here,,700.00\n"
        "2027-01-12,service fee,15.00,\n")
r = post("/payments/upload", {"file": (io.BytesIO(bank.encode()), "bank.csv")}, page="/payments/upload", content_type="multipart/form-data")
ok("3 money-in lines read: 2 matched" in flashes(r), "bank file: 2 lines matched by reference, 1 to review")
ok(engine.balance(con, u101["id"]) == 0, "unit 101 fully paid by the matched transfer")
ok(engine.balance(con, u305a["id"]) == engine.r2(con.execute("SELECT total_due FROM bills WHERE unit_id=?", (u305a["id"],)).fetchone()[0] - 500),
   "FOR305A matched to 305A, not 305")
r = post("/payments/upload", {"file": (io.BytesIO(bank.encode()), "bank.csv")}, page="/payments/upload", content_type="multipart/form-data")
ok("3 already imported" in flashes(r), "the same bank file twice adds nothing")
rv = con.execute("SELECT * FROM reviews WHERE kind='payment_unmatched' AND status='open'").fetchone()
post(f"/reviews/{rv['id']}", {"action": "assign", "unit_id": str(u305["id"])}, page="/reviews")
r = post("/payments/new", {"unit_id": str(u305["id"]), "amount": "100", "pay_date": "2027-01-15", "method": "cash"}, page="/payments/new")
ok("receipt issued" in flashes(r), "cash payment with receipt")
pid = con.execute("SELECT MAX(id) FROM payments").fetchone()[0]
before = engine.balance(con, u305["id"])
post(f"/payments/{pid}/void", {"reason": "typed twice"}, page="/payments")
ok(engine.balance(con, u305["id"]) == engine.r2(before + 100), "voiding adds a reversing line")
ok(con.execute("SELECT COUNT(*) FROM ledger WHERE kind='void'").fetchone()[0] == 1, "nothing is erased from the ledger")
ok(any(s["Subject"].startswith("Receipt") for s in SENT), "receipts are emailed")

# ---------- reminders, overdue, penalty on the next bill
n = len(SENT)
scheduler.run_jobs(con, dt.date(2027, 1, 17))
ok(any("Reminder" in s["Subject"] for s in SENT[n:]), "reminder before the due date")
ok(not any(s["To"] == "u101@example.com" and "Reminder" in s["Subject"] for s in SENT[n:]), "no reminder for a paid account")
n = len(SENT)
scheduler.run_jobs(con, dt.date(2027, 1, 17))
ok(len(SENT) == n, "a reminder is never sent twice")
scheduler.run_jobs(con, dt.date(2027, 1, 21))
ok(any("Overdue" in s["Subject"] for s in SENT[n:]), "overdue notice after the due date")
scheduler.run_jobs(con, dt.date(2027, 1, 25))
m2 = engine.open_month(con)
ok(m2 and m2["code"] == "2027-02", "next month opens by itself")
scheduler.run_jobs(con, dt.date(2027, 1, 28))
con.execute("INSERT INTO supplier_bills(month_id, utility, supplier, amount) VALUES (?,?,?,?)", (m2["id"], "elec", "BENECO", 19000))
con.execute("INSERT INTO posted_prices VALUES (?,?,?)", (m2["id"], "lpg_price", 100))
con.commit()
unpaid_102 = engine.balance(con, con.execute("SELECT id FROM units WHERE unit_no='102'").fetchone()[0], "2027-01-20")
post(f"/months/{m2['id']}/issue", {}, page=f"/months/{m2['id']}")
b102 = con.execute("SELECT b.* FROM bills b JOIN units u ON u.id=b.unit_id WHERE u.unit_no='102' AND b.month_id=?", (m2["id"],)).fetchone()
ok(b102["penalty"] == engine.r2(unpaid_102 * 0.10), "10% penalty on the whole unpaid bill")
b101b = con.execute("SELECT * FROM bills WHERE unit_id=? AND month_id=?", (u101["id"], m2["id"])).fetchone()
ok(b101b["penalty"] == 0 and b101b["prev_balance"] == 0, "no penalty for a unit that paid on time")
ok(b102["total_due"] == engine.r2(b102["prev_balance"] + b102["penalty"] + b102["current_charges"]), "total = balance + penalty + this month")
w = next(ln for ln in json.loads(b101b["lines"]) if ln["utility"] == "water")
ok(w["estimated"], "all meters unread in month 2 are estimated and marked")

# ---------- screens
for p in ["/", "/months", f"/months/{m['id']}", f"/months/{m2['id']}", "/reviews", "/reviews?show=resolved", "/units",
          f"/units/{u305['id']}", "/payments", "/reports", "/settings", "/read", f"/bills/{b102['id']}", f"/months/{m['id']}/print",
          f"/u/{u101['portal_token']}", "/export/ledger.csv", "/export/balances.csv", "/export/readings.csv", "/units/contacts.csv", "/backup"]:
    get(p)
ok(True, "every screen opens")

# ---------- number display
ok([A.num(x, d) for x, d in [(26000.4, 0), (1000.001, 2), (19720.3, 2), (5, 2), (0.16, 3)]] == ["26,000", "1,000", "19,720.3", "5", "0.16"],
   "numbers like 26,000 and 1,000.001 display correctly")

# ---------- phones and old records
ph = get("/phones").get_data(as_text=True)
ok("<svg" in ph and "/read" in ph, "the Phones page shows a QR code that opens meter reading")
old = get("/old").get_data(as_text=True)
ok("2026-" in old or "2025-" in old, "Old records lists the old billing months")
per = re.search(r'href="/old/(\d{4}-\d{2})"', old).group(1)
pp = get("/old/" + per).get_data(as_text=True)
ok("Old system bills, " + per in pp and "Total due" in pp, "an old month shows every unit's bill")
link = re.search(r'href="(/old/unit/\d+/\d{4}-\d{2})"', pp).group(1)
ok("Charges this month" in get(link).get_data(as_text=True), "a single old bill opens in full")
ok("Every old bill" in get(link.rsplit("/", 1)[0]).get_data(as_text=True), "a unit's old history opens")
ok("Forbes" in get("/old?q=forbes").get_data(as_text=True), "old records can be searched by unit")
get("/old/1999-01", 404)

print("\n" + ("ALL PASSED" if not fails else f"{len(fails)} FAILED: " + "; ".join(fails)))
sys.exit(1 if fails else 0)
