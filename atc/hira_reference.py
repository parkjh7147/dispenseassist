import html
import os
import re
import time
from pathlib import Path
from difflib import SequenceMatcher

from .version import USER_AGENT
from urllib.parse import urljoin, unquote
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

HIRA_PAGE = 'https://www.hira.or.kr/bbsDummyKR.do?pgmid=HIRAA030014050000'

ALIASES = {
    'code': {'제품코드','보험코드','수가코드','보험수가코드','약제코드','edi코드','급여코드'},
    'product_name': {'제품명','상품명','약품명','품목명'},
    'company': {'업체명','회사','회사명','제약사','제조사','제조업체','제조업체명'},
    'ingredient_name': {'성분명','주성분명','일반명','성분'},
    'main_ingredient_code': {'주성분코드','주성분 코드','일반명코드','성분코드'},
    'upper_price': {'상한금액','상한가','급여상한금액','상한금액(원)'},
}

_CACHE = {'path': None, 'mtime': None, 'data': None, 'meta': None}


def _nh(v):
    return re.sub(r'[\s_\-()/]+', '', str(v or '').strip().lower())


def _code(v):
    s = str(v or '').strip()
    if re.fullmatch(r'\d+\.0+', s):
        s = s.split('.')[0]
    s = ''.join(ch for ch in s if ch.isdigit())
    return s if len(s) == 9 else ''


def _v(row, idx):
    return row[idx] if idx is not None and idx < len(row) else None


def _find_header(rows, max_rows=250):
    aliases = {k: {_nh(x) for x in vals} for k, vals in ALIASES.items()}
    best = None
    for rno, row in enumerate(rows[:max_rows], 1):
        mapped = {}
        score = 0
        for i, v in enumerate(row):
            h = _nh(v)
            if not h:
                continue
            for k, vals in aliases.items():
                if (h in vals or any((len(a) >= 4 and a in h) for a in vals)) and k not in mapped:
                    mapped[k] = i
                    score += 12 if k == 'code' else (8 if k == 'main_ingredient_code' else (5 if k == 'product_name' else 2))
                    break
        if 'code' in mapped and ('main_ingredient_code' in mapped or 'product_name' in mapped):
            cand = (score, -rno, rno, mapped)
            if best is None or cand > best:
                best = cand
    return (best[2], best[3]) if best else (None, {})


def resolve_hira_dir(base_dir, cfg):
    raw = str(cfg.get('hira_directory') or 'reference/HIRA').strip()
    p = Path(raw)
    if not p.is_absolute():
        p = Path(base_dir) / p
    p.mkdir(parents=True, exist_ok=True)
    return p


def current_hira_file(base_dir, cfg):
    folder = resolve_hira_dir(base_dir, cfg)
    named = str(cfg.get('hira_filename') or '').strip()
    if named:
        p = Path(named)
        if not p.is_absolute():
            p = folder / p
        if p.exists() and p.suffix.lower() in ('.xlsx', '.xlsm'):
            return p
    files = [p for p in folder.glob('*.xlsx') if not p.name.startswith('~$')]
    files += [p for p in folder.glob('*.xlsm') if not p.name.startswith('~$')]
    if not files:
        return None
    def key(p):
        nums = [int(x) for x in re.findall(r'(20\d{2}|\d{1,2})', p.stem)]
        return (nums, p.stat().st_mtime)
    return max(files, key=key)


