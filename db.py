"""Database layer for RBRA Billing (version 2).

One SQLite file on the host's persistent disk. The design rules from the board's design doc:
  * people type only facts (readings with photos, supplier bills, payments) and decisions (with reasons);
  * money lives in an append-only ledger, so a balance is always the sum of its lines;
  * closed months are locked; corrections are new ledger lines, never edits.
"""
import os
import re
import secrets
import sqlite3
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("RBRA_DATA_DIR") or os.path.join(BASE_DIR, "data")
DB_PATH = os.path.join(DATA_DIR, "rbra.db")
PHOTO_DIR = os.path.join(DATA_DIR, "photos")
SCAN_DIR = os.path.join(DATA_DIR, "scans")
ONLINE = os.environ.get("RBRA_ONLINE", "") not in ("", "0")

UTILITIES = ("elec", "water", "gas")
UTIL_LABEL = {"elec": "Electricity", "water": "Water", "gas": "Gas (LPG)"}
UTIL_UNIT = {"elec": "kWh", "water": "cu.m.", "gas": "m³"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL, full_name TEXT, email TEXT,
  pw_hash TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'reader',      -- admin | staff | reader
  active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS buildings (
  id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, code TEXT UNIQUE NOT NULL, sort_order INTEGER NOT NULL DEFAULT 0
);

-- A physical place that uses utilities. Permanent.
CREATE TABLE IF NOT EXISTS units (
  id INTEGER PRIMARY KEY,
  building_id INTEGER NOT NULL REFERENCES buildings(id),
  unit_no TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'residential',     -- residential | common (common areas: carried by the association)
  pay_ref TEXT UNIQUE,                          -- payment reference printed on every bill, e.g. FOR-305
  portal_token TEXT UNIQUE,                     -- the unit's private link
  active INTEGER NOT NULL DEFAULT 1,
  notes TEXT,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP,
  UNIQUE(building_id, unit_no)
);

-- Who is responsible for a unit's bills, from a date to a date. A unit keeps its history.
CREATE TABLE IF NOT EXISTS holders (
  id INTEGER PRIMARY KEY, unit_id INTEGER NOT NULL REFERENCES units(id),
  name TEXT NOT NULL, email TEXT, phone TEXT,
  start_date TEXT NOT NULL, end_date TEXT
);

-- One meter, installed in a unit on a date. A replaced meter is a new meter, so readings never go backwards.
CREATE TABLE IF NOT EXISTS meters (
  id INTEGER PRIMARY KEY, unit_id INTEGER NOT NULL REFERENCES units(id),
  utility TEXT NOT NULL, serial TEXT,
  installed_on TEXT NOT NULL, removed_on TEXT,
  start_reading REAL NOT NULL DEFAULT 0
);

-- One billing cycle. Code 2027-01 = the bill issued in January 2027 for readings taken on 26 December.
CREATE TABLE IF NOT EXISTS months (
  id INTEGER PRIMARY KEY, code TEXT UNIQUE NOT NULL,
  read_date TEXT NOT NULL, bill_date TEXT NOT NULL, due_date TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'reading',      -- reading | issued | closed
  rules TEXT,                                   -- JSON: the settings in force when bills were issued
  summary TEXT,                                 -- JSON: rates and totals, as calculated at issue
  issued_at TEXT, issued_by TEXT,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS readings (
  id INTEGER PRIMARY KEY,
  month_id INTEGER NOT NULL REFERENCES months(id),
  meter_id INTEGER NOT NULL REFERENCES meters(id),
  value REAL NOT NULL,
  prev_value REAL NOT NULL,
  consumption REAL NOT NULL,
  estimated INTEGER NOT NULL DEFAULT 0,
  photo TEXT, ocr_value TEXT,
  note TEXT,
  status TEXT NOT NULL DEFAULT 'ok',            -- ok | flagged | accepted
  flag_reason TEXT,
  read_by TEXT, read_at TEXT,
  UNIQUE(month_id, meter_id)
);

-- What RBRA itself was charged (BENECO, Baguio Water District, EchoGas ...), with the scan.
CREATE TABLE IF NOT EXISTS supplier_bills (
  id INTEGER PRIMARY KEY, month_id INTEGER NOT NULL REFERENCES months(id),
  utility TEXT NOT NULL, supplier TEXT, amount REAL NOT NULL DEFAULT 0, quantity REAL,
  scan TEXT, due_date TEXT, paid_on TEXT, paid_ref TEXT,
  entered_by TEXT, entered_at TEXT DEFAULT CURRENT_TIMESTAMP
);

-- Main (mother) meter use for the system-loss check
CREATE TABLE IF NOT EXISTS main_meters (
  month_id INTEGER NOT NULL, utility TEXT NOT NULL, consumption REAL,
  PRIMARY KEY (month_id, utility)
);

-- Posted prices for a month (used by utilities set to 'posted': electricity per kWh, LPG price)
CREATE TABLE IF NOT EXISTS posted_prices (
  month_id INTEGER NOT NULL, key TEXT NOT NULL, value REAL,
  PRIMARY KEY (month_id, key)
);

-- Baguio Water District residential tariff. blocks = JSON [[upto_cu_m or null, peso_per_cu_m], ...] above the minimum
CREATE TABLE IF NOT EXISTS water_tariffs (
  id INTEGER PRIMARY KEY, effective_from TEXT NOT NULL UNIQUE,
  min_cu REAL NOT NULL DEFAULT 10, min_charge REAL NOT NULL,
  blocks TEXT NOT NULL DEFAULT '[]', note TEXT
);

-- One consolidated statement per unit per month: all utilities, one reference number, one total due.
CREATE TABLE IF NOT EXISTS bills (
  id INTEGER PRIMARY KEY,
  month_id INTEGER NOT NULL REFERENCES months(id),
  unit_id INTEGER NOT NULL REFERENCES units(id),
  bill_no TEXT UNIQUE NOT NULL,
  holder_name TEXT, holder_email TEXT,
  lines TEXT NOT NULL,                          -- JSON: one item per utility with readings, usage, rate, amount
  current_charges REAL NOT NULL DEFAULT 0,
  penalty REAL NOT NULL DEFAULT 0,
  prev_balance REAL NOT NULL DEFAULT 0,         -- ledger balance just before this bill (after payments)
  total_due REAL NOT NULL DEFAULT 0,
  due_date TEXT,
  estimated INTEGER NOT NULL DEFAULT 0,
  emailed_at TEXT,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP,
  UNIQUE(month_id, unit_id)
);

-- Append-only money movements. amount > 0 = charge, amount < 0 = credit (payment, correction).
CREATE TABLE IF NOT EXISTS ledger (
  id INTEGER PRIMARY KEY, unit_id INTEGER NOT NULL REFERENCES units(id),
  entry_date TEXT NOT NULL,
  kind TEXT NOT NULL,                           -- bill | penalty | payment | correction | void
  amount REAL NOT NULL,
  memo TEXT,
  month_id INTEGER, bill_id INTEGER, payment_id INTEGER,
  created_by TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS payments (
  id INTEGER PRIMARY KEY, unit_id INTEGER NOT NULL REFERENCES units(id),
  pay_date TEXT NOT NULL, amount REAL NOT NULL,
  method TEXT, reference TEXT, payer TEXT, note TEXT,
  receipt_no TEXT UNIQUE NOT NULL,
  matched TEXT NOT NULL DEFAULT 'manual',       -- manual | auto (from a bank file) | assigned (from the review list)
  bank_line_id INTEGER,
  entered_by TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP,
  voided INTEGER NOT NULL DEFAULT 0, void_reason TEXT
);

-- Lines from an uploaded bank / e-wallet statement
CREATE TABLE IF NOT EXISTS bank_lines (
  id INTEGER PRIMARY KEY, upload_name TEXT, line_date TEXT, amount REAL, description TEXT,
  fingerprint TEXT UNIQUE,                      -- stops the same line being imported twice
  status TEXT NOT NULL DEFAULT 'unmatched',     -- matched | unmatched | ignored
  unit_id INTEGER, payment_id INTEGER, created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

-- The review list: only odd things wait here for a person.
CREATE TABLE IF NOT EXISTS reviews (
  id INTEGER PRIMARY KEY, kind TEXT NOT NULL,   -- reading_low | reading_high | reading_missing | supplier_gap | payment_unmatched | overdue | dispute
  month_id INTEGER, unit_id INTEGER, meter_id INTEGER, reading_id INTEGER, bank_line_id INTEGER, dispute_id INTEGER,
  detail TEXT, status TEXT NOT NULL DEFAULT 'open',   -- open | resolved
  resolution TEXT, resolved_by TEXT, resolved_at TEXT,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS disputes (
  id INTEGER PRIMARY KEY, unit_id INTEGER NOT NULL, bill_id INTEGER,
  message TEXT NOT NULL, contact TEXT, reply TEXT,
  status TEXT NOT NULL DEFAULT 'open', created_at TEXT DEFAULT CURRENT_TIMESTAMP, answered_at TEXT, answered_by TEXT
);

CREATE TABLE IF NOT EXISTS outbox (
  id INTEGER PRIMARY KEY, to_email TEXT NOT NULL, subject TEXT NOT NULL, body_html TEXT NOT NULL, body_text TEXT,
  kind TEXT, unit_id INTEGER, bill_id INTEGER,
  status TEXT NOT NULL DEFAULT 'queued',        -- queued | sent | failed
  error TEXT, tries INTEGER NOT NULL DEFAULT 0,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP, sent_at TEXT
);

-- Old-system statements, read-only, for reference on the unit's page
CREATE TABLE IF NOT EXISTS history (
  id INTEGER PRIMARY KEY, unit_id INTEGER NOT NULL, period TEXT NOT NULL, data TEXT NOT NULL
);

-- Automatic jobs already done (so a restart never sends a reminder twice)
CREATE TABLE IF NOT EXISTS jobs_done (key TEXT PRIMARY KEY, done_at TEXT DEFAULT CURRENT_TIMESTAMP);

CREATE TABLE IF NOT EXISTS audit_log (
  id INTEGER PRIMARY KEY, ts TEXT DEFAULT CURRENT_TIMESTAMP, username TEXT, action TEXT, detail TEXT
);
CREATE TABLE IF NOT EXISTS login_failures (id INTEGER PRIMARY KEY, username TEXT, ip TEXT, ts TEXT);

CREATE INDEX IF NOT EXISTS ix_ledger_unit ON ledger(unit_id, entry_date);
CREATE INDEX IF NOT EXISTS ix_readings_meter ON readings(meter_id);
CREATE INDEX IF NOT EXISTS ix_meters_unit ON meters(unit_id);
CREATE INDEX IF NOT EXISTS ix_holders_unit ON holders(unit_id);
CREATE INDEX IF NOT EXISTS ix_history_unit ON history(unit_id, period);
CREATE INDEX IF NOT EXISTS ix_reviews_open ON reviews(status, kind);
"""

DEFAULT_SETTINGS = {
    "assoc_name": "The Residences at Brent Residents Association",
    "assoc_address": "Baguio City",
    "assoc_email": "",
    "public_url": "",                  # e.g. https://rbra-billing.onrender.com (used in emailed links)
    "go_live": "2027-01-01",           # every account opens at zero on this date
    "read_day": "26", "bill_day": "5", "due_day": "20",
    # bank details printed next to each unit's payment reference (filled in later by the admin)
    "bank_name": "", "bank_account_name": "", "bank_account_no": "", "bank_branch": "",
    "payment_note": "Please put your payment reference in the transfer's notes so it is matched to your unit automatically.",
    # how each utility is priced
    "elec_mode": "prorate",            # prorate = BENECO total / total kWh of all meters | posted = price per kWh entered each month
    "gas_mode": "posted",              # posted = factor A x factor B x LPG price per gas-meter unit | prorate = EchoGas total / total use
    "gas_factor_a": "2.2774", "gas_factor_b": "2.3609",
    # water always follows the Baguio Water District tariff table
    # late penalty: percent of the whole unpaid bill, applied once on the next bill
    "penalty_pct": "0", "penalty_grace_days": "0",
    # checks
    "spike_factor": "3", "estimate_months": "3",
    "reminder_days_before_due": "3",
    "statement_note": "Please examine this statement. Questions can be raised from your unit page within 15 days.",
    "ai_ocr_enabled": "0", "ai_model": "claude-opus-5-5",
    "next_bill_no": "1", "next_receipt_no": "1",
}

DEFAULT_BUILDINGS = [("Hamilton", "HAM"), ("Hackett", "HAC"), ("Forbes", "FOR"), ("Halsema", "HAL"),
                     ("Ogilby", "OGI"), ("Prime Bishop", "PBI")]

# Baguio Water District residential minimum for 2026, confirmed by RBRA: P518 for the first 10 cu.m.
# The block rates above 10 cu.m. are still to be entered from BWD's official schedule.
DEFAULT_TARIFF = ("2026-01-01", 10, 518.0, "[]", "BWD residential 2026. Add the rates above 10 cu.m. from BWD's schedule.")


def now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _natkey(text):
    return re.sub(r"\d+", lambda m: m.group(0).zfill(8), str(text or "").upper())


def connect(path=None):
    os.makedirs(DATA_DIR, exist_ok=True)
    con = sqlite3.connect(path or DB_PATH, timeout=20)
    con.row_factory = sqlite3.Row
    con.create_function("nat", 1, _natkey, deterministic=True)
    con.execute("PRAGMA foreign_keys = ON")
    con.execute("PRAGMA journal_mode = WAL")
    return con


UNIT_SQL = """SELECT u.*, b.name AS building, b.code AS bcode, b.sort_order AS bsort FROM units u
              JOIN buildings b ON b.id = u.building_id"""
UNIT_ORDER = "u.kind DESC, b.sort_order, nat(u.unit_no)"


def init_db():
    for d in (DATA_DIR, PHOTO_DIR, SCAN_DIR):
        os.makedirs(d, exist_ok=True)
    con = connect()
    con.executescript(SCHEMA)
    for k, v in DEFAULT_SETTINGS.items():
        con.execute("INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)", (k, v))
    if con.execute("SELECT COUNT(*) FROM buildings").fetchone()[0] == 0:
        for i, (name, code) in enumerate(DEFAULT_BUILDINGS):
            con.execute("INSERT INTO buildings(name, code, sort_order) VALUES (?,?,?)", (name, code, (i + 1) * 10))
    if con.execute("SELECT COUNT(*) FROM water_tariffs").fetchone()[0] == 0:
        con.execute("INSERT INTO water_tariffs(effective_from, min_cu, min_charge, blocks, note) VALUES (?,?,?,?,?)",
                    DEFAULT_TARIFF)
    con.commit()
    con.close()


def get_settings(con):
    return {r["key"]: r["value"] for r in con.execute("SELECT key, value FROM settings")}


def set_setting(con, key, value):
    con.execute("INSERT INTO settings(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value)))


def setf(s, key, default=0.0):
    try:
        return float(s.get(key) or default)
    except (TypeError, ValueError):
        return default


def audit(con, user, action, detail=""):
    con.execute("INSERT INTO audit_log(ts, username, action, detail) VALUES (?,?,?,?)", (now_str(), user, action, detail))


def next_number(con, key, prefix):
    """One sequence per kind, never reused: bills B000001..., receipts R000001..."""
    n = int(con.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()[0] or 1)
    set_setting(con, key, n + 1)
    return f"{prefix}{n:06d}"


def new_token():
    return secrets.token_urlsafe(18)


def make_pay_ref(con, unit_id):
    u = con.execute(UNIT_SQL + " WHERE u.id=?", (unit_id,)).fetchone()
    base = f"{u['bcode']}-{re.sub(r'[^0-9A-Za-z]', '', u['unit_no']).upper()}"
    ref, n = base, 2
    while con.execute("SELECT 1 FROM units WHERE pay_ref=? AND id!=?", (ref, unit_id)).fetchone():
        ref, n = f"{base}{n}", n + 1
    return ref


def current_holder(con, unit_id, on=None):
    on = on or datetime.now().strftime("%Y-%m-%d")
    return con.execute("""SELECT * FROM holders WHERE unit_id=? AND start_date<=? AND (end_date IS NULL OR end_date>=?)
                          ORDER BY start_date DESC, id DESC LIMIT 1""", (unit_id, on, on)).fetchone() \
        or con.execute("SELECT * FROM holders WHERE unit_id=? ORDER BY start_date DESC, id DESC LIMIT 1", (unit_id,)).fetchone()


def active_meters(con, unit_id=None, on=None):
    on = on or datetime.now().strftime("%Y-%m-%d")
    q = "SELECT * FROM meters WHERE installed_on<=? AND (removed_on IS NULL OR removed_on>?)"
    args = [on, on]
    if unit_id is not None:
        q += " AND unit_id=?"
        args.append(unit_id)
    return con.execute(q + " ORDER BY unit_id, utility", args).fetchall()
