import csv
import re
import time
from pathlib import Path

from .api import hira_effect, mfds_permit
from .code_utils import normalize_drug_code, normalize_edi_code


ALIASES = {
    'code': {'수가코드','보험코드','보험수가코드','보험/식별코드','보험식별코드','식별코드','내부코드','edi','edi코드','edi_code','급여코드'},
    'product_name': {'상품명','약품명','제품명','품목명','약이름'},
    'display_name': {'자리명','진열명','약자리명','표시명'},
    'company': {'회사','회사명','제조사','제조업체','업체명'},
    'ingredient_name': {'성분명','주성분명','성분'},
    'location': {'위치','약위치','약 위치','보관위치'},
    'noncovered': {'비급여','비급여여부','비급여 여부','급여구분'},
    'noncovered_price': {'비급여가','비급여가격','비급여 가격','비급여단가'},
    'main_ingredient_code': {'주성분코드','주성분 코드','성분코드'},
    'note': {'비고','메모','note'},
    'atc_code': {'atc','atc코드','atc code'},
    'etc_otc_code': {'전문일반','전문/일반','전문일반구분'},
    'efficacy': {'효능효과','효능·효과','적응증'},
    'dosage': {'용법용량','용법·용량'},
    'precautions': {'주의사항','사용상의주의사항'},
    'storage_method': {'저장방법','보관방법'},
    'valid_term': {'유효기간'},
    'permit_status': {'허가상태','취소상태'},
    'chart': {'성상'},
    'drug_effect_code': {'약효분류번호','약효코드'},
    'drug_effect_name': {'약효','약효분류','약효분류명'},
    'dosage_form': {'제형','제형구분명'},
    'administration_route': {'투여경로','투여경로명'},
    'image_search_name': {'이미지검색명','이미지 검색명'},
    'reference_edi_code': {'참조edi','참조 edi','공식edi','공식 edi'},
}


def nh(v):
    return re.sub(r'[\s_\-()/]+', '', str(v or '').strip().lower())


def code(v):
    return normalize_drug_code(v)


def edi_code(v):
    return normalize_edi_code(v)


def find_header(rows, max_rows=150):
    an = {k:{nh(x) for x in vals} for k, vals in ALIASES.items()}; best = None
    for rno, row in enumerate(rows[:max_rows], 1):
        mapped = {}; score = 0
        for i, v in enumerate(row):
            h = nh(v)
            if not h: continue
            for k, als in an.items():
                if h in als and k not in mapped:
                    mapped[k] = i; score += 10 if k == 'code' else (6 if k == 'product_name' else 1); break
        if 'code' in mapped:
            cand = (score, -rno, rno, mapped)
            if best is None or cand > best: best = cand
    return (best[2], best[3]) if best else (None,{})


def _v(row, idx):
    return row[idx] if idx is not None and idx < len(row) else None


def _import_rows(rows, db, source_name=''):
    """약 DB Excel/CSV는 보험/식별코드 + 상품명만 가져온다.

    운영 규칙:
    - 처음 보는 코드는 신규 추가
    - 이미 등록된 코드는 기존 DB를 그대로 유지
    - 단, 기존 상품명이 비어 있고 Excel 상품명이 있으면 상품명만 보완
    - Excel의 다른 열(위치/회사/성분 등)은 약 DB 가져오기에서 반영하지 않음
    """
    header, m = find_header(rows)
    if not header:
        return {'added':0,'filled':0,'kept':0,'skipped':0,'header':None}

    added = filled = kept = skipped = 0
    for row in rows[header:]:
        c = code(_v(row, m.get('code')))
        name = str(_v(row, m.get('product_name')) or '').strip() if 'product_name' in m else ''

        if not c:
            if any(x not in (None, '') for x in row):
                skipped += 1
            continue

        old = db.drug_master_get(c)
        if old:
            if not str(old.get('product_name') or '').strip() and name:
                db.drug_master_upsert(c, {'product_name': name}, source='EXCEL', overwrite=False)
                filled += 1
            else:
                kept += 1
            continue

        if not name:
            # 신규 약은 수가코드와 약품명이 모두 있어야 등록한다.
            skipped += 1
            continue

        db.drug_master_upsert(c, {'product_name': name}, source='EXCEL', overwrite=False)
        added += 1

    return {'added':added,'filled':filled,'kept':kept,'skipped':skipped,'header':header}