def load_hira_file(path):
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f'HIRA 기준자료 파일이 없습니다: {p}')
    if p.suffix.lower() not in ('.xlsx', '.xlsm'):
        raise ValueError('HIRA 기준자료는 XLSX/XLSM 파일을 사용해 주세요.')
    mtime = p.stat().st_mtime
    if _CACHE['path'] == str(p.resolve()) and _CACHE['mtime'] == mtime and _CACHE['data'] is not None:
        return _CACHE['data'], dict(_CACHE['meta'])

    from openpyxl import load_workbook
    wb = load_workbook(p, data_only=True, read_only=True)
    best_sheet = None
    best_header = None
    best_map = None
    best_score = -1
    for ws in wb.worksheets:
        preview = []
        for i, row in enumerate(ws.iter_rows(values_only=True)):
            preview.append(tuple(row))
            if i >= 249:
                break
        hdr, m = _find_header(preview)
        if hdr:
            score = len(m) + (5 if 'main_ingredient_code' in m else 0) + (3 if 'product_name' in m else 0)
            if score > best_score:
                best_sheet, best_header, best_map, best_score = ws.title, hdr, m, score
    if not best_sheet:
        raise ValueError('HIRA 파일에서 제품코드/보험코드와 주성분코드 또는 제품명 헤더를 찾지 못했습니다.')

    ws = wb[best_sheet]
    lookup = {}
    skipped = 0
    for rno, row in enumerate(ws.iter_rows(values_only=True), 1):
        if rno <= best_header:
            continue
        c = _code(_v(row, best_map.get('code')))
        if not c:
            if any(x not in (None, '') for x in row):
                skipped += 1
            continue
        item = {'code': c}
        for k in ('product_name', 'company', 'ingredient_name', 'main_ingredient_code', 'upper_price'):
            if k in best_map:
                v = _v(row, best_map[k])
                item[k] = str(v if v is not None else '').strip()
        # 동일 제품코드가 여러 줄이면 비어 있지 않은 값을 합친다.
        old = lookup.get(c, {})
        merged = dict(old)
        merged['code'] = c
        for k, v in item.items():
            if k == 'code' or (v and not merged.get(k)):
                merged[k] = v
        lookup[c] = merged
    if not lookup:
        raise ValueError('HIRA 파일에서 9자리 제품코드 데이터를 찾지 못했습니다.')

    meta = {
        'source_file': p.name,
        'path': str(p),
        'sheet': best_sheet,
        'header': best_header,
        'columns': sorted(best_map.keys()),
        'row_count': len(lookup),
        'skipped': skipped,
        'has_ingredient_name': 'ingredient_name' in best_map,
        'modified_at': time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(mtime)),
    }
    _CACHE.update(path=str(p.resolve()), mtime=mtime, data=lookup, meta=meta)
    return lookup, dict(meta)


def _apply_record(db, c, record):
    old = db.drug_master_get(c)
    if not old or not record:
        return None
    # v5.0.15: HIRA Excel은 회사/주성분코드 기준. 성분명은 MFDS 허가정보의 영문명+함량을 우선한다.
    vals = {k: str(record.get(k) or '').strip() for k in ('company','main_ingredient_code') if str(record.get(k) or '').strip()}
    # HIRA 제품명은 괄호/함량 표기가 길어 이미지 상품명 매칭을 방해할 수 있다.
    # 사용자가 가진 상품명은 유지하고, 상품명이 비어 있을 때만 HIRA 제품명을 채운다.
    if not str(old.get('product_name') or '').strip() and str(record.get('product_name') or '').strip():
        vals['product_name'] = str(record.get('product_name') or '').strip()
    if not vals:
        return {'changed': False, 'fields': []}
    before = {k: str(old.get(k) or '') for k in vals}
    vals['match_status'] = '정상'
    db.drug_master_upsert(c, vals, source='HIRA_EXCEL', overwrite=False)
    after = db.drug_master_get(c) or {}
    fields = [k for k in vals if before.get(k, '') != str(after.get(k) or '')]
    return {'changed': bool(fields), 'fields': fields}


def apply_hira_file(path, db, only_code=None, only_missing=False):
    lookup, meta = load_hira_file(path)
    stats = {'matched':0, 'updated_drugs':0, 'product_name':0, 'company':0, 'ingredient_name':0, 'main_ingredient_code':0, 'not_found':0}
    if only_code:
        one = db.drug_master_get(only_code)
        codes = [one['code']] if one else []
    else:
        codes = [r['code'] for r in db.drug_master_list(include_inactive=True)]
    for c in codes:
        if not c:
            continue
        old = db.drug_master_get(c)
        if not old:
            continue
        # 내부 관계키(code)는 보험코드 변경 후에도 유지될 수 있으므로 현재 표시코드/참조 EDI로 HIRA를 찾는다.
        current_edi = _code(old.get('external_code')) or _code(c)
        rec = lookup.get(current_edi) if current_edi else None
        if not rec:
            ref = _code((old or {}).get('reference_edi_code'))
            if ref:
                rec = lookup.get(ref)
        if not rec:
            stats['not_found'] += 1
            continue
        stats['matched'] += 1
        if only_missing:
            rec = {k:v for k,v in rec.items() if k == 'code' or not str(old.get(k) or '').strip()}
        result = _apply_record(db, c, rec)
        if result and result['changed']:
            stats['updated_drugs'] += 1
            for k in result['fields']:
                if k in stats:
                    stats[k] += 1
    return {'stats': stats, 'meta': meta}


