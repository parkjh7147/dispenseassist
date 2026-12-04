import html
import re
import time
from difflib import SequenceMatcher

SERVICE_LIST = 'MFDS 제품허가 목록'
SERVICE_DETAIL = 'MFDS 제품허가 상세'
BASE = 'https://apis.data.go.kr/1471000/DrugPrdtPrmsnInfoService07'
LIST_URL = BASE + '/getDrugPrdtPrmsnInq07'
# 공공데이터포털 서비스 개편 시 오퍼레이션 suffix가 달라진 사례가 있어 두 후보를 순차 시도한다.
DETAIL_URLS = [BASE + '/getDrugPrdtPrmsnDtlInq06', BASE + '/getDrugPrdtPrmsnDtlInq07']


def first(item, *keys):
    for k in keys:
        v = (item or {}).get(k)
        if v not in (None, ''):
            return str(v).strip()
    return ''


def doc_text(v):
    t = html.unescape(str(v or ''))
    t = re.sub(r'<br\s*/?>', '\n', t, flags=re.I)
    t = re.sub(r'</(?:p|div|li|tr|h[1-6])>', '\n', t, flags=re.I)
    t = re.sub(r'<[^>]+>', ' ', t)
    t = re.sub(r'[ \t\r\f\v]+', ' ', t)
    t = re.sub(r'\n\s*\n+', '\n', t)
    return t.strip()


def item_to_values(item):
    return {
        'company': first(item, 'ENTP_NAME','entp_name','mnfEntpNm'),
        'ingredient_name': first(item, 'MAIN_INGR_ENG','main_ingr_eng','MAIN_ITEM_INGR_ENG','main_item_ingr_eng','MAIN_ITEM_INGR','main_item_ingr','INGR_NAME','MAIN_INGR','MATERIAL_NAME'),
        'item_seq': first(item, 'ITEM_SEQ','item_seq'),
        'atc_code': first(item, 'ATC_CODE','atc_code'),
        'etc_otc_code': first(item, 'ETC_OTC_CODE','etc_otc_code'),
        'efficacy': doc_text(first(item, 'EE_DOC_DATA','ee_doc_data')),
        'dosage': doc_text(first(item, 'UD_DOC_DATA','ud_doc_data')),
        'precautions': doc_text(first(item, 'NB_DOC_DATA','nb_doc_data')),
        'storage_method': doc_text(first(item, 'STORAGE_METHOD','storage_method')),
        'valid_term': first(item, 'VALID_TERM','valid_term'),
        'permit_status': first(item, 'CANCEL_NAME','cancel_name'),
        'chart': doc_text(first(item, 'CHART','chart')),
        'api_checked_at': time.strftime('%Y-%m-%d %H:%M:%S'),
    }


def detail(client, item_seq):
    seq = str(item_seq or '').strip()
    if not seq:
        return None
    errors = []
    for url in DETAIL_URLS:
        try:
            rows = client.json_items(SERVICE_DETAIL, url, {'item_seq': seq, 'pageNo':1, 'numOfRows':5, 'type':'json'})
            for x in rows:
                if first(x, 'ITEM_SEQ','item_seq') == seq:
                    return x
            if rows:
                return rows[0]
        except Exception as e:
            errors.append(e)
    if errors:
        raise errors[-1]
    return None


def find_by_edi_or_name(client, edi_code, name=''):
    attempts = []
    if edi_code: attempts.append({'edi_code': edi_code})
    if name: attempts.append({'item_name': name})
    last_error = None
    for params in attempts:
        try:
            rows = client.json_items(SERVICE_LIST, LIST_URL, {**params, 'pageNo':1, 'numOfRows':100, 'type':'json'})
        except Exception as e:
            last_error = e
            continue
        exact = [x for x in rows if first(x, 'EDI_CODE','edi_code') == edi_code]
        if exact: return exact[0]
        if name and rows:
            normalized = lambda z: re.sub(r'\s+', '', str(z or '')).lower()
            n = normalized(name)
            same = [x for x in rows if normalized(first(x, 'ITEM_NAME','item_name')) == n]
            if len(same) == 1: return same[0]
    if last_error is not None:
        raise last_error
    return None


def search_candidates(client, name, limit=30):
    q = str(name or '').strip()
    if len(q) < 2:
        return []
    rows = client.json_items(SERVICE_LIST, LIST_URL, {'item_name':q, 'pageNo':1, 'numOfRows':100, 'type':'json'})
    nq = re.sub(r'\s+', '', q).lower()
    out=[]; seen=set()
    for x in rows:
        seq = first(x,'ITEM_SEQ','item_seq')
        if not seq or seq in seen:
            continue
        seen.add(seq)
        nm = first(x,'ITEM_NAME','item_name')
        nn = re.sub(r'\s+', '', nm).lower()
        score = SequenceMatcher(None, nq, nn).ratio() if nq and nn else 0
        if nq and nn and (nq in nn or nn in nq):
            score += .15
        out.append({
            'item_seq':seq, 'item_name':nm,
            'entp_name':first(x,'ENTP_NAME','entp_name'),
            'edi_code':first(x,'EDI_CODE','edi_code'),
            'atc_code':first(x,'ATC_CODE','atc_code'),
            'etc_otc_code':first(x,'ETC_OTC_CODE','etc_otc_code'),
            'score':min(score,1.0), 'raw':x,
        })
    out.sort(key=lambda z:z.get('score',0), reverse=True)
    return out[:max(1,int(limit))]


def test(client):
    client.json_items(SERVICE_LIST, LIST_URL, {'pageNo':1, 'numOfRows':1, 'type':'json', 'item_name':'정'})
    return True
