"""Billing engine: readings, checks, estimates, rates, consolidated bills, ledger, payments.

Nothing here is typed by a person except what they observed (readings), what arrived (supplier bills,
payments) and what they decided (corrections, with a reason). Everything else is calculated.
"""
import calendar
import csv
import hashlib
import io
import json
import re
from datetime import date, datetime, timedelta

from db import (UNIT_ORDER, UNIT_SQL, UTIL_LABEL, UTIL_UNIT, UTILITIES, audit, current_holder,
                get_settings, next_number, now_str, setf)


def r2(x):
    return round((x or 0) + 1e-9, 2)


def r3(x):
    return round((x or 0) + 1e-9, 3)


def d(s):
    if not s:
        return None
    if isinstance(s, date):
        return s
    try:
        return datetime.strptime(str(s)[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def iso(x):
    return x.isoformat() if x else None


# ---------------------------------------------------------------- months
def month_dates(code, s):
    """2027-01 -> read 2026-12-26, bill 2027-01-05, due 2027-01-20 (days from Settings)."""
    y, m = int(code[:4]), int(code[5:7])
    py, pm = (y - 1, 12) if m == 1 else (y, m - 1)

    def day(yy, mm, dd):
        return date(yy, mm, min(int(dd), calendar.monthrange(yy, mm)[1]))
    return (day(py, pm, s.get("read_day") or 26), day(y, m, s.get("bill_day") or 5), day(y, m, s.get("due_day") or 20))


def next_month_code(con, s):
    last = con.execute("SELECT code FROM months ORDER BY code DESC LIMIT 1").fetchone()
    if last:
        y, m = int(last["code"][:4]), int(last["code"][5:7])
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
        return f"{y}-{m:02d}"
    live = d(s.get("go_live")) or date.today()
    return f"{live.year}-{live.month:02d}"


def create_month(con, code, user):
    s = get_settings(con)
    if not re.fullmatch(r"\d{4}-\d{2}", code or ""):
        raise ValueError("Month must look like 2027-01.")
    if con.execute("SELECT 1 FROM months WHERE code=?", (code,)).fetchone():
        raise ValueError(f"{code} already exists.")
    if con.execute("SELECT 1 FROM months WHERE status='reading' AND code<?", (code,)).fetchone():
        raise ValueError("Issue the earlier month first.")
    rd, bd, dd = month_dates(code, s)
    cur = con.execute("INSERT INTO months(code, read_date, bill_date, due_date) VALUES (?,?,?,?)",
                      (code, iso(rd), iso(bd), iso(dd)))
    audit(con, user, "month.create", code)
    return cur.lastrowid


def get_month(con, month_id):
    return con.execute("SELECT * FROM months WHERE id=?", (month_id,)).fetchone()


def open_month(con):
    return con.execute("SELECT * FROM months WHERE status='reading' ORDER BY code LIMIT 1").fetchone()


# ---------------------------------------------------------------- meters and readings
def meters_for_month(con, month):
    """Meters to bill in a month: in service on the reading date, plus any meter with a reading that month
    (e.g. a meter replaced on the reading date gives its final reading)."""
    rd = month["read_date"]
    rows = con.execute(
        """SELECT m.*, u.kind, u.unit_no, b.name AS building FROM meters m JOIN units u ON u.id=m.unit_id
           JOIN buildings b ON b.id=u.building_id
           WHERE u.active=1 AND ((m.installed_on<=? AND (m.removed_on IS NULL OR m.removed_on>?))
                 OR m.id IN (SELECT meter_id FROM readings WHERE month_id=?))
           ORDER BY b.sort_order, nat(u.unit_no), m.utility, m.installed_on""", (rd, rd, month["id"])).fetchall()
    return rows


def previous_value(con, meter, month_code):
    row = con.execute(
        """SELECT r.value FROM readings r JOIN months mo ON mo.id=r.month_id
           WHERE r.meter_id=? AND mo.code<? ORDER BY mo.code DESC LIMIT 1""", (meter["id"], month_code)).fetchone()
    return row["value"] if row else (meter["start_reading"] or 0.0)


def average_use(con, meter_id, month_code, n=3):
    """Average of the meter's last n actual (not estimated) monthly uses before this month."""
    rows = con.execute(
        """SELECT r.consumption FROM readings r JOIN months mo ON mo.id=r.month_id
           WHERE r.meter_id=? AND mo.code<? AND r.estimated=0 ORDER BY mo.code DESC LIMIT ?""",
        (meter_id, month_code, int(n))).fetchall()
    vals = [r["consumption"] for r in rows if r["consumption"] is not None]
    if not vals:
        vals = old_system_uses(con, meter_id, int(n))
    return sum(vals) / len(vals) if vals else None


def old_system_uses(con, meter_id, n=3):
    """Before the new system has its own history, use the last months on the old bills."""
    m = con.execute("SELECT unit_id, utility FROM meters WHERE id=?", (meter_id,)).fetchone()
    if not m:
        return []
    vals = []
    for h in con.execute("SELECT data FROM history WHERE unit_id=? ORDER BY period DESC LIMIT 12", (m["unit_id"],)):
        st = json.loads(h["data"])
        use = st.get(f"{m['utility']}_cons")
        if use is None and st.get(f"{m['utility']}_curr") is not None and st.get(f"{m['utility']}_prev") is not None:
            use = st[f"{m['utility']}_curr"] - st[f"{m['utility']}_prev"]
        if use is not None and use >= 0:
            vals.append(float(use))
        if len(vals) >= n:
            break
    return vals


def unit_meter_label(m):
    return f"{m['building']} {m['unit_no']}" if m["kind"] != "common" else f"{m['building']} common areas"


def _close_reading_reviews(con, reading_id, user, resolution):
    con.execute("""UPDATE reviews SET status='resolved', resolution=?, resolved_by=?, resolved_at=?
                   WHERE reading_id=? AND status='open'""", (resolution, user, now_str(), reading_id))


def record_reading(con, month, meter_id, value, user, photo=None, ocr_value=None, note=None, accept=False):
    """Save a reading and check it. Normal readings are accepted; odd ones go to the review list."""
    if month["status"] != "reading":
        raise ValueError("This month's bills are already issued; readings are locked.")
    s = get_settings(con)
    meter = con.execute("""SELECT m.*, u.kind, u.unit_no, b.name AS building FROM meters m JOIN units u ON u.id=m.unit_id
                           JOIN buildings b ON b.id=u.building_id WHERE m.id=?""", (meter_id,)).fetchone()
    prev = previous_value(con, meter, month["code"])
    use = r3(value - prev)
    avg = average_use(con, meter_id, month["code"], setf(s, "estimate_months", 3))
    status, reason = "ok", None
    if use < 0:
        status, reason = "flagged", f"Reading {value:g} is lower than last month's {prev:g}."
    elif avg and avg > 0 and use > setf(s, "spike_factor", 3) * avg and use > 1:
        status, reason = "flagged", f"Use of {use:g} {UTIL_UNIT[meter['utility']]} is more than {setf(s, 'spike_factor', 3):g} times the usual {avg:.1f}."
    if status == "flagged" and accept:
        status = "accepted"
    old = con.execute("SELECT * FROM readings WHERE month_id=? AND meter_id=?", (month["id"], meter_id)).fetchone()
    if old:
        con.execute("""UPDATE readings SET value=?, prev_value=?, consumption=?, estimated=0, photo=COALESCE(?, photo),
                       ocr_value=?, note=?, status=?, flag_reason=?, read_by=?, read_at=? WHERE id=?""",
                    (value, prev, use, photo, ocr_value, note, status, reason, user, now_str(), old["id"]))
        rid = old["id"]
        _close_reading_reviews(con, rid, user, "reading replaced")
    else:
        rid = con.execute("""INSERT INTO readings(month_id, meter_id, value, prev_value, consumption, photo, ocr_value,
                             note, status, flag_reason, read_by, read_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                          (month["id"], meter_id, value, prev, use, photo, ocr_value, note, status, reason,
                           user, now_str())).lastrowid
    if status == "flagged":
        con.execute("""INSERT INTO reviews(kind, month_id, unit_id, meter_id, reading_id, detail) VALUES (?,?,?,?,?,?)""",
                    ("reading_low" if use < 0 else "reading_high", month["id"], meter["unit_id"], meter_id, rid,
                     f"{unit_meter_label(meter)}, {UTIL_LABEL[meter['utility']].lower()}: {reason}"))
    audit(con, user, "reading.save", f"{month['code']} meter {meter_id} = {value}" + (" (flagged)" if status == "flagged" else ""))
    return con.execute("SELECT * FROM readings WHERE id=?", (rid,)).fetchone()


def accept_reading(con, reading_id, user, note=""):
    con.execute("UPDATE readings SET status='accepted', note=COALESCE(NULLIF(?,''), note) WHERE id=?", (note, reading_id))
    _close_reading_reviews(con, reading_id, user, "confirmed" + (f": {note}" if note else ""))
    audit(con, user, "reading.accept", str(reading_id))


def replace_meter(con, month, old_meter_id, final_value, new_start, new_value, new_serial, user):
    """The meter was swapped: the old one gives its final reading, the new one starts from its own counter."""
    old = con.execute("SELECT * FROM meters WHERE id=?", (old_meter_id,)).fetchone()
    rd = month["read_date"]
    con.execute("UPDATE meters SET removed_on=? WHERE id=?", (rd, old_meter_id))
    record_reading(con, month, old_meter_id, final_value, user, note="final reading, meter replaced", accept=True)
    new_id = con.execute("""INSERT INTO meters(unit_id, utility, serial, installed_on, start_reading) VALUES (?,?,?,?,?)""",
                         (old["unit_id"], old["utility"], new_serial or None, rd, new_start or 0)).lastrowid
    record_reading(con, month, new_id, new_value, user, note="new meter", accept=True)
    rid = con.execute("SELECT id FROM readings WHERE month_id=? AND meter_id=?", (month["id"], old_meter_id)).fetchone()["id"]
    con.execute("""UPDATE reviews SET status='resolved', resolution='meter replaced', resolved_by=?, resolved_at=?
                   WHERE meter_id=? AND month_id=? AND status='open'""", (user, now_str(), old_meter_id, month["id"]))
    audit(con, user, "meter.replace", f"meter {old_meter_id} -> {new_id} on {rd}")
    return new_id, rid


def estimate_missing(con, month, user="system"):
    """Meters not read: estimate from average use, mark 'estimated'. The next actual reading corrects it,
    because next month's use is measured from this estimated value."""
    s = get_settings(con)
    n = 0
    for m in meters_for_month(con, month):
        if con.execute("SELECT 1 FROM readings WHERE month_id=? AND meter_id=?", (month["id"], m["id"])).fetchone():
            continue
        prev = previous_value(con, m, month["code"])
        avg = average_use(con, m["id"], month["code"], setf(s, "estimate_months", 3)) or 0.0
        use = r3(avg)
        con.execute("""INSERT INTO readings(month_id, meter_id, value, prev_value, consumption, estimated, note, status,
                       read_by, read_at) VALUES (?,?,?,?,?,1,?, 'ok', ?, ?)""",
                    (month["id"], m["id"], r3(prev + use), prev, use,
                     "estimated from average use" if avg else "no history: estimated at zero", user, now_str()))
        n += 1
    if n:
        audit(con, user, "reading.estimate", f"{month['code']}: {n} meters estimated")
    return n


def reading_progress(con, month):
    meters = meters_for_month(con, month)
    read = {r["meter_id"]: r for r in con.execute("SELECT * FROM readings WHERE month_id=?", (month["id"],))}
    out = {ut: {"total": 0, "read": 0, "estimated": 0, "flagged": 0} for ut in UTILITIES}
    for m in meters:
        o = out[m["utility"]]
        o["total"] += 1
        r = read.get(m["id"])
        if r:
            if r["estimated"]:
                o["estimated"] += 1
            else:
                o["read"] += 1
            if r["status"] == "flagged":
                o["flagged"] += 1
    return out


# ---------------------------------------------------------------- water tariff (Baguio Water District)
def tariff_on(con, on):
    return con.execute("SELECT * FROM water_tariffs WHERE effective_from<=? ORDER BY effective_from DESC LIMIT 1",
                       (iso(d(on)) or on,)).fetchone() \
        or con.execute("SELECT * FROM water_tariffs ORDER BY effective_from LIMIT 1").fetchone()


def water_charge(tariff, use):
    """BWD residential: a minimum charge covers the first min_cu; each block above has its own price per cu.m.
    blocks = [[upto, rate], ...] where upto is the cumulative cu.m. the block ends at (null = no end)."""
    use = max(0.0, use or 0.0)
    min_cu, min_charge = tariff["min_cu"], tariff["min_charge"]
    parts = [{"label": f"first {min_cu:g} cu.m. (minimum charge)", "qty": min(use, min_cu), "rate": None, "amount": r2(min_charge)}]
    total = min_charge
    missing = False
    if use > min_cu:
        blocks = json.loads(tariff["blocks"] or "[]")
        lower = min_cu
        rest = use - min_cu
        for upto, rate in blocks:
            if rest <= 0:
                break
            width = (upto - lower) if upto is not None else rest
            q = min(rest, width)
            amt = r2(q * rate)
            parts.append({"label": f"{lower:g} to {upto:g} cu.m." if upto is not None else f"over {lower:g} cu.m.",
                          "qty": r3(q), "rate": rate, "amount": amt})
            total += amt
            rest -= q
            lower = upto if upto is not None else lower
        if rest > 1e-9:
            missing = True
            parts.append({"label": f"{r3(rest):g} cu.m. above the tariff table (no rate set)", "qty": r3(rest), "rate": 0, "amount": 0.0})
    return r2(total), parts, missing


# ---------------------------------------------------------------- ledger
def balance(con, unit_id, as_of=None):
    if as_of:
        row = con.execute("SELECT COALESCE(SUM(amount),0) AS b FROM ledger WHERE unit_id=? AND entry_date<=?",
                          (unit_id, iso(d(as_of)))).fetchone()
    else:
        row = con.execute("SELECT COALESCE(SUM(amount),0) AS b FROM ledger WHERE unit_id=?", (unit_id,)).fetchone()
    return r2(row["b"])


def all_balances(con):
    return {r["unit_id"]: r2(r["b"]) for r in con.execute("SELECT unit_id, SUM(amount) AS b FROM ledger GROUP BY unit_id")}


def ledger_rows(con, unit_id):
    rows = [dict(r) for r in con.execute("SELECT * FROM ledger WHERE unit_id=? ORDER BY entry_date, id", (unit_id,))]
    bal = 0.0
    for r in rows:
        bal = r2(bal + r["amount"])
        r["balance"] = bal
    return rows


def aging(con, unit_id, as_of=None):
    """Oldest-first: credits pay the oldest charges. Returns (balance, oldest unpaid due date, buckets)."""
    as_of = d(as_of) or date.today()
    rows = con.execute("""SELECT l.*, b.due_date FROM ledger l LEFT JOIN bills b ON b.id=l.bill_id
                          WHERE l.unit_id=? ORDER BY l.entry_date, l.id""", (unit_id,)).fetchall()
    credit = -sum(r["amount"] for r in rows if r["amount"] < 0)
    buckets = {"current": 0.0, "1-30": 0.0, "31-60": 0.0, "61-90": 0.0, "90+": 0.0}
    oldest = None
    for r in rows:
        if r["amount"] <= 0:
            continue
        used = min(credit, r["amount"])
        credit -= used
        rest = r2(r["amount"] - used)
        if rest <= 0:
            continue
        due = d(r["due_date"]) or d(r["entry_date"])
        oldest = oldest or due
        days = (as_of - due).days
        key = "current" if days <= 0 else "1-30" if days <= 30 else "31-60" if days <= 60 else "61-90" if days <= 90 else "90+"
        buckets[key] = r2(buckets[key] + rest)
    bal = r2(sum(r["amount"] for r in rows))
    if bal < 0:
        buckets["current"] = r2(buckets["current"] + bal)
    return bal, oldest, buckets


def add_correction(con, unit_id, amount, reason, user, on=None):
    if not reason:
        raise ValueError("A correction needs a reason.")
    con.execute("INSERT INTO ledger(unit_id, entry_date, kind, amount, memo, created_by) VALUES (?,?,?,?,?,?)",
                (unit_id, iso(d(on)) or iso(date.today()), "correction", r2(amount), reason, user))
    audit(con, user, "ledger.correction", f"unit {unit_id}: {amount:+.2f} {reason}")


# ---------------------------------------------------------------- bill calculation
def posted(con, month_id, key):
    r = con.execute("SELECT value FROM posted_prices WHERE month_id=? AND key=?", (month_id, key)).fetchone()
    return r["value"] if r and r["value"] is not None else None


def supplier_total(con, month_id, utility):
    return r2(con.execute("SELECT COALESCE(SUM(amount),0) AS t FROM supplier_bills WHERE month_id=? AND utility=?",
                          (month_id, utility)).fetchone()["t"])


def compute(con, month_id):
    """Work out every unit's consolidated bill for a month, without saving anything.
    Returns {'units': [...], 'summary': {...}, 'blockers': [...], 'warnings': [...]}"""
    s = get_settings(con)
    month = get_month(con, month_id)
    meters = meters_for_month(con, month)
    readings = {r["meter_id"]: r for r in con.execute("SELECT * FROM readings WHERE month_id=?", (month_id,))}
    blockers, warnings = [], []

    missing = [m for m in meters if m["id"] not in readings]
    if missing:
        blockers.append(f"{len(missing)} meters have no reading yet. Read them, or estimate them from average use.")
    flagged = [r for r in readings.values() if r["status"] == "flagged"]
    if flagged:
        blockers.append(f"{len(flagged)} readings are on the review list. Confirm or correct them first.")

    # use per unit and utility (a replaced meter adds its final use to the new meter's)
    per_unit = {}
    totals = {ut: 0.0 for ut in UTILITIES}
    for m in meters:
        r = readings.get(m["id"])
        use = max(0.0, r["consumption"]) if r else 0.0
        pu = per_unit.setdefault(m["unit_id"], {})
        line = pu.setdefault(m["utility"], {"utility": m["utility"], "meters": [], "use": 0.0, "estimated": False})
        line["meters"].append({"serial": m["serial"], "prev": r["prev_value"] if r else None,
                               "value": r["value"] if r else None, "use": r3(use),
                               "estimated": bool(r and r["estimated"]), "photo": r["photo"] if r else None})
        line["use"] = r3(line["use"] + use)
        line["estimated"] = line["estimated"] or bool(r and r["estimated"])
        totals[m["utility"]] += use

    # rates
    rates, rate_notes = {}, {}
    sup = {ut: supplier_total(con, month_id, ut) for ut in UTILITIES}
    if s.get("elec_mode", "prorate") == "prorate":
        if sup["elec"] > 0 and totals["elec"] > 0:
            rates["elec"] = sup["elec"] / totals["elec"]
            rate_notes["elec"] = f"BENECO bill ₱{sup['elec']:,.2f} ÷ {totals['elec']:,.1f} kWh used by all meters"
        else:
            blockers.append("Enter the BENECO bill for this month to work out the electricity rate.")
    else:
        v = posted(con, month_id, "elec_rate")
        if v is None:
            blockers.append("Enter this month's electricity price per kWh.")
        else:
            rates["elec"] = v
            rate_notes["elec"] = f"posted price ₱{v:,.4f} per kWh"
    if s.get("gas_mode", "posted") == "posted":
        v = posted(con, month_id, "lpg_price")
        if v is None:
            blockers.append("Enter this month's LPG price.")
        else:
            a, b = setf(s, "gas_factor_a", 1), setf(s, "gas_factor_b", 1)
            rates["gas"] = a * b * v
            rate_notes["gas"] = f"{a:g} × {b:g} × LPG price ₱{v:,.2f}"
    else:
        if sup["gas"] > 0 and totals["gas"] > 0:
            rates["gas"] = sup["gas"] / totals["gas"]
            rate_notes["gas"] = f"EchoGas purchases ₱{sup['gas']:,.2f} ÷ {totals['gas']:,.3f} used by all meters"
        elif totals["gas"] > 0:
            blockers.append("Enter the EchoGas purchases for this month to work out the gas rate.")
    tariff = tariff_on(con, month["bill_date"])
    rate_notes["water"] = (f"Baguio Water District residential tariff from {tariff['effective_from']}: "
                           f"₱{tariff['min_charge']:,.2f} for the first {tariff['min_cu']:g} cu.m.")

    # penalty basis: the last issued bill before this month
    pen_pct = setf(s, "penalty_pct") / 100.0
    grace = int(setf(s, "penalty_grace_days"))
    prev_month = con.execute("SELECT * FROM months WHERE status!='reading' AND code<? ORDER BY code DESC LIMIT 1",
                             (month["code"],)).fetchone()
    cutoff = (d(prev_month["due_date"]) + timedelta(days=grace)) if prev_month else None
    if cutoff and d(month["bill_date"]) <= cutoff:
        cutoff = None   # bills go out before the previous due date has passed: no penalty yet

    units = con.execute(UNIT_SQL + " WHERE u.active=1 ORDER BY " + UNIT_ORDER).fetchall()
    out = []
    sums = {"residential": 0.0, "common": 0.0, "penalty": 0.0, "due": 0.0,
            "by_util": {ut: {"residential": 0.0, "common": 0.0} for ut in UTILITIES}}
    water_missing_rate = 0
    for u in units:
        lines_in = per_unit.get(u["id"])
        if not lines_in:
            continue
        lines = []
        for ut in UTILITIES:
            ln = lines_in.get(ut)
            if not ln:
                continue
            ln = dict(ln)
            if ut == "water":
                amt, parts, miss = water_charge(tariff, ln["use"])
                ln.update(amount=amt, parts=parts, rate=None)
                water_missing_rate += 1 if miss else 0
            else:
                rate = rates.get(ut)
                ln.update(rate=rate, amount=r2(ln["use"] * rate) if rate is not None else 0.0)
            ln["label"], ln["unit"] = UTIL_LABEL[ut], UTIL_UNIT[ut]
            lines.append(ln)
            sums["by_util"][ut]["common" if u["kind"] == "common" else "residential"] += ln["amount"]
        current = r2(sum(ln["amount"] for ln in lines))
        holder = current_holder(con, u["id"], month["bill_date"])
        row = {"unit": u, "unit_id": u["id"], "kind": u["kind"], "lines": lines, "current": current,
               "estimated": any(ln["estimated"] for ln in lines),
               "holder_name": holder["name"] if holder else "", "holder_email": holder["email"] if holder else ""}
        if u["kind"] == "common":
            row.update(penalty=0.0, prev_balance=0.0, total_due=0.0)
            sums["common"] += current
        else:
            penalty = 0.0
            if pen_pct > 0 and cutoff:
                unpaid = balance(con, u["id"], cutoff)
                if unpaid > 0:
                    penalty = r2(unpaid * pen_pct)
            prev_bal = balance(con, u["id"])
            row.update(penalty=penalty, prev_balance=prev_bal, total_due=r2(prev_bal + penalty + current))
            sums["residential"] += current
            sums["penalty"] += penalty
            sums["due"] += row["total_due"]
        out.append(row)
    if water_missing_rate:
        warnings.append(f"{water_missing_rate} units used more than {tariff['min_cu']:g} cu.m. of water, but the tariff has no "
                        "rates above the minimum yet, so that extra use is billed at zero. Add BWD's block rates in Settings.")

    # checks against the supplier bills and the main meters
    checks = {}
    for ut in UTILITIES:
        billed = r2(sums["by_util"][ut]["residential"] + sums["by_util"][ut]["common"])
        main = con.execute("SELECT consumption FROM main_meters WHERE month_id=? AND utility=?", (month_id, ut)).fetchone()
        main_use = main["consumption"] if main else None
        checks[ut] = {"supplier": sup[ut], "billed": billed, "residential": r2(sums["by_util"][ut]["residential"]),
                      "common": r2(sums["by_util"][ut]["common"]), "difference": r2(billed - sup[ut]) if sup[ut] else None,
                      "use": r3(totals[ut]), "rate": rates.get(ut), "rate_note": rate_notes.get(ut),
                      "main_use": main_use,
                      "loss_pct": r2((main_use - totals[ut]) / main_use * 100) if main_use else None}
        if ut == "elec" and s.get("elec_mode") == "prorate" and sup[ut] and abs(billed - sup[ut]) > 5:
            warnings.append(f"Electricity bills add up to ₱{billed:,.2f}, ₱{abs(billed - sup[ut]):,.2f} away from the BENECO bill.")
    summary = {"code": month["code"], "residential": r2(sums["residential"]), "common": r2(sums["common"]),
               "penalty": r2(sums["penalty"]), "due": r2(sums["due"]), "checks": checks,
               "units": sum(1 for r in out if r["kind"] != "common"),
               "estimated_units": sum(1 for r in out if r["estimated"]),
               "tariff": dict(tariff) if tariff else None, "penalty_cutoff": iso(cutoff)}
    return {"units": out, "summary": summary, "blockers": blockers, "warnings": warnings, "month": month}


def issue_month(con, month_id, user):
    """Issue every bill for the month in one step and lock the month."""
    month = get_month(con, month_id)
    if month["status"] != "reading":
        raise ValueError("This month is already issued.")
    res = compute(con, month_id)
    if res["blockers"]:
        raise ValueError(" ".join(res["blockers"]))
    s = get_settings(con)
    bill_ids = []
    for row in res["units"]:
        if row["kind"] == "common":
            continue
        bill_no = next_number(con, "next_bill_no", "B")
        lines = [{k: v for k, v in ln.items()} for ln in row["lines"]]
        bid = con.execute(
            """INSERT INTO bills(month_id, unit_id, bill_no, holder_name, holder_email, lines, current_charges, penalty,
                 prev_balance, total_due, due_date, estimated) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (month_id, row["unit_id"], bill_no, row["holder_name"], row["holder_email"], json.dumps(lines),
             row["current"], row["penalty"], row["prev_balance"], row["total_due"], month["due_date"],
             1 if row["estimated"] else 0)).lastrowid
        if row["penalty"]:
            con.execute("""INSERT INTO ledger(unit_id, entry_date, kind, amount, memo, month_id, bill_id, created_by)
                           VALUES (?,?,?,?,?,?,?,?)""",
                        (row["unit_id"], month["bill_date"], "penalty", row["penalty"],
                         f"Late payment penalty {setf(s, 'penalty_pct'):g}% of the unpaid balance", month_id, bid, user))
        con.execute("""INSERT INTO ledger(unit_id, entry_date, kind, amount, memo, month_id, bill_id, created_by)
                       VALUES (?,?,?,?,?,?,?,?)""",
                    (row["unit_id"], month["bill_date"], "bill", row["current"], f"Bill {bill_no} ({month['code']})",
                     month_id, bid, user))
        bill_ids.append(bid)
    rules = {k: s.get(k) for k in ("elec_mode", "gas_mode", "gas_factor_a", "gas_factor_b", "penalty_pct", "penalty_grace_days")}
    con.execute("UPDATE months SET status='issued', issued_at=?, issued_by=?, rules=?, summary=? WHERE id=?",
                (now_str(), user, json.dumps(rules), json.dumps(res["summary"], default=str), month_id))
    audit(con, user, "month.issue", f"{month['code']}: {len(bill_ids)} bills")
    return bill_ids


def close_month(con, month_id, user):
    con.execute("UPDATE months SET status='closed' WHERE id=? AND status='issued'", (month_id,))
    audit(con, user, "month.close", str(month_id))


# ---------------------------------------------------------------- payments
def record_payment(con, unit_id, pay_date, amount, user, method="", reference="", payer="", note="",
                   matched="manual", bank_line_id=None):
    if not amount or amount <= 0:
        raise ValueError("Enter an amount above zero.")
    receipt = next_number(con, "next_receipt_no", "R")
    pid = con.execute("""INSERT INTO payments(unit_id, pay_date, amount, method, reference, payer, note, receipt_no,
                         matched, bank_line_id, entered_by) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                      (unit_id, iso(d(pay_date)) or iso(date.today()), r2(amount), method, reference, payer, note,
                       receipt, matched, bank_line_id, user)).lastrowid
    con.execute("""INSERT INTO ledger(unit_id, entry_date, kind, amount, memo, payment_id, created_by)
                   VALUES (?,?,?,?,?,?,?)""",
                (unit_id, iso(d(pay_date)) or iso(date.today()), "payment", -r2(amount),
                 f"Payment, receipt {receipt}" + (f" ({method})" if method else ""), pid, user))
    audit(con, user, "payment.record", f"unit {unit_id} {amount:.2f} {receipt} {matched}")
    return pid


def void_payment(con, payment_id, reason, user):
    p = con.execute("SELECT * FROM payments WHERE id=?", (payment_id,)).fetchone()
    if not p or p["voided"]:
        raise ValueError("Payment not found or already voided.")
    if not reason:
        raise ValueError("Give a reason for voiding.")
    con.execute("UPDATE payments SET voided=1, void_reason=? WHERE id=?", (reason, payment_id))
    con.execute("""INSERT INTO ledger(unit_id, entry_date, kind, amount, memo, payment_id, created_by) VALUES (?,?,?,?,?,?,?)""",
                (p["unit_id"], iso(date.today()), "void", p["amount"], f"Receipt {p['receipt_no']} voided: {reason}",
                 payment_id, user))
    if p["bank_line_id"]:
        con.execute("UPDATE bank_lines SET status='unmatched', unit_id=NULL, payment_id=NULL WHERE id=?", (p["bank_line_id"],))
    audit(con, user, "payment.void", f"{p['receipt_no']}: {reason}")


def norm(text):
    return re.sub(r"[^0-9A-Z]", "", (text or "").upper())


def _parse_amount(v):
    v = (v or "").replace(",", "").replace("₱", "").replace("PHP", "").strip()
    neg = v.startswith("(") and v.endswith(")")
    v = v.strip("()")
    try:
        x = float(v)
    except ValueError:
        return None
    return -x if neg else x


def _parse_date(v):
    v = (v or "").strip()
    cands = {v, v[:10], v.split(" ")[0], v.split("T")[0]}
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%d/%m/%Y", "%m/%d/%y", "%b %d, %Y", "%d %b %Y", "%B %d, %Y", "%Y/%m/%d",
                "%d-%b-%Y", "%d-%b-%y", "%m-%d-%Y"):
        for c in cands:
            try:
                return datetime.strptime(c, fmt).date()
            except ValueError:
                continue
    return None


def parse_bank_csv(text):
    """Read a bank or e-wallet export. Finds the date, amount (or credit) and description columns by their names."""
    rows = list(csv.reader(io.StringIO(text)))
    head_i = None
    for i, r in enumerate(rows[:15]):
        low = [c.strip().lower() for c in r]
        if any("date" in c for c in low) and any(k in c for c in low for k in ("amount", "credit", "deposit")):
            head_i = i
            break
    if head_i is None:
        raise ValueError("Couldn't find the header row. The file needs columns named like Date, Amount (or Credit) and Description.")
    head = [c.strip().lower() for c in rows[head_i]]

    def col(*names):
        for n in names:
            for i, c in enumerate(head):
                if n in c:
                    return i
        return None
    ci_date = col("posting date", "transaction date", "value date", "date")
    ci_amt = col("credit", "deposit", "amount", "money in")
    ci_desc = [i for i, c in enumerate(head) if any(k in c for k in ("desc", "remark", "reference", "particular", "details",
                                                                       "narrative", "memo", "note", "sender", "name"))]
    out = []
    for r in rows[head_i + 1:]:
        if not r or ci_date is None or ci_amt is None or len(r) <= max(ci_date, ci_amt):
            continue
        dt, amt = _parse_date(r[ci_date]), _parse_amount(r[ci_amt])
        if not dt or amt is None or amt <= 0:
            continue
        desc = " | ".join(r[i].strip() for i in ci_desc if i < len(r) and r[i].strip())
        out.append({"date": dt, "amount": r2(amt), "description": desc})
    return out


def import_bank_lines(con, lines, upload_name, user):
    """Match each money-in line to a unit by its payment reference. Matches become payments with receipts;
    the rest go to the review list."""
    refs = {}
    for r in con.execute("SELECT id, pay_ref FROM units WHERE pay_ref IS NOT NULL"):
        code, _, unit = r["pay_ref"].partition("-")
        refs[r["pay_ref"]] = (r["id"], re.compile(r"(?<![A-Z0-9])" + re.escape(code.upper()) + r"[\s\-_/.#:]*"
                                                 + re.escape(unit.upper()) + r"(?![0-9])"))
    result = {"matched": [], "unmatched": 0, "duplicate": 0}
    for ln in lines:
        fp = hashlib.sha1(f"{ln['date']}|{ln['amount']:.2f}|{ln['description']}".encode()).hexdigest()
        if con.execute("SELECT 1 FROM bank_lines WHERE fingerprint=?", (fp,)).fetchone():
            result["duplicate"] += 1
            continue
        blid = con.execute("""INSERT INTO bank_lines(upload_name, line_date, amount, description, fingerprint)
                              VALUES (?,?,?,?,?)""", (upload_name, iso(ln["date"]), ln["amount"], ln["description"], fp)).lastrowid
        text = (ln["description"] or "").upper()
        found = [(ref, uid) for ref, (uid, rx) in refs.items() if rx.search(text)]
        if len(found) > 1:   # FOR-305 also matches inside FOR-305A: keep the longest reference
            found.sort(key=lambda x: -len(x[0]))
            found = found[:1] if len(found[0][0]) > len(found[1][0]) else found
        hits = {uid for _, uid in found}
        if len(hits) == 1:
            uid = hits.pop()
            pid = record_payment(con, uid, ln["date"], ln["amount"], user, method="bank transfer",
                                 reference=ln["description"][:120], matched="auto", bank_line_id=blid)
            con.execute("UPDATE bank_lines SET status='matched', unit_id=?, payment_id=? WHERE id=?", (uid, pid, blid))
            result["matched"].append(pid)
        else:
            con.execute("INSERT INTO reviews(kind, bank_line_id, detail) VALUES ('payment_unmatched', ?, ?)",
                        (blid, f"₱{ln['amount']:,.2f} on {ln['date']}: \"{ln['description'][:140]}\" has no unit payment reference."))
            result["unmatched"] += 1
    audit(con, user, "bank.import", f"{upload_name}: {len(result['matched'])} matched, {result['unmatched']} to review")
    return result


def assign_bank_line(con, bank_line_id, unit_id, user):
    bl = con.execute("SELECT * FROM bank_lines WHERE id=?", (bank_line_id,)).fetchone()
    if not bl or bl["status"] == "matched":
        raise ValueError("That bank line is already matched.")
    pid = record_payment(con, unit_id, bl["line_date"], bl["amount"], user, method="bank transfer",
                         reference=(bl["description"] or "")[:120], matched="assigned", bank_line_id=bank_line_id)
    con.execute("UPDATE bank_lines SET status='matched', unit_id=?, payment_id=? WHERE id=?", (unit_id, pid, bank_line_id))
    con.execute("""UPDATE reviews SET status='resolved', resolution=?, resolved_by=?, resolved_at=?
                   WHERE bank_line_id=? AND status='open'""", (f"assigned to unit {unit_id}", user, now_str(), bank_line_id))
    return pid


# ---------------------------------------------------------------- overview numbers
def collections_overview(con, today=None):
    today = d(today) or date.today()
    units = con.execute(UNIT_SQL + " WHERE u.kind='residential' AND u.active=1 ORDER BY " + UNIT_ORDER).fetchall()
    buckets = {"current": 0.0, "1-30": 0.0, "31-60": 0.0, "61-90": 0.0, "90+": 0.0}
    owing = []
    for u in units:
        bal, oldest, b = aging(con, u["id"], today)
        for k in buckets:
            buckets[k] = r2(buckets[k] + b[k])
        if bal > 0.005:
            owing.append({"unit": u, "balance": bal, "oldest_due": oldest,
                          "days": (today - oldest).days if oldest else 0})
    owing.sort(key=lambda x: (-x["days"], -x["balance"]))
    y0 = f"{today.year}-01-01"
    billed_year = con.execute("SELECT COALESCE(SUM(amount),0) FROM ledger WHERE kind IN ('bill','penalty') AND entry_date>=?",
                              (y0,)).fetchone()[0]
    paid_year = -con.execute("SELECT COALESCE(SUM(amount),0) FROM ledger WHERE kind IN ('payment','void') AND entry_date>=?",
                             (y0,)).fetchone()[0]
    return {"buckets": buckets, "owing": owing, "outstanding": r2(sum(o["balance"] for o in owing)),
            "billed_year": r2(billed_year), "paid_year": r2(paid_year)}


def month_collections(con, month):
    billed = con.execute("SELECT COALESCE(SUM(current_charges+penalty),0) FROM bills WHERE month_id=?", (month["id"],)).fetchone()[0]
    paid = -con.execute("""SELECT COALESCE(SUM(amount),0) FROM ledger WHERE kind IN ('payment','void') AND entry_date>=?""",
                        (month["bill_date"],)).fetchone()[0]
    return r2(billed), r2(paid)


def usage_history(con, unit_id, n=12):
    """Monthly use per utility for the last n months: the new system's readings, filled in with the old bills
    before go-live so residents see a full year from the start."""
    rows = con.execute(
        """SELECT mo.code, m.utility, SUM(r.consumption) AS use, MAX(r.estimated) AS est FROM readings r
           JOIN meters m ON m.id=r.meter_id JOIN months mo ON mo.id=r.month_id
           WHERE m.unit_id=? AND mo.status!='reading' GROUP BY mo.code, m.utility ORDER BY mo.code DESC""", (unit_id,)).fetchall()
    out = {}
    for r in rows:
        out.setdefault(r["code"], {})[r["utility"]] = (r3(r["use"]), bool(r["est"]))
    first_new = min(out) if out else "9999-99"
    for h in con.execute("SELECT period, data FROM history WHERE unit_id=? AND period<? ORDER BY period DESC LIMIT ?",
                         (unit_id, first_new, n)):
        st = json.loads(h["data"])
        for ut in UTILITIES:
            use = st.get(f"{ut}_cons")
            if use is None and st.get(f"{ut}_curr") is not None and st.get(f"{ut}_prev") is not None:
                use = st[f"{ut}_curr"] - st[f"{ut}_prev"]
            if use is not None and use >= 0:
                out.setdefault(h["period"], {}).setdefault(ut, (r3(use), False))
    codes = sorted(out)[-n:]
    return [(c, out[c]) for c in codes]
