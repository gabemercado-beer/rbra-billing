"""End-to-end check. Run:  RBRA_DATA_DIR=data-test python seed_demo.py && RBRA_DATA_DIR=data-test python tests_e2e.py"""
import os, re, io, sys
os.environ['RBRA_DATA_DIR']=os.environ.get('RBRA_DATA_DIR','data-test')
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import app as A
c = A.app.test_client()
def ok(r, what):
    assert r.status_code in (200,302), (what, r.status_code, r.data[:500])
    return r
ok(c.post('/login', data={'username':'admin','password':'admin123'}), 'login')
for url in ['/', '/units', '/units/1', '/units/new', '/periods', '/periods/1', '/periods/2', '/periods/2/readings?utility=elec',
            '/periods/1/readings?utility=water', '/read', '/read?utility=gas&building=Ogilby', '/periods/1/bills', '/bills/1',
            '/periods/1/print?skip_common=1', '/payments', '/payments/new', '/reports', '/settings', '/units/import',
            '/units/template.csv', '/connect', '/healthz', '/export/bills.csv', '/export/balances.csv', '/export/readings.csv?period=1', '/account']:
    r = c.get(url); assert r.status_code == 200, (url, r.status_code, r.data[-800:])
print('all pages 200')
# missing readings in period 2: compute should warn
r = ok(c.post('/periods/2/compute', follow_redirects=True), 'compute')
assert b'missing readings' in r.data, 'expected missing warning'
# capture a reading via mobile form w/ photo
import db, billing
con = db.connect()
u = con.execute("select * from units where building='Ogilby' and unit_no='501'").fetchone()
p = con.execute("select * from periods where id=2").fetchone()
prev = billing.previous_value(con, u, 'elec', p)
png = b'\xff\xd8\xff\xe0' + b'0'*100
r = ok(c.post('/read', data={'period':'2','utility':'elec','unit_id':str(u['id']),'value':str(prev+200),'prev':str(prev),
        'ocr_value':str(prev+200),'ocr_source':'ocr','photo':(io.BytesIO(png),'m.jpg')}, content_type='multipart/form-data', follow_redirects=True), 'capture')
assert b'Saved Ogilby-501' in r.data, r.data[:2000]
rd = con.execute("select * from readings where period_id=2 and unit_id=? and utility='elec'", (u['id'],)).fetchone()
assert rd['consumption']==200 and rd['photo'], dict(rd)
assert c.get('/photos/'+rd['photo']).status_code==200
# grid entry for remaining
_, rows = None, None
with A.app.test_request_context():
    pass
form = {}
for ut in ('elec','water','gas'):
    data = {}
    for uu in con.execute(f"select * from units where active=1 and coalesce({ut}_meter,'')!=''"):
        ex = con.execute("select * from readings where period_id=2 and unit_id=? and utility=?", (uu['id'],ut)).fetchone()
        if ex: continue
        pv = billing.previous_value(con, uu, ut, p)
        data[f'prev_{uu["id"]}'] = str(pv); data[f'curr_{uu["id"]}'] = str(pv + 10)
    if data:
        ok(c.post(f'/periods/2/readings?utility={ut}', data=data), 'grid')
