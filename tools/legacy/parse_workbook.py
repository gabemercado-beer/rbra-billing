import sys, re, json, openpyxl, datetime
def norm(v): return re.sub(r'\s+',' ',str(v)).strip().lower() if v is not None else ''
def num(v):
    if isinstance(v,(int,float)): return float(v)
    return None
def parse_sheet(ws, wsf):
    cells={}
    for row in ws.iter_rows():
        for c in row:
            if c.value is not None: cells[(c.row,c.column)]=c.value
    def right(r,c,maxd=8):
        for d in range(1,maxd+1):
            v=cells.get((r,c+d))
            if v is not None and num(v) is not None: return num(v)
        return None
    out={'sheet':ws.title}
    # header block: find ELECTRICITY/WATER/GAS label in col H then Current/Previous below
    sect=None
    for (r,c),v in sorted(cells.items()):
        t=norm(v)
        if c>=7:
            if t in('electricity','water','gas'): sect=t; continue
            if t=='current' and sect: out[sect+'_curr']=right(r,c,2)
            if t=='previous' and sect: out[sect+'_prev']=right(r,c,2)
            if t.startswith('rate (electricity)'): out['elec_rate']=right(r,c,2)
            if t.startswith('rate (water)'): out['water_rate']=right(r,c,2)
            if t=='rate gas': out['gas_rate']=right(r,c,2); out['gas_rate_formula']=str(wsf.cell(r,c+1).value)
            if t=='credit': out['credit']=right(r,c,2)
            if t=='rate':
                if 'elec_rate' not in out: out['elec_rate']=right(r,c,2)
                elif 'water_rate' not in out: out['water_rate']=right(r,c,2)
        if c<=2:
            if t.startswith('unit'): out['unit']=str(v).strip()
            if t.startswith('current charges') and 'cons_sect' in out: pass
            if t.endswith('charges') or 'charges:' in t:
                for k in('electricity','water','gas'):
                    if t.startswith(k): out['_cs']=k
            if t.startswith('current charges:') and out.get('_cs'):
                k=out['_cs']; out[k+'_cons']=num(cells.get((r,3))); out[k+'_amt']=right(r,3,5)
                if out[k+'_amt'] is None:  # amount may be on next row (G col)
                    out[k+'_amt']=num(cells.get((r+1,7))) or num(cells.get((r+2,7)))
            if 'balance from last bill' in t: out['prev_balance']=right(r,c,6)
            if 'payment received' in t: out['payment']=right(r,c,6)
            if t.startswith('total amount due'):
                out['total_due']=right(r,c,6); m=re.search(r'due date:?\s*([a-z]+ \d+, ?\d{4})',t); out['due_text']=m.group(1) if m else None
            if t=='12% vat' or t.startswith('12% vat'): out['vat']=right(r,c,6)
            if t=='total' : out['subtotal']=right(r,c,6)
            if t=='current charges': out['current_charges']=right(r,c,6)
            if t.startswith('period covered'): out['period_text']=str(v)
        if c==1 and isinstance(v,datetime.datetime) and 'bill_date' not in out: out['bill_date']=v.date().isoformat()
        if c==1 and r<12 and isinstance(v,str) and re.search(r'\d{4}$',v.strip()) and 'bill_date' not in out and 'statement' not in t: out['bill_date']=v.strip()
        if c==1 and r<12 and isinstance(v,str) and not t.startswith(('unit','billing')) and 'hall' not in t and 'bill_date' in out and 'name' not in out and not re.search(r'\d{4}$',v.strip()): out['name']=str(v).strip()
        if c==1 and 'hall' in t and 'residences' in t: out['building']=str(v).split(',')[0].strip()
        if 'ref. no' in t: out['ref']=re.sub(r'[^0-9]','',str(v)) or None
    out.pop('_cs',None)
    return out
p=sys.argv[1]
wb=openpyxl.load_workbook(p,data_only=True); wbf=openpyxl.load_workbook(p)
rows=[parse_sheet(wb[n],wbf[n]) for n in wb.sheetnames]
json.dump(rows,sys.stdout,default=str)
