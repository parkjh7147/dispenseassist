import json
import mimetypes
import os
import re
import socket
import sqlite3
import threading
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlparse, unquote, parse_qs, urlencode, quote
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
import queue

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / 'config.json'
DB_PATH = BASE_DIR / 'atc_viewer.db'
API_URL = 'https://apis.data.go.kr/1471000/MdcinGrnIdntfcInfoService03/getMdcinGrnIdntfcInfoList03'

USAGE_KEYS = [('B', '아침'), ('L', '점심'), ('D', '저녁'), ('N', '취침전')]
TIME_FIELD_MAP = [('B', 6), ('L', 7), ('D', 8), ('N', 9)]


def load_config():
    defaults = {
        'log_directory': '',
        'log_pattern': '*.log',
        'fixed_log_path': r'C:\Users\parkj\Desktop\24.log',
        'service_key': '',
        'auto_fetch_images': True,
        'image_workers': 3,
        'host': '0.0.0.0',
        'port': 5000,
        'max_orders': 300,
        'image_directory': 'images',
        'poll_interval_seconds': 0.5,
    }
    if CONFIG_PATH.exists():
        try:
            defaults.update(json.loads(CONFIG_PATH.read_text(encoding='utf-8')))
        except Exception as e:
            print(f'[경고] config.json 읽기 실패: {e}')
    return defaults


CONFIG = load_config()
print(f"[설정] fixed_log_path = {CONFIG.get('fixed_log_path', '')}")
print(f"[설정] log_directory = {CONFIG.get('log_directory', '')}")
IMAGE_DIR = (BASE_DIR / CONFIG['image_directory']).resolve()
IMAGE_DIR.mkdir(parents=True, exist_ok=True)


def fmt_qty(value: str) -> str:
    try:
        d = Decimal(value)
        if d == d.to_integral():
            return str(int(d))
        return format(d.normalize(), 'f')
    except (InvalidOperation, ValueError):
        return value


def positive(value: str) -> bool:
    try:
        return Decimal(value) > 0
    except Exception:
        return False


def split_fields(line: str):
    return line.strip('\r\n').split('|')


@dataclass
class Drug:
    name: str
    code: str
    cassette: str
    days: str
    doses: dict


def image_url_for(code: str):
    code = re.sub(r'\D', '', str(code or ''))
    if len(code) != 9:
        return None
    return f'/images/by-code/{code}'