def import_drug_file(path, db):
    p = Path(path); ext = p.suffix.lower()
    totals = {'added':0,'filled':0,'kept':0,'skipped':0}
    details = []

    def add_result(r, label):
        for k in totals:
            totals[k] += int(r.get(k, 0) or 0)
        if r.get('header'):
            details.append(f'{label} {r["header"]}행')

    if ext == '.csv':
        raw = p.read_bytes(); text = None
        for enc in ('utf-8-sig','cp949','euc-kr'):
            try: text = raw.decode(enc); break
            except Exception: pass
        if text is None: raise ValueError('CSV 문자 인코딩을 읽지 못했습니다.')
        rows = list(csv.reader(text.splitlines()))
        r = _import_rows(rows, db, p.name)
        add_result(r, 'CSV')
    else:
        if ext not in ('.xlsx','.xlsm'):
            raise ValueError('XLSX/XLSM/CSV 파일을 사용해 주세요.')
        from openpyxl import load_workbook
        wb = load_workbook(p, data_only=True, read_only=True)
        sheets = [wb['개정']] if '개정' in wb.sheetnames else list(wb.worksheets)
        for ws in sheets:
            rows = [tuple(r) for r in ws.iter_rows(values_only=True)]
            r = _import_rows(rows, db, ws.title)
            add_result(r, ws.title)

    if not details:
        raise ValueError('보험/식별코드(또는 보험코드/수가코드) 열을 찾지 못했습니다.')

    # 기존 호출부 호환용 imported는 실제 신규 추가 수만 의미한다.
    return {**totals, 'imported':totals['added'], 'details':details}

def export_drug_excel(path, db):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter
    wb = Workbook(); ws = wb.active; ws.title = '약DB'
    headers = ['보험/식별코드','상품명','자리명','회사','성분명','위치','비급여 유무','비급여가','주성분코드','약효분류번호','약효분류명','제형','투여경로','ATC코드','전문/일반','효능효과','용법용량','주의사항','저장방법','유효기간','허가상태','성상','MFDS ITEM_SEQ','참조 공식 EDI','이미지검색명','비고','DB 상태','출처','최근수정']
    ws.append(headers)
    for c in ws[1]:
        c.font = Font(bold=True); c.fill = PatternFill('solid', fgColor='D9EAF7'); c.alignment = Alignment(horizontal='center')
    for r in db.drug_master_list():
        loc = db.resolve_location(r['code'],'1').get('location','')
        ws.append([r.get('external_code') or r['code'],r.get('product_name',''),r.get('display_name',''),r.get('company',''),r.get('ingredient_name',''),loc,r.get('noncovered',''),r.get('noncovered_price',''),r.get('main_ingredient_code',''),r.get('drug_effect_code',''),r.get('drug_effect_name',''),r.get('dosage_form',''),r.get('administration_route',''),r.get('atc_code',''),r.get('etc_otc_code',''),r.get('efficacy',''),r.get('dosage',''),r.get('precautions',''),r.get('storage_method',''),r.get('valid_term',''),r.get('permit_status',''),r.get('chart',''),r.get('item_seq',''),r.get('reference_edi_code',''),r.get('image_search_name',''),r.get('note',''),r.get('match_status',''),r.get('source',''),r.get('updated_at','')])
    widths = [14,32,20,22,36,26,12,14,16,14,24,16,14,14,12,48,48,48,30,18,18,36,16,16,28,28,16,10,20]
    for i,w in enumerate(widths,1): ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = 'A2'; ws.auto_filter.ref = ws.dimensions; wb.save(path)
    return max(ws.max_row-1, 0)


def _has_strength(text):
    return bool(re.search(r'\b\d+(?:\.\d+)?\s*(?:mg|g|mcg|μg|ug|ml|mL|%|IU|unit|units)\b', str(text or ''), re.I))


