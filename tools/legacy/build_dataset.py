"""Turn the per-workbook extracts (parse_workbook.py output) into one clean dataset.

Usage: python build_dataset.py <extract_dir> <out_dir>

<extract_dir> holds one JSON per workbook named "<folder>|<file>.json".
Writes to <out_dir>:
  accounts.json    one entry per account with its statements in month order
  mapping.csv      which workbook became which account (for the office to confirm)
  exceptions.csv   every statement that needs a human look, with the reason
  periods.csv      the rates posted each month (mode across all statements)
"""
import collections, csv, datetime, glob, json, os, re, statistics, sys

MON = ['jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec']
TYPO = {'jau': 'jan', 'fen': 'feb', 'sept': 'sep'}
GAS_K = 2.2774 * 2.3609

# workbooks that are copies, samples or superseded drafts: not imported, listed in mapping.csv
SKIP = {
    ('Forbes', 'FORBES 105'): 'copy of 105 (stops at Nov 2025)',
    ('Forbes', '3458B000'): 'copy of 105 (stops at Nov 2025, no file extension)',
    ('Hackett', 'Sample Billing'): 'sample sheet, not a real account',
    ('Halsema', '501'): 'older copy of "501 2" (stops at Aug 2026)',
    ('Hamilton', 'HH101_UPDATED'): 'two-month working copy of 101 (Jun-Jul 2020)',
}
# account unit number and units covered, where the file name is not a plain unit number
UNIT_OVERRIDE = {
    ('Forbes', '103 FORBES'): ('103', ''),
    ('Forbes', '305-306'): ('305-306', '305, 306'),
    ('Hackett', '101-103'): ('101-103', '101, 103'),
    ('Hackett', '205-207'): ('205-207', '205, 207'),
    ('Hackett', '303-305'): ('303-305', '303, 305'),
    ('Hackett', '501-505'): ('501-505', '501, 502, 503, 505'),
    ('Halsema', '301-401'): ('301-401', '301, 401'),
    ('Halsema', '501 2'): ('501', ''),
    ('Hamilton', '201-202'): ('201-202', '201, 202'),
    ('Ogilby', '105 and 106'): ('105-106', '105, 106'),
    ('Ogilby', '301 and 305'): ('301-305', '301, 305'),
    ('Ogilby', '307 and 308'): ('307-308', '307, 308'),
    ('Ogilby', '405 and 406'): ('405-406', '405, 406'),
}
INACTIVE = {('Forbes', '305-306'): 'split into 305 and 306 from the Nov 2020 bill'}


def r2(x):
    return None if x is None else round(float(x) + 0.0, 2)


def month_of(word):
    w = word.lower().strip('. ')
    for k, v in TYPO.items():
        if w.startswith(k):
            return MON.index(v) + 1
    return MON.index(w[:3]) + 1 if w[:3] in MON else None


def parse_bill_date(s):
    """Lenient: '2026-12-04', 'January 2, 2019', 'Jan. 3, 2018', 'Febraury 2, 2017'."""
    if not s:
        return None
    s = str(s).strip()
    m = re.match(r'(\d{4})-(\d{2})-(\d{2})', s)
    if m:
        return datetime.date(int(m[1]), int(m[2]), int(m[3]))
    m = re.match(r'([A-Za-z]+)\.?\s+(\d{1,2}),?\s*(\d{4})', s)
    if m and month_of(m[1]):
        try:
            return datetime.date(int(m[3]), month_of(m[1]), int(m[2]))
        except ValueError:
            return None
    return None


def sheet_month(name):
    """('2026', 11) style tuple from a tab name; year may be None ('DECEMBER.')."""
    t = name.lower()
    m = re.search(r'([a-z]{3,})\.?\s*[-_ ]?\s*(\d{4}|\d{2})?(?!\d)', t)
    while m:
        mo = month_of(m[1])
        if mo:
            y = m[2]
            y = (int(y) + 2000 if len(y) == 2 else int(y)) if y else None
            return y, mo
        m = re.search(r'([a-z]{3,})\.?\s*[-_ ]?\s*(\d{4}|\d{2})?(?!\d)', t[m.end():])
        if m:
            t = t  # keep scanning the rest
    return None


def code(y, m):
    return f'{y}-{m:02d}'


def add(c, n):
    y, m = map(int, c.split('-'))
    m += n
    while m > 12:
        y, m = y + 1, m - 12
    while m < 1:
        y, m = y - 1, m + 12
    return code(y, m)