r = ok(c.post('/periods/2/compute', follow_redirects=True), 'compute2')
assert b'missing readings' not in r.data
# totals check prorate
t = con.execute("select sum(elec_amount) e, sum(water_amount) w, sum(gas_amount) g from bills where period_id=2").fetchone()
print('period2 totals', dict(t))
assert abs(t['e']-398500) < 2 and abs(t['w']-58000) < 2 and abs(t['g']-41000) < 2
# prev balances carried
pb = con.execute("select count(*) from bills where period_id=2 and prev_balance>0").fetchone()[0]
print('units with previous balance', pb)
# penalty: enable 10% elec and recompute
ok(c.post('/settings', data={'s_penalty_rate':'10','s_penalty_basis':'elec','s_penalty_grace_days':'0'}), 'settings')
ok(c.post('/periods/2/compute'), 'compute3')
pen = con.execute("select count(*), sum(penalty) from bills where period_id=2 and penalty>0").fetchone()
print('penalties', pen[:])
assert pen[0] == pb
# finalize
r = ok(c.post('/periods/2/finalize', follow_redirects=True), 'finalize')
assert b'finalized' in r.data
assert con.execute("select status from periods where id=2").fetchone()[0]=='finalized'
# locked: capture rejected
r = c.post('/read', data={'period':'2','utility':'elec','unit_id':str(u['id']),'value':'1'}, follow_redirects=True)
assert b'finalized' in r.data
# payment
bal = billing.balance(con, u['id'])
r = ok(c.post('/payments/new', data={'unit_id':str(u['id']),'amount':str(bal),'method':'Cash','then':'receipt'}, follow_redirects=True), 'pay')
assert b'PAYMENT RECEIPT' in r.data
assert abs(billing.balance(con, u['id'])) < 0.01
# reports aging
r = ok(c.get('/reports'), 'reports'); assert b'Receivables aging' in r.data
# backup
r = c.get('/backup'); assert r.status_code==200 and r.data[:2]==b'PK'
# new period & import
r = ok(c.post('/periods/new', data={'code':'2027-03','reading_date':'2027-02-26','bill_date':'2027-03-05','due_date':'2027-03-20'}, follow_redirects=True),'newp')
csvdata = "building,unit_no,kind,resident_name,elec_meter,water_meter,gas_meter,elec_initial\nPrime Bishop,101,residential,New Owner,E-PB101,W-PB101,G-PB101,100\nHamilton,101,,Changed Name,,,,\nNew Tower,1,,X,E-NT1,,,0\n"
r = ok(c.post('/units/import', data={'file':(io.BytesIO(csvdata.encode()),'u.csv')}, content_type='multipart/form-data', follow_redirects=True),'import')
assert b'2 added, 1 updated' in r.data and b'New Tower' in r.data, r.data[:3000]
assert con.execute("select resident_name from units where building='Hamilton' and unit_no='101'").fetchone()[0]=='Changed Name'
assert con.execute("select elec_meter from units where building='Hamilton' and unit_no='101'").fetchone()[0]=='E-HAM101'
# reader role restrictions
c2 = A.app.test_client(); ok(c2.post('/login', data={'username':'reader','password':'reader123'}),'login2')
assert c2.get('/read').status_code==200 and c2.get('/payments').status_code==403 and c2.get('/settings').status_code==403
# photos on unit record
assert con.execute("select count(*) from photos where unit_id=?", (u['id'],)).fetchone()[0] == 1
r = ok(c.post(f"/units/{u['id']}/photos", data={'utility':'water','caption':'leak','photo':[(io.BytesIO(png),'a.jpg'),(io.BytesIO(png),'b.jpg')]}, content_type='multipart/form-data', follow_redirects=True), 'upload')
assert b'2 photo(s) added' in r.data and r.data.count(b'class="ph"') == 3, r.data[-3000:]
# building ordering: route follows configured order (Hamilton first, Common Areas last)
r = c.get('/units'); i1 = r.data.find(b'<b>Hamilton</b>'); i2 = r.data.find(b'<b>Ogilby</b>'); i3 = r.data.find(b'<b>Common Areas</b>')
assert 0 < i1 < i2 < i3, (i1, i2, i3)
# rename building propagates
bid = con.execute("select id from buildings where name='Hackett'").fetchone()[0]
form = {'bid': [str(bid)], f'name_{bid}': 'Hackett Hall', f'order_{bid}': '20'}
ok(c.post('/buildings', data=form), 'rename')
assert con.execute("select count(*) from units where building='Hackett Hall'").fetchone()[0] == 25
for url in ['/periods/2', '/periods/2/bills?building=Ogilby', '/reports?building=Forbes', '/settings', f"/units/{u['id']}", '/units/new?building=Common%20Areas']:
    assert c.get(url).status_code == 200, url
# posted monthly rates + LPG formula + VAT (the old spreadsheet method)
pid3 = con.execute("select id from periods where code='2027-03'").fetchone()[0]
ok(c.post('/settings', data={'s_elec_mode':'posted','s_water_mode':'posted','s_gas_mode':'posted','s_penalty_rate':'0'}), 'posted mode')
ok(c.post(f'/periods/{pid3}/rates', data={'elec_rate':'11.5','water_rate':'37','lpg_price':'145','vat_pct':'12'}), 'rates')
for ut in ('elec','water','gas'):
    data = {}
    p3 = con.execute("select * from periods where id=?", (pid3,)).fetchone()
    for uu in con.execute(f"select * from units where active=1 and coalesce({ut}_meter,'')!=''"):
        pv = billing.previous_value(con, uu, ut, p3)
        data[f'prev_{uu["id"]}'] = str(pv); data[f'curr_{uu["id"]}'] = str(pv + 2)
    ok(c.post(f'/periods/{pid3}/readings?utility={ut}', data=data), 'grid3')
r = ok(c.post(f'/periods/{pid3}/compute', follow_redirects=True), 'compute posted')
b = con.execute("""select b.* from bills b join units u on u.id=b.unit_id where b.period_id=? and u.kind='residential'
                   and u.elec_meter!='' and u.water_meter!='' and u.gas_meter!='' limit 1""", (pid3,)).fetchone()
gas_rate = 2.2774 * 2.3609 * 145
assert abs(b['elec_amount'] - 23.0) < .01 and abs(b['water_amount'] - 74.0) < .01, dict(b)
assert abs(b['gas_amount'] - round(2 * gas_rate, 2)) < .01, dict(b)
assert abs(b['vat_amount'] - round((23 + 74 + round(2 * gas_rate, 2)) * .12, 2)) < .02, dict(b)
assert b['ref_no'] and len(b['ref_no']) == 6
r = ok(c.get(f"/bills/{b['id']}"), 'statement'); assert b'BILLING STATEMENT' in r.data and b'12% VAT' in r.data and b'Balance from last bill' in r.data
# new month copies the posted rates
ok(c.post('/periods/new', data={'code':'2027-04','reading_date':'2027-03-26','bill_date':'2027-04-05','due_date':'2027-04-20'}), 'newp4')
p4 = con.execute("select * from periods where code='2027-04'").fetchone()
assert p4['elec_rate'] == 11.5 and p4['lpg_price'] == 145 and p4['vat_pct'] == 12, dict(p4)
# login lockout after repeated failures
c3 = A.app.test_client()
for i in range(5):
    c3.post('/login', data={'username':'reader','password':'wrong'})
r = c3.post('/login', data={'username':'reader','password':'reader123'})
assert r.status_code == 429, r.status_code
con.execute("delete from login_failures"); con.commit()
print('E2E OK')