def _ingredient_with_strength(permit, strengths):
    base = mfds_permit.first(permit or {}, 'MAIN_INGR_ENG','main_ingr_eng','MAIN_ITEM_INGR_ENG','main_item_ingr_eng','MAIN_ITEM_INGR','main_item_ingr','INGR_NAME','MAIN_INGR')
    if not base: base = mfds_permit.first(permit or {}, 'MATERIAL_NAME','material_name')
    base = mfds_permit.doc_text(base)
    if base and _has_strength(base): return base
    strengths = [s for s in strengths or [] if s]
    if base and len(strengths) == 1: return f'{base} {strengths[0]}'.strip()
    return base


def _permit_record(images, c, name='', item_seq=''):
    client = images.api
    seq = str(item_seq or '').strip()
    first_error = None
    if seq:
        try:
            rec = mfds_permit.detail(client, seq)
            if rec: return rec, seq, None
        except Exception as e:
            first_error = e
    found = None
    try:
        found = mfds_permit.find_by_edi_or_name(client, c, name)
    except Exception as e:
        if first_error is None: first_error = e
    if found:
        seq = seq or mfds_permit.first(found, 'ITEM_SEQ','item_seq')
        if seq:
            try:
                detailed = mfds_permit.detail(client, seq)
                if detailed: return detailed, seq, None
            except Exception as e:
                first_error = e
        return found, seq, first_error
    if first_error is not None:
        raise first_error
    return None, seq, None


def fill_permit_one(db, images, c, name='', item_seq=''):
    c = code(c)
    if not c: raise ValueError('보험/식별코드를 입력해 주세요.')
    old = db.drug_master_get(c) or {}
    current_edi = edi_code(old.get('external_code')) or edi_code(c)
    reference_edi = edi_code(old.get('reference_edi_code'))
    existing_seq = str(item_seq or old.get('item_seq') or '').strip()
    rec = None; seq = ''; detail_error = None
    # 현재 보험 EDI가 바뀐 경우에는 과거 ITEM_SEQ보다 새 EDI를 먼저 확인한다.
    # 비급여/내부코드처럼 EDI가 없으면 기존 ITEM_SEQ/수동 참조 EDI를 그대로 활용한다.
    if current_edi:
        rec, seq, detail_error = _permit_record(images, current_edi, name or old.get('product_name',''), '')
    if not rec:
        rec, seq2, err2 = _permit_record(images, reference_edi, name or old.get('product_name',''), existing_seq)
        seq = seq or seq2
        detail_error = detail_error or err2
    if not rec:
        return {'status':'needs_selection','item_seq':seq or existing_seq,'detail_error':str(detail_error or '')}
    vals = mfds_permit.item_to_values(rec)
    if seq: vals['item_seq'] = seq
    vals = {k:v for k,v in vals.items() if v not in (None,'')}
    db.drug_master_upsert(c, vals, source='MFDS_PERMIT', overwrite=False)
    return {'status':'ok','item_seq':seq,'values':vals,'permit':rec,'detail_error':str(detail_error or '')}


def fill_permit_missing(db, images, progress=None):
    rows = [r for r in db.drug_master_list(include_inactive=False) if not (r.get('item_seq') and r.get('ingredient_name') and r.get('atc_code'))]
    result = {'total':len(rows),'ok':0,'needs_selection':0,'error':0}
    for i,r in enumerate(rows,1):
        try:
            out = fill_permit_one(db, images, r['code'], r.get('product_name',''), r.get('item_seq',''))
            result['ok' if out.get('status') == 'ok' else 'needs_selection'] += 1
        except Exception:
            result['error'] += 1
        if progress: progress(i, len(rows), result, r)
    return result


def fill_effect_one(db, images, c):
    row = db.drug_master_get(c) or {}
    mc = str(row.get('main_ingredient_code') or '').strip()
    if not mc:
        return {'status':'no_main_code','rows':[],'values':{}}
    rows = hira_effect.by_main_code(images.api, mc)
    if not rows:
        return {'status':'not_found','rows':[],'values':{}}
    summary = hira_effect.summarize(rows)
    vals = {k:v for k,v in summary.items() if not k.startswith('_') and v}
    if vals:
        db.drug_master_upsert(c, vals, source='HIRA_EFFECT', overwrite=False)
    return {'status':'ok','rows':rows,'values':vals,'strengths':summary.get('_strengths',[])}