def search_hira_candidates(path, query, limit=20):
    """보험코드 매칭이 안 될 때 사용자가 상품명으로 공식 HIRA 후보를 찾는다."""
    lookup, meta = load_hira_file(path)
    q = str(query or '').strip()
    nq = _nh(q)
    if len(nq) < 2:
        return []
    out = []
    for rec in lookup.values():
        name = str(rec.get('product_name') or '').strip()
        nn = _nh(name)
        if not nn:
            continue
        score = SequenceMatcher(None, nq, nn).ratio()
        if nq in nn or nn in nq:
            score += 0.20
        if score < 0.38 and nq not in nn:
            continue
        x = dict(rec); x['score'] = min(score, 1.0); out.append(x)
    out.sort(key=lambda x: x.get('score',0), reverse=True)
    return out[:max(1, int(limit))]


def find_hira_reference(path, edi_code='', product_name='', company=''):
    """선택한 MFDS 품목을 HIRA 기준자료에 연결한다. EDI 우선, 없으면 정확한 상품명/회사로 보완."""
    lookup, _ = load_hira_file(path)
    edi = _code(edi_code)
    if edi and edi in lookup:
        return dict(lookup[edi])
    nq = _nh(product_name)
    if not nq:
        return None
    exact = [dict(r) for r in lookup.values() if _nh(r.get('product_name')) == nq]
    if len(exact) == 1:
        return exact[0]
    if exact and company:
        nc = _nh(company)
        same = [r for r in exact if nc and (nc in _nh(r.get('company')) or _nh(r.get('company')) in nc)]
        if len(same) == 1:
            return same[0]
        if same:
            exact = same
    # 포장단위/상한가만 다른 중복 행이더라도 주성분코드가 모두 같으면 안전하게 연결한다.
    main_codes = {str(r.get('main_ingredient_code') or '').strip() for r in exact if str(r.get('main_ingredient_code') or '').strip()}
    if exact and len(main_codes) == 1:
        return exact[0]
    return exact[0] if len(exact) == 1 else None


def apply_reference_record(db, target_code, record, reference_edi=''):
    """선택한 공식 HIRA 레코드의 회사/주성분코드만 해당 내부 약품에 적용한다."""
    if not record:
        return {'changed':False,'fields':[]}
    old = db.drug_master_get(target_code) or {}
    c = old.get('code') or ''
    if not c:
        return {'changed':False,'fields':[]}
    vals = {k:str(record.get(k) or '').strip() for k in ('company','main_ingredient_code') if str(record.get(k) or '').strip()}
    ref = _code(reference_edi or record.get('code'))
    current_edi = _code(old.get('external_code')) or _code(c)
    if ref and ref != current_edi:
        vals['reference_edi_code'] = ref
    if not vals:
        return {'changed':False,'fields':[]}
    before = {k:str(old.get(k) or '') for k in vals}
    db.drug_master_upsert(c, vals, source='HIRA_EXCEL', overwrite=False)
    after = db.drug_master_get(c) or {}
    fields = [k for k in vals if before.get(k,'') != str(after.get(k) or '')]
    return {'changed':bool(fields),'fields':fields}


def _fetch(url, timeout=25):
    req = Request(url, headers={
        'User-Agent': f'Mozilla/5.0 (Windows NT 10.0; Win64; x64) {USER_AGENT}',
        'Accept-Language': 'ko-KR,ko;q=0.9,en;q=0.7',
        'Referer': 'https://www.hira.or.kr/',
    })
    try:
        return urlopen(req, timeout=timeout)
    except HTTPError as e:
        raise RuntimeError(f'HIRA HTTP 오류 {e.code}')
    except URLError as e:
        raise RuntimeError(f'HIRA 연결 오류: {e.reason}')


def _decode(raw, headers=None):
    ctype = str((headers or {}).get('Content-Type', ''))
    m = re.search(r'charset=([\w-]+)', ctype, re.I)
    encs = [m.group(1)] if m else []
    encs += ['utf-8', 'euc-kr', 'cp949']
    for enc in encs:
        try:
            return raw.decode(enc)
        except Exception:
            pass
    return raw.decode('utf-8', errors='replace')


def _urls_from_html(text, base):
    out = []
    # href/src/onclick 안의 URL과 상대경로를 폭넓게 수집한다.
    for m in re.finditer(r'''(?is)(?:href|src)\s*=\s*["']([^"']+)["']''', text):
        u = html.unescape(m.group(1)).strip()
        if u and not u.lower().startswith(('javascript:', '#')):
            out.append(urljoin(base, u))
    for m in re.finditer(r'''(?is)onclick\s*=\s*["']([^"']+)["']''', text):
        s = html.unescape(m.group(1))
        for q in re.findall(r'''["']([^"']+(?:bbsDummy|file|download|attach)[^"']*)["']''', s, re.I):
            out.append(urljoin(base, q))
    return list(dict.fromkeys(out))


