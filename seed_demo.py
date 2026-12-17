"""Fill a fresh database with demo data (125 units in 5 buildings + 11 common-area meters; Prime Bishop left empty).

    python seed_demo.py            -> creates data in ./data-demo  (run the app with RBRA_DATA_DIR=data-demo)
Never run this against your real data folder.
"""
import os, random, sys
os.environ.setdefault("RBRA_DATA_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data-demo"))
from werkzeug.security import generate_password_hash
import db, billing

random.seed(7)
db.init_db()
con = db.connect()
if con.execute("SELECT COUNT(*) FROM units").fetchone()[0]:
    sys.exit("Demo folder already has data: " + db.DATA_DIR)
con.execute("INSERT INTO users(username, full_name, pw_hash, role) VALUES ('admin','Demo Admin',?, 'admin')", (generate_password_hash("admin123"),))
con.execute("INSERT INTO users(username, full_name, pw_hash, role) VALUES ('reader','Meter Reader',?, 'reader')", (generate_password_hash("reader123"),))
# the demo shows the prorate method; real installs default to posted monthly rates
for ut in ("elec", "water", "gas"):
    con.execute("UPDATE settings SET value='prorate' WHERE key=?", (f"{ut}_mode",))
first = ["Ana", "Ben", "Carla", "Dan", "Ella", "Felix", "Gina", "Hugo", "Ines", "Jon", "Kara", "Leo"]
last = ["Santos", "Reyes", "Cruz", "Bautista", "Garcia", "Mendoza", "Torres", "Flores", "Ramos", "Navarro"]
BLDGS = ["Hamilton", "Hackett", "Forbes", "Halsema", "Ogilby"]
for b in BLDGS:
    code = b[:3].upper()
    for i in range(25):
        no = f"{(i // 5) + 1}{(i % 5) + 1:02d}"
        con.execute("""INSERT INTO units(building, unit_no, kind, resident_name, contact, elec_meter, water_meter, gas_meter,
                       elec_initial, water_initial, gas_initial) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (b, no, "residential", f"{random.choice(first)} {random.choice(last)}", f"0917{random.randint(1000000, 9999999)}",
                     f"E-{code}{no}", f"W-{code}{no}", f"G-{code}{no}", random.randint(1000, 20000), random.randint(50, 900), random.randint(10, 300)))
    for c in range(2 if b != "Ogilby" else 3):
        con.execute("INSERT INTO units(building, unit_no, kind, resident_name, elec_meter, elec_initial) VALUES (?,?,?,?,?,?)",
                    ("Common Areas", f"{b} {['Hallway', 'Water pump', 'Gate'][c]}", "common", f"{b} common area",
                     f"E-{code}C{c + 1}", random.randint(5000, 30000)))
con.commit()

def make_period(code, rd, bd, dd, beneco, bawadi, gas):
    cur = con.execute("INSERT INTO periods(code, reading_date, bill_date, due_date) VALUES (?,?,?,?)", (code, rd, bd, dd))
    pid = cur.lastrowid
    for ut, sup, amt, due in (("elec", "BENECO", beneco, f"{code}-07"), ("water", "Brent School", 50000, None),
                              ("water", "BAWADI", bawadi, f"{code}-23"), ("gas", "EchoGas", gas, None)):
        con.execute("INSERT INTO provider_charges(period_id, utility, supplier, description, amount, due_date) VALUES (?,?,?,?,?,?)",
                    (pid, ut, sup, "", amt, due))
    p = con.execute("SELECT * FROM periods WHERE id=?", (pid,)).fetchone()
    for u in con.execute("SELECT * FROM units"):
        for ut, lo, hi in (("elec", 80, 400), ("water", 4, 25), ("gas", 1, 12)):
            if not u[f"{ut}_meter"]:
                continue
            if u["kind"] == "common":
                lo, hi = 150, 900
            prev = billing.previous_value(con, u, ut, p)
            used = random.randint(lo, hi)
            con.execute("""INSERT INTO readings(period_id, unit_id, utility, prev_value, curr_value, consumption, read_by, read_at, ocr_source)
                           VALUES (?,?,?,?,?,?,?,?,?)""", (pid, u["id"], ut, prev, prev + used, used, "demo", db.now_str(), "manual"))
    con.commit()
    return pid

p1 = make_period("2027-01", "2026-12-26", "2027-01-05", "2027-01-20", 412000, 8000, 38000)
billing.compute_period(con, p1)
con.execute("UPDATE periods SET status='finalized', finalized_at=?, finalized_by='demo' WHERE id=?", (db.now_str(), p1))
for b in con.execute("SELECT * FROM bills WHERE period_id=?", (p1,)).fetchall():
    if b["current_charges"] > 0 and random.random() < 0.8:
        con.execute("INSERT INTO payments(unit_id, pay_date, amount, method, received_by) VALUES (?,?,?,?,?)",
                    (b["unit_id"], f"2027-01-{random.randint(8, 20):02d}", b["total_due"], random.choice(["Cash", "Bank transfer", "GCash"]), "demo"))
con.commit()
p2 = make_period("2027-02", "2027-01-26", "2027-02-05", "2027-02-20", 398500, 8000, 41000)
con.execute("DELETE FROM readings WHERE period_id=? AND unit_id IN (SELECT id FROM units WHERE building='Ogilby' AND unit_no LIKE '5%')", (p2,))
con.commit()
print("Demo data created in", db.DATA_DIR, "\nSign in with admin / admin123 (or reader / reader123).")