def fill_core_one(db, images, c, name='', item_seq='', force_full=False):
    """한 약의 필요한 정보만 보완한다.

    일괄 빈정보 채우기에서는 이미 저장된 정보의 API를 다시 호출하지 않는다.
    선택약 자동 채우기처럼 전체 허가정보 갱신이 필요할 때만 force_full=True를 사용한다.
    """
    c = code(c)
    if not c: raise ValueError('보험/식별코드를 입력해 주세요.')
    old = db.drug_master_get(c) or {}
    result = {'status':'ok','permit':{'status':'skipped'},'effect':{'status':'skipped'},
              'image_status':'exists' if images.existing(c) else 'missing','errors':{},'skipped':[]}

    # 회사/성분/ITEM_SEQ가 이미 있으면 일괄작업에서 제품허가 API를 다시 부르지 않는다.
    # 긴 허가문서(효능효과/용법/주의사항)는 선택약 전체 채우기(force_full)에서만 강제 확인한다.
    need_permit = force_full or not old.get('company') or not old.get('ingredient_name') or not old.get('item_seq')
    permit_out = None
    if need_permit:
        try:
            permit_out = fill_permit_one(db, images, c, name or old.get('product_name',''), item_seq or old.get('item_seq',''))
            result['permit'] = permit_out
            if permit_out.get('status') != 'ok': result['status'] = 'needs_selection'
            if permit_out.get('detail_error'):
                result['errors']['MFDS 제품허가 상세'] = permit_out['detail_error']
        except Exception as e:
            result['errors']['MFDS 제품허가'] = str(e)
            result['status'] = 'partial'
    else:
        result['skipped'].append('MFDS 제품허가')

    current = db.drug_master_get(c) or old
    # 약효가 이미 있으면 HIRA 성분약효 API도 재호출하지 않는다.
    # 성분을 새로 만드는 경우에는 함량 보완을 위해 성분약효 결과가 필요할 수 있다.
    need_effect = force_full or not current.get('drug_effect_name') or (not old.get('ingredient_name') and need_permit)
    effect_out = {'status':'skipped','rows':[],'values':{},'strengths':[]}
    if need_effect:
        try:
            effect_out = fill_effect_one(db, images, c)
            result['effect'] = effect_out
        except Exception as e:
            result['errors']['HIRA 성분약효'] = str(e)
            result['effect'] = {'status':'error','rows':[],'values':{},'strengths':[],'error':str(e)}
            result['status'] = 'partial'
    else:
        result['skipped'].append('HIRA 성분약효')

    # 같은 MFDS 상세를 다시 호출하지 않고 위에서 받은 permit 레코드를 재사용한다.
    permit_rec = (permit_out or {}).get('permit') if permit_out else None
    if not old.get('ingredient_name'):
        ing = _ingredient_with_strength(permit_rec, effect_out.get('strengths') or [])
        if ing:
            db.drug_master_upsert(c, {'ingredient_name':ing}, source='MFDS_PERMIT', overwrite=False)

    # 이미 이미지 파일이 있으면 낱알식별 API는 호출하지 않는다.
    if not images.existing(c):
        try:
            cur = db.drug_master_get(c) or {}
            seq = str(cur.get('item_seq') or '').strip()
            if seq:
                result['image_status'] = images.fetch_item_seq(c, seq, name or cur.get('product_name',''), match_method='CORE_ITEM_SEQ') or 'ok'
            else:
                result['image_status'] = images.fetch_exact(c, name or cur.get('product_name',''), False) or 'ok'
        except Exception as e:
            result['image_status'] = 'error'
            result['errors']['MFDS 낱알식별'] = str(e)
            try: db.image_set(c, 'error', drug_name=name or old.get('product_name',''), error=str(e)[:500])
            except Exception: pass
            result['status'] = 'partial'
    else:
        result['image_status'] = 'exists'
        result['skipped'].append('MFDS 낱알식별')

    db.recalculate_drug_status(c)
    return result


def search_info_candidates(images, name, limit=30):
    """EDI로 공식정보가 안 잡힐 때 MFDS 제품허가의 상품명 후보를 반환한다."""
    return mfds_permit.search_candidates(images.api, name, limit=limit)


