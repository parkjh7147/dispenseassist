import re, time
from urllib.parse import quote
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from .code_utils import normalize_drug_code

USAGE_KEYS=[('B','아침'),('L','점심'),('D','저녁'),('N','취침전')]
TIME_FIELD_MAP=[('B',6),('L',7),('D',8),('N',9)]

def fmt_qty(v):
    try:
        d=Decimal(v); return str(int(d)) if d==d.to_integral() else format(d.normalize(),'f')
    except (InvalidOperation,ValueError): return v

def positive(v):
    try:return Decimal(v)>0
    except:return False

def split_fields(line): return line.strip('\r\n').split('|')

@dataclass
class Drug: name:str; code:str; cassette:str; days:str; doses:dict

def image_url_for(code):
    code=normalize_drug_code(code)
    return f'/images/by-code/{quote(code, safe="")}' if code else None

def parse_block(block_text):
    lines=[x.strip() for x in block_text.splitlines() if x.strip()]
    device=None; h=None; ds=[]; ps=[]
    for line in lines:
        if re.fullmatch(r'\|ATDPS\d+\|',line): device=line.strip('|')
        elif line.startswith('|H|'): h=split_fields(line)
        elif line.startswith('|D|'): ds.append(split_fields(line))
        elif line.startswith('|P|'): ps.append(split_fields(line))
    if not h or len(h)<12:return None
    m=re.search(r'\[Date/Time\]\s*:\s*(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2})(?::(\d{2}))?',block_text)
    transferred=f'{m.group(1)} {m.group(2)}:{m.group(3) or "00"}' if m else time.strftime('%Y-%m-%d %H:%M:%S')
    flag=h[7] if len(h)>7 else ''; mode='연속' if flag=='0' else ('표준' if flag=='1' else f'미확인({flag})')
    labels={p[3]:p[4] for p in ps if len(p)>4 and p[3] in {'B','L','D','N'}}
    drugs=[]
    for d in ds:
        if len(d)<19: continue
        drugs.append(Drug(d[5],d[18],d[4],d[3],{k:(d[i] if len(d)>i else '0') for k,i in TIME_FIELD_MAP}))
    groups=[]
    for key,default in USAGE_KEYS:
        meds=[]
        for drug in drugs:
            q=drug.doses.get(key,'0')
            if positive(q): meds.append({'name':drug.name,'qty':fmt_qty(q),'code':drug.code,'cassette':drug.cassette,'image_url':image_url_for(drug.code)})
        if meds: groups.append({'key':key,'label':labels.get(key,default),'meds':meds})
    return {'device':device or '','job_no':h[2],'patient':h[3],'mode':mode,'mode_flag':flag,'date':h[11] if len(h)>11 else '',
            'days':drugs[0].days if drugs else '','groups':groups,'drug_count':len(drugs),'transferred_at':transferred}

def iter_blocks(data:bytes):
    marker=b'|END|'; pos=0
    while True:
        idx=data.find(marker,pos)
        if idx<0: break
        chunk=data[pos:idx+len(marker)]; pos=idx+len(marker)
        txt=chunk.decode('cp949',errors='replace')
        if 'Transferred PAM-Pro ==> ATDPS' in txt and '|H|' in txt and '|D|' in txt: yield txt
