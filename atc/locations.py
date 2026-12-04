import re
from pathlib import Path
from .parser import iter_blocks, parse_block
from .code_utils import normalize_drug_code

HEADER_ALIASES={
    'code': {'수가코드','보험수가코드','보험코드','보험/식별코드','보험식별코드','식별코드','내부코드','edi','edi코드','edi_code','코드'},
    'location': {'위치','약위치','약 위치','보관위치','보관 위치'},
    'dose': {'복용량','수량','1회량','용량','알수','알 수'},
    'name': {'약품명','약이름','약 이름','품목명'},
    'note': {'비고','메모','note'},
    'cassette': {'카세트','카세트번호','카세트 번호'}
}


def norm_header(v):
    return re.sub(r'[\s_\-]+','',str(v or '').strip().lower())


def norm_code(v):
    return normalize_drug_code(v)


def _find_header(ws, max_rows=120):
    """시트 첫 줄 고정이 아니라 '수가코드'와 '위치'가 있는 행을 찾아 헤더로 사용한다."""
    best=None
    alias_norm={k:{norm_header(x) for x in vals} for k,vals in HEADER_ALIASES.items()}
    for rno,row in enumerate(ws.iter_rows(min_row=1,max_row=min(ws.max_row,max_rows),values_only=True),1):
        mapped={}; score=0
        for idx,val in enumerate(row):
            h=norm_header(val)
            if not h: continue
            for key,aliases in alias_norm.items():
                if h in aliases and key not in mapped:
                    mapped[key]=idx
                    if key=='code': score += 10 if h==norm_header('수가코드') else 6
                    elif key=='location': score += 10 if h==norm_header('위치') else 6
                    else: score += 1
                    break
        if 'code' in mapped and 'location' in mapped:
            candidate=(score,-rno,rno,mapped)
            if best is None or candidate>best: best=candidate
    return (best[2],best[3]) if best else (None,{})


def _cell(row,idx):
    return row[idx] if idx is not None and idx < len(row) else None


def import_location_excel(path, db, update_existing=False):
    """약위치 Excel을 추가 가져오기한다.

    기본값은 기존 위치 규칙을 보존하고 신규 보험/식별코드+복용량만 추가한다.
    따라서 같은 Excel을 다시 가져오거나, 기존 목록이 포함된 새 Excel을 가져와도
    웹/관리자에서 수동 수정한 위치를 덮어쓰지 않는다.
    """
    try:
        from openpyxl import load_workbook
    except Exception as e:
        raise RuntimeError('Excel 가져오기에 openpyxl이 필요합니다. requirements.txt를 설치해 주세요.') from e
    wb=load_workbook(path, data_only=True, read_only=True)
    imported=0; skipped=0; sheets=[]; headers=[]; groups={}; cassette_updates={}
    for ws in wb.worksheets:
        header_row,mapped=_find_header(ws)
        if not header_row: continue
        sheets.append(ws.title); headers.append(f'{ws.title}:{header_row}행')
        for row in ws.iter_rows(min_row=header_row+1,values_only=True):
            code=norm_code(_cell(row,mapped.get('code')))
            raw_loc=_cell(row,mapped.get('location'))
            location=str(raw_loc if raw_loc is not None else '').strip()
            if not code or not location:
                if any(v not in (None,'') for v in row): skipped+=1
                continue
            dose=_cell(row,mapped.get('dose')) if 'dose' in mapped else '1'
            dose=str(dose or '1').strip().replace('알','').strip() or '1'
            if dose in ('*','기본','전체'): dose='1'
            name=str(_cell(row,mapped.get('name')) or '').strip() if 'name' in mapped else ''
            note=str(_cell(row,mapped.get('note')) or '').strip() if 'note' in mapped else ''
            key=(code,dose)
            g=groups.setdefault(key,{'name':name,'note':note,'locations':[]})
            if name: g['name']=name
            if note: g['note']=note
            for loc in re.split(r'[\n;]+',location):
                loc=loc.strip()
                if loc and loc not in g['locations']: g['locations'].append(loc)
            if 'cassette' in mapped:
                cassette=str(_cell(row,mapped.get('cassette')) or '').strip()
                if cassette and cassette!='0': cassette_updates[code]=(name,cassette)
            imported+=1
    if not sheets:
        raise ValueError('Excel 안에서 “보험/식별코드(또는 수가코드)”와 “위치” 열을 찾지 못했습니다. 두 제목이 같은 행에 있으면 위치는 어느 행에 있어도 자동으로 찾습니다.')

    added_rules=0; existing_skipped=0; added_codes=set()
    # 한 파일 안의 같은 보험코드/복용량 여러 행을 먼저 합쳐 한 규칙으로 저장한다.
    for (code,dose),g in groups.items():
        old = db.location_rule_get(code, dose)
        if old and not update_existing:
            existing_skipped += 1
            continue
        # 입력 Excel에 상품명 열이 없어도 약품 DB에 등록된 상품명을 자동 연결한다.
        name = g['name']
        if not name:
            master = db.drug_master_get(code) or {}
            name = str(master.get('product_name') or master.get('display_name') or '').strip()
        db.set_location(code,dose,name,'\n'.join(g['locations']),g['note'],'EXCEL',merge=False)
        added_rules += 1
        added_codes.add(code)

    # 신규로 위치 규칙이 추가된 코드만 Excel의 카세트 값도 반영한다.
    # 기존 코드의 수동 카세트/로그값은 추가 가져오기로 덮어쓰지 않는다.
    for code,(name,cassette) in cassette_updates.items():
        if update_existing or code in added_codes:
            if not name:
                master = db.drug_master_get(code) or {}
                name = str(master.get('product_name') or master.get('display_name') or '').strip()
            db.set_manual_cassette(code,name,cassette)
    return {
        'imported':imported,'rules':len(groups),'added_rules':added_rules,
        'existing_skipped':existing_skipped,'skipped':skipped,'sheets':sheets,'headers':headers
    }


