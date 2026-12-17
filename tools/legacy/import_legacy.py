"""Load the old spreadsheet history (accounts.json from build_dataset.py) into the app's database.

Usage (from the repository root):
    RBRA_DATA_DIR=/path/to/data python tools/legacy/import_legacy.py accounts.json [--replace]

What it writes:
  * one finalized, read-only period per billing month, with that month's posted rates and VAT
  * one account (unit) per workbook; combined units list what they cover
  * the readings and the statement exactly as printed (amounts, VAT, ref no, name)
  * the "payment received" on each statement as a payment dated the day before that bill
  * where a statement's balance does not follow from the last one, an adjustment for the difference
    (listed in exceptions.csv), so every account's balance equals its last printed total due
Common-area meters are imported for their readings and charges only; they carry no receivable.

--replace removes earlier imported history first. Months and entries made in the app are never touched.
"""
import datetime, json, os, sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..'))
import db  # noqa: E402

UT = (('elec', 'elec'), ('water', 'water'), ('gas', 'gas'))


def day_before(d):
    return (datetime.date.fromisoformat(d) - datetime.timedelta(days=1)).isoformat()


class ImportRefused(ValueError):
    pass


def run_import(con, data, replace=False, user='import'):
    """Load the dataset in one transaction. Raises ImportRefused (nothing written) when it can't."""
    if not isinstance(data, dict) or 'accounts' not in data or 'periods' not in data:
        raise ImportRefused('This is not the old-system history file (accounts.json).')
    with con:
        if con.execute("SELECT COUNT(*) FROM periods WHERE imported=1").fetchone()[0]:
            if not replace:
                raise ImportRefused('History was already imported. Tick "replace" to load it afresh.')
            con.execute("DELETE FROM readings WHERE period_id IN (SELECT id FROM periods WHERE imported=1)")
            con.execute("DELETE FROM bills WHERE imported=1")
            con.execute("DELETE FROM payments WHERE imported=1")
            con.execute("DELETE FROM adjustments WHERE imported=1")
            con.execute("DELETE FROM periods WHERE imported=1")
        clash = con.execute("SELECT code FROM periods WHERE code <= ? AND imported=0 ORDER BY code",
                            (max(p['period'] for p in data['periods']),)).fetchall()
        if clash:
            raise ImportRefused('These months already exist in the app and overlap the old history: '
                     + ', '.join(r[0] for r in clash))

        pid = {}
        prates = {p['period']: p for p in data['periods']}
        for p in data['periods']:
            reading = datetime.date.fromisoformat(p['period'] + '-01') - datetime.timedelta(days=4)
            cur = con.execute(
                """INSERT INTO periods(code, reading_date, bill_date, due_date, status, finalized_at, finalized_by,
                                       elec_rate, water_rate, lpg_price, vat_pct, imported)
                   VALUES (?,?,?,?, 'finalized', ?, 'import', ?,?,?,?,1)""",
                (p['period'], reading.replace(day=27).isoformat(), p['bill_date'] or p['period'] + '-05',
                 p['due_date'] or p['period'] + '-20', db.now_str(),
                 p['elec_rate'] or None, p['water_rate'] or None, p['lpg_price'] or None, p['vat_pct']))
            pid[p['period']] = (cur.lastrowid, p['bill_date'] or p['period'] + '-05')

        n_bills = n_pay = n_adj = 0
        for a in data['accounts']:
            building = 'Common Areas' if a['kind'] == 'common' else a['building']
            unit_no = a['building'] if a['kind'] == 'common' else a['unit_no']
            db.ensure_building(con, building)
            last = a['statements'][-1]
            meters = {ut: ('old system' if ut in a['utilities'] else '') for ut, _ in UT}
            names = '; '.join(f"{p}: {n}" for p, n in a['name_history'][:-1])
            note = f"Imported from {a['folder']}/{a['file']}.xlsx" + (f". Earlier names: {names}" if names else '')
            row = con.execute("SELECT id FROM units WHERE building=? AND unit_no=?", (building, unit_no)).fetchone()
            vals = dict(kind=a['kind'], resident_name=a['resident'], covers=a['covers'],
                        elec_meter=meters['elec'], water_meter=meters['water'], gas_meter=meters['gas'],
                        elec_initial=last.get('elec_curr') or 0, water_initial=last.get('water_curr') or 0,
                        gas_initial=last.get('gas_curr') or 0, active=1 if a['active'] else 0, notes=note)
            if row:
                uid = row[0]
                con.execute("UPDATE units SET " + ", ".join(f"{k}=?" for k in vals) + " WHERE id=?",
                            (*vals.values(), uid))
            else:
                uid = con.execute("INSERT INTO units(building, unit_no, " + ", ".join(vals) + ") VALUES (?,?,"
                                  + ",".join("?" * len(vals)) + ")", (building, unit_no, *vals.values())).lastrowid
            common = a['kind'] == 'common'
            prev_total = 0.0
            for s in a['statements']:
                period_id, bill_date = pid[s['period']]
                pr = prates[s['period']]
                rates = {'elec': s.get('elec_rate') or pr['elec_rate'] or 0,
                         'water': s.get('water_rate') or pr['water_rate'] or 0,
                         'gas': s.get('gas_rate') or (pr['lpg_price'] or 0) * 2.2774 * 2.3609}
                for ut, key in UT:
                    if s.get(f'{key}_curr') is None and s.get(f'{key}_prev') is None:
                        continue
                    con.execute("""INSERT INTO readings(period_id, unit_id, utility, prev_value, curr_value, consumption,
                                     note, read_by, read_at) VALUES (?,?,?,?,?,?,?,?,?)""",
                                (period_id, uid, ut, s.get(f'{key}_prev'), s.get(f'{key}_curr'), s.get(f'{key}_cons'),
                                 'imported', 'import', bill_date))
                if not common:
                    pay_date = day_before(bill_date)
                    if s['payment']:
                        con.execute("""INSERT INTO payments(unit_id, pay_date, amount, method, note, received_by, imported)
                                       VALUES (?,?,?,?,?, 'import', 1)""",
                                    (uid, pay_date, s['payment'],
                                     'assumed' if s['payment_assumed'] else 'old system',
                                     f"Payment received, {s['period']} statement"
                                     + (" (pre-2020 layout shows no payments; treated as paid)" if s['payment_assumed'] else '')))
                        n_pay += 1
                    if s['other']:
                        first = prev_total == 0.0 and s is a['statements'][0]
                        con.execute("""INSERT INTO adjustments(unit_id, adj_date, amount, reason, created_by, imported)
                                       VALUES (?,?,?,?, 'import', 1)""",
                                    (uid, pay_date if first else bill_date, s['other'],
                                     'Opening balance from the old system' if first else
                                     f"Old statement {s['period']}: balance carried did not follow from the last bill"))
                        n_adj += 1
                cur = 0.0 if common else s['current']
                carried = 0.0 if common else round(s['total_due'] - s['current'], 2)
                flags = ['imported']
                if common:
                    flags.append(f"common area: association expense (old statement total due {s['total_due']:,.2f})")
                if s.get('rounding'):
                    flags.append(f"includes {s['rounding']:+.2f} rounding from the old sheet")
                con.execute(
                    """INSERT INTO bills(period_id, unit_id, bill_no, elec_cons, elec_rate, elec_amount,
                         water_cons, water_rate, water_amount, gas_cons, gas_rate, gas_amount, common_share,
                         current_charges, prev_balance, penalty, total_due, flags, vat_amount, ref_no, printed_name,
                         imported, source)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,0,?,?,0,?,?,?,?,?,1,?)""",
                    (period_id, uid, f"{s['period']}-{uid:04d}",
                     s.get('elec_cons') or 0, rates['elec'], s.get('elec_amount') or 0,
                     s.get('water_cons') or 0, rates['water'], s.get('water_amount') or 0,
                     s.get('gas_cons') or 0, rates['gas'], s.get('gas_amount') or 0,
                     cur, carried, 0.0 if common else s['total_due'], '; '.join(flags), s.get('vat') or 0,
                     s.get('ref'), s.get('name'), f"{a['folder']}/{a['file']}.xlsx, tab {s['tab']}"))
                n_bills += 1
                prev_total = s['total_due']
        for k, v in (data.get('statement') or {}).items():
            con.execute("UPDATE settings SET value=? WHERE key=? AND COALESCE(value,'')=''", (v, k))
        summary = (f"{len(data['accounts'])} accounts, {len(pid)} months, {n_bills} statements, "
                   f"{n_pay} payments, {n_adj} adjustments")
        db.audit(con, user, 'legacy import', summary)
    return summary


def main(path, replace=False):
    data = json.load(open(path, encoding='utf-8'))
    db.init_db()
    con = db.connect()
    try:
        print('Imported ' + run_import(con, data, replace))
    except ImportRefused as e:
        sys.exit(str(e))
    finally:
        con.close()


if __name__ == '__main__':
    args = [a for a in sys.argv[1:] if not a.startswith('--')]
    if len(args) != 1:
        sys.exit(__doc__)
    main(args[0], replace='--replace' in sys.argv)
