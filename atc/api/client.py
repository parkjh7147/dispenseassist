import json
import logging
import socket
import ssl
import time
import xml.etree.ElementTree as ET
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, quote
from urllib.request import Request, urlopen

from ..version import USER_AGENT


class ApiError(RuntimeError):
    def __init__(self, service, message, *, retryable=False):
        self.service = service
        self.retryable = retryable
        super().__init__(f'{service}: {message}')


class ApiClient:
    """공공데이터 API 공통 클라이언트: 서비스명, timeout, 자동 재시도, 로그를 통합한다."""
    def __init__(self, cfg, timeout=20, retries=2):
        self.cfg = cfg
        self.timeout = int(cfg.get('api_timeout_seconds', timeout) or timeout)
        self.retries = int(cfg.get('api_retries', retries) or retries)
        self.log = logging.getLogger('api')

    def service_key(self):
        return str(self.cfg.get('service_key', '') or '').strip()

    def _key_for_url(self, key):
        return key if '%' in key else quote(key, safe='')

    def _read(self, service, url, timeout=None):
        last = None
        attempts = max(1, self.retries + 1)
        for attempt in range(1, attempts + 1):
            try:
                req = Request(url, headers={'User-Agent': USER_AGENT})
                with urlopen(req, timeout=timeout or self.timeout) as r:
                    return r.read(), r.headers
            except HTTPError as e:
                # 4xx 대부분은 재시도해도 동일. 5xx만 재시도.
                retryable = e.code >= 500
                last = ApiError(service, f'HTTP {e.code}', retryable=retryable)
            except (URLError, TimeoutError, socket.timeout, ssl.SSLError) as e:
                reason = getattr(e, 'reason', e)
                last = ApiError(service, f'연결 실패/시간초과: {reason}', retryable=True)
            except Exception as e:
                last = ApiError(service, str(e), retryable=False)
            self.log.warning('%s 호출 실패 %s/%s: %s', service, attempt, attempts, last)
            if not getattr(last, 'retryable', False) or attempt >= attempts:
                break
            time.sleep(min(0.8 * attempt, 2.0))
        raise last or ApiError(service, '알 수 없는 연결 오류')

    def json_items(self, service, base_url, params, *, key_name='serviceKey', timeout=None):
        key = self.service_key()
        if not key:
            raise ApiError(service, '공공데이터 서비스키가 설정되지 않았습니다.')
        q = dict(params)
        q.setdefault('pageNo', 1); q.setdefault('numOfRows', 10)
        if 'type' not in q and '_type' not in q:
            q['type'] = 'json'
        url = f'{base_url}?{key_name}={self._key_for_url(key)}&{urlencode(q)}'
        raw, _ = self._read(service, url, timeout)
        try:
            data = json.loads(raw.decode('utf-8'))
        except Exception as e:
            raise ApiError(service, f'JSON 응답 해석 실패: {e}')
        header = data.get('header') or data.get('response', {}).get('header') or {}
        rc = str(header.get('resultCode', '00'))
        if rc not in ('00', '0'):
            raise ApiError(service, f"API {rc}: {header.get('resultMsg','')}")
        body = data.get('body') or data.get('response', {}).get('body') or {}
        items = body.get('items', [])
        if isinstance(items, dict): items = items.get('item', items)
        if isinstance(items, dict): items = [items]
        return items if isinstance(items, list) else []

    def xml_items(self, service, base_url, params, *, key_name='ServiceKey', timeout=None):
        key = self.service_key()
        if not key:
            raise ApiError(service, '공공데이터 서비스키가 설정되지 않았습니다.')
        q = dict(params); q.setdefault('pageNo', 1); q.setdefault('numOfRows', 20)
        url = f'{base_url}?{key_name}={self._key_for_url(key)}&{urlencode(q)}'
        raw, _ = self._read(service, url, timeout)
        try:
            root = ET.fromstring(raw)
        except Exception as e:
            raise ApiError(service, f'XML 응답 해석 실패: {e}')
        rc = (root.findtext('.//resultCode') or '00').strip()
        msg = (root.findtext('.//resultMsg') or '').strip()
        if rc not in ('00', '0'):
            raise ApiError(service, f'API {rc}: {msg}')
        out = []
        for item in root.findall('.//item'):
            d = {ch.tag: (ch.text or '').strip() for ch in list(item)}
            if d: out.append(d)
        return out

    def download_bytes(self, service, url, *, timeout=None, user_agent='Mozilla/5.0'):
        last = None
        attempts = max(1, self.retries + 1)
        for attempt in range(1, attempts + 1):
            try:
                with urlopen(Request(url, headers={'User-Agent': user_agent}), timeout=timeout or self.timeout) as r:
                    return r.read(), r.headers
            except Exception as e:
                last = ApiError(service, f'다운로드 실패/시간초과: {getattr(e, "reason", e)}', retryable=True)
                self.log.warning('%s 다운로드 실패 %s/%s: %s', service, attempt, attempts, last)
                if attempt < attempts: time.sleep(min(0.8 * attempt, 2.0))
        raise last