class Database:
    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.Lock()
        self._init()

    def connect(self):
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def _init(self):
        with self.connect() as con:
            con.execute('''
                CREATE TABLE IF NOT EXISTS orders (
                    job_no TEXT PRIMARY KEY,
                    patient TEXT NOT NULL,
                    transferred_at TEXT,
                    mode TEXT,
                    device TEXT,
                    days TEXT,
                    payload_json TEXT NOT NULL,
                    saved_at TEXT NOT NULL
                )
            ''')
            con.execute('CREATE INDEX IF NOT EXISTS idx_orders_patient ON orders(patient)')
            con.execute('CREATE INDEX IF NOT EXISTS idx_orders_time ON orders(transferred_at DESC)')
            con.execute('''
                CREATE TABLE IF NOT EXISTS drug_image_cache (
                    code TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    source_url TEXT,
                    last_attempt TEXT NOT NULL,
                    error TEXT
                )
            ''')

    def upsert(self, order):
        payload = json.dumps(order, ensure_ascii=False)
        with self.lock, self.connect() as con:
            con.execute('''
                INSERT INTO orders(job_no, patient, transferred_at, mode, device, days, payload_json, saved_at)
                VALUES(?,?,?,?,?,?,?,?)
                ON CONFLICT(job_no) DO UPDATE SET
                    patient=excluded.patient,
                    transferred_at=excluded.transferred_at,
                    mode=excluded.mode,
                    device=excluded.device,
                    days=excluded.days,
                    payload_json=excluded.payload_json,
                    saved_at=excluded.saved_at
            ''', (
                order['job_no'], order['patient'], order['transferred_at'], order['mode'],
                order['device'], order['days'], payload, time.strftime('%Y-%m-%d %H:%M:%S')
            ))

    def recent(self, q='', limit=300):
        limit = max(1, min(int(limit), 1000))
        with self.lock, self.connect() as con:
            if q:
                rows = con.execute('''
                    SELECT payload_json FROM orders
                    WHERE patient LIKE ? OR job_no LIKE ?
                    ORDER BY COALESCE(transferred_at, saved_at) DESC
                    LIMIT ?
                ''', (f'%{q}%', f'%{q}%', limit)).fetchall()
            else:
                rows = con.execute('''
                    SELECT payload_json FROM orders
                    ORDER BY COALESCE(transferred_at, saved_at) DESC
                    LIMIT ?
                ''', (limit,)).fetchall()
        return [json.loads(r['payload_json']) for r in rows]

    def get(self, job_no):
        with self.lock, self.connect() as con:
            row = con.execute('SELECT payload_json FROM orders WHERE job_no=?', (job_no,)).fetchone()
        return json.loads(row['payload_json']) if row else None

    def image_cache_get(self, code):
        with self.lock, self.connect() as con:
            row = con.execute('SELECT * FROM drug_image_cache WHERE code=?', (code,)).fetchone()
        return dict(row) if row else None

    def image_cache_set(self, code, status, source_url='', error=''):
        with self.lock, self.connect() as con:
            con.execute('''
                INSERT INTO drug_image_cache(code,status,source_url,last_attempt,error)
                VALUES(?,?,?,?,?)
                ON CONFLICT(code) DO UPDATE SET
                    status=excluded.status, source_url=excluded.source_url,
                    last_attempt=excluded.last_attempt, error=excluded.error
            ''', (code, status, source_url or '', time.strftime('%Y-%m-%d %H:%M:%S'), error or ''))


DB = Database(DB_PATH)



def _api_service_key_for_url(key: str) -> str:
    key = (key or '').strip()
    if '%' in key:
        return key
    return quote(key, safe='')


def _find_existing_image(code: str):
    if not code:
        return None
    for ext in ('.jpg', '.jpeg', '.png', '.webp'):
        p = IMAGE_DIR / f'{code}{ext}'
        if p.exists() and p.is_file():
            return p
    return None


