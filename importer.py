"""Set up the new system from the old spreadsheets' extracted data (accounts.json).

What it does, per the design doc ("Bringing the history over"):
  * one unit per active account, with its current account holder and the older names as dated history;
  * one meter per utility the unit uses; its starting reading is the last "current reading" on the old bills,
    so the first new bill (January 2027) measures use from there;
  * every old statement is kept as read-only history on the unit's page;
  * no balances are carried: every account opens at zero on the go-live date (old collectibles are settled).

Run from the app (Settings > Set up from the old data) or:  python importer.py accounts.json
It can be run again: existing units are updated, not duplicated, and nothing billed in the new system is touched.
"""
import json
import sys
from datetime import date, timedelta

from db import audit, connect, init_db, make_pay_ref, new_token

UTIL_KEYS = ("elec", "water", "gas")


def _last_reading(statements, ut):
    for st in reversed(statements):
        v = st.get(f"{ut}_curr")
        if v is not None:
            return float(v), st["period"]
    return None, None


def _month_start(period):
    return f"{period}-01"


def import_accounts(con, data, user="import"):
    accounts = data["accounts"] if isinstance(data, dict) else data
    buildings = {r["name"].lower(): r["id"] for r in con.execute("SELECT id, name FROM buildings")}
    stats = {"units": 0, "new_units": 0, "meters": 0, "holders": 0, "history": 0, "skipped": 0}
    for a in accounts:
        if not a.get("active") or not a.get("statements"):
            stats["skipped"] += 1
            continue
        bname = a["building"]
        if bname.lower() not in buildings:
            code = "".join(ch for ch in bname.upper() if ch.isalpha())[:3] or "BLD"
            n = 1
            while con.execute("SELECT 1 FROM buildings WHERE code=?", (code,)).fetchone():
                code, n = f"{code[:2]}{n}", n + 1
            sort = con.execute("SELECT COALESCE(MAX(sort_order),0)+10 FROM buildings").fetchone()[0]
            buildings[bname.lower()] = con.execute("INSERT INTO buildings(name, code, sort_order) VALUES (?,?,?)",
                                                   (bname, code, sort)).lastrowid
        bid = buildings[bname.lower()]
        kind = "common" if a.get("kind") == "common" else "residential"
        unit_no = "Common areas" if kind == "common" else str(a["unit_no"])
        row = con.execute("SELECT * FROM units WHERE building_id=? AND unit_no=?", (bid, unit_no)).fetchone()
        if row:
            uid = row["id"]
        else:
            uid = con.execute("INSERT INTO units(building_id, unit_no, kind, portal_token) VALUES (?,?,?,?)",
                              (bid, unit_no, kind, new_token())).lastrowid
            if kind == "residential":
                con.execute("UPDATE units SET pay_ref=? WHERE id=?", (make_pay_ref(con, uid), uid))
            stats["new_units"] += 1
        stats["units"] += 1

        # account holders: the names on file, each from the month it first appeared
        if not con.execute("SELECT 1 FROM holders WHERE unit_id=?", (uid,)).fetchone():
            hist = a.get("name_history") or [[a["statements"][0]["period"], a.get("resident") or ""]]
            for i, (period, name) in enumerate(hist):
                start = _month_start(period)
                end = None
                if i + 1 < len(hist):
                    end = (date.fromisoformat(_month_start(hist[i + 1][0])) - timedelta(days=1)).isoformat()
                con.execute("INSERT INTO holders(unit_id, name, start_date, end_date) VALUES (?,?,?,?)",
                            (uid, (name or "").strip() or "(name not on file)", start, end))
                stats["holders"] += 1

        # meters and their starting readings, unless the new system has already read them
        first_period = a["statements"][0]["period"]
        for ut in UTIL_KEYS:
            val, _ = _last_reading(a["statements"], ut)
            if val is None or (a.get("utilities") and ut not in a["utilities"] and val == 0):
                continue
            m = con.execute("SELECT * FROM meters WHERE unit_id=? AND utility=? AND removed_on IS NULL", (uid, ut)).fetchone()
            if m is None:
                con.execute("INSERT INTO meters(unit_id, utility, installed_on, start_reading) VALUES (?,?,?,?)",
                            (uid, ut, _month_start(first_period), val))
                stats["meters"] += 1
            elif not con.execute("SELECT 1 FROM readings WHERE meter_id=?", (m["id"],)).fetchone():
                con.execute("UPDATE meters SET start_reading=? WHERE id=?", (val, m["id"]))

        # read-only history
        con.execute("DELETE FROM history WHERE unit_id=?", (uid,))
        for st in a["statements"]:
            con.execute("INSERT INTO history(unit_id, period, data) VALUES (?,?,?)", (uid, st["period"], json.dumps(st)))
            stats["history"] += 1
    audit(con, user, "import.old_data", json.dumps(stats))
    return stats


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("usage: python importer.py accounts.json")
    init_db()
    c = connect()
    with open(sys.argv[1], encoding="utf-8") as f:
        print(import_accounts(c, json.load(f)))
    c.commit()