def export_location_excel(path, db):
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill, Alignment
    except Exception as e:
        raise RuntimeError('Excel 내보내기에 openpyxl이 필요합니다. requirements.txt를 설치해 주세요.') from e
    wb=Workbook(); ws=wb.active; ws.title='약위치DB'
    headers=['보험/식별코드','약품명','복용량','위치','비고','카세트수동값','카세트로그값','위치출처','업데이트일']
    ws.append(headers)
    for cell in ws[1]:
        cell.font=Font(bold=True); cell.fill=PatternFill('solid',fgColor='D9EAF7'); cell.alignment=Alignment(horizontal='center')
    for r in db.location_rules_for_export():
        locations=db.split_locations(r.get('location','')) or ['']
        for loc in locations:
            ws.append([r.get('external_code') or r.get('code',''),r.get('drug_name',''),r.get('dose_key','1'),loc,r.get('note',''),
                       r.get('manual_cassette',''),r.get('observed_cassette',''),r.get('source',''),r.get('updated_at','')])
    widths=[14,30,10,32,28,16,16,12,20]
    for i,w in enumerate(widths,1): ws.column_dimensions[chr(64+i)].width=w
    ws.freeze_panes='A2'; ws.auto_filter.ref=ws.dimensions
    wb.save(path)
    return {'rows':max(ws.max_row-1,0),'path':str(path)}


def scan_logs_for_locations(locator, db, progress=None, start_date=None, end_date=None):
    logs = locator.logs_between(start_date,end_date) if start_date is not None and end_date is not None else locator.all_logs()
    meds=0
    for i,p in enumerate(logs,1):
        try:
            for txt in iter_blocks(p.read_bytes()):
                o=parse_block(txt)
                if not o: continue
                seen=o.get('transferred_at','')
                for g in o.get('groups',[]):
                    for m in g.get('meds',[]):
                        code=norm_code(m.get('code','')); name=m.get('name','')
                        if not code: continue
                        db.remember_drug(code,name,str(p))
                        db.remember_dose(code,name,m.get('qty',''),str(p),seen)
                        db.observe_cassette(code,name,m.get('cassette',''),seen)
                        meds+=1
        except Exception:
            pass
        if progress: progress(i,len(logs),meds,str(p))
    return {'logs':len(logs),'med_rows':meds}