class DrugImageFetcher:
    def __init__(self):
        self.q = queue.Queue()
        self.pending = set()
        self.lock = threading.Lock()
        self.workers = []

    def start(self):
        n = max(1, min(int(CONFIG.get('image_workers', 3)), 8))
        for i in range(n):
            t = threading.Thread(target=self._worker, daemon=True, name=f'image-worker-{i+1}')
            t.start(); self.workers.append(t)

    def enqueue(self, code):
        code = re.sub(r'\D', '', str(code or ''))
        if len(code) != 9 or not CONFIG.get('auto_fetch_images', True):
            return
        if _find_existing_image(code):
            return
        # 'not_found'는 매번 재조회하지 않음. error는 다음 실행에서 다시 시도 가능.
        cached = DB.image_cache_get(code)
        if cached and cached.get('status') in ('ok', 'not_found'):
            return
        with self.lock:
            if code in self.pending:
                return
            self.pending.add(code)
        self.q.put(code)

    def _worker(self):
        while True:
            code = self.q.get()
            try:
                self._fetch(code)
            except Exception as e:
                DB.image_cache_set(code, 'error', error=str(e)[:500])
                print(f'[이미지 오류] {code}: {e}')
            finally:
                with self.lock:
                    self.pending.discard(code)
                self.q.task_done()

    def _fetch(self, code):
        key = str(CONFIG.get('service_key', '')).strip()
        if not key:
            return
        other = urlencode({'edi_code': code, 'pageNo': 1, 'numOfRows': 10, 'type': 'json'})
        url = f"{API_URL}?serviceKey={_api_service_key_for_url(key)}&{other}"
        req = Request(url, headers={'User-Agent': 'JvmAtcViewer/4.0'})
        try:
            with urlopen(req, timeout=15) as r:
                raw = r.read()
        except HTTPError as e:
            raise RuntimeError(f'API HTTP {e.code}')
        except URLError as e:
            raise RuntimeError(f'API 연결 오류: {e.reason}')

        try:
            data = json.loads(raw.decode('utf-8'))
        except Exception:
            raise RuntimeError('API 응답을 JSON으로 읽지 못함')

        header = data.get('header') or data.get('response', {}).get('header') or {}
        result_code = str(header.get('resultCode', '00'))
        if result_code not in ('00', '0'):
            raise RuntimeError(f"API {result_code}: {header.get('resultMsg','')}")

        body = data.get('body') or data.get('response', {}).get('body') or {}
        items_obj = body.get('items', [])
        items = items_obj.get('item', []) if isinstance(items_obj, dict) else items_obj
        if isinstance(items, dict): items = [items]
        if not isinstance(items, list): items = []

        exact = []
        for x in items:
            got = str(x.get('EDI_CODE') or x.get('edi_code') or x.get('ediCode') or '').strip()
            if got == code: exact.append(x)
        candidates = exact or items
        if not candidates:
            DB.image_cache_set(code, 'not_found')
            print(f'[이미지 없음] {code} API 검색결과 없음')
            return

        item = candidates[0]
        image_url = str(item.get('ITEM_IMAGE') or item.get('itemImage') or item.get('item_image') or '').strip()
        if not image_url:
            DB.image_cache_set(code, 'not_found')
            print(f'[이미지 없음] {code} ITEM_IMAGE 없음')
            return

        img_req = Request(image_url, headers={'User-Agent': 'Mozilla/5.0'})
        with urlopen(img_req, timeout=20) as r:
            content = r.read()
            ctype = (r.headers.get_content_type() or '').lower()
        if not content:
            raise RuntimeError('빈 이미지 응답')
        ext = '.png' if 'png' in ctype else ('.webp' if 'webp' in ctype else '.jpg')
        out = IMAGE_DIR / f'{code}{ext}'
        tmp = IMAGE_DIR / f'{code}{ext}.tmp'
        tmp.write_bytes(content)
        tmp.replace(out)
        DB.image_cache_set(code, 'ok', source_url=image_url)
        print(f'[이미지 저장] {code} -> {out.name}')


IMAGE_FETCHER = DrugImageFetcher()

def parse_block(block_text: str):
    lines = [x.strip() for x in block_text.splitlines() if x.strip()]
    device = None
    h = None
    d_lines = []
    p_lines = []

    for line in lines:
        if re.fullmatch(r'\|ATDPS\d+\|', line):
            device = line.strip('|')
        elif line.startswith('|H|'):
            h = split_fields(line)
        elif line.startswith('|D|'):
            d_lines.append(split_fields(line))
        elif line.startswith('|P|'):
            p_lines.append(split_fields(line))

    if not h or len(h) < 12:
        return None

    m = re.search(r'\[Date/Time\]\s*:\s*(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2})(?::(\d{2}))?', block_text)
    if m:
        sec = m.group(3) or '00'
        transferred_at = f'{m.group(1)} {m.group(2)}:{sec}'
    else:
        transferred_at = time.strftime('%Y-%m-%d %H:%M:%S')

    job_no = h[2]
    patient = h[3]
    # 실사용 로그 비교 결과: '-' 바로 다음 값, 0=연속 / 1=표준
    mode_flag = h[7] if len(h) > 7 else ''
    mode = '연속' if mode_flag == '0' else ('표준' if mode_flag == '1' else f'미확인({mode_flag})')
    rx_date = h[11] if len(h) > 11 else ''

    usage_labels = {}
    for p in p_lines:
        if len(p) > 4 and p[3] in {'B', 'L', 'D', 'N'}:
            usage_labels[p[3]] = p[4]

    drugs = []
    for d in d_lines:
        if len(d) < 19:
            continue
        doses = {key: (d[idx] if len(d) > idx else '0') for key, idx in TIME_FIELD_MAP}
        drugs.append(Drug(
            name=d[5], code=d[18], cassette=d[4], days=d[3], doses=doses
        ))

    groups = []
    for key, default_name in USAGE_KEYS:
        meds = []
        for drug in drugs:
            qty = drug.doses.get(key, '0')
            if positive(qty):
                meds.append({
                    'name': drug.name,
                    'qty': fmt_qty(qty),
                    'code': drug.code,
                    'cassette': drug.cassette,
                    'image_url': image_url_for(drug.code),
                })
        if meds:
            groups.append({'key': key, 'label': usage_labels.get(key, default_name), 'meds': meds})

    days = drugs[0].days if drugs else ''
    return {
        'device': device or '', 'job_no': job_no, 'patient': patient,
        'mode': mode, 'mode_flag': mode_flag, 'date': rx_date, 'days': days,
        'groups': groups, 'drug_count': len(drugs), 'transferred_at': transferred_at,
    }