def _detail_candidates(list_html):
    candidates = []
    # 제목 주변의 bbsDummy 상세 링크를 우선한다.
    for m in re.finditer(r'(?is).{0,500}(약제\s*급여\s*목록|약제급여목록표).{0,700}', list_html):
        chunk = m.group(0)
        for u in _urls_from_html(chunk, HIRA_PAGE):
            if 'bbsDummy' in u and ('brdBltNo=' in u or 'brdScnBltNo=' in u):
                candidates.append(u)
    # 페이지 순서가 최신순이므로 중복 제거 후 앞쪽을 우선한다.
    return list(dict.fromkeys(candidates))


def _attachment_candidates(detail_html, detail_url):
    out = []
    for u in _urls_from_html(detail_html, detail_url):
        low = u.lower()
        if any(x in low for x in ('.xlsx', '.xlsm', '.xls', 'filedown', 'download', 'attach', 'fileNo=', 'fileSeq=', 'atchFileId=')):
            out.append(u)
    # 직접 URL이 JS 함수 인자로만 들어간 경우 보완
    for m in re.finditer(r'''(?is)["']([^"']*(?:\.xlsx|\.xlsm|\.xls|fileDown|download|attach)[^"']*)["']''', detail_html):
        u = html.unescape(m.group(1)).strip()
        if u and not u.lower().startswith('javascript:'):
            out.append(urljoin(detail_url, u))
    return list(dict.fromkeys(out))


def _filename_from_headers(headers, fallback='HIRA_약제급여목록.xlsx'):
    cd = str(headers.get('Content-Disposition', '') or '')
    m = re.search(r"filename\*=UTF-8''([^;]+)", cd, re.I)
    if m:
        return unquote(m.group(1)).replace('/', '_').replace('\\', '_')
    m = re.search(r'filename="?([^";]+)', cd, re.I)
    if m:
        raw = m.group(1).strip()
        for enc in ('latin1',):
            try:
                raw = raw.encode(enc).decode('utf-8')
                break
            except Exception:
                pass
        return raw.replace('/', '_').replace('\\', '_')
    return fallback


def download_latest_hira(save_dir):
    """HIRA 약제급여목록표 페이지에서 최신 게시물의 Excel 첨부파일을 찾아 저장한다.
    HIRA 사이트 구조가 바뀌면 명확한 오류를 내고 사용자가 페이지를 직접 열 수 있게 한다.
    """
    save_dir = Path(save_dir)
    save_dir.mkdir(parents=True, exist_ok=True)
    with _fetch(HIRA_PAGE) as r:
        raw = r.read(); page = _decode(raw, r.headers)
    details = _detail_candidates(page)
    if not details:
        raise RuntimeError('HIRA 목록 페이지에서 약제급여목록 게시물 링크를 찾지 못했습니다. HIRA 사이트 구조가 변경됐을 수 있습니다.')

    errors = []
    for detail in details[:12]:
        try:
            with _fetch(detail) as r:
                d_raw = r.read(); d_html = _decode(d_raw, r.headers)
        except Exception as e:
            errors.append(str(e)); continue
        if '약제급여' not in re.sub(r'\s+', '', d_html):
            continue
        for u in _attachment_candidates(d_html, detail):
            try:
                with _fetch(u, timeout=40) as r:
                    data = r.read(); headers = r.headers
                ctype = str(headers.get('Content-Type','')).lower()
                fname = _filename_from_headers(headers)
                ext = Path(fname).suffix.lower()
                # 실제 Excel ZIP 시그니처 또는 Excel content-type/확장자로 검증
                is_zip_xlsx = data[:2] == b'PK'
                is_excel = is_zip_xlsx or 'spreadsheet' in ctype or 'excel' in ctype or ext in ('.xlsx','.xlsm','.xls')
                if not is_excel or len(data) < 5000:
                    continue
                if is_zip_xlsx and ext not in ('.xlsx','.xlsm'):
                    if not ext: fname += '.xlsx'
                    else: fname = str(Path(fname).with_suffix('.xlsx'))
                target = save_dir / fname
                target.write_bytes(data)
                # 내려받은 파일이 openpyxl로 열리는지까지 확인한다.
                if target.suffix.lower() in ('.xlsx','.xlsm'):
                    try:
                        load_hira_file(target)
                    except Exception:
                        target.unlink(missing_ok=True)
                        continue
                return target
            except Exception as e:
                errors.append(str(e))
                continue
    tail = (' / '.join(errors[-3:])) if errors else 'Excel 첨부파일을 찾지 못했습니다.'
    raise RuntimeError('최신 HIRA Excel 자동 다운로드에 실패했습니다. ' + tail)
