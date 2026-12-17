"""Bill computation and account ledger logic.

Computation follows the process in the board memo (Dec 12, 2026):
  * Each meter's consumption = current reading - previous reading.
  * Prorate mode (default): the supplier bill(s) for the month are split by each meter's
    share of the total sub-meter consumption, common-area meters included.
      - Electricity: BENECO bill
      - Water: Brent fixed fee + BAWADI charge
      - LPG: EchoGas tank purchases of the previous month
  * Posted mode (default, RBRA practice since 2018): consumption x the rate posted on the billing
    month. Electricity per kWh and water per cu.m. are entered directly; the LPG rate per gas-meter
    unit is factor A x factor B x the month's LPG price (2.2774 x 2.3609 x price on the old statements).
    The prorated rate is still shown as a suggestion when supplier bills are entered.
  * Rate mode (optional): consumption x fixed rate + fixed monthly charge.
  * VAT (optional, per month): a percentage of the current charges, shown as its own line.
"""
from datetime import date, datetime, timedelta

from db import UTILITIES, get_settings, setf


def r2(x):
    return round((x or 0) + 0.0000001, 2)


def parse_date(s):
    if not s:
        return None
    try:
        return datetime.strptime(s[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


# ---------------------------------------------------------------- previous readings
def previous_value(con, unit, utility, period):
    """Last recorded reading before this period, else the unit's initial reading."""
    row = con.execute(
        """SELECT r.curr_value FROM readings r JOIN periods p ON p.id = r.period_id
           WHERE r.unit_id = ? AND r.utility = ? AND p.code < ? AND r.curr_value IS NOT NULL
           ORDER BY p.code DESC LIMIT 1""",
        (unit["id"], utility, period["code"]),
    ).fetchone()
    if row:
        return row["curr_value"]
    return unit[f"{utility}_initial"] or 0


def recent_average(con, unit_id, utility, period_code, n=3):
    rows = con.execute(
        """SELECT r.consumption FROM readings r JOIN periods p ON p.id = r.period_id
           WHERE r.unit_id = ? AND r.utility = ? AND p.code < ? AND r.consumption IS NOT NULL
           ORDER BY p.code DESC LIMIT ?""",
        (unit_id, utility, period_code, n),
    ).fetchall()
    vals = [r["consumption"] for r in rows if r["consumption"] is not None]
    return sum(vals) / len(vals) if vals else None


def posted_rate(s, period, utility):
    """Rate posted on the billing month for a utility, or None if not entered."""
    keys = period.keys()
    if utility == "gas":
        price = period["lpg_price"] if "lpg_price" in keys else None
        if price is None:
            return None
        return setf(s, "gas_factor_a", 1.0) * setf(s, "gas_factor_b", 1.0) * price
    v = period[f"{utility}_rate"] if f"{utility}_rate" in keys else None
    return v


def next_ref_no(con, unit_id, period_code):
    """Statement reference number: continues the account's own sequence (000103 -> 000104)."""
    row = con.execute(
        """SELECT b.ref_no FROM bills b JOIN periods p ON p.id=b.period_id
           WHERE b.unit_id=? AND p.code < ? AND COALESCE(b.ref_no,'')!='' ORDER BY p.code DESC LIMIT 1""",
        (unit_id, period_code)).fetchone()
    try:
        n = int(row["ref_no"]) + 1 if row else 1
    except (TypeError, ValueError):
        n = 1
    return f"{n:06d}"


def has_meter(unit, utility):
    return bool((unit[f"{utility}_meter"] or "").strip())


# ---------------------------------------------------------------- ledger
def ledger(con, unit_id):
    """Chronological account entries for a unit (issued bills, adjustments, payments)."""
    entries = []
    for b in con.execute(
        """SELECT b.*, p.code, p.bill_date, p.due_date FROM bills b JOIN periods p ON p.id = b.period_id
           WHERE b.unit_id = ? AND p.status = 'finalized' ORDER BY p.code""",
        (unit_id,),
    ):
        entries.append({
            "date": b["bill_date"] or b["code"] + "-01", "kind": "bill",
            "desc": f"Bill {b['bill_no']} ({b['code']})" + (f", incl. penalty {b['penalty']:,.2f}" if b["penalty"] else ""),
            "debit": r2(b["current_charges"] + b["penalty"]), "credit": 0.0,
            "due_date": b["due_date"], "ref": b["id"],
        })
    for a in con.execute("SELECT * FROM adjustments WHERE unit_id = ? ORDER BY adj_date", (unit_id,)):
        entries.append({
            "date": a["adj_date"], "kind": "adjustment", "desc": f"Adjustment: {a['reason'] or ''}",
            "debit": r2(a["amount"]) if a["amount"] > 0 else 0.0,
            "credit": r2(-a["amount"]) if a["amount"] < 0 else 0.0,
            "due_date": a["adj_date"], "ref": a["id"],
        })
    for p in con.execute("SELECT * FROM payments WHERE unit_id = ? AND voided = 0 ORDER BY pay_date", (unit_id,)):
        entries.append({
            "date": p["pay_date"], "kind": "payment",
            "desc": f"Payment {p['method'] or ''} {p['reference'] or ''}".strip(),
            "debit": 0.0, "credit": r2(p["amount"]), "due_date": None, "ref": p["id"],
        })
    order = {"bill": 0, "adjustment": 1, "payment": 2}
    entries.sort(key=lambda e: (e["date"] or "", order[e["kind"]]))
    bal = 0.0
    for e in entries:
        bal = r2(bal + e["debit"] - e["credit"])
        e["balance"] = bal
    return entries


def balance(con, unit_id):
    row = con.execute(
        """SELECT
             COALESCE((SELECT SUM(b.current_charges + b.penalty) FROM bills b JOIN periods p ON p.id=b.period_id
                       WHERE b.unit_id=:u AND p.status='finalized'),0)
           + COALESCE((SELECT SUM(amount) FROM adjustments WHERE unit_id=:u),0)
           - COALESCE((SELECT SUM(amount) FROM payments WHERE unit_id=:u AND voided=0),0) AS bal""",
        {"u": unit_id},
    ).fetchone()
    return r2(row["bal"])


def all_balances(con):
    rows = con.execute(
        """SELECT u.id,
             COALESCE((SELECT SUM(b.current_charges + b.penalty) FROM bills b JOIN periods p ON p.id=b.period_id
                       WHERE b.unit_id=u.id AND p.status='finalized'),0)
           + COALESCE((SELECT SUM(amount) FROM adjustments WHERE unit_id=u.id),0)
           - COALESCE((SELECT SUM(amount) FROM payments WHERE unit_id=u.id AND voided=0),0) AS bal
           FROM units u"""
    ).fetchall()
    return {r["id"]: r2(r["bal"]) for r in rows}


def aging(con, unit_id, as_of=None):
    """FIFO: apply credits to the oldest charges; return open charges with days overdue."""
    as_of = as_of or date.today()
    entries = ledger(con, unit_id)
    credit = sum(e["credit"] for e in entries)
    open_items = []
    for e in entries:
        if e["debit"] <= 0:
            continue
        applied = min(credit, e["debit"])
        credit -= applied
        rest = r2(e["debit"] - applied)
        if rest > 0:
            due = parse_date(e["due_date"]) or parse_date(e["date"])
            days = (as_of - due).days if due else 0
            open_items.append({**e, "outstanding": rest, "days_overdue": max(0, days)})
    return open_items


def aging_bucket(days):
    if days <= 0:
        return "current"
    if days <= 30:
        return "1-30"
    if days <= 60:
        return "31-60"
    if days <= 90:
        return "61-90"
    return "90+"


# ---------------------------------------------------------------- computation
def compute_period(con, period_id):
    """(Re)compute bills for a period that is not finalized. Returns a summary dict."""
    s = get_settings(con)
    period = con.execute("SELECT * FROM periods WHERE id = ?", (period_id,)).fetchone()
    if period["status"] == "finalized":
        raise ValueError("This period is finalized and locked.")
    if period["imported"]:
        raise ValueError("This month was imported from the old spreadsheets and can't be recomputed.")

    units = con.execute("SELECT * FROM units WHERE active = 1 ORDER BY bord(building), building, nat(unit_no)").fetchall()
    readings = {}
    for r in con.execute("SELECT * FROM readings WHERE period_id = ?", (period_id,)):
        readings[(r["unit_id"], r["utility"])] = r

    summary = {"utilities": {}, "warnings": [], "missing": {u: [] for u in UTILITIES}}
    per_unit = {u["id"]: {"flags": []} for u in units}

    for ut in UTILITIES:
        mode = s.get(f"{ut}_mode", "posted")
        minimum = setf(s, f"{ut}_min")
        cons_by_unit = {}
        for u in units:
            if not has_meter(u, ut):
                continue
            rd = readings.get((u["id"], ut))
            if rd is None or rd["curr_value"] is None:
                summary["missing"][ut].append(f"{u['building']}-{u['unit_no']}")
                per_unit[u["id"]]["flags"].append(f"no {ut} reading")
                cons = 0.0
            else:
                cons = max(0.0, rd["consumption"] or 0.0)
            billable = max(cons, minimum) if (u["kind"] == "residential" and minimum > 0) else cons
            cons_by_unit[u["id"]] = (cons, billable)

        total_cons = sum(c for c, _ in cons_by_unit.values())
        total_billable = sum(b for _, b in cons_by_unit.values())
        supplier_total = con.execute(
            "SELECT COALESCE(SUM(amount),0) AS t FROM provider_charges WHERE period_id=? AND utility=?",
            (period_id, ut),
        ).fetchone()["t"]
        main = con.execute("SELECT consumption FROM main_meters WHERE period_id=? AND utility=?",
                           (period_id, ut)).fetchone()
        main_cons = main["consumption"] if main else None

        prorated = supplier_total / total_billable if total_billable > 0 else 0.0
        if mode == "prorate":
            rate = prorated
            fixed = 0.0
            if supplier_total == 0 and cons_by_unit:
                summary["warnings"].append(f"{ut}: no supplier bill entered, so the charge is zero.")
        elif mode == "posted":
            pr = posted_rate(s, period, ut)
            rate = pr or 0.0
            fixed = 0.0
            if pr is None and cons_by_unit:
                what = "LPG price" if ut == "gas" else "rate"
                summary["warnings"].append(f"{ut}: no {what} posted for this month, so the charge is zero.")
        else:
            rate = setf(s, f"{ut}_rate")
            fixed = setf(s, f"{ut}_fixed")

        billed = 0.0
        for uid, (cons, billable) in cons_by_unit.items():
            amt = r2(billable * rate + fixed)
            per_unit[uid][ut] = (cons, rate, amt)
            billed += amt

        summary["utilities"][ut] = {
            "mode": mode, "supplier_total": r2(supplier_total), "total_cons": total_cons,
            "total_billable": total_billable, "rate": rate, "billed": r2(billed),
            "prorated_rate": prorated if supplier_total else None,
            "rounding_diff": r2(billed - supplier_total) if mode == "prorate" else None,
            "vs_supplier": r2(billed - supplier_total) if (mode != "prorate" and supplier_total) else None,
            "main_cons": main_cons,
            "loss_pct": ((main_cons - total_cons) / main_cons * 100) if main_cons else None,
        }

    # common area handling
    common_total = 0.0
    residential = [u for u in units if u["kind"] == "residential"]
    for u in units:
        if u["kind"] == "common":
            common_total += sum(per_unit[u["id"]].get(ut, (0, 0, 0))[2] for ut in UTILITIES)
    if s.get("common_handling") == "spread" and residential:
        share = r2(common_total / len(residential))
    else:
        share = 0.0
    summary["common_total"] = r2(common_total)
    summary["common_share"] = share

    # penalty settings
    pen_rate = setf(s, "penalty_rate") / 100.0
    pen_basis = s.get("penalty_basis", "elec")
    grace = int(setf(s, "penalty_grace_days"))
    bill_date = parse_date(period["bill_date"]) or date.today()
    vat_pct = (period["vat_pct"] or 0.0) / 100.0

    con.execute("DELETE FROM bills WHERE period_id = ?", (period_id,))
    totals = {"current": 0.0, "penalty": 0.0, "due": 0.0, "count": 0}
    for u in units:
        pu = per_unit[u["id"]]
        e = pu.get("elec", (0, 0, 0))
        w = pu.get("water", (0, 0, 0))
        g = pu.get("gas", (0, 0, 0))
        cs = share if (u["kind"] == "residential") else 0.0
        if u["kind"] == "common":
            # common-area meters never carry a receivable: the cost is either spread to residents
            # or absorbed by the association (shown in the summary as an association expense)
            current = 0.0
            pu["flags"].append("common area: " + ("spread to residents" if share else "association expense"))
        else:
            current = r2(e[2] + w[2] + g[2] + cs)
        vat = r2(current * vat_pct) if current > 0 else 0.0
        current = r2(current + vat)
        if not any(has_meter(u, ut) for ut in UTILITIES):
            continue

        prev_bal = balance(con, u["id"])
        penalty = 0.0
        if pen_rate > 0 and prev_bal > 0:
            last = con.execute(
                """SELECT b.*, p.due_date FROM bills b JOIN periods p ON p.id=b.period_id
                   WHERE b.unit_id=? AND p.status='finalized' AND p.code < ? ORDER BY p.code DESC LIMIT 1""",
                (u["id"], period["code"]),
            ).fetchone()
            if last and parse_date(last["due_date"]) and bill_date > parse_date(last["due_date"]) + timedelta(days=grace):
                basis = prev_bal if pen_basis == "all" else min(prev_bal, last["elec_amount"])
                penalty = r2(basis * pen_rate)
        total_due = r2(prev_bal + current + penalty)
        con.execute(
            """INSERT INTO bills(period_id, unit_id, bill_no, elec_cons, elec_rate, elec_amount,
                 water_cons, water_rate, water_amount, gas_cons, gas_rate, gas_amount,
                 common_share, current_charges, prev_balance, penalty, total_due, flags,
                 vat_amount, ref_no, printed_name)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (period_id, u["id"], f"{period['code']}-{u['id']:04d}",
             e[0], e[1], e[2], w[0], w[1], w[2], g[0], g[1], g[2],
             cs, current, prev_bal, penalty, total_due, "; ".join(pu["flags"]),
             vat, next_ref_no(con, u["id"], period["code"]), u["resident_name"]),
        )
        totals["current"] += current
        totals["penalty"] += penalty
        totals["due"] += total_due
        totals["count"] += 1
    summary["totals"] = {k: r2(v) if k != "count" else v for k, v in totals.items()}
    con.execute("UPDATE periods SET status='computed' WHERE id=?", (period_id,))
    return summary