def resolve_log_path():
    """Return a real log file path only.

    fixed_log_path must point to a file. If a directory is supplied by mistake,
    search that directory for the newest matching log instead of trying to open
    the directory as a file.
    """
    fixed = str(CONFIG.get('fixed_log_path', '')).strip()
    pattern = str(CONFIG.get('log_pattern', '*.log')).strip() or '*.log'

    if fixed:
        p = Path(fixed).expanduser()
        if p.is_file():
            return p
        if p.is_dir():
            files = [x for x in p.glob(pattern) if x.is_file()]
            return max(files, key=lambda x: x.stat().st_mtime) if files else None
        return None

    directory = str(CONFIG.get('log_directory', '')).strip()
    if not directory:
        return None

    d = Path(directory).expanduser()
    if not d.is_dir():
        return None

    files = [x for x in d.glob(pattern) if x.is_file()]
    return max(files, key=lambda x: x.stat().st_mtime) if files else None


class LogTailer(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self.current_path = None
        self.offset = 0
        self.buffer = b''
        self.stop_event = threading.Event()

    def load_existing(self, path: Path):
        data = path.read_bytes()
        self.offset = len(data)
        self.buffer = b''
        self._consume(data)

    def _consume(self, data: bytes):
        self.buffer += data
        marker = b'|END|'
        while True:
            idx = self.buffer.find(marker)
            if idx < 0:
                if len(self.buffer) > 2_000_000:
                    self.buffer = self.buffer[-500_000:]
                return
            end = idx + len(marker)
            chunk = self.buffer[:end]
            self.buffer = self.buffer[end:]
            try:
                text = chunk.decode('cp949', errors='replace')
                if 'Transferred PAM-Pro ==> ATDPS' in text and '|H|' in text and '|D|' in text:
                    order = parse_block(text)
                    if order:
                        DB.upsert(order)
                        print(f"[처방] {order['patient']} / {order['mode']} / {order['days']}일 / {order['transferred_at']}")
            except Exception as e:
                print(f'[파싱 오류] {e}')

    def run(self):
        interval = float(CONFIG.get('poll_interval_seconds', 0.5))
        while not self.stop_event.is_set():
            try:
                path = resolve_log_path()
                if path is None:
                    time.sleep(interval); continue
                if self.current_path != path:
                    self.current_path = path
                    self.offset = 0
                    self.buffer = b''
                    print(f'[로그] {path}')
                    self.load_existing(path)
                else:
                    size = path.stat().st_size
                    if size < self.offset:
                        self.offset = 0; self.buffer = b''
                    if size > self.offset:
                        with path.open('rb') as f:
                            f.seek(self.offset); data = f.read()
                        self.offset += len(data)
                        self._consume(data)
            except Exception as e:
                print(f'[로그 감시 오류] {e}')
            time.sleep(interval)


HTML = r'''<!doctype html>
<html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>ATC 조제검수 보조</title>
<style>
:root{font-family:Arial,'Noto Sans KR',sans-serif;color:#111;background:#f4f6f8}*{box-sizing:border-box}body{margin:0}
.top{position:sticky;top:0;background:#fff;border-bottom:1px solid #ddd;padding:12px 14px;z-index:10}.title{font-size:22px;font-weight:900}.sub{font-size:12px;color:#666;margin-top:3px}
.searchrow{display:flex;gap:8px;margin-top:10px}.search{flex:1;font-size:18px;padding:11px 13px;border:1px solid #bbb;border-radius:10px}.btn{border:0;background:#111;color:#fff;border-radius:10px;padding:0 16px;font-weight:800}
.wrap{max-width:1100px;margin:auto;padding:12px}.list{background:#fff;border-radius:14px;overflow:hidden;box-shadow:0 2px 10px #00000010}.row{padding:14px;border-bottom:1px solid #eee;display:flex;justify-content:space-between;gap:10px;cursor:pointer}.row:last-child{border-bottom:0}.row:active{background:#f0f2f4}
.name{font-size:22px;font-weight:900}.meta{font-size:13px;color:#666;margin-top:4px}.badge{align-self:center;padding:6px 9px;border-radius:999px;background:#eef1f4;font-weight:800;white-space:nowrap}.empty{text-align:center;color:#777;padding:50px 12px}
.back{display:inline-block;margin-bottom:10px;border:0;background:#fff;border-radius:9px;padding:9px 12px;font-weight:800}.order{background:#fff;border-radius:14px;overflow:hidden;box-shadow:0 2px 10px #00000012}.head{padding:16px;border-bottom:1px solid #eee;display:flex;justify-content:space-between;gap:10px}.patient{font-size:30px;font-weight:900}.group{padding:16px;border-bottom:1px solid #eee}.usage{font-size:22px;font-weight:900;margin-bottom:12px}.meds{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:10px}.med{display:grid;grid-template-columns:92px 1fr;gap:11px;border:1px solid #e0e4e7;border-radius:12px;padding:9px}.pic,.noimg{width:92px;height:92px;border-radius:9px;background:#f3f4f5}.pic{object-fit:contain}.noimg{display:flex;align-items:center;justify-content:center;text-align:center;color:#888;font-size:11px}.drug{font-size:17px;font-weight:850;line-height:1.25}.qty{font-size:26px;font-weight:900;margin-top:5px}.code{font-size:12px;color:#666;margin-top:5px;word-break:break-all}
@media(max-width:600px){.wrap{padding:8px}.meds{grid-template-columns:1fr}.patient{font-size:26px}}
</style></head><body>
<div class="top"><div class="title">ATC 조제검수 보조</div><div class="sub" id="status">로그 확인 중...</div><div class="searchrow"><input id="q" class="search" placeholder="환자명 또는 조제번호 검색" autocomplete="off"><button class="btn" onclick="loadList()">검색</button></div></div>
<main class="wrap" id="app"></main>
<script>
let orders=[]; let detailJob=null; const app=document.getElementById('app'); const q=document.getElementById('q');
function esc(s){return String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
function medHtml(m){let pic=m.image_url?`<img class="pic" src="${esc(m.image_url)}?t=${Date.now()}" onerror="this.style.display='none';this.nextElementSibling.style.display='flex'"><div class="noimg" style="display:none">이미지 준비 중<br>${esc(m.code)}</div>`:`<div class="noimg">이미지 없음<br>${esc(m.code)}</div>`;return `<div class="med">${pic}<div><div class="drug">${esc(m.name)}</div><div class="qty">${esc(m.qty)}알</div><div class="code">보험코드 ${esc(m.code)} · 카세트 ${esc(m.cassette)}</div></div></div>`}
function showDetail(job){detailJob=job;let o=orders.find(x=>x.job_no===job);if(!o)return;app.innerHTML=`<button class="back" onclick="renderList()">← 환자 목록</button><section class="order"><div class="head"><div><div class="patient">${esc(o.patient)}</div><div class="meta">${esc(o.transferred_at)} · ${esc(o.days)}일분 · 조제번호 ${esc(o.job_no)}${o.device?' · '+esc(o.device):''}</div></div><div class="badge">${esc(o.mode)} 조제</div></div>${o.groups.map(g=>`<div class="group"><div class="usage">${esc(g.label)}</div><div class="meds">${g.meds.map(medHtml).join('')}</div></div>`).join('')}</section>`;window.scrollTo(0,0)}
function renderList(){detailJob=null;if(!orders.length){app.innerHTML='<div class="empty">검색된 조제 환자가 없습니다.</div>';return}app.innerHTML=`<div class="list">${orders.map(o=>`<div class="row" onclick="showDetail('${esc(o.job_no)}')"><div><div class="name">${esc(o.patient)}</div><div class="meta">${esc(o.transferred_at)} · ${esc(o.days)}일분 · ${esc(o.job_no)}</div></div><div class="badge">${esc(o.mode)}</div></div>`).join('')}</div>`}
async function loadList(){try{let term=q.value.trim();let r=await fetch('/api/orders?q='+encodeURIComponent(term),{cache:'no-store'});let data=await r.json();orders=data.orders||[];document.getElementById('status').textContent=(data.log_path||'로그 파일 대기')+' · '+new Date().toLocaleTimeString();renderList()}catch(e){document.getElementById('status').textContent='연결 오류'}}
q.addEventListener('keydown',e=>{if(e.key==='Enter')loadList()});q.addEventListener('input',()=>{clearTimeout(window._t);window._t=setTimeout(loadList,250)});loadList();setInterval(()=>{if(detailJob){showDetail(detailJob)}else if(!q.value.trim()){loadList()}},5000);
</script></body></html>'''


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args): return

    def _send(self, status, content_type, body: bytes):
        self.send_response(status); self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body))); self.send_header('Cache-Control', 'no-store')
        self.end_headers(); self.wfile.write(body)

    def do_GET(self):
        parsed = urlparse(self.path); path = parsed.path
        if path == '/': return self._send(200, 'text/html; charset=utf-8', HTML.encode('utf-8'))
        if path == '/api/orders':
            qs = parse_qs(parsed.query); q = qs.get('q', [''])[0].strip()
            payload = {'log_path': str(resolve_log_path() or ''), 'orders': DB.recent(q=q, limit=int(CONFIG.get('max_orders',300)))}
            return self._send(200, 'application/json; charset=utf-8', json.dumps(payload, ensure_ascii=False).encode('utf-8'))
        if path.startswith('/images/by-code/'):
            code = re.sub(r'\D', '', unquote(path[len('/images/by-code/'):]))
            p = _find_existing_image(code)
            if not p:
                IMAGE_FETCHER.enqueue(code)
                return self._send(404, 'text/plain; charset=utf-8', b'not found')
            ctype = mimetypes.guess_type(str(p))[0] or 'application/octet-stream'
            return self._send(200, ctype, p.read_bytes())
        if path.startswith('/images/'):
            name = Path(unquote(path[len('/images/'):])).name; p = IMAGE_DIR / name
            if not p.exists() or not p.is_file(): return self._send(404, 'text/plain; charset=utf-8', b'not found')
            ctype = mimetypes.guess_type(str(p))[0] or 'application/octet-stream'
            return self._send(200, ctype, p.read_bytes())
        return self._send(404, 'text/plain; charset=utf-8', b'not found')


def get_lan_ip():
    try:
        s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM); s.connect(('8.8.8.8',80)); ip=s.getsockname()[0]; s.close(); return ip
    except Exception: return '127.0.0.1'


def main():
    IMAGE_FETCHER.start()
    tailer=LogTailer(); tailer.start(); host=CONFIG.get('host','0.0.0.0'); port=int(CONFIG.get('port',5000))
    server=ThreadingHTTPServer((host,port),Handler)
    print('\n=============================================')
    print(' JVM ATC 조제검수 보조 v4')
    print(f' PC에서:     http://127.0.0.1:{port}')
    print(f' 태블릿에서: http://{get_lan_ip()}:{port}')
    print(f' DB:         {DB_PATH}')
    print(f" 이미지 API: {'사용' if str(CONFIG.get('service_key','')).strip() else '서비스키 미설정'}")
    print(' 종료: Ctrl+C\n=============================================')
    try: server.serve_forever()
    except KeyboardInterrupt: pass
    finally: tailer.stop_event.set(); server.server_close()

if __name__=='__main__': main()
