import hashlib
import json
import queue
import re
import threading
import time
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import urlencode

from .api.client import ApiClient, ApiError
from .code_utils import normalize_drug_code, normalize_edi_code

API_URL = 'https://apis.data.go.kr/1471000/MdcinGrnIdntfcInfoService03/getMdcinGrnIdntfcInfoList03'
SERVICE_NAME = 'MFDS 낱알식별'


def norm_code(v):
    return normalize_drug_code(v)


def norm_edi(v):
    return normalize_edi_code(v)


def sha256_bytes(b):
    return hashlib.sha256(b).hexdigest()


def sha256_file(p):
    h = hashlib.sha256()
    with open(p, 'rb') as f:
        for c in iter(lambda: f.read(1024 * 1024), b''):
            h.update(c)
    return h.hexdigest()


class ImageManager:
    def __init__(self, base_dir, cfg, db):
        self.base_dir = Path(base_dir)
        self.cfg = cfg
        self.db = db
        self.api = ApiClient(cfg)
        self.image_dir = (self.base_dir / cfg.get('image_directory', 'images')).resolve()
        self.image_dir.mkdir(parents=True, exist_ok=True)
        self.q = queue.Queue()
        self.pending = set()
        self.lock = threading.Lock()
        self.candidate_cache = {}

    def existing(self, code):
        for ext in ('.jpg', '.jpeg', '.png', '.webp'):
            p = self.image_dir / f'{code}{ext}'
            if p.is_file():
                return p
        return None

    def merge_code_files(self, source_code, target_code):
        """보험코드 변경으로 DB 행을 합칠 때 기존 이미지 파일도 가능한 경우 보존한다."""
        source = norm_code(source_code); target = norm_code(target_code)
        if not source or not target or source == target:
            return self.existing(target)
        src = self.existing(source); dst = self.existing(target)
        if src and not dst:
            dst = self.image_dir / f'{target}{src.suffix.lower()}'
            try:
                src.replace(dst)
            except Exception:
                import shutil
                shutil.copy2(src, dst)
            return dst
        return dst

    def _request(self, params):
        proxy = str(self.cfg.get('api_proxy_url', '')).strip()
        if proxy:
            url = proxy.rstrip('/') + '?' + urlencode(params)
            raw, _ = self.api._read(SERVICE_NAME, url)
            try:
                data = json.loads(raw.decode('utf-8'))
            except Exception as e:
                raise ApiError(SERVICE_NAME, f'프록시 JSON 응답 해석 실패: {e}')
            header = data.get('header') or data.get('response', {}).get('header') or {}
            rc = str(header.get('resultCode', '00'))
            if rc not in ('00', '0'):
                raise ApiError(SERVICE_NAME, f"API {rc}: {header.get('resultMsg','')}")
            body = data.get('body') or data.get('response', {}).get('body') or {}
            items = body.get('items', [])
            if isinstance(items, dict): items = items.get('item', [])
            if isinstance(items, dict): items = [items]
            return items if isinstance(items, list) else []
        return self.api.json_items(SERVICE_NAME, API_URL, params, key_name='serviceKey')

    def test_api(self):
        self._request({'pageNo': 1, 'numOfRows': 1, 'type': 'json', 'item_name': '정'})
        return True

    def _download(self, url):
        b, headers = self.api.download_bytes('MFDS 낱알 이미지', url, timeout=max(25, self.api.timeout))
        c = (headers.get_content_type() or '').lower() if headers else ''
        if not b:
            raise RuntimeError('MFDS 낱알 이미지: 빈 이미지 응답')
        ext = '.png' if 'png' in c else ('.webp' if 'webp' in c else '.jpg')
        return b, ext

    def _save(self, code, b, ext, meta):
        for oldext in ('.jpg', '.jpeg', '.png', '.webp'):
            old = self.image_dir / f'{code}{oldext}'
            if old.exists() and old.suffix != ext:
                try: old.unlink()
                except Exception: pass
        out = self.image_dir / f'{code}{ext}'
        tmp = self.image_dir / f'{code}{ext}.tmp'
        tmp.write_bytes(b)
        tmp.replace(out)
        self.db.image_set(code, 'ok', image_hash=sha256_bytes(b), saved_at=time.strftime('%Y-%m-%d %H:%M:%S'), **meta)
        return out

    def exact_item(self, code):
        items = self._request({'edi_code': code, 'pageNo': 1, 'numOfRows': 100, 'type': 'json'})
        for x in items:
            got = str(x.get('EDI_CODE') or x.get('edi_code') or '').strip()
            if got == code:
                return x
        return None

    def item_by_seq(self, item_seq):
        items = self._request({'item_seq': item_seq, 'pageNo': 1, 'numOfRows': 20, 'type': 'json'})
        for x in items:
            if str(x.get('ITEM_SEQ') or '').strip() == str(item_seq):
                return x
        return items[0] if items else None

    def fetch_exact(self, code, name='', force=False):
        code = norm_code(code)
        if not code: return 'invalid'
        code = self.db.resolve_drug_code(code)
        if self.existing(code) and not force: return 'exists'
        row = self.db.drug_master_get(code) or {}
        lookup_edi = norm_edi(row.get('external_code')) or norm_edi(row.get('reference_edi_code')) or norm_edi(code)
        if not lookup_edi:
            self.db.image_set(code, 'needs_selection', drug_name=name or row.get('product_name',''), error='EDI 없음: 상품명/ITEM_SEQ로 수동 매칭 필요')
            return 'needs_selection'
        item = self.exact_item(lookup_edi)
        if not item:
            self.db.image_set(code, 'needs_selection', drug_name=name)
            return 'needs_selection'
        url = str(item.get('ITEM_IMAGE') or '').strip()
        if not url:
            self.db.image_set(code, 'needs_selection', drug_name=name, item_seq=str(item.get('ITEM_SEQ') or ''))
            return 'needs_selection'
        b, ext = self._download(url)
        self._save(code, b, ext, {
            'source_url': url, 'item_seq': str(item.get('ITEM_SEQ') or ''),
            'drug_name': name or str(item.get('ITEM_NAME') or ''), 'match_method': 'EDI'
        })
        return 'ok'

    def fetch_item_seq(self, code, item_seq, name='', match_method='ITEM_SEQ', force=False):
        code = norm_code(code)
        if not code: return 'invalid'
        code = self.db.resolve_drug_code(code)
        if self.existing(code) and not force: return 'exists'
        item = self.item_by_seq(item_seq)
        if not item:
            self.db.image_set(code, 'needs_selection', drug_name=name, item_seq=str(item_seq or ''))
            return 'needs_selection'
        url = str(item.get('ITEM_IMAGE') or '').strip()
        if not url:
            self.db.image_set(code, 'needs_selection', drug_name=name, item_seq=str(item.get('ITEM_SEQ') or item_seq))
            return 'needs_selection'
        b, ext = self._download(url)
        self._save(code, b, ext, {
            'source_url': url, 'item_seq': str(item.get('ITEM_SEQ') or item_seq),
            'drug_name': name or str(item.get('ITEM_NAME') or ''), 'match_method': match_method
        })
        return 'ok'

    def enqueue(self, code, name='', force=False):
        code = norm_code(code)
        if not code or not self.cfg.get('auto_fetch_images', True): return
        code = self.db.resolve_drug_code(code)
        if self.existing(code) and not force: return
        with self.lock:
            if code in self.pending: return
            self.pending.add(code)
        self.q.put((code, name, force))

    def start(self):
        for i in range(max(1, min(int(self.cfg.get('image_workers', 3)), 8))):
            threading.Thread(target=self._worker, daemon=True, name=f'image-worker-{i+1}').start()

    def _worker(self):
        while True:
            code, name, force = self.q.get()
            try:
                self.fetch_exact(code, name, force)
            except Exception as e:
                self.db.image_set(code, 'error', drug_name=name, error=str(e)[:500])
            finally:
                with self.lock: self.pending.discard(code)
                self.q.task_done()

    def search_candidates(self, code, name):
        terms = []; n = str(name or '').strip()
        if n:
            terms = [n, re.sub(r'\s*\d+(?:\.\d+)?\s*(?:mg|g|mcg|㎎|정|캡슐).*?$', '', n, flags=re.I).strip()]
        seen = {}
        for term in [x for x in dict.fromkeys(terms) if len(x) >= 2][:3]:
            for x in self._request({'item_name': term, 'pageNo': 1, 'numOfRows': 100, 'type': 'json'}):
                url = str(x.get('ITEM_IMAGE') or '').strip(); seq = str(x.get('ITEM_SEQ') or '').strip()
                if not url or not seq: continue
                cand = str(x.get('ITEM_NAME') or '')
                score = SequenceMatcher(None, re.sub(r'\s+', '', n.lower()), re.sub(r'\s+', '', cand.lower())).ratio()
                if n and (n in cand or cand in n): score += .15
                seen[seq] = {
                    'item_seq': seq, 'item_name': cand, 'entp_name': str(x.get('ENTP_NAME') or ''),
                    'edi_code': str(x.get('EDI_CODE') or ''), 'image_url': url, 'score': min(score, 1.0)
                }
        out = sorted(seen.values(), key=lambda x: x['score'], reverse=True)[:20]
        self.candidate_cache[code] = out
        return out

    def select_candidate(self, code, item_seq, name=''):
        code = self.db.resolve_drug_code(norm_code(code))
        if not code: raise ValueError('보험/식별코드를 확인해 주세요.')
        item = self.item_by_seq(item_seq)
        if not item: raise RuntimeError('선택한 품목을 다시 찾지 못했습니다.')
        url = str(item.get('ITEM_IMAGE') or '').strip()
        if not url: raise RuntimeError('선택한 품목에 이미지가 없습니다.')
        b, ext = self._download(url)
        return self._save(code, b, ext, {
            'source_url': url, 'item_seq': str(item.get('ITEM_SEQ') or item_seq),
            'drug_name': name or str(item.get('ITEM_NAME') or ''), 'match_method': 'MANUAL_API'
        })

    def import_manual(self, code, source, name=''):
        code = self.db.resolve_drug_code(norm_code(code)); src = Path(source)
        if not code: raise ValueError('보험/식별코드를 확인해 주세요.')
        if src.suffix.lower() not in {'.jpg','.jpeg','.png','.webp'}:
            raise ValueError('JPG/PNG/WEBP 이미지만 가능합니다.')
        b = src.read_bytes(); ext = src.suffix.lower()
        return self._save(code, b, ext, {'source_url':'','item_seq':'','drug_name':name,'match_method':'MANUAL_FILE'})

    def quick_check(self, code):
        code = self.db.resolve_drug_code(norm_code(code)); rec = self.db.image_get(code) or {}; item = None
        row = self.db.drug_master_get(code) or {}
        current_edi = norm_edi(row.get('external_code')) or norm_edi(code)
        if current_edi:
            item = self.exact_item(current_edi)
        if not item and rec.get('item_seq'):
            item = self.item_by_seq(rec['item_seq'])
        if not item:
            ref_edi = norm_edi(row.get('reference_edi_code'))
            if ref_edi and ref_edi != current_edi: item = self.exact_item(ref_edi)
        now = time.strftime('%Y-%m-%d %H:%M:%S')
        if not item:
            self.db.image_set(code, rec.get('status','ok'), last_checked_at=now, check_status='lookup_failed')
            return 'lookup_failed'
        current = str(item.get('ITEM_IMAGE') or '').strip(); old = str(rec.get('source_url') or '').strip()
        status = 'same_url' if current and current == old else ('url_changed' if current else 'no_image_url')
        self.db.image_set(code, rec.get('status','ok'), last_checked_at=now, check_status=status)
        return status

    def refresh_one(self, code, name=''):
        code = self.db.resolve_drug_code(norm_code(code)); rec = self.db.image_get(code) or {}; item = None; method = 'EDI'
        row = self.db.drug_master_get(code) or {}
        current_edi = norm_edi(row.get('external_code')) or norm_edi(code)
        if current_edi:
            item = self.exact_item(current_edi); method = 'EDI_CURRENT'
        if not item and rec.get('item_seq'):
            item = self.item_by_seq(rec['item_seq']); method = rec.get('match_method') or 'ITEM_SEQ'
        if not item:
            ref_edi = norm_edi(row.get('reference_edi_code'))
            if ref_edi and ref_edi != current_edi:
                item = self.exact_item(ref_edi); method = 'REFERENCE_EDI'
        if not item:
            self.db.image_set(code, 'needs_selection', drug_name=name or rec.get('drug_name',''))
            return 'needs_selection'
        url = str(item.get('ITEM_IMAGE') or '').strip()
        if not url: return 'no_image'
        b, ext = self._download(url)
        self._save(code, b, ext, {
            'source_url': url, 'item_seq': str(item.get('ITEM_SEQ') or ''),
            'drug_name': name or rec.get('drug_name','') or str(item.get('ITEM_NAME') or ''),
            'match_method': method
        })
        return 'updated'