def assign_periods(rows):
    """Give each tab a billing month (the month the bill is dated), walking the tabs in order."""
    prev = None
    for r in rows:
        bd = parse_bill_date(r.get('bill_date'))
        r['_bill_date'] = bd.isoformat() if bd else None
        sm = sheet_month(r['sheet'])
        opts = []
        if sm and sm[0]:
            opts.append(add(code(sm[0], sm[1]), 1))           # tab month + 1
        if bd:
            opts.append(code(bd.year, bd.month))               # bill-date month
        if sm and not sm[0]:
            for y in ([bd.year, bd.year - 1] if bd else []) + ([int(prev[:4]), int(prev[:4]) + 1] if prev else []):
                opts.append(add(code(y, sm[1]), 1))
        exp = add(prev, 1) if prev else None
        pick = None
        if exp and exp in opts:
            pick = exp
        elif prev and any(o > prev for o in opts):
            pick = min(o for o in opts if o > prev)
        elif opts:
            pick = opts[0]
        r['period'] = pick
        r['_period_note'] = None
        if pick and bd and pick != code(bd.year, bd.month) and abs(int(pick[:4]) - bd.year) != 1:
            r['_period_note'] = f'statement is dated {bd.isoformat()} but sits where the {pick} bill belongs; imported as {pick}'
        if pick and (not prev or pick > prev):
            prev = pick
    return rows


def current_of(r):
    """Current charges in the app's sense: utilities + VAT."""
    vat = r2(r.get('vat')) or 0.0
    cc = r.get('current_charges')
    if cc is None:
        parts = [r.get(k) for k in ('electricity_amt', 'water_amt', 'gas_amt')]
        if all(p is None for p in parts):
            return None, vat
        cc = sum(p or 0 for p in parts)
    return r2(r2(cc) + vat), vat


