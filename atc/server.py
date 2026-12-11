import base64
import hashlib
import hmac
import json
import logging
import mimetypes
import os
import re
import secrets
import tempfile
import threading
from io import BytesIO
import time
from http import cookies
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlparse, parse_qs, unquote, quote

from .code_utils import normalize_drug_code
from .config import save_config
from .version import VERSION, UPDATE_REPOSITORY
from .cassette_analysis import CassetteAnalyzer


def _pin_hash(pin, salt=None):
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac('sha256', str(pin).encode('utf-8'), salt.encode('ascii'), 180000).hex()
    return f'{salt}${digest}'


def _pin_verify(pin, stored):
    try:
        salt, expected = str(stored or '').split('$', 1)
        got = _pin_hash(pin, salt).split('$', 1)[1]
        return hmac.compare_digest(got, expected)
    except Exception:
        return False


class WebServer:
    def __init__(self, resource_dir, data_dir, cfg, db, locator, images, cabinet_photos, app=None):
        self.resource_dir = Path(resource_dir)
        self.data_dir = Path(data_dir)
        self.cfg = cfg
        self.db = db
        self.locator = locator
        self.images = images
        self.cabinet_photos = cabinet_photos
        self.app = app
        self.httpd = None
        self.log = logging.getLogger('web')
        self.sessions = {}
        self.sessions_lock = threading.Lock()
        self.cassette_analyzer = CassetteAnalyzer(locator, db)
        self.cassette_jobs = {}
        self.cassette_jobs_lock = threading.Lock()

    def _orders_payload(self, q='', device=''):
        # 사용자 웹은 '오늘 조제분'만 표시한다. 과거 처방은 DB에 그대로 보존되며
        # 관리자/카세트 분석에서 계속 사용할 수 있다. 목록은 요약 컬럼만 읽고,
        # 약품/이미지/위치는 환자가 상세화면을 열 때 해당 처방 1건만 조회한다.
        orders = self.db.recent_summaries(
            q, device, self.cfg.get('max_orders', 500), today_only=True
        )
        return {'log_path': str(self.locator.active_log() or ''), 'orders': orders}

    def _order_detail_payload(self, job_no):
        order = self.db.get_order(job_no)
        if not order:
            return None

        # 한 처방 안에서 같은 약이 여러 복용시간에 반복되므로 코드/표시코드 조회는 캐시한다.
        code_cache = {}
        display_cache = {}
        image_cache = {}
        location_cache = {}
        for group in order.get('groups', []):
            for med in group.get('meds', []):
                raw_code = med.get('code','')
                internal_code = code_cache.get(raw_code)
                if internal_code is None:
                    internal_code = self.db.resolve_drug_code(raw_code)
                    code_cache[raw_code] = internal_code

                loc_key = (internal_code, str(med.get('qty','')))
                info = location_cache.get(loc_key)
                if info is None:
                    info = self.db.resolve_location(internal_code, med.get('qty',''))
                    location_cache[loc_key] = info

                if internal_code not in display_cache:
                    display_cache[internal_code] = self.db.display_drug_code(internal_code) or raw_code
                med['display_code'] = display_cache[internal_code]

                if internal_code not in image_cache:
                    image_cache[internal_code] = bool(internal_code and self.images.existing(internal_code))
                med['image_url'] = f"/images/by-code/{quote(internal_code, safe='')}" if image_cache[internal_code] else med.get('image_url')
                med['location'] = info.get('location','')
                med['locations'] = info.get('locations',[])
                med['location_parts'] = info.get('location_parts',[])
                med['location_dose'] = info.get('location_dose','')
                med['managed_cassette'] = info.get('cassette','')
                med['cassette_manual'] = info.get('cassette_manual',False)
        return order

    def _new_session(self):
        token = secrets.token_urlsafe(32)
        ttl = max(1, float(self.cfg.get('admin_session_hours') or 12)) * 3600
        with self.sessions_lock:
            self.sessions[token] = time.time() + ttl
        return token

    def _session_valid(self, token):
        if not token:
            return False
        now = time.time()
        with self.sessions_lock:
            expired = [k for k,v in self.sessions.items() if v < now]
            for k in expired: self.sessions.pop(k, None)
            exp = self.sessions.get(token)
            if exp and exp >= now:
                return True
        return False

    def _logout(self, token):
        with self.sessions_lock:
            self.sessions.pop(token, None)

    def _cassette_settings(self):
        try: c1 = int(self.cfg.get('cassette_capacity_device1') or 200)
        except Exception: c1 = 200
        try: c2 = int(self.cfg.get('cassette_capacity_device2') or 200)
        except Exception: c2 = 200
        try: rc = int(self.cfg.get('cassette_recommend_count') or 0)
        except Exception: rc = 0
        return {
            'capacity1': max(1, min(c1, 1000)),
            'capacity2': max(1, min(c2, 1000)),
            'recommend_count': max(0, min(rc, 5000)),
        }

    def _start_cassette_job(self, start, end, force=True):
        job_id = secrets.token_urlsafe(12)
        now = time.time()
        with self.cassette_jobs_lock:
            # 오래된 작업 상태 정리
            for k in list(self.cassette_jobs):
                if now - self.cassette_jobs[k].get('created_at', now) > 6 * 3600:
                    self.cassette_jobs.pop(k, None)
            self.cassette_jobs[job_id] = {
                'id': job_id, 'state': 'running', 'progress': 0,
                'phase': '분석 준비', 'detail': '', 'created_at': now,
            }

        def update(percent, phase, detail=''):
            with self.cassette_jobs_lock:
                job = self.cassette_jobs.get(job_id)
                if not job: return
                job.update(progress=max(0, min(100, int(percent))), phase=str(phase or ''), detail=str(detail or ''))

        def worker():
            try:
                result = self.cassette_analyzer.analyze(start, end, force=force, progress=update)
                with self.cassette_jobs_lock:
                    job = self.cassette_jobs.get(job_id)
                    if job:
                        job.update(state='done', progress=100, phase='분석 완료', detail=f"처방 {result.get('orders',0):,}건", result=result)
            except Exception as e:
                self.log.exception('카세트 분석 작업 실패')
                with self.cassette_jobs_lock:
                    job = self.cassette_jobs.get(job_id)
                    if job:
                        job.update(state='error', phase='분석 실패', detail=str(e), error=str(e))
        threading.Thread(target=worker, daemon=True, name=f'cassette-{job_id[:6]}').start()
        return job_id

    def _cassette_job(self, job_id):
        with self.cassette_jobs_lock:
            job = self.cassette_jobs.get(str(job_id or ''))
            return dict(job) if job else None

    def handler_class(self):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                outer.log.debug('%s - %s', self.address_string(), fmt % args)

            def sendb(self, status, ctype, b, headers=None, cache='no-store'):
                self.send_response(status)
                self.send_header('Content-Type', ctype)
                self.send_header('Content-Length', str(len(b)))
                self.send_header('Cache-Control', cache)
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.send_header('X-Frame-Options', 'SAMEORIGIN')
                if headers:
                    for k,v in headers.items(): self.send_header(k, v)
                self.end_headers()
                self.wfile.write(b)

            def sendj(self, obj, status=200, headers=None):
                self.sendb(status, 'application/json; charset=utf-8', json.dumps(obj, ensure_ascii=False).encode('utf-8'), headers=headers)

            def query(self, u):
                return parse_qs(u.query)

            def read_json(self):
                try:
                    n = int(self.headers.get('Content-Length') or 0)
                except Exception:
                    n = 0
                if n <= 0:
                    return {}
                if n > 32 * 1024 * 1024:
                    raise ValueError('요청 크기가 너무 큽니다.')
                raw = self.rfile.read(n)
                return json.loads(raw.decode('utf-8')) if raw else {}

            def _cookie_token(self):
                raw = self.headers.get('Cookie') or ''
                try:
                    jar = cookies.SimpleCookie(); jar.load(raw)
                    m = jar.get('dispense_admin')
                    return m.value if m else ''
                except Exception:
                    return ''

            def _is_localhost(self):
                return self.client_address[0] in {'127.0.0.1', '::1'}

            def _admin_ok(self):
                return outer._session_valid(self._cookie_token())

            def _require_admin(self):
                if self._admin_ok(): return True
                self.sendj({'status':'unauthorized'}, 401)
                return False

            def _serve_file(self, f, ctype=None, cache='no-store'):
                f = Path(f)
                if not f.is_file(): return self.sendb(404, 'text/plain; charset=utf-8', b'not found')
                return self.sendb(200, ctype or mimetypes.guess_type(str(f))[0] or 'application/octet-stream', f.read_bytes(), cache=cache)

            def _serve_root(self):
                return self._serve_file(outer.resource_dir / 'web' / 'user_page.html', 'text/html; charset=utf-8')

            def _serve_admin(self):
                return self._serve_file(outer.resource_dir / 'web' / 'admin_page.html', 'text/html; charset=utf-8')

            def _serve_drug_image(self, path):
                code = normalize_drug_code(unquote(path.split('/')[-1]))
                code = outer.db.resolve_drug_code(code)
                f = outer.images.existing(code)
                if not f: return self.sendb(404,'text/plain',b'not found')
                return self._serve_file(f)

            def _serve_location_image(self, path):
                try: pid = int(unquote(path.split('/')[-1]))
                except Exception: return self.sendb(404,'text/plain',b'not found')
                f = outer.cabinet_photos.path_for(pid)
                if not f: return self.sendb(404,'text/plain',b'not found')
                return self._serve_file(f)

            def _admin_status(self):
                ip = outer.app.lan_ip() if outer.app else '127.0.0.1'
                port = int(outer.cfg.get('port',5000))
                return {
                    'status':'ok','version':VERSION,
                    'server': {'ip':ip,'port':port,'user_url':f'http://{ip}:{port}/','admin_url':f'http://{ip}:{port}/admin'},
                    'pampro': str(outer.locator.find() or ''), 'active_log': str(outer.locator.active_log() or ''),
                    'data_dir': str(outer.data_dir), 'image_counts': outer.db.image_counts(),
                    'github_repo': UPDATE_REPOSITORY,
                    'update_configured': bool(outer.app and outer.app.updater.configured()),
                    'admin_pin_set': bool(outer.cfg.get('admin_pin_hash')),
                }

            def _drug_payload(self, q=''):
                rows = outer.db.drug_master_list(q=q, include_inactive=True)
                out=[]
                for r in rows:
                    code=r.get('code','')
                    loc=outer.db.resolve_location(code,'1')
                    rr=dict(r)
                    rr['display_code']=r.get('external_code') or code
                    rr['location']=loc.get('location','')
                    rr['cassette']=loc.get('cassette','')
                    rr['image_ok']=bool(outer.images.existing(code))
                    out.append(rr)
                return out

            def do_GET(self):
                u = urlparse(self.path); p = u.path; qs = self.query(u)
                try:
                    if p == '/': return self._serve_root()
                    if p in {'/admin','/admin/'}: return self._serve_admin()
                    if p == '/manifest.webmanifest': return self._serve_file(outer.resource_dir/'web'/'manifest.webmanifest','application/manifest+json; charset=utf-8', cache='public, max-age=3600')
                    if p == '/sw.js': return self._serve_file(outer.resource_dir/'web'/'sw.js','application/javascript; charset=utf-8', cache='no-cache')
                    if p == '/assets/dispensing.png': return self._serve_file(outer.resource_dir/'assets'/'dispensing.png','image/png', cache='public, max-age=86400')
                    if p == '/api/orders':
                        q = qs.get('q',[''])[0].strip(); device = qs.get('device',[''])[0].strip()
                        return self.sendj(outer._orders_payload(q, device))
                    if p == '/api/order':
                        job_no = qs.get('job_no',[''])[0].strip()
                        order = outer._order_detail_payload(job_no)
                        if not order: return self.sendj({'status':'not_found'},404)
                        return self.sendj({'status':'ok','order':order})
                    if p == '/api/location-visual':
                        location = qs.get('location',[''])[0].strip(); visual = outer.cabinet_photos.visual_for_location(location)
                        if not visual: return self.sendj({'status':'not_found','location':location},404)
                        return self.sendj({'status':'ok','location':location,'title':visual.get('title',''),'image_url':visual.get('image_url',''),'shape':visual.get('shape','ellipse'),'x1':visual.get('x1',0),'y1':visual.get('y1',0),'x2':visual.get('x2',1),'y2':visual.get('y2',1)})
                    if p.startswith('/images/by-code/'): return self._serve_drug_image(p)
                    if p.startswith('/location-images/'): return self._serve_location_image(p)
                    if p.startswith('/api/image-candidates/'):
                        code=p.split('/')[-1]; name=qs.get('name',[''])[0]
                        return self.sendj({'candidates':outer.images.search_candidates(code,name)})

                    # 관리자 인증 전 상태 확인은 허용
                    if p == '/api/admin/auth-state':
                        return self.sendj({'authenticated':self._admin_ok(),'pin_set':bool(outer.cfg.get('admin_pin_hash')),'setup_allowed':self._is_localhost()})
                    if p.startswith('/api/admin/') and not self._require_admin(): return
                    if p == '/api/admin/status': return self.sendj(self._admin_status())
                    if p == '/api/admin/drugs': return self.sendj({'rows':self._drug_payload(qs.get('q',[''])[0].strip())})
                    if p == '/api/admin/drug':
                        code=qs.get('code',[''])[0]; row=outer.db.drug_master_get(code)
                        if not row:return self.sendj({'status':'not_found'},404)
                        row['display_code']=outer.db.display_drug_code(row['code']) or row['code']
                        row['aliases']=outer.db.drug_code_aliases(row['code'])
                        row['location_1']=outer.db.resolve_location(row['code'],'1')
                        return self.sendj(row)
                    if p == '/api/admin/locations': return self.sendj({'rows':outer.db.location_inventory()})
                    if p == '/api/admin/photos': return self.sendj({'photos':outer.db.cabinet_photo_list(),'regions':outer.db.location_regions()})
                    if p == '/api/admin/cassette/settings':
                        return self.sendj({'status':'ok', **outer._cassette_settings()})
                    if p == '/api/admin/cassette/progress':
                        job=outer._cassette_job(qs.get('job',[''])[0])
                        if not job: return self.sendj({'status':'not_found','error':'분석 작업을 찾을 수 없습니다.'},404)
                        return self.sendj(job)
                    if p == '/api/admin/cassette/analyze':
                        # 구버전 웹과의 호환용 동기 분석
                        start=qs.get('start',[''])[0].strip(); end=qs.get('end',[''])[0].strip()
                        if not start or not end: return self.sendj({'status':'error','error':'분석 시작일과 종료일을 입력해 주세요.'},400)
                        return self.sendj(outer.cassette_analyzer.analyze(start,end,force=qs.get('force',['0'])[0]=='1'))
                    if p == '/api/admin/cassette/export':
                        start=qs.get('start',[''])[0].strip(); end=qs.get('end',[''])[0].strip(); q=qs.get('q',[''])[0].strip().lower()
                        sort_key=qs.get('sort',['score'])[0].strip() or 'score'; sort_desc=qs.get('desc',['1'])[0] != '0'
                        if not start or not end: return self.sendj({'status':'error','error':'분석 시작일과 종료일을 입력해 주세요.'},400)
                        data=outer.cassette_analyzer.analyze(start,end,force=False)
                        all_rows=list(data.get('new_candidates') or [])
                        rank_map={str(r.get('display_code') or ''): int(r.get('recommend_rank') or i) for i,r in enumerate(all_rows,1)}
                        rows=list(all_rows)
                        if q:
                            def hit(r):
                                vals=[r.get('name',''),r.get('display_code',''),r.get('company',''),r.get('ingredient',''),r.get('main_ingredient_code',''),r.get('dosage_form','')]
                                vals += [x.get('name','') for x in (r.get('top_pairs') or [])]
                                vals += [x.get('name','') for x in (r.get('same_ingredient_candidates') or [])]
                                return any(q in str(v or '').lower() for v in vals)
                            rows=[r for r in rows if hit(r)]
                        def sort_val(r):
                            if sort_key == 'rank': return rank_map.get(str(r.get('display_code') or ''), 10**9)
                            if sort_key == 'priority_value': return -rank_map.get(str(r.get('display_code') or ''), 10**9)
                            if sort_key == 'pair_sort': return ', '.join(str(x.get('name','')) for x in (r.get('top_pairs') or []))
                            if sort_key == 'same_ing_sort': return ', '.join(str(x.get('name','')) for x in (r.get('same_ingredient_candidates') or []))
                            v=r.get(sort_key,'')
                            if isinstance(v,(int,float)): return v
                            return str(v or '').lower()
                        rows=sorted(rows,key=sort_val,reverse=sort_desc)
                        settings=outer._cassette_settings()
                        free=max(0,settings['capacity1']-int(data.get('inventory',{}).get('device1') or 0))+max(0,settings['capacity2']-int(data.get('inventory',{}).get('device2') or 0))
                        priority_n=settings['recommend_count'] or free
                        try:
                            from openpyxl import Workbook
                            from openpyxl.utils import get_column_letter
                            wb=Workbook(); ws=wb.active; ws.title='신규카세트추천'
                            headers=['우선추천','추천순위','추천점수','상품명','보험/식별코드','회사','성분명','주성분코드','제형','해결가능 STS건','분할포함건','사용일수','STS 총알수','1일 권장 유지량(P90)','분할 준비량(P90)','1호기 효율(%)','2호기 효율(%)','같이 나오는 약','동일성분 후보']
                            ws.append(headers)
                            for r in rows:
                                rank=rank_map.get(str(r.get('display_code') or ''), int(r.get('recommend_rank') or 999999))
                                pairs=', '.join(f"{x.get('name','')}({x.get('count',0)})" for x in (r.get('top_pairs') or [])[:4])
                                same=', '.join(f"{x.get('name','')} {x.get('company','')}".strip() for x in (r.get('same_ingredient_candidates') or [])[:8])
                                split_txt=', '.join(f"{x.get('dose','')}T {x.get('recommended_pieces',0)}개" for x in (r.get('split_prep') or [])); ws.append(['Y' if rank<=priority_n else '',rank,r.get('score',0),r.get('name',''),r.get('display_code',''),r.get('company',''),r.get('ingredient',''),r.get('main_ingredient_code',''),r.get('dosage_form',''),r.get('benefit_rx',0),r.get('split_rx',0),r.get('days_seen',0),r.get('sts_tablets',0),r.get('whole_daily_p90',0),split_txt,r.get('eff1',0),r.get('eff2',0),pairs,same])
                            for cell in ws[1]: cell.font=cell.font.copy(bold=True)
                            ws.freeze_panes='A2'; ws.auto_filter.ref=ws.dimensions
                            widths=[10,10,12,28,18,18,30,18,18,16,14,12,14,20,30,14,14,42,42]
                            for i,w in enumerate(widths,1): ws.column_dimensions[get_column_letter(i)].width=w
                            info=wb.create_sheet('지표설명')
                            info.append(['항목','설명'])
                            info.append(['우선추천',f"추천점수 상위 {priority_n}개. 우선추천 개수 0이면 현재 빈 슬롯 합계를 사용합니다."])
                            info.append(['추천점수','해결가능 STS건×100 + 사용일수×5 + ln(1+STS 총알수). 수동조제 횟수를 가장 크게 반영합니다.'])
                            info.append(['1/2호기 효율','해당 약을 그 호기에 배치한다고 가정했을 때, 그 약이 포함된 처방의 약품 항목 중 해당 호기 카세트로 함께 처리 가능한 비율의 평균입니다. 과거 실제 라우팅 호기는 사용하지 않습니다.'])
                            info.append(['1일 권장 유지량(P90)','해당 약을 실제 사용한 날짜별 조제 소모량의 90백분위를 올림한 값입니다. 30일분 처방은 전송 당일 30일분 전체를 조제한 것으로 계산합니다.'])
                            info.append(['분할 준비량(P90)','0.5T/0.25T/0.33T 등 분할 크기별로 실제 사용일의 조각 개수 P90을 계산합니다.'])
                            for cell in info[1]: cell.font=cell.font.copy(bold=True)
                            info.column_dimensions['A'].width=22; info.column_dimensions['B'].width=100
                            bio=BytesIO(); wb.save(bio); b=bio.getvalue()
                        except Exception as e:
                            return self.sendj({'status':'error','error':f'Excel 생성 실패: {e}'},500)
                        fname=quote(f'카세트_신규제작추천_{start}_{end}.xlsx')
                        return self.sendb(200,'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',b,headers={'Content-Disposition':f"attachment; filename*=UTF-8''{fname}"})
                    if p == '/api/admin/cassette/stock/export':
                        start=qs.get('start',[''])[0].strip(); end=qs.get('end',[''])[0].strip(); q=qs.get('q',[''])[0].strip().lower()
                        sort_key=qs.get('sort',['whole_daily_p90'])[0].strip() or 'whole_daily_p90'; sort_desc=qs.get('desc',['1'])[0] != '0'
                        if not start or not end: return self.sendj({'status':'error','error':'분석 시작일과 종료일을 입력해 주세요.'},400)
                        data=outer.cassette_analyzer.analyze(start,end,force=False)
                        rows=[r for r in (data.get('stock_rows') or data.get('rows') or []) if int(r.get('whole_daily_p90') or 0)>0 or (r.get('split_prep') or [])]
                        def stock_cur(r):
                            a=str(r.get('current_assignment') or 'none')
                            if a=='1': return f"1호기 #{r.get('cassette1','')}"
                            if a=='2': return f"2호기 #{r.get('cassette2','')}"
                            if a=='both': return f"1호기 #{r.get('cassette1','')} · 2호기 #{r.get('cassette2','')}"
                            return '없음'
                        if q:
                            rows=[r for r in rows if q in ' '.join([str(r.get('name','')),str(r.get('display_code','')),str(r.get('company','')),str(r.get('ingredient','')),stock_cur(r),' '.join(str(x.get('dose','')) for x in (r.get('split_prep') or []))]).lower()]
                        def stock_sort_val(r):
                            if sort_key == 'current_label': return stock_cur(r)
                            v=r.get(sort_key,'')
                            if isinstance(v,(int,float)): return v
                            return str(v or '').lower()
                        rows=sorted(rows,key=stock_sort_val,reverse=sort_desc)
                        try:
                            from openpyxl import Workbook
                            from openpyxl.utils import get_column_letter
                            wb=Workbook(); ws=wb.active; ws.title='1일권장준비량'
                            headers=['상품명','보험/식별코드','회사','현재 카세트','처방건수','온전한 알 사용일','1일 권장 유지량(P90)','사용일 평균','1일 최대','분할 준비량(P90)','분할 평균/최대']
                            ws.append(headers)
                            for r in rows:
                                split_rec=', '.join(f"{x.get('dose','')}T {x.get('recommended_pieces',0)}개" for x in (r.get('split_prep') or []))
                                split_detail=', '.join(f"{x.get('dose','')}T 평균 {x.get('avg_pieces',0)} / 최대 {x.get('max_pieces',0)}" for x in (r.get('split_prep') or []))
                                ws.append([r.get('name',''),r.get('display_code',''),r.get('company',''),stock_cur(r),r.get('rx_count',0),r.get('whole_use_days',0),r.get('whole_daily_p90',0),r.get('whole_daily_avg',0),r.get('whole_daily_max',0),split_rec,split_detail])
                            for cell in ws[1]: cell.font=cell.font.copy(bold=True)
                            ws.freeze_panes='A2'; ws.auto_filter.ref=ws.dimensions
                            widths=[28,18,18,28,12,16,22,14,14,36,48]
                            for i,w in enumerate(widths,1): ws.column_dimensions[get_column_letter(i)].width=w
                            info=wb.create_sheet('계산기준')
                            info.append(['항목','설명'])
                            info.append(['P90','해당 약/분할 규격을 실제 사용한 날짜의 일별 소모량을 정렬해 90백분위(nearest-rank)를 선택하고 알/조각 단위로 올림합니다. 대략 사용일의 90%를 커버하는 준비량입니다.'])
                            info.append(['온전한 알약','각 복용시점의 정수 부분을 처방일수만큼 합산합니다. 예: 30일분 1T 아침+저녁은 전송일에 60알 소모로 계산합니다.'])
                            info.append(['분할 조각','각 복용시점의 소수 부분을 규격별 조각 수로 셉니다. 예: 30일분 0.5T 아침+저녁은 0.5T 조각 60개로 계산합니다.'])
                            info.append(['주의','현재 v5.1.4 기반 분석과 동일하게 FillLog 전송을 집계합니다. 재전송/취소 정제 규칙은 이 버전에서 별도로 추가하지 않았습니다.'])
                            for cell in info[1]: cell.font=cell.font.copy(bold=True)
                            info.column_dimensions['A'].width=20; info.column_dimensions['B'].width=110
                            bio=BytesIO(); wb.save(bio); b=bio.getvalue()
                        except Exception as e:
                            return self.sendj({'status':'error','error':f'Excel 생성 실패: {e}'},500)
                        fname=quote(f'카세트_1일권장준비량_{start}_{end}.xlsx')
                        return self.sendb(200,'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',b,headers={'Content-Disposition':f"attachment; filename*=UTF-8''{fname}"})
                    if p == '/api/admin/cassette/duplicate/export':
                        start=qs.get('start',[''])[0].strip(); end=qs.get('end',[''])[0].strip(); q=qs.get('q',[''])[0].strip().lower()
                        sort_key=qs.get('sort',['rx_count'])[0].strip() or 'rx_count'; sort_desc=qs.get('desc',['1'])[0] != '0'
                        if not start or not end: return self.sendj({'status':'error','error':'분석 시작일과 종료일을 입력해 주세요.'},400)
                        data=outer.cassette_analyzer.analyze(start,end,force=False)
                        rows=list(data.get('duplicate_candidates') or [])
                        if q:
                            rows=[r for r in rows if q in ' '.join([str(r.get('name','')),str(r.get('display_code','')),str(r.get('company','')),str(r.get('ingredient',''))]).lower()]
                        def dup_sort_val(r):
                            if sort_key == 'current_label': return {'1':'1호기','2':'2호기','both':'양쪽','none':'미배치'}.get(str(r.get('current_assignment') or ''),'')
                            if sort_key == 'pair_sort': return ', '.join(str(x.get('name','')) for x in (r.get('top_pairs') or []))
                            v=r.get(sort_key,'')
                            if isinstance(v,(int,float)): return v
                            return str(v or '').lower()
                        rows=sorted(rows,key=dup_sort_val,reverse=sort_desc)
                        try:
                            from openpyxl import Workbook
                            from openpyxl.utils import get_column_letter
                            wb=Workbook(); ws=wb.active; ws.title='중복카세트후보'
                            headers=['순위','상품명','보험/식별코드','현재배치','처방건수','1호기 효율(%)','2호기 효율(%)','권장배치','같이 나오는 약']
                            ws.append(headers)
                            for r in rows:
                                cur={'1':'1호기','2':'2호기','both':'양쪽','none':'미배치'}.get(str(r.get('current_assignment') or ''),'')
                                rec={'1':'1호기','2':'2호기','both':'양쪽','none':'미배치'}.get(str(r.get('recommended_assignment') or ''),'')
                                pairs=', '.join(f"{x.get('name','')}({x.get('count',0)})" for x in (r.get('top_pairs') or [])[:4])
                                ws.append([r.get('duplicate_rank',''),r.get('name',''),r.get('display_code',''),cur,r.get('rx_count',0),r.get('eff1',0),r.get('eff2',0),rec,pairs])
                            for cell in ws[1]: cell.font=cell.font.copy(bold=True)
                            ws.freeze_panes='A2'; ws.auto_filter.ref=ws.dimensions
                            widths=[9,28,18,12,12,14,14,12,48]
                            for i,w in enumerate(widths,1): ws.column_dimensions[get_column_letter(i)].width=w
                            bio=BytesIO(); wb.save(bio); b=bio.getvalue()
                        except Exception as e:
                            return self.sendj({'status':'error','error':f'Excel 생성 실패: {e}'},500)
                        fname=quote(f'카세트_중복검토후보_{start}_{end}.xlsx')
                        return self.sendb(200,'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',b,headers={'Content-Disposition':f"attachment; filename*=UTF-8''{fname}"})
                    if p == '/api/admin/update/check':
                        if not outer.app:return self.sendj({'status':'error','error':'updater unavailable'},500)
                        return self.sendj(outer.app.updater.check_latest(force=True))
                    return self.sendb(404,'text/plain',b'not found')
                except Exception as e:
                    outer.log.exception('GET %s 실패', p)
                    return self.sendj({'status':'error','error':str(e)},500)

            def do_POST(self):
                u = urlparse(self.path); p = u.path; qs = self.query(u)
                try:
                    # 기존 사용자 페이지 이미지 작업
                    if p.startswith('/api/image-retry/'):
                        code=p.split('/')[-1]; name=qs.get('name',[''])[0]
                        return self.sendj({'status':outer.images.fetch_exact(code,name,False)})
                    if p.startswith('/api/image-select/'):
                        code=p.split('/')[-1]; seq=qs.get('item_seq',[''])[0]; name=qs.get('name',[''])[0]
                        outer.images.select_candidate(code,seq,name); return self.sendj({'status':'ok'})

                    data = self.read_json()
                    if p == '/api/admin/setup-pin':
                        if outer.cfg.get('admin_pin_hash'):
                            return self.sendj({'status':'already_set'},409)
                        if not self._is_localhost():
                            return self.sendj({'status':'forbidden','error':'최초 PIN 설정은 ATC 컴퓨터에서만 가능합니다.'},403)
                        pin=str(data.get('pin') or '').strip()
                        if not re.fullmatch(r'\d{4,8}',pin): return self.sendj({'status':'error','error':'PIN은 숫자 4~8자리로 입력해 주세요.'},400)
                        outer.cfg['admin_pin_hash']=_pin_hash(pin); save_config(outer.cfg)
                        token=outer._new_session()
                        return self.sendj({'status':'ok'}, headers={'Set-Cookie':f'dispense_admin={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age=43200'})
                    if p == '/api/admin/login':
                        pin=str(data.get('pin') or '').strip()
                        if not _pin_verify(pin, outer.cfg.get('admin_pin_hash')):
                            return self.sendj({'status':'error','error':'PIN이 올바르지 않습니다.'},401)
                        token=outer._new_session(); max_age=int(float(outer.cfg.get('admin_session_hours') or 12)*3600)
                        return self.sendj({'status':'ok'}, headers={'Set-Cookie':f'dispense_admin={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age={max_age}'})
                    if p == '/api/admin/logout':
                        outer._logout(self._cookie_token())
                        return self.sendj({'status':'ok'}, headers={'Set-Cookie':'dispense_admin=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0'})

                    if p.startswith('/api/admin/') and not self._require_admin(): return

                    if p == '/api/admin/config':
                        # v5.1.2부터 업데이트 저장소는 배포자가 고정한다. 구버전 웹 요청과의 호환만 유지한다.
                        if data.get('github_asset_name') is not None:
                            outer.cfg['github_asset_name']=str(data.get('github_asset_name') or '').strip() or '조제검수_보조.exe'
                        save_config(outer.cfg); return self.sendj({'status':'ok','github_repo':UPDATE_REPOSITORY})
                    if p == '/api/admin/change-pin':
                        old=str(data.get('old_pin') or ''); new=str(data.get('new_pin') or '')
                        if not _pin_verify(old, outer.cfg.get('admin_pin_hash')): return self.sendj({'status':'error','error':'현재 PIN이 올바르지 않습니다.'},401)
                        if not re.fullmatch(r'\d{4,8}',new): return self.sendj({'status':'error','error':'새 PIN은 숫자 4~8자리로 입력해 주세요.'},400)
                        outer.cfg['admin_pin_hash']=_pin_hash(new); save_config(outer.cfg); return self.sendj({'status':'ok'})
                    if p == '/api/admin/drug/save':
                        code=str(data.get('code') or '').strip(); original=str(data.get('original_code') or '').strip()
                        vals=dict(data.get('values') or {})
                        if not code:return self.sendj({'status':'error','error':'보험/식별코드를 입력해 주세요.'},400)
                        if original:
                            internal=outer.db.resolve_drug_code(original)
                            if internal and code != (outer.db.display_drug_code(internal) or ''):
                                outer.db.drug_master_set_external_code(internal, code)
                            code=internal or code
                        row=outer.db.drug_master_upsert(code, vals, source='MANUAL', overwrite=True)
                        return self.sendj({'status':'ok','row':row})
                    if p == '/api/admin/drug/delete':
                        code=str(data.get('code') or '')
                        outer.db.drug_master_delete(code); return self.sendj({'status':'ok'})
                    if p == '/api/admin/drug/active':
                        outer.db.drug_master_set_active(str(data.get('code') or ''), bool(data.get('active'))); return self.sendj({'status':'ok'})
                    if p == '/api/admin/location/save':
                        code=str(data.get('code') or ''); dose=str(data.get('dose') or '1'); location=str(data.get('location') or '')
                        row=outer.db.drug_master_get(code) or {}; name=row.get('product_name','')
                        outer.db.set_location(code,dose,name,location,str(data.get('note') or ''),'MANUAL',merge=False)
                        if data.get('cassette') is not None: outer.db.set_manual_cassette(code,name,str(data.get('cassette') or ''))
                        return self.sendj({'status':'ok'})
                    if p == '/api/admin/location/delete-dose':
                        outer.db.delete_location_dose(str(data.get('code') or ''), str(data.get('dose') or '1'), reason='웹 관리자 삭제'); return self.sendj({'status':'ok'})
                    if p == '/api/admin/location/reset-drug':
                        outer.db.reset_location_drug(str(data.get('code') or '')); return self.sendj({'status':'ok'})
                    if p == '/api/admin/cassette/settings':
                        try:
                            c1=int(data.get('capacity1') or 200); c2=int(data.get('capacity2') or 200); rc=int(data.get('recommend_count') or 0)
                        except Exception:
                            return self.sendj({'status':'error','error':'카세트 수는 숫자로 입력해 주세요.'},400)
                        if not (1 <= c1 <= 1000 and 1 <= c2 <= 1000 and 0 <= rc <= 5000):
                            return self.sendj({'status':'error','error':'최대 카세트는 1~1000, 우선추천 개수는 0~5000 범위로 입력해 주세요.'},400)
                        outer.cfg['cassette_capacity_device1']=c1; outer.cfg['cassette_capacity_device2']=c2; outer.cfg['cassette_recommend_count']=rc
                        save_config(outer.cfg)
                        return self.sendj({'status':'ok', **outer._cassette_settings()})
                    if p == '/api/admin/cassette/analyze/start':
                        start=str(data.get('start') or '').strip(); end=str(data.get('end') or '').strip()
                        if not start or not end: return self.sendj({'status':'error','error':'분석 시작일과 종료일을 입력해 주세요.'},400)
                        job=outer._start_cassette_job(start,end,force=bool(data.get('force',True)))
                        return self.sendj({'status':'ok','job':job})
                    if p == '/api/admin/cassette/drugs/add':
                        start=str(data.get('start') or '').strip(); end=str(data.get('end') or '').strip()
                        codes=data.get('codes') or []
                        if not start or not end:
                            return self.sendj({'status':'error','error':'분석 시작일과 종료일을 입력해 주세요.'},400)
                        if not isinstance(codes, list) or not codes:
                            return self.sendj({'status':'error','error':'약 DB에 추가할 약을 선택해 주세요.'},400)
                        analysis=outer.cassette_analyzer.analyze(start,end,force=False)
                        candidates={}
                        for r in analysis.get('unregistered_drugs') or []:
                            for key in (r.get('display_code'), r.get('code')):
                                if key: candidates[str(key)] = r
                        added=[]; existing=[]; missing=[]; errors=[]
                        for raw in codes[:1000]:
                            raw=str(raw or '').strip()
                            cand=candidates.get(raw)
                            if not cand:
                                missing.append(raw); continue
                            code=str(cand.get('display_code') or cand.get('code') or raw).strip()
                            try:
                                old=outer.db.drug_master_get(code)
                                if old:
                                    existing.append(code); continue
                                name=str(cand.get('name') or '').strip()
                                row=outer.db.drug_master_upsert(
                                    code, {'product_name':name, 'active':1},
                                    source='MANUAL', overwrite=False
                                )
                                internal=row.get('code') or code
                                outer.db.set_location(
                                    internal, '1', row.get('product_name') or name,
                                    '신약대기', '카세트 분석에서 선택 등록', 'MANUAL', merge=False
                                )
                                added.append({
                                    'code': outer.db.display_drug_code(internal) or code,
                                    'name': row.get('product_name') or name,
                                })
                            except Exception as e:
                                errors.append({'code':code,'error':str(e)})
                        outer.cassette_analyzer.invalidate_cache()
                        return self.sendj({
                            'status':'ok','added':added,'existing':existing,
                            'missing':missing,'errors':errors,
                        })
                    if p == '/api/admin/cassette/simulate':
                        start=str(data.get('start') or '').strip(); end=str(data.get('end') or '').strip()
                        if not start or not end: return self.sendj({'status':'error','error':'분석 시작일과 종료일을 입력해 주세요.'},400)
                        assignments=data.get('assignments') or {}
                        if not isinstance(assignments, dict): assignments={}
                        return self.sendj(outer.cassette_analyzer.simulate(start,end,assignments))
                    if p == '/api/admin/cassette/simulate/export':
                        start=str(data.get('start') or '').strip(); end=str(data.get('end') or '').strip()
                        if not start or not end: return self.sendj({'status':'error','error':'분석 시작일과 종료일을 입력해 주세요.'},400)
                        assignments=data.get('assignments') or {}; locks=data.get('locks') or {}
                        if not isinstance(assignments, dict): assignments={}
                        if not isinstance(locks, dict): locks={}
                        analysis=outer.cassette_analyzer.analyze(start,end,force=False)
                        sim=outer.cassette_analyzer.simulate(start,end,assignments)
                        settings=outer._cassette_settings()
                        def alabel(a):
                            return {'1':'1호기','2':'2호기','both':'1·2호기 중복','none':'미배치/STS'}.get(str(a or 'none'),str(a or ''))
                        def change_label(cur,new):
                            cur=str(cur or 'none'); new=str(new or 'none')
                            if cur==new: return '유지'
                            if cur=='none' and new in {'1','2'}: return '신규제작'
                            if cur=='none' and new=='both': return '신규 2개 제작'
                            if cur in {'1','2'} and new=='both': return '중복 추가제작'
                            if cur=='both' and new in {'1','2'}: return '중복 1개 제거'
                            if cur in {'1','2','both'} and new=='none': return '카세트 제거'
                            if cur in {'1','2'} and new in {'1','2'}: return '호기 이동'
                            return '배치 변경'
                        try:
                            from openpyxl import Workbook
                            from openpyxl.utils import get_column_letter
                            wb=Workbook(); ws=wb.active; ws.title='시뮬레이션요약'
                            ws.append(['항목','값'])
                            summary_rows=[
                                ('분석기간',f'{start} ~ {end}'),('처방건수',sim.get('orders',0)),
                                ('1호기 슬롯',f"{sim.get('slots1',0)} / {settings['capacity1']}"),('2호기 슬롯',f"{sim.get('slots2',0)} / {settings['capacity2']}"),
                                ('처방 완결률(%)',sim.get('complete_rate',0)),('평균 카세트 충족률(%)',sim.get('avg_completion',0)),
                                ('예상 STS 약품항목',sim.get('expected_sts_items',0)),('예상 라우팅 1호기',sim.get('routed1',0)),('예상 라우팅 2호기',sim.get('routed2',0)),
                            ]
                            for x in summary_rows: ws.append(list(x))
                            ws.append([]); ws.append(['지표 설명',''])
                            ws.append(['처방 완결률','각 처방을 1·2호기 중 카세트 충족도가 높은 쪽으로 보낸다고 가정했을 때, 한 호기 카세트로 처방 약품 항목을 모두 처리할 수 있는 처방 비율입니다.'])
                            ws.append(['평균 카세트 충족률','각 처방에서 더 유리한 호기를 선택했을 때 카세트가 있는 약품 항목 비율을 처방별로 계산해 평균낸 값입니다.'])
                            ws.append(['예상 STS 약품항목','더 유리한 호기로 라우팅해도 카세트가 없어 남는 약품 항목 수의 합입니다.'])
                            for cell in ws[1]: cell.font=cell.font.copy(bold=True)
                            ws.column_dimensions['A'].width=28; ws.column_dimensions['B'].width=100

                            plan=wb.create_sheet('배치목록')
                            headers=['상품명','보험/식별코드','현재배치','시뮬레이션배치','변경유형','잠금','처방건수','해결가능 STS건','분할포함건','1호기 효율(%)','2호기 효율(%)','신규후보','중복후보','같이 나오는 약']
                            plan.append(headers)
                            rows=[]
                            for r in (analysis.get('rows') or []):
                                code=str(r.get('display_code') or '')
                                cur=str(r.get('current_assignment') or 'none')
                                new=str(assignments.get(code,cur) or 'none')
                                if cur=='none' and new=='none' and not r.get('new_candidate') and not r.get('duplicate_hint'):
                                    continue
                                rows.append((r,code,cur,new))
                            rows.sort(key=lambda t:(alabel(t[3]), str(t[0].get('name') or '').lower()))
                            for r,code,cur,new in rows:
                                pairs=', '.join(f"{x.get('name','')}({x.get('count',0)})" for x in (r.get('top_pairs') or [])[:4])
                                plan.append([r.get('name',''),code,alabel(cur),alabel(new),change_label(cur,new),'Y' if locks.get(code) else '',r.get('rx_count',0),r.get('benefit_rx',0),r.get('split_rx',0),r.get('eff1',0),r.get('eff2',0),'Y' if r.get('new_candidate') else '','Y' if r.get('duplicate_hint') else '',pairs])
                            for cell in plan[1]: cell.font=cell.font.copy(bold=True)
                            plan.freeze_panes='A2'; plan.auto_filter.ref=plan.dimensions
                            widths=[28,18,16,18,16,8,12,16,14,14,14,10,10,48]
                            for i,w in enumerate(widths,1): plan.column_dimensions[get_column_letter(i)].width=w

                            hourly=wb.create_sheet('시간대부하')
                            hourly.append(['시간','1호기 예상처방','2호기 예상처방'])
                            h1={int(x.get('hour')):int(x.get('orders') or 0) for x in (sim.get('hourly1') or [])}
                            h2={int(x.get('hour')):int(x.get('orders') or 0) for x in (sim.get('hourly2') or [])}
                            for h in range(24): hourly.append([f'{h:02d}:00~{h:02d}:59',h1.get(h,0),h2.get(h,0)])
                            for cell in hourly[1]: cell.font=cell.font.copy(bold=True)
                            hourly.freeze_panes='A2'; hourly.column_dimensions['A'].width=18; hourly.column_dimensions['B'].width=18; hourly.column_dimensions['C'].width=18
                            bio=BytesIO(); wb.save(bio); b=bio.getvalue()
                        except Exception as e:
                            return self.sendj({'status':'error','error':f'Excel 생성 실패: {e}'},500)
                        fname=quote(f'카세트_배치시뮬레이션_{start}_{end}.xlsx')
                        return self.sendb(200,'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',b,headers={'Content-Disposition':f"attachment; filename*=UTF-8''{fname}"})
                    if p == '/api/admin/photo/upload':
                        name=str(data.get('file_name') or 'cabinet.jpg'); title=str(data.get('title') or Path(name).stem)
                        raw=str(data.get('data') or '')
                        if ',' in raw: raw=raw.split(',',1)[1]
                        b=base64.b64decode(raw, validate=False)
                        if len(b)>20*1024*1024: return self.sendj({'status':'error','error':'사진은 20MB 이하로 사용해 주세요.'},400)
                        ext=Path(name).suffix.lower() or '.jpg'
                        with tempfile.NamedTemporaryFile(delete=False,suffix=ext) as tf:
                            tf.write(b); tmp=tf.name
                        try: row=outer.cabinet_photos.import_photo(tmp,title)
                        finally:
                            try: os.unlink(tmp)
                            except Exception: pass
                        return self.sendj({'status':'ok','photo':row})
                    if p == '/api/admin/photo/delete':
                        outer.cabinet_photos.delete_photo(int(data.get('photo_id'))); return self.sendj({'status':'ok'})
                    if p == '/api/admin/photo/rotate':
                        row=outer.cabinet_photos.rotate_photo(int(data.get('photo_id')), clockwise=bool(data.get('clockwise',True))); return self.sendj({'status':'ok','photo':row})
                    if p == '/api/admin/region/save':
                        outer.db.location_region_set(str(data.get('location_code') or ''), int(data.get('photo_id')), data.get('x1'),data.get('y1'),data.get('x2'),data.get('y2'), 'ellipse')
                        return self.sendj({'status':'ok'})
                    if p == '/api/admin/region/delete':
                        outer.db.location_region_delete(str(data.get('location_code') or '')); return self.sendj({'status':'ok'})
                    if p == '/api/admin/update/download':
                        if not outer.app:return self.sendj({'status':'error','error':'updater unavailable'},500)
                        info=outer.app.updater.check_latest(force=True)
                        if not info.get('available'): return self.sendj({'status':'no_update','info':info})
                        got=outer.app.updater.download_latest(info); return self.sendj({'status':'ok','downloaded':got,'info':info})
                    if p == '/api/admin/update/apply':
                        if not outer.app:return self.sendj({'status':'error','error':'updater unavailable'},500)
                        path=str(data.get('path') or '')
                        if not path:return self.sendj({'status':'error','error':'다운로드한 업데이트 파일이 없습니다.'},400)
                        outer.app.updater.apply_downloaded({'path':path})
                        def shutdown_later():
                            time.sleep(0.8)
                            try:
                                if outer.app.gui: outer.app.gui._ui(outer.app.stop)
                                else: outer.app.stop()
                            finally:
                                time.sleep(0.5); os._exit(0)
                        threading.Thread(target=shutdown_later,daemon=True).start()
                        return self.sendj({'status':'restarting'})
                    return self.sendb(404,'text/plain',b'not found')
                except Exception as e:
                    outer.log.exception('POST %s 실패', p)
                    return self.sendj({'status':'error','error':str(e)},500)
        return Handler

    def serve_forever(self):
        addr = (self.cfg.get('host','0.0.0.0'), int(self.cfg.get('port',5000)))
        self.httpd = ThreadingHTTPServer(addr, self.handler_class())
        self.log.info('웹서버 시작: %s:%s', *addr)
        self.httpd.serve_forever()

    def shutdown(self):
        if self.httpd:
            self.httpd.shutdown(); self.httpd.server_close(); self.log.info('웹서버 종료')
