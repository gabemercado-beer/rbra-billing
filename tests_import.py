"""Check the old-spreadsheet importer on a small made-up history. Run:  python tests_import.py"""
import json, os, shutil, subprocess, sys, tempfile
here = os.path.dirname(os.path.abspath(__file__))
tmp = tempfile.mkdtemp()
os.environ['RBRA_DATA_DIR'] = tmp
sys.path.insert(0, here)

def stmt(period, cur, total, pb=None, pay=None, **kw):
    s = dict(period=period, tab=period, bill_date=period + '-05', name='TEST RESIDENT', ref=None,
             elec_prev=None, elec_curr=None, elec_cons=None, elec_rate=None, elec_amount=None,
             water_prev=None, water_curr=None, water_cons=None, water_rate=None, water_amount=None,
             gas_prev=None, gas_curr=None, gas_cons=None, gas_rate=None, gas_amount=None,
             vat=0, current=cur, printed_balance=pb, payment=pay or 0, payment_assumed=False, other=0,
             rounding=0, total_due=total, due_text=None)
    s.update(kw)
    return s

# account A: opening balance 500, pays 300, then a 50 unexplained difference
a = [stmt('2026-10', 1000, 1500, pb=500, pay=0, other=500, ref='000001', elec_prev=0, elec_curr=100, elec_cons=100, elec_rate=10, elec_amount=1000),
     stmt('2026-11', 800, 2000, pb=1500, pay=300, ref='000002', elec_prev=100, elec_curr=180, elec_cons=80, elec_rate=10, elec_amount=800),
     stmt('2026-12', 900, 2950, pb=2000, pay=0, other=50, ref='000003', elec_prev=180, elec_curr=270, elec_cons=90, elec_rate=10, elec_amount=900)]
data = {'accounts': [
    {'folder': 'X', 'file': '101', 'building': 'Hamilton', 'unit_no': '101', 'covers': '', 'kind': 'residential',
     'active': True, 'resident': 'TEST RESIDENT', 'name_history': [['2026-10', 'TEST RESIDENT']], 'utilities': ['elec'], 'statements': a},
    {'folder': 'Common Areas', 'file': 'Hamilton Common Areas', 'building': 'Hamilton', 'unit_no': 'Common areas', 'covers': '',
     'kind': 'common', 'active': True, 'resident': 'ASSOC', 'name_history': [], 'utilities': ['elec'],
     'statements': [stmt('2026-12', 400, 900, elec_prev=0, elec_curr=40, elec_cons=40, elec_amount=400)]}],
    'periods': [dict(period=p, elec_rate=10, water_rate=37, lpg_price=145, vat_pct=0, bill_date=p + '-05',
                     due_date=p + '-20', statements=1) for p in ('2026-10', '2026-11', '2026-12')],
    'statement': {'prepared_by': 'TEST PREPARER'}}
path = os.path.join(tmp, 'accounts.json')
json.dump(data, open(path, 'w'))
script = os.path.join(here, 'tools', 'legacy', 'import_legacy.py')
run = lambda *x: subprocess.run([sys.executable, script, path, *x], capture_output=True, text=True, env=os.environ)
r = run(); assert r.returncode == 0, r.stderr
r = run(); assert r.returncode != 0 and 'already imported' in (r.stderr + r.stdout)
r = run('--replace'); assert r.returncode == 0, r.stderr

import db, billing
con = db.connect()
u = con.execute("SELECT * FROM units WHERE building='Hamilton' AND unit_no='101'").fetchone()
assert billing.balance(con, u['id']) == 2950, billing.balance(con, u['id'])
assert con.execute("SELECT COUNT(*) FROM periods WHERE imported=1 AND status='finalized'").fetchone()[0] == 3
assert con.execute("SELECT SUM(amount) FROM payments WHERE unit_id=?", (u['id'],)).fetchone()[0] == 300
assert sorted(r[0] for r in con.execute("SELECT amount FROM adjustments WHERE unit_id=?", (u['id'],))) == [50, 500]
cu = con.execute("SELECT * FROM units WHERE building='Common Areas' AND unit_no='Hamilton'").fetchone()
assert cu['kind'] == 'common' and billing.balance(con, cu['id']) == 0
assert con.execute("SELECT value FROM settings WHERE key='prepared_by'").fetchone()[0] == 'TEST PREPARER'
# the next month bills on top of the imported balance and continues the ref sequence
p = con.execute("INSERT INTO periods(code, bill_date, due_date, elec_rate, water_rate, lpg_price) VALUES ('2027-01','2027-01-05','2027-01-20',11.5,37,145)").lastrowid
prev = billing.previous_value(con, u, 'elec', con.execute("SELECT * FROM periods WHERE id=?", (p,)).fetchone())
assert prev == 270, prev
con.execute("INSERT INTO readings(period_id, unit_id, utility, prev_value, curr_value, consumption) VALUES (?,?,?,?,?,?)", (p, u['id'], 'elec', 270, 370, 100))
con.commit()
billing.compute_period(con, p)
b = con.execute("SELECT * FROM bills WHERE period_id=? AND unit_id=?", (p, u['id'])).fetchone()
assert (b['prev_balance'], b['current_charges'], b['total_due'], b['ref_no']) == (2950, 1150, 4100, '000004'), dict(b)
con.close()
print('IMPORT OK')

# the same import from Settings, by upload
tmp2 = tempfile.mkdtemp()
os.environ['RBRA_DATA_DIR'] = tmp2
r = subprocess.run([sys.executable, '-c', f'''
import io, json, os, sys
sys.path.insert(0, {here!r})
import app as A, db
from werkzeug.security import generate_password_hash
db.init_db(); con = db.connect()
con.execute("INSERT INTO users(username, full_name, pw_hash, role) VALUES ('admin','A',?, 'admin')", (generate_password_hash('admin12345'),)); con.commit()
c = A.app.test_client()
c.post('/login', data={{'username': 'admin', 'password': 'admin12345'}})
data = open({path!r}, 'rb').read()
r = c.post('/import-history', data={{'file': (io.BytesIO(data), 'accounts.json')}}, content_type='multipart/form-data', follow_redirects=True)
assert b'Old history imported' in r.data, r.data[-1500:]
r = c.post('/import-history', data={{'file': (io.BytesIO(data), 'accounts.json')}}, content_type='multipart/form-data', follow_redirects=True)
assert b'already imported' in r.data
r = c.post('/import-history', data={{'file': (io.BytesIO(b'not json'), 'x.json')}}, content_type='multipart/form-data', follow_redirects=True)
assert b'could not be read' in r.data
assert b'Imported: 3 months' in c.get('/settings').data
print('UPLOAD OK')
'''], capture_output=True, text=True, env=os.environ)
assert r.returncode == 0 and 'UPLOAD OK' in r.stdout, r.stdout + r.stderr
shutil.rmtree(tmp2)
shutil.rmtree(tmp)
print('UPLOAD IMPORT OK')
