"""SQLite database layer for the RBRA utilities billing app."""
import os
import sqlite3
from datetime import datetime

import sys

APP_NAME = "RBRA Billing"
# Where templates/static live: inside the PyInstaller bundle when installed, else next to this file
BASE_DIR = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))


def default_data_dir():
    """Installed app: a per-user folder that survives upgrades and uninstalls. Source checkout: ./data"""
    if getattr(sys, "frozen", False):
        if sys.platform == "win32":
            root = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~\\AppData\\Local")
        elif sys.platform == "darwin":
            root = os.path.expanduser("~/Library/Application Support")
        else:
            root = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
        return os.path.join(root, APP_NAME)
    return os.path.join(BASE_DIR, "data")


DATA_DIR = os.environ.get("RBRA_DATA_DIR") or default_data_dir()
DB_PATH = os.path.join(DATA_DIR, "rbra.db")
PHOTO_DIR = os.path.join(DATA_DIR, "photos")

UTILITIES = ("elec", "water", "gas")
UTIL_LABEL = {"elec": "Electricity", "water": "Water", "gas": "LPG"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL, full_name TEXT,
  pw_hash TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'reader', active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS units (
  id INTEGER PRIMARY KEY,
  building TEXT NOT NULL, unit_no TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'residential',      -- residential | common
  resident_name TEXT, contact TEXT, email TEXT,
  elec_meter TEXT, water_meter TEXT, gas_meter TEXT,
  elec_initial REAL DEFAULT 0, water_initial REAL DEFAULT 0, gas_initial REAL DEFAULT 0,
  deposit REAL DEFAULT 0,
  active INTEGER NOT NULL DEFAULT 1, notes TEXT,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP,
  UNIQUE(building, unit_no)
);

CREATE TABLE IF NOT EXISTS periods (
  id INTEGER PRIMARY KEY, code TEXT UNIQUE NOT NULL,   -- billing month, e.g. 2027-01
  reading_date TEXT, bill_date TEXT, due_date TEXT,
  status TEXT NOT NULL DEFAULT 'open',                 -- open | computed | finalized
  created_at TEXT DEFAULT CURRENT_TIMESTAMP, finalized_at TEXT, finalized_by TEXT
);

-- Supplier bills (BENECO, Brent, BAWADI, EchoGas...) that are split among units
CREATE TABLE IF NOT EXISTS provider_charges (
  id INTEGER PRIMARY KEY, period_id INTEGER NOT NULL REFERENCES periods(id),
  utility TEXT NOT NULL, supplier TEXT, description TEXT, amount REAL NOT NULL DEFAULT 0,
  due_date TEXT, paid_date TEXT, paid_ref TEXT
);

-- Main / mother meter consumption for reconciliation (system loss)
CREATE TABLE IF NOT EXISTS main_meters (
  period_id INTEGER NOT NULL, utility TEXT NOT NULL, consumption REAL,
  PRIMARY KEY (period_id, utility)
);

CREATE TABLE IF NOT EXISTS readings (
  id INTEGER PRIMARY KEY,
  period_id INTEGER NOT NULL REFERENCES periods(id),
  unit_id INTEGER NOT NULL REFERENCES units(id),
  utility TEXT NOT NULL,
  prev_value REAL, curr_value REAL, consumption REAL,
  photo TEXT, ocr_value TEXT, ocr_source TEXT,
  note TEXT, read_by TEXT, read_at TEXT,
  UNIQUE(period_id, unit_id, utility)
);

CREATE TABLE IF NOT EXISTS bills (
  id INTEGER PRIMARY KEY,
  period_id INTEGER NOT NULL REFERENCES periods(id),
  unit_id INTEGER NOT NULL REFERENCES units(id),
  bill_no TEXT,
  elec_cons REAL DEFAULT 0, elec_rate REAL DEFAULT 0, elec_amount REAL DEFAULT 0,
  water_cons REAL DEFAULT 0, water_rate REAL DEFAULT 0, water_amount REAL DEFAULT 0,
  gas_cons REAL DEFAULT 0, gas_rate REAL DEFAULT 0, gas_amount REAL DEFAULT 0,
  common_share REAL DEFAULT 0,
  current_charges REAL DEFAULT 0,
  prev_balance REAL DEFAULT 0,
  penalty REAL DEFAULT 0,
  total_due REAL DEFAULT 0,
  flags TEXT,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP,
  UNIQUE(period_id, unit_id)
);

CREATE TABLE IF NOT EXISTS payments (
  id INTEGER PRIMARY KEY,
  unit_id INTEGER NOT NULL REFERENCES units(id),
  pay_date TEXT NOT NULL, amount REAL NOT NULL,
  method TEXT, reference TEXT, note TEXT,
  received_by TEXT, voided INTEGER NOT NULL DEFAULT 0, void_reason TEXT,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

-- Manual debit (+) / credit (-) adjustments to a unit's account
CREATE TABLE IF NOT EXISTS adjustments (
  id INTEGER PRIMARY KEY, unit_id INTEGER NOT NULL REFERENCES units(id),
  adj_date TEXT NOT NULL, amount REAL NOT NULL, reason TEXT, created_by TEXT,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS audit_log (
  id INTEGER PRIMARY KEY, ts TEXT DEFAULT CURRENT_TIMESTAMP, username TEXT, action TEXT, detail TEXT
);

CREATE INDEX IF NOT EXISTS ix_readings_unit ON readings(unit_id, utility);
CREATE INDEX IF NOT EXISTS ix_bills_unit ON bills(unit_id);
CREATE INDEX IF NOT EXISTS ix_pay_unit ON payments(unit_id);
"""

DEFAULT_SETTINGS = {
    "assoc_name": "Residences at Brent Residents Association",
    "assoc_address": "Baguio City",
    "payment_instructions": "Pay at the RBRA Admin Office or by bank transfer. Please quote your bill number.",
    "currency": "PHP",
    "reading_day": "26",
    "bill_day": "5",
    "due_day": "20",
    # per-utility billing method: prorate = split supplier bill by consumption share; rate = fixed rate per unit
    "elec_mode": "prorate", "elec_rate": "0", "elec_fixed": "0", "elec_min": "0", "elec_unit": "kWh",
    "water_mode": "prorate", "water_rate": "0", "water_fixed": "0", "water_min": "0", "water_unit": "cu.m.",
    "gas_mode": "prorate", "gas_rate": "0", "gas_fixed": "0", "gas_min": "0", "gas_unit": "m3",
    # common-area meters: association = charges stay with RBRA; spread = shared equally by residential units
    "common_handling": "association",
    # late payment penalty
    "penalty_rate": "0",          # percent, e.g. 10
    "penalty_basis": "elec",      # elec | all
    "penalty_grace_days": "0",
    # sanity check: warn if consumption > N x the unit's recent average
    "spike_factor": "3",
    # optional AI vision meter reading (Claude). Off unless enabled AND an API key is present.
    "ai_ocr_enabled": "0",
    "ai_model": "claude-opus-5-5",
    "anthropic_api_key": "",
}


def now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def connect():
    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(PHOTO_DIR, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=15)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    con.execute("PRAGMA journal_mode = WAL")
    return con


def init_db():
    con = connect()
    con.executescript(SCHEMA)
    for k, v in DEFAULT_SETTINGS.items():
        con.execute("INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)", (k, v))
    con.commit()
    con.close()


def get_settings(con):
    return {r["key"]: r["value"] for r in con.execute("SELECT key, value FROM settings")}


def setf(s, key, default=0.0):
    try:
        return float(s.get(key) or default)
    except (TypeError, ValueError):
        return default


def audit(con, user, action, detail=""):
    con.execute("INSERT INTO audit_log(username, action, detail) VALUES (?,?,?)", (user, action, detail))