def apply_info_candidate(db, images, hira_path, target_code, candidate):
    """사용자가 고른 MFDS 후보를 내부 약품 레코드에 연결해 정보/약효/이미지를 한 번에 보완한다."""
    from .hira_reference import find_hira_reference, apply_reference_record
    c = code(target_code)
    if not c:
        raise ValueError('보험/식별코드를 입력해 주세요.')
    seq = str((candidate or {}).get('item_seq') or '').strip()
    if not seq:
        raise ValueError('선택한 후보에 MFDS ITEM_SEQ가 없습니다.')
    detail = mfds_permit.detail(images.api, seq) or (candidate or {}).get('raw') or {}
    vals = mfds_permit.item_to_values(detail)
    vals['item_seq'] = seq
    official_edi = edi_code((candidate or {}).get('edi_code') or mfds_permit.first(detail,'EDI_CODE','edi_code'))
    current_edi = edi_code((db.drug_master_get(c) or {}).get('external_code')) or edi_code(c)
    if official_edi and official_edi != current_edi:
        vals['reference_edi_code'] = official_edi
    vals = {k:v for k,v in vals.items() if v not in (None,'')}
    db.drug_master_upsert(c, vals, source='MFDS_PERMIT', overwrite=False)

    hira_rec = None
    if hira_path:
        hira_rec = find_hira_reference(hira_path, official_edi,
                                       (candidate or {}).get('item_name') or mfds_permit.first(detail,'ITEM_NAME','item_name'),
                                       (candidate or {}).get('entp_name') or mfds_permit.first(detail,'ENTP_NAME','entp_name'))
        if hira_rec:
            apply_reference_record(db, c, hira_rec, official_edi or hira_rec.get('code'))

    effect_out = {'status':'no_main_code','rows':[],'values':{},'strengths':[]}
    try:
        effect_out = fill_effect_one(db, images, c)
    except Exception as e:
        effect_out = {'status':'error','rows':[],'values':{},'strengths':[],'error':str(e)}
    ing = _ingredient_with_strength(detail, effect_out.get('strengths') or [])
    if ing:
        db.drug_master_upsert(c, {'ingredient_name':ing}, source='MFDS_PERMIT', overwrite=False)

    image_status = 'exists' if images.existing(c) else 'missing'
    if not images.existing(c):
        try:
            image_status = images.fetch_item_seq(c, seq, (db.drug_master_get(c) or {}).get('product_name',''), match_method='INFO_MATCH_ITEM_SEQ') or 'ok'
        except Exception as e:
            image_status = 'error'
            db.image_set(c, 'error', drug_name=(db.drug_master_get(c) or {}).get('product_name',''), error=str(e)[:500])
    db.recalculate_drug_status(c)
    return {'status':'ok','item_seq':seq,'official_edi':official_edi,'hira_matched':bool(hira_rec),
            'effect':effect_out,'image_status':image_status,'values':vals}


def fill_core_missing(db, images, progress=None):
    rows = [r for r in db.drug_master_list(include_inactive=False) if (not r.get('company') or not r.get('ingredient_name') or not r.get('main_ingredient_code') or not r.get('drug_effect_name') or not images.existing(r['code']))]
    result = {'total':len(rows),'ok':0,'partial':0,'needs_selection':0,'error':0,'effect_ok':0,'image_ok':0,'service_errors':{}}
    for i,r in enumerate(rows,1):
        try:
            out = fill_core_one(db, images, r['code'], r.get('product_name',''), r.get('item_seq',''))
            st = out.get('status','ok')
            if st == 'ok': result['ok'] += 1
            elif st == 'needs_selection': result['needs_selection'] += 1
            else: result['partial'] += 1
            current = db.drug_master_get(r['code']) or {}
            if current.get('drug_effect_name'): result['effect_ok'] += 1
            if images.existing(r['code']): result['image_ok'] += 1
            for service, err in (out.get('errors') or {}).items():
                result['service_errors'][service] = result['service_errors'].get(service,0) + 1
        except Exception:
            result['error'] += 1
        if progress: progress(i, len(rows), result, r)
    return result