def main(src, out):
    os.makedirs(out, exist_ok=True)
    exc = []
    mapping = []
    accounts = []

    def flag(acct, r, kind, detail):
        exc.append({'building': acct['building'], 'account': acct['unit_no'], 'file': acct['file'],
                    'tab': r['sheet'] if r else '', 'month': (r or {}).get('period', ''), 'issue': kind, 'detail': detail})

    for f in sorted(glob.glob(os.path.join(src, '*.json'))):
        folder, fname = os.path.basename(f)[:-5].split('|', 1)
        rows = json.load(open(f))
        if (folder, fname) in SKIP:
            mapping.append({'folder': folder, 'file': fname, 'action': 'not imported', 'building': '', 'unit_no': '',
                            'covers': '', 'resident': '', 'first_month': '', 'last_month': '', 'statements': len(rows),
                            'nov_2026_total_due': '', 'note': SKIP[(folder, fname)]})
            continue
        common = folder == 'Common Areas'
        building = fname.replace(' Common Areas', '') if common else folder
        unit_no, covers = ('Common areas', '') if common else UNIT_OVERRIDE.get((folder, fname), (fname, ''))
        acct = {'folder': folder, 'file': fname, 'building': building, 'unit_no': unit_no, 'covers': covers,
                'kind': 'common' if common else 'residential', 'active': (folder, fname) not in INACTIVE}
        assign_periods(rows)

        # common areas: from Aug 2026 electricity and water sit on separate tabs; merge per month
        if common:
            merged = collections.OrderedDict()
            for r in rows:
                if not r['period']:
                    continue
                m = merged.setdefault(r['period'], dict(r, _tabs=[]))
                m['_tabs'].append(r['sheet'])
                if m is not r:
                    for k, v in r.items():
                        if k.startswith(('electricity', 'water', 'gas', 'elec_', 'water_', 'gas_')) and v is not None:
                            m[k] = v
            rows = list(merged.values())

        # drop tabs with no month, resolve duplicate months
        by = collections.OrderedDict()
        for i, r in enumerate(rows):
            r['_i'] = i
            if not r['period']:
                flag(acct, r, 'no month', 'could not tell which month this tab is for; left out')
                continue
            by.setdefault(r['period'], []).append(r)
        chosen = []
        periods = list(by)
        for j, p in enumerate(periods):
            cands = [c for c in by[p] if c.get('total_due') is not None] or by[p]
            if len(by[p]) > 1:
                nxt = by[periods[j + 1]][0] if j + 1 < len(periods) else None
                link = [c for c in cands if nxt and nxt.get('prev_balance') is not None and c.get('total_due') is not None
                        and abs(r2(c['total_due']) - r2(nxt['prev_balance'])) < 0.01]
                bad = re.compile(r'prorat|old|draft', re.I)
                pick = (link or [c for c in cands if not bad.search(c['sheet'])] or cands)[-1]
                flag(acct, pick, 'duplicate month',
                     f'tabs {", ".join(repr(c["sheet"]) for c in by[p])} are all for {p}; imported {pick["sheet"]!r}'
                     + (' (its total matches the next bill\'s balance)' if link else ' (the later tab)'))
            else:
                pick = by[p][0]
            if pick.get('_period_note'):
                flag(acct, pick, 'month unclear', pick['_period_note'])
            chosen.append(pick)
        chosen.sort(key=lambda r: r['period'])

        stmts = []
        last = None
        refs = collections.Counter()
        for r in chosen:
            cur, vat = current_of(r)
            td = r2(r.get('total_due'))
            if td is None:
                flag(acct, r, 'no total', 'no "Total amount due" found on this tab; left out')
                continue
            if cur is None:
                cur = 0.0
                flag(acct, r, 'no charges', 'no current charges found; imported with zero charges')
            carried = r2(td - cur)                 # net balance brought in (balance from last bill - payment)
            pb, pp = r2(r.get('prev_balance')), r2(r.get('payment'))
            assumed = False
            if last is None:
                pay = pp if (pp and pb is not None) else 0.0
                other = r2(carried + pay)          # opening balance before the first statement in the file
            else:
                movement = r2(last['total_due'] - carried)
                if pb is None and pp is None:
                    # pre-2020 layout: no balance lines, every bill stood alone, so treat it as paid by the next one
                    pay, assumed = max(0.0, movement), True
                elif pb is not None and abs(pb - last['total_due']) < 0.015:
                    pay = pp or 0.0
                elif pp and abs(pp - movement) < 0.015:
                    pay = pp
                else:
                    # balance line not updated from the last bill (usually a copied tab); keep the net movement
                    pay = 0.0
                other = r2(carried - (last['total_due'] - pay))
            pay, other = r2(pay), r2(other)
            rounding = 0.0
            if last is not None and 0 < abs(other) < 1.0:
                # the sheets carry unrounded totals; fold centavo drift into this bill instead of an adjustment
                rounding, cur, other = other, r2(cur + other), 0.0
            s = {
                'period': r['period'], 'tab': r['sheet'], 'bill_date': r['_bill_date'],
                'name': r.get('name'), 'ref': r.get('ref'),
                'elec_prev': r.get('electricity_prev'), 'elec_curr': r.get('electricity_curr'), 'elec_cons': r.get('electricity_cons'),
                'elec_rate': r.get('elec_rate'), 'elec_amount': r2(r.get('electricity_amt')),
                'water_prev': r.get('water_prev'), 'water_curr': r.get('water_curr'), 'water_cons': r.get('water_cons'),
                'water_rate': r.get('water_rate'), 'water_amount': r2(r.get('water_amt')),
                'gas_prev': r.get('gas_prev'), 'gas_curr': r.get('gas_curr'), 'gas_cons': r.get('gas_cons'),
                'gas_rate': r.get('gas_rate'), 'gas_amount': r2(r.get('gas_amt')),
                'vat': vat, 'current': cur, 'printed_balance': r2(r.get('prev_balance')), 'payment': pay,
                'payment_assumed': assumed, 'other': other, 'rounding': rounding, 'total_due': td, 'due_text': r.get('due_text'),
            }
            # checks
            if last is not None and abs(other) >= 0.01:
                flag(acct, r, 'balance does not follow',
                     f'balance from last bill {pb if pb is not None else "-"} / payment {pp if pp is not None else "-"} on this tab '
                     f'do not follow from last bill\'s total {last["total_due"]:,.2f}; imported the difference '
                     f'of {other:,.2f} as an adjustment so the total due stays {td:,.2f}')
            if last is not None and r['period'] != add(last['period'], 1):
                flag(acct, r, 'gap', f'no statement between {last["period"]} and {r["period"]}')
            for ut in ('elec', 'water', 'gas'):
                pv, cv, cn, rt, am = (s[f'{ut}_prev'], s[f'{ut}_curr'], s[f'{ut}_cons'], s[f'{ut}_rate'], s[f'{ut}_amount'])
                if cn is not None and cn < 0:
                    flag(acct, r, 'negative use', f'{ut} consumption {cn:g}')
                if last is not None and pv is not None and last.get(f'{ut}_curr') is not None and abs(pv - last[f'{ut}_curr']) > 0.005:
                    flag(acct, r, 'reading jump', f'{ut} previous reading {pv:g} but last bill\'s current was {last[f"{ut}_curr"]:g}')
                if cn is not None and rt and am is not None and abs(cn * rt - am) > 1.0:
                    flag(acct, r, 'amount check', f'{ut}: {cn:g} x {rt:g} = {cn * rt:,.2f} but printed {am:,.2f}')
            if s['ref']:
                refs[s['ref']] += 1
            stmts.append(s)
            last = s
        for ref, n in refs.items():
            if n > 1:
                flag(acct, None, 'duplicate ref no', f'ref {ref} used on {n} statements')
        if not stmts:
            continue
        lastname = next((s['name'] for s in reversed(stmts) if s['name']), '')
        acct['resident'] = lastname
        acct['statements'] = stmts
        names = []
        for s in stmts:
            if s['name'] and (not names or names[-1][1] != s['name']):
                names.append((s['period'], s['name']))
        acct['name_history'] = names
        acct['utilities'] = [ut for ut in ('elec', 'water', 'gas')
                             if any(s.get(f'{ut}_curr') is not None or s.get(f'{ut}_amount') for s in stmts[-12:])]
        accounts.append(acct)
        tot = stmts[-1]['total_due'] if stmts[-1]['period'] == '2026-12' else ''
        mapping.append({'folder': folder, 'file': fname, 'action': 'imported' if acct['active'] else 'imported (closed)',
                        'building': building, 'unit_no': unit_no, 'covers': covers, 'resident': lastname,
                        'first_month': stmts[0]['period'], 'last_month': stmts[-1]['period'], 'statements': len(stmts),
                        'nov_2026_total_due': tot,
                        'note': '; '.join(filter(None, [INACTIVE.get((folder, fname)),
                                                        'common areas carry no receivable in the app' if common else '',
                                                        f'{len(names)} different names on file' if len(names) > 1 else '']))})

    # monthly posted rates
    per = collections.defaultdict(lambda: collections.defaultdict(list))
    for a in accounts:
        for s in a['statements']:
            P = per[s['period']]
            for k in ('elec_rate', 'water_rate'):
                if s[k]:
                    P[k].append(round(s[k], 4))
            if s['gas_rate']:
                P['lpg'].append(round(s['gas_rate'] / GAS_K, 2))
            P['vat'].append(12 if s['vat'] else 0)
            if s['bill_date']:
                P['bill'].append(s['bill_date'])
            if s['due_text']:
                d = parse_bill_date(s['due_text'])
                if d:
                    P['due'].append(d.isoformat())
    prows = []
    for p in sorted(per):
        P = per[p]
        mode = lambda v: statistics.mode(v) if v else ''
        prows.append({'period': p, 'elec_rate': mode(P['elec_rate']), 'water_rate': mode(P['water_rate']),
                      'lpg_price': mode(P['lpg']), 'vat_pct': 12 if P['vat'].count(12) * 2 > len(P['vat']) else 0,
                      # only dates that fall in the billing month: some tabs carry a wrong year
                      'bill_date': mode([d for d in P['bill'] if d[:7] == p]) or p + '-05',
                      'due_date': mode([d for d in P['due'] if d[:7] == p]) or p + ('-20' if p >= '2020-03' else '-15'),
                      'statements': len(P['vat'])})

    # signatories as printed on the latest statements (filled into Settings only where blank)
    statement = {'prepared_by': 'ELZINA MARIE COSTALES', 'noted_by': 'KEVIN K. GARCIA'}
    json.dump({'accounts': accounts, 'periods': prows, 'statement': statement}, open(os.path.join(out, 'accounts.json'), 'w'), default=str, indent=1)
    for name, rows in (('mapping.csv', mapping), ('exceptions.csv', exc), ('periods.csv', prows)):
        with open(os.path.join(out, name), 'w', newline='', encoding='utf-8') as fh:
            w = csv.DictWriter(fh, fieldnames=list(rows[0]))
            w.writeheader()
            w.writerows(rows)
    print(f'{len(accounts)} accounts, {sum(len(a["statements"]) for a in accounts)} statements, {len(exc)} exceptions')
    print(collections.Counter(e['issue'] for e in exc).most_common())


if __name__ == '__main__':
    main(sys.argv[1], sys.argv[2])
