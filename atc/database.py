import json
import re
import shutil
import sqlite3
import threading
import time
from decimal import Decimal
from pathlib import Path

from .code_utils import normalize_drug_code, normalize_edi_code


def _code_key(v, strict=False):
    return normalize_drug_code(v, strict=strict)


def _dose_key(v):
    s = str(v or '').strip().replace('알', '').strip()
    if not s or s in {'*', '전체', '기본'}:
        return '1'
    try:
        d = Decimal(s)
        return str(int(d)) if d == d.to_integral() else format(d.normalize(), 'f')
    except Exception:
        return s


def _dose_components(v):
    """위치 표시용 구성요소. 1알 이상은 1알 위치 + 소수부 위치를 사용한다."""
    try:
        d = Decimal(str(v or '1').strip().replace('알', ''))
    except Exception:
        return ['1']
    if d <= 0:
        return []
    out = []
    if d >= 1:
        out.append('1')
    frac = d - int(d)
    if frac > 0:
        out.append(format(frac.normalize(), 'f'))
    elif d < 1:
        out.append(format(d.normalize(), 'f'))
    return list(dict.fromkeys(out))


def _split_locations(v):
    if isinstance(v, (list, tuple)):
        parts = [str(x).strip() for x in v]
    else:
        parts = re.split(r'[\n;]+', str(v or ''))
    out = []
    for x in parts:
        x = x.strip()
        if x and x not in out:
            out.append(x)
    return out


def _join_locations(v):
    return '\n'.join(_split_locations(v))


class Database:
    ORDERS_SCHEMA_VERSION = 1
    DRUG_SCHEMA_VERSION = 4
    LOCATION_SCHEMA_VERSION = 3

    """세 개의 SQLite 파일을 하나의 안정적인 인터페이스로 제공한다.

    data/orders.db          : 환자/조제 로그
    data/drug_master.db     : 약품 마스터 + 이미지 메타데이터 + 로그에서 본 약
    data/drug_locations.db  : 복용량별 위치 + 카세트 관찰/수동값

    v5.0.16까지의 atc_viewer.db가 있으면 최초 실행 시 자동 복사 마이그레이션한다.
    """

    MASTER_FIELDS = (
        'product_name', 'display_name', 'company', 'ingredient_name',
        'noncovered', 'noncovered_price', 'main_ingredient_code', 'note', 'item_seq',
        'atc_code', 'etc_otc_code', 'efficacy', 'dosage', 'precautions',
        'storage_method', 'valid_term', 'permit_status', 'chart',
        'drug_effect_code', 'drug_effect_name', 'dosage_form', 'administration_route',
        'image_search_name', 'reference_edi_code',
    )

    SOURCE_PRIORITY = {
        'LOG': 1,
        'API': 2,                # 구버전 호환
        'MFDS_PERMIT': 2,
        'HIRA_EFFECT': 2,
        'MFDS_IMAGE': 2,
        'HIRA': 3,               # 구버전 호환
        'HIRA_EXCEL': 3,
        'EXCEL': 4,
        'MANUAL': 5,
    }

    def __init__(self, base_or_legacy: Path):
        p = Path(base_or_legacy).resolve()
        if p.suffix.lower() == '.db':
            self.base_dir = p.parent
            self.legacy_path = p
        else:
            self.base_dir = p
            self.legacy_path = self.base_dir / 'atc_viewer.db'
        self.data_dir = self.base_dir / 'data'
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.orders_path = self.data_dir / 'orders.db'
        self.drug_path = self.data_dir / 'drug_master.db'
        self.location_path = self.data_dir / 'drug_locations.db'
        self.lock = threading.RLock()
        self._init_orders()
        self._init_drugs()
        self._init_locations()
        self._migrate_legacy_if_needed()
        self._ensure_code_aliases()

    def _ensure_code_aliases(self):
        """구버전/레거시에서 들어온 행에도 현재 표시코드와 별칭을 보장한다."""
        now = time.strftime('%Y-%m-%d %H:%M:%S')
        with self.lock, self._connect(self.drug_path) as con:
            con.execute("UPDATE drug_master SET external_code=code WHERE COALESCE(external_code,'')='' ")
            con.execute("""INSERT OR IGNORE INTO drug_code_aliases(alias_code,code,created_at,note)
                SELECT external_code,code,?, '현재 보험/식별코드' FROM drug_master WHERE COALESCE(external_code,'') <> ''""", (now,))

    @property
    def paths(self):
        return {
            'orders': self.orders_path,
            'drug_master': self.drug_path,
            'locations': self.location_path,
        }

    def _connect(self, path):
        con = sqlite3.connect(path, timeout=20)
        con.row_factory = sqlite3.Row
        con.execute('PRAGMA journal_mode=WAL')
        con.execute('PRAGMA synchronous=NORMAL')
        con.execute('PRAGMA foreign_keys=ON')
        return con

    # 구버전 외부 코드 호환. 새 코드에서는 kind를 명시하는 것이 권장된다.
    def connect(self, kind='orders'):
        path = {'orders': self.orders_path, 'drug': self.drug_path, 'location': self.location_path}.get(kind, self.orders_path)
        return self._connect(path)

    @staticmethod
    def _schema_version(con):
        con.execute('CREATE TABLE IF NOT EXISTS schema_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)')
        row = con.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()
        try: return int(row['value']) if row else 0
        except Exception: return 0

    @staticmethod
    def _set_schema_version(con, version):
        con.execute('CREATE TABLE IF NOT EXISTS schema_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)')
        con.execute("INSERT INTO schema_meta(key,value) VALUES('schema_version',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(version),))

    def _init_orders(self):
        with self._connect(self.orders_path) as con:
            old_version = self._schema_version(con)
            con.execute('''CREATE TABLE IF NOT EXISTS orders(
                job_no TEXT PRIMARY KEY, patient TEXT NOT NULL, transferred_at TEXT,
                mode TEXT, device TEXT, days TEXT, payload_json TEXT NOT NULL, saved_at TEXT NOT NULL)''')
            con.execute('CREATE INDEX IF NOT EXISTS idx_orders_patient ON orders(patient)')
            con.execute('CREATE INDEX IF NOT EXISTS idx_orders_time ON orders(transferred_at DESC)')
            self._set_schema_version(con, self.ORDERS_SCHEMA_VERSION)

    def _init_drugs(self):
        with self._connect(self.drug_path) as con:
            old_version = self._schema_version(con)
            con.execute('''CREATE TABLE IF NOT EXISTS known_drugs(
                code TEXT PRIMARY KEY, drug_name TEXT, first_seen TEXT, last_seen TEXT, source_log TEXT)''')
            con.execute('''CREATE TABLE IF NOT EXISTS drug_master(
                code TEXT PRIMARY KEY, product_name TEXT, display_name TEXT, company TEXT, ingredient_name TEXT,
                noncovered TEXT, noncovered_price TEXT, main_ingredient_code TEXT, note TEXT, item_seq TEXT,
                atc_code TEXT, etc_otc_code TEXT, efficacy TEXT, dosage TEXT, precautions TEXT,
                storage_method TEXT, valid_term TEXT, permit_status TEXT, chart TEXT,
                drug_effect_code TEXT, drug_effect_name TEXT, dosage_form TEXT, administration_route TEXT,
                image_search_name TEXT,
                match_status TEXT, source TEXT, field_sources_json TEXT, api_checked_at TEXT,
                updated_at TEXT, active INTEGER DEFAULT 1)''')
            dm_cols = {r['name'] for r in con.execute('PRAGMA table_info(drug_master)').fetchall()}
            for name in self.MASTER_FIELDS:
                if name not in dm_cols:
                    con.execute(f'ALTER TABLE drug_master ADD COLUMN {name} TEXT')
            # v5.0.25: 실제 DB 관계키(code)는 고정하고, 사용자가 보는 보험/식별코드는 별도 관리한다.
            # 보험코드가 바뀌어도 위치/이미지/과거 로그 연결이 끊어지지 않는다.
            if 'external_code' not in dm_cols:
                con.execute('ALTER TABLE drug_master ADD COLUMN external_code TEXT')
            con.execute("UPDATE drug_master SET external_code=code WHERE COALESCE(external_code,'')='' ")
            con.execute('''CREATE TABLE IF NOT EXISTS drug_code_aliases(
                alias_code TEXT PRIMARY KEY, code TEXT NOT NULL, created_at TEXT, note TEXT)''')
            now = time.strftime('%Y-%m-%d %H:%M:%S')
            con.execute("""INSERT OR IGNORE INTO drug_code_aliases(alias_code,code,created_at,note)
                SELECT external_code,code,?, '현재 보험/식별코드' FROM drug_master WHERE COALESCE(external_code,'') <> ''""", (now,))
            con.execute('CREATE INDEX IF NOT EXISTS idx_drug_alias_target ON drug_code_aliases(code)')
            for name, typ in {'match_status': 'TEXT', 'source': 'TEXT', 'field_sources_json': 'TEXT', 'api_checked_at': 'TEXT', 'updated_at': 'TEXT', 'active': 'INTEGER DEFAULT 1'}.items():
                if name not in dm_cols:
                    con.execute(f'ALTER TABLE drug_master ADD COLUMN {name} {typ}')
            con.execute('CREATE INDEX IF NOT EXISTS idx_drug_master_name ON drug_master(product_name)')
            con.execute('CREATE INDEX IF NOT EXISTS idx_drug_master_main_code ON drug_master(main_ingredient_code)')
            con.execute('''CREATE TABLE IF NOT EXISTS drug_image_cache(
                code TEXT PRIMARY KEY, status TEXT NOT NULL, source_url TEXT,
                last_attempt TEXT NOT NULL, error TEXT, item_seq TEXT, drug_name TEXT,
                match_method TEXT, image_hash TEXT, saved_at TEXT, last_checked_at TEXT, check_status TEXT)''')
            cols = {r['name'] for r in con.execute('PRAGMA table_info(drug_image_cache)').fetchall()}
            for name, typ in {
                'item_seq': 'TEXT', 'drug_name': 'TEXT', 'match_method': 'TEXT',
                'image_hash': 'TEXT', 'saved_at': 'TEXT', 'last_checked_at': 'TEXT', 'check_status': 'TEXT'
            }.items():
                if name not in cols:
                    con.execute(f'ALTER TABLE drug_image_cache ADD COLUMN {name} {typ}')
            # 앞으로 스키마 변경은 old_version 기준 단계별 migration을 이 구간에 추가한다.
            self._set_schema_version(con, self.DRUG_SCHEMA_VERSION)

    def _init_locations(self):
        with self._connect(self.location_path) as con:
            old_version = self._schema_version(con)
            con.execute('''CREATE TABLE IF NOT EXISTS known_drug_doses(
                code TEXT NOT NULL, dose_key TEXT NOT NULL, drug_name TEXT,
                first_seen TEXT, last_seen TEXT, source_log TEXT,
                PRIMARY KEY(code,dose_key))''')
            con.execute('''CREATE TABLE IF NOT EXISTS drug_location_rules(
                code TEXT NOT NULL, dose_key TEXT NOT NULL, drug_name TEXT,
                location TEXT, note TEXT, source TEXT, updated_at TEXT,
                PRIMARY KEY(code,dose_key))''')
            con.execute('''CREATE TABLE IF NOT EXISTS cassette_locations(
                code TEXT PRIMARY KEY, drug_name TEXT, observed_cassette TEXT, observed_at TEXT,
                manual_cassette TEXT, manual_updated_at TEXT)''')
            # 구버전 * 기본 위치를 1알로 정규화
            con.execute("INSERT OR IGNORE INTO drug_location_rules(code,dose_key,drug_name,location,note,source,updated_at) SELECT code,'1',drug_name,location,note,source,updated_at FROM drug_location_rules WHERE dose_key='*'")
            con.execute("DELETE FROM drug_location_rules WHERE dose_key='*'")
            con.execute("INSERT OR IGNORE INTO known_drug_doses(code,dose_key,drug_name,first_seen,last_seen,source_log) SELECT code,'1',drug_name,first_seen,last_seen,source_log FROM known_drug_doses WHERE dose_key='*'")
            con.execute("DELETE FROM known_drug_doses WHERE dose_key='*'")
            con.execute('''CREATE TABLE IF NOT EXISTS location_hidden(
                code TEXT PRIMARY KEY, hidden_at TEXT, reason TEXT)''')
            con.execute('''CREATE TABLE IF NOT EXISTS location_dose_hidden(
                code TEXT NOT NULL, dose_key TEXT NOT NULL, hidden_at TEXT NOT NULL, reason TEXT,
                PRIMARY KEY(code,dose_key))''')
            con.execute('''CREATE TABLE IF NOT EXISTS cabinet_photos(
                id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, file_name TEXT NOT NULL UNIQUE,
                note TEXT, created_at TEXT, updated_at TEXT)''')
            con.execute('''CREATE TABLE IF NOT EXISTS location_photo_regions(
                location_code TEXT COLLATE NOCASE PRIMARY KEY, photo_id INTEGER NOT NULL, shape TEXT DEFAULT 'ellipse',
                x1 REAL NOT NULL, y1 REAL NOT NULL, x2 REAL NOT NULL, y2 REAL NOT NULL, updated_at TEXT,
                FOREIGN KEY(photo_id) REFERENCES cabinet_photos(id) ON DELETE CASCADE)''')
            self._set_schema_version(con, self.LOCATION_SCHEMA_VERSION)

    @staticmethod
    def _table_exists(con, name):
        return bool(con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())

    def _migrate_legacy_if_needed(self):
        if not self.legacy_path.is_file():
            return
        with self._connect(self.orders_path) as ocon:
            done = ocon.execute("SELECT value FROM schema_meta WHERE key='legacy_split_migrated'").fetchone()
            if done and done['value'] == '1':
                return
        # 원본 보존용 1회 백업
        try:
            backup_dir = self.base_dir / 'backups' / 'legacy'
            backup_dir.mkdir(parents=True, exist_ok=True)
            target = backup_dir / 'atc_viewer_before_v5.0.17.db'
            if not target.exists():
                shutil.copy2(self.legacy_path, target)
        except Exception:
            pass
        with self.lock:
            old = self._connect(self.legacy_path)
            try:
                if self._table_exists(old, 'orders'):
                    rows = old.execute('SELECT * FROM orders').fetchall()
                    with self._connect(self.orders_path) as con:
                        for r in rows:
                            d = dict(r)
                            con.execute('''INSERT OR REPLACE INTO orders(job_no,patient,transferred_at,mode,device,days,payload_json,saved_at)
                                VALUES(?,?,?,?,?,?,?,?)''', tuple(d.get(k, '') for k in ('job_no','patient','transferred_at','mode','device','days','payload_json','saved_at')))
                with self._connect(self.drug_path) as con:
                    if self._table_exists(old, 'known_drugs'):
                        for r in old.execute('SELECT * FROM known_drugs'):
                            d = dict(r)
                            con.execute('''INSERT OR REPLACE INTO known_drugs(code,drug_name,first_seen,last_seen,source_log) VALUES(?,?,?,?,?)''',
                                        tuple(d.get(k, '') for k in ('code','drug_name','first_seen','last_seen','source_log')))
                    if self._table_exists(old, 'drug_master'):
                        old_cols = {r['name'] for r in old.execute('PRAGMA table_info(drug_master)').fetchall()}
                        new_cols = [r['name'] for r in con.execute('PRAGMA table_info(drug_master)').fetchall()]
                        common = [c for c in new_cols if c in old_cols]
                        if common:
                            col_sql = ','.join(common)
                            qs = ','.join('?' for _ in common)
                            for r in old.execute(f'SELECT {col_sql} FROM drug_master'):
                                con.execute(f'INSERT OR REPLACE INTO drug_master({col_sql}) VALUES({qs})', tuple(r[c] for c in common))
                    if self._table_exists(old, 'drug_image_cache'):
                        old_cols = {r['name'] for r in old.execute('PRAGMA table_info(drug_image_cache)').fetchall()}
                        new_cols = [r['name'] for r in con.execute('PRAGMA table_info(drug_image_cache)').fetchall()]
                        common = [c for c in new_cols if c in old_cols]
                        if common:
                            col_sql = ','.join(common); qs = ','.join('?' for _ in common)
                            for r in old.execute(f'SELECT {col_sql} FROM drug_image_cache'):
                                con.execute(f'INSERT OR REPLACE INTO drug_image_cache({col_sql}) VALUES({qs})', tuple(r[c] for c in common))
                with self._connect(self.location_path) as con:
                    for table in ('known_drug_doses', 'drug_location_rules', 'cassette_locations'):
                        if not self._table_exists(old, table):
                            continue
                        old_cols = {r['name'] for r in old.execute(f'PRAGMA table_info({table})').fetchall()}
                        new_cols = [r['name'] for r in con.execute(f'PRAGMA table_info({table})').fetchall()]
                        common = [c for c in new_cols if c in old_cols]
                        if not common:
                            continue
                        col_sql = ','.join(common); qs = ','.join('?' for _ in common)
                        for r in old.execute(f'SELECT {col_sql} FROM {table}'):
                            con.execute(f'INSERT OR REPLACE INTO {table}({col_sql}) VALUES({qs})', tuple(r[c] for c in common))
                # known_drugs만 있던 구버전도 약품 마스터에 최소 정보 등록
                with self._connect(self.drug_path) as con:
                    now = time.strftime('%Y-%m-%d %H:%M:%S')
                    con.execute('''INSERT OR IGNORE INTO drug_master(code,product_name,match_status,source,field_sources_json,updated_at,active)
                        SELECT code,COALESCE(drug_name,''),'정보 누락','LOG','{"product_name":"LOG"}',COALESCE(last_seen,first_seen,?),1
                        FROM known_drugs WHERE length(code)=9''', (now,))
                with self._connect(self.orders_path) as con:
                    con.execute("INSERT INTO schema_meta(key,value) VALUES('legacy_split_migrated','1') ON CONFLICT(key) DO UPDATE SET value='1'")
            finally:
                old.close()

    # ---------- 조제 주문 ----------
    def upsert_order(self, order):
        payload = json.dumps(order, ensure_ascii=False)
        now = time.strftime('%Y-%m-%d %H:%M:%S')
        seen_at = order.get('transferred_at') or now
        with self.lock, self._connect(self.orders_path) as con:
            con.execute('''INSERT INTO orders(job_no,patient,transferred_at,mode,device,days,payload_json,saved_at)
                VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(job_no) DO UPDATE SET
                patient=excluded.patient,transferred_at=excluded.transferred_at,mode=excluded.mode,
                device=excluded.device,days=excluded.days,payload_json=excluded.payload_json,saved_at=excluded.saved_at''',
                (order['job_no'], order['patient'], order.get('transferred_at',''), order.get('mode',''),
                 order.get('device',''), order.get('days',''), payload, now))
        # 서로 다른 DB 파일에 기록하므로 주문 트랜잭션 밖에서 독립 저장한다.
        for g in order.get('groups', []):
            for m in g.get('meds', []):
                code, name = m.get('code',''), m.get('name','')
                self.remember_drug(code, name, '', promote_to_master=False)
                self.remember_dose(code, name, m.get('qty',''), '', seen_at)
                self.observe_cassette(code, name, m.get('cassette',''), seen_at)

    def recent(self, q='', device='', limit=500):
        """최근 주문 전체 payload 반환. 관리자/내부 호환용."""
        limit = max(1, min(int(limit), 2000)); args = []
        sql = 'SELECT payload_json FROM orders WHERE 1=1'
        if q:
            sql += ' AND (patient LIKE ? OR job_no LIKE ?)'; args += [f'%{q}%', f'%{q}%']
        if device:
            sql += ' AND device=?'; args.append(device)
        sql += ' ORDER BY COALESCE(transferred_at,saved_at) DESC LIMIT ?'; args.append(limit)
        with self.lock, self._connect(self.orders_path) as con:
            rows = con.execute(sql, args).fetchall()
        return [json.loads(r['payload_json']) for r in rows]

    def recent_summaries(self, q='', device='', limit=500, today_only=False, day=''):
        """사용자 목록용 경량 조회.

        목록 화면에서는 약품/이미지/위치 정보가 필요하지 않으므로 payload_json을
        역직렬화하지 않고 orders 테이블의 요약 컬럼만 읽는다.

        today_only=True이면 ATC PC의 로컬 날짜 기준 당일 전송분만 조회한다.
        과거 처방은 DB에서 삭제하지 않으며 관리자 기능/카세트 분석에는 그대로 남는다.
        """
        limit = max(1, min(int(limit), 2000)); args = []
        sql = 'SELECT job_no,patient,transferred_at,mode,device,days FROM orders WHERE 1=1'
        if today_only:
            target_day = str(day or time.strftime('%Y-%m-%d')).strip()[:10]
            # FillLog transferred_at을 우선 사용한다. 구형/이관 데이터처럼 값이 비어 있을 때만 saved_at으로 보완한다.
            sql += " AND ((transferred_at>=? AND transferred_at<?) OR (COALESCE(transferred_at,'')='' AND saved_at>=? AND saved_at<?))"
            from datetime import datetime, timedelta
            start = datetime.strptime(target_day, '%Y-%m-%d')
            end = start + timedelta(days=1)
            start_s = start.strftime('%Y-%m-%d %H:%M:%S')
            end_s = end.strftime('%Y-%m-%d %H:%M:%S')
            args += [start_s, end_s, start_s, end_s]
        if q:
            sql += ' AND (patient LIKE ? OR job_no LIKE ?)'; args += [f'%{q}%', f'%{q}%']
        if device:
            sql += ' AND device=?'; args.append(device)
        sql += ' ORDER BY COALESCE(transferred_at,saved_at) DESC LIMIT ?'; args.append(limit)
        with self.lock, self._connect(self.orders_path) as con:
            rows = con.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    def get_order(self, job_no):
        """조제번호 1건의 전체 payload 반환."""
        job_no = str(job_no or '').strip()
        if not job_no:
            return None
        with self.lock, self._connect(self.orders_path) as con:
            row = con.execute('SELECT payload_json FROM orders WHERE job_no=?', (job_no,)).fetchone()
        if not row:
            return None
        try:
            return json.loads(row['payload_json'])
        except Exception:
            return None

    # ---------- 로그에서 관찰한 약 ----------
    def remember_drug(self, code, name, source_log='', con=None, promote_to_master=True):
        # con 인자는 v5.0.16 호환용이며 분리 DB 구조에서는 사용하지 않는다.
        # 실시간 처방 수집은 known_drugs에만 관찰 기록을 남기고, 약품 마스터 승격은
        # 명시적인 가져오기/사용자 선택 작업에서만 수행할 수 있다.
        raw_code = _code_key(code)
        if not raw_code:
            return
        code = self.resolve_drug_code(raw_code)
        now = time.strftime('%Y-%m-%d %H:%M:%S')
        with self.lock, self._connect(self.drug_path) as dbcon:
            dbcon.execute('''INSERT INTO known_drugs(code,drug_name,first_seen,last_seen,source_log) VALUES(?,?,?,?,?)
                ON CONFLICT(code) DO UPDATE SET
                drug_name=CASE WHEN excluded.drug_name<>'' THEN excluded.drug_name ELSE known_drugs.drug_name END,
                last_seen=excluded.last_seen,
                source_log=CASE WHEN excluded.source_log<>'' THEN excluded.source_log ELSE known_drugs.source_log END''',
                (code, name, now, now, source_log))
            if promote_to_master:
                old = dbcon.execute('SELECT product_name,field_sources_json,active FROM drug_master WHERE code=?', (code,)).fetchone()
                if not old:
                    dbcon.execute('''INSERT INTO drug_master(code,external_code,product_name,match_status,source,field_sources_json,updated_at,active)
                        VALUES(?,?,?,?,?,?,?,1)''', (code, raw_code, name or '', '정보 누락', 'LOG', json.dumps({'product_name':'LOG'}, ensure_ascii=False), now))
                elif not (old['product_name'] or '').strip() and name:
                    try: sources = json.loads(old['field_sources_json'] or '{}')
                    except Exception: sources = {}
                    sources['product_name'] = 'LOG'
                    dbcon.execute('UPDATE drug_master SET product_name=?,field_sources_json=?,updated_at=? WHERE code=?',
                                  (name, json.dumps(sources, ensure_ascii=False), now, code))
                self._register_code_alias(raw_code, code, '로그/입력 식별코드', con=dbcon)
        if promote_to_master:
            self.recalculate_drug_status(code)

    def remember_dose(self, code, name, dose, source_log='', seen_at='', con=None):
        raw_code = _code_key(code); components = _dose_components(dose)
        if not raw_code or not components:
            return
        code = self.resolve_drug_code(raw_code)
        now = seen_at or time.strftime('%Y-%m-%d %H:%M:%S')
        with self.lock, self._connect(self.location_path) as dbcon:
            dbcon.execute('DELETE FROM location_hidden WHERE code=?', (code,))
            for dose_key in components:
                # 사용자가 특정 복용량(예: 0.25T)을 지운 뒤 예전 로그를 다시 분석해도
                # 그 항목이 즉시 되살아나지 않게 한다. 삭제 시각보다 새로운 실제 로그에서
                # 다시 관찰된 경우에만 숨김을 풀고 복구한다. 기본 1T는 항상 관리한다.
                if dose_key != '1':
                    hidden = dbcon.execute('SELECT hidden_at FROM location_dose_hidden WHERE code=? AND dose_key=?',
                                           (code, dose_key)).fetchone()
                    if hidden:
                        hidden_at = hidden['hidden_at'] or ''
                        if now and hidden_at and now <= hidden_at:
                            continue
                        dbcon.execute('DELETE FROM location_dose_hidden WHERE code=? AND dose_key=?', (code, dose_key))
                dbcon.execute('''INSERT INTO known_drug_doses(code,dose_key,drug_name,first_seen,last_seen,source_log)
                    VALUES(?,?,?,?,?,?) ON CONFLICT(code,dose_key) DO UPDATE SET
                    drug_name=CASE WHEN excluded.drug_name<>'' THEN excluded.drug_name ELSE known_drug_doses.drug_name END,
                    last_seen=CASE WHEN excluded.last_seen>COALESCE(known_drug_doses.last_seen,'') THEN excluded.last_seen ELSE known_drug_doses.last_seen END,
                    source_log=CASE WHEN excluded.source_log<>'' THEN excluded.source_log ELSE known_drug_doses.source_log END''',
                    (code, dose_key, name, now, now, source_log))

    def observe_cassette(self, code, name, cassette, seen_at='', con=None):
        raw_code = _code_key(code); cassette = str(cassette or '').strip()
        if not raw_code or not cassette or cassette == '0':
            return
        code = self.resolve_drug_code(raw_code)
        seen_at = seen_at or time.strftime('%Y-%m-%d %H:%M:%S')
        with self.lock, self._connect(self.location_path) as dbcon:
            dbcon.execute('DELETE FROM location_hidden WHERE code=?', (code,))
            old = dbcon.execute('SELECT observed_at FROM cassette_locations WHERE code=?', (code,)).fetchone()
            if not old or seen_at >= (old['observed_at'] or ''):
                dbcon.execute('''INSERT INTO cassette_locations(code,drug_name,observed_cassette,observed_at,manual_cassette,manual_updated_at)
                    VALUES(?,?,?,?,?,?) ON CONFLICT(code) DO UPDATE SET
                    drug_name=CASE WHEN excluded.drug_name<>'' THEN excluded.drug_name ELSE cassette_locations.drug_name END,
                    observed_cassette=excluded.observed_cassette, observed_at=excluded.observed_at''',
                    (code, name, cassette, seen_at, '', ''))

    def known_drugs(self):
        with self.lock, self._connect(self.drug_path) as con:
            return [dict(r) for r in con.execute('SELECT * FROM known_drugs ORDER BY drug_name,code')]

    # ---------- 약품 식별코드 / 과거코드 별칭 ----------
    def resolve_drug_code(self, value):
        raw = _code_key(value)
        if not raw:
            return ''
        with self.lock, self._connect(self.drug_path) as con:
            r = con.execute('SELECT code FROM drug_code_aliases WHERE alias_code=?', (raw,)).fetchone()
            if r:
                return r['code']
            r = con.execute('SELECT code FROM drug_master WHERE code=? OR external_code=? LIMIT 1', (raw, raw)).fetchone()
            return r['code'] if r else raw

    def display_drug_code(self, value):
        code = self.resolve_drug_code(value)
        if not code:
            return ''
        with self.lock, self._connect(self.drug_path) as con:
            r = con.execute('SELECT external_code FROM drug_master WHERE code=?', (code,)).fetchone()
        return (r['external_code'] if r and r['external_code'] else code)

    def drug_code_aliases(self, value):
        """현재 코드와 과거/연결 식별코드를 사람이 확인할 수 있게 반환한다."""
        code = self.resolve_drug_code(value)
        if not code:
            return []
        current = self.display_drug_code(code)
        with self.lock, self._connect(self.drug_path) as con:
            rows = [dict(r) for r in con.execute(
                'SELECT alias_code,created_at,note FROM drug_code_aliases WHERE code=? ORDER BY created_at,alias_code',
                (code,)).fetchall()]
        rows.sort(key=lambda r: (0 if r.get('alias_code') == current else 1, str(r.get('created_at') or ''), str(r.get('alias_code') or '')))
        return rows

    def _register_code_alias(self, alias, code, note='', con=None):
        alias = _code_key(alias); code = _code_key(code)
        if not alias or not code:
            return
        owns = False
        if con is None:
            con = self._connect(self.drug_path); owns = True
        try:
            old = con.execute('SELECT code FROM drug_code_aliases WHERE alias_code=?', (alias,)).fetchone()
            if old and old['code'] != code:
                raise ValueError(f'식별코드 {alias}는 이미 다른 약품에서 사용 중입니다.')
            con.execute('''INSERT INTO drug_code_aliases(alias_code,code,created_at,note) VALUES(?,?,?,?)
                ON CONFLICT(alias_code) DO UPDATE SET code=excluded.code,note=excluded.note''',
                (alias, code, time.strftime('%Y-%m-%d %H:%M:%S'), note or '식별코드'))
            if owns:
                con.commit()
        finally:
            if owns:
                con.close()

    def drug_master_set_external_code(self, code, new_external_code):
        """보험/식별코드를 바꿔도 내부 관계키는 유지한다.

        이전 코드는 별칭으로 남아 과거 PAM-Pro 로그와 위치/이미지 연결이 유지된다.
        """
        internal = self.resolve_drug_code(code)
        new_code = _code_key(new_external_code, strict=True)
        if not internal or not new_code:
            raise ValueError('보험/식별코드를 입력해 주세요.')
        now = time.strftime('%Y-%m-%d %H:%M:%S')
        with self.lock, self._connect(self.drug_path) as con:
            row = con.execute('SELECT external_code FROM drug_master WHERE code=?', (internal,)).fetchone()
            if not row:
                raise ValueError('변경할 약품을 찾지 못했습니다.')
            owner = con.execute('SELECT code FROM drug_code_aliases WHERE alias_code=?', (new_code,)).fetchone()
            if owner and owner['code'] != internal:
                raise ValueError(f'{new_code} 코드는 이미 다른 약품에서 사용 중입니다.')
            direct = con.execute('SELECT code FROM drug_master WHERE external_code=? AND code<>?', (new_code, internal)).fetchone()
            if direct:
                raise ValueError(f'{new_code} 코드는 이미 다른 약품에서 사용 중입니다.')
            old_external = _code_key(row['external_code'])
            if old_external:
                self._register_code_alias(old_external, internal, '과거 보험/식별코드', con=con)
            self._register_code_alias(new_code, internal, '현재 보험/식별코드', con=con)
            con.execute('UPDATE drug_master SET external_code=?,updated_at=? WHERE code=?', (new_code, now, internal))
        return self.drug_master_get(internal)

    def drug_master_merge_for_code_change(self, target_code, source_code, new_external_code):
        """보험코드 변경 뒤 새 코드가 로그에서 별도 약으로 생긴 경우 두 행을 안전하게 합친다.

        target_code의 사용자/Excel 값을 우선 보존하고 source_code의 빈칸 보완값,
        복용량/위치/카세트/이미지 메타데이터/과거코드 별칭을 target으로 모은다.
        실제 이미지 파일 이동은 ImageManager가 후처리한다.
        """
        target = self.resolve_drug_code(target_code)
        source = self.resolve_drug_code(source_code)
        new_external = _code_key(new_external_code, strict=True)
        if not target or not source or not new_external:
            raise ValueError('합칠 약품 코드를 확인해 주세요.')
        if target == source:
            self.drug_master_set_external_code(target, new_external)
            return {'target':target,'source':source,'merged':False}
        trow = self.drug_master_get(target) or {}
        srow = self.drug_master_get(source) or {}
        if not trow or not srow:
            raise ValueError('합칠 약품 정보를 찾지 못했습니다.')

        # 대상의 기존 값을 우선하고 빈 필드만 원본 행에서 보완한다.
        vals = {f:srow.get(f,'') for f in self.MASTER_FIELDS if not str(trow.get(f) or '').strip() and str(srow.get(f) or '').strip()}
        if vals:
            try: fs = json.loads(srow.get('field_sources_json') or '{}')
            except Exception: fs = {}
            self.drug_master_upsert(target, vals, source=str(srow.get('source') or 'LOG'), overwrite=False, field_sources=fs)

        # 위치/복용량/카세트 자료 병합. 사용자가 설정한 대상 위치는 유지하면서 source 위치를 추가한다.
        with self.lock, self._connect(self.location_path) as con:
            src_rules = [dict(r) for r in con.execute('SELECT * FROM drug_location_rules WHERE code=?', (source,)).fetchall()]
            src_doses = [dict(r) for r in con.execute('SELECT * FROM known_drug_doses WHERE code=?', (source,)).fetchall()]
            src_cass = con.execute('SELECT * FROM cassette_locations WHERE code=?', (source,)).fetchone()
            tgt_cass = con.execute('SELECT * FROM cassette_locations WHERE code=?', (target,)).fetchone()
        for r in src_rules:
            self.set_location(target, r.get('dose_key','1'), r.get('drug_name','') or trow.get('product_name',''), r.get('location',''), r.get('note',''), r.get('source','') or 'LOG', merge=True)
        for r in src_doses:
            self.remember_dose(target, r.get('drug_name','') or trow.get('product_name',''), r.get('dose_key','1'), r.get('source_log',''), r.get('last_seen',''))
        if src_cass:
            sc = dict(src_cass); tc = dict(tgt_cass) if tgt_cass else {}
            if sc.get('observed_cassette') and (not tc.get('observed_at') or str(sc.get('observed_at') or '') >= str(tc.get('observed_at') or '')):
                self.observe_cassette(target, sc.get('drug_name','') or trow.get('product_name',''), sc.get('observed_cassette',''), sc.get('observed_at',''))
            if sc.get('manual_cassette') and not tc.get('manual_cassette'):
                self.set_manual_cassette(target, sc.get('drug_name','') or trow.get('product_name',''), sc.get('manual_cassette',''))

        with self.lock, self._connect(self.location_path) as con:
            for table in ('drug_location_rules','known_drug_doses','cassette_locations','location_hidden','location_dose_hidden'):
                con.execute(f'DELETE FROM {table} WHERE code=?', (source,))

        with self.lock, self._connect(self.drug_path) as con:
            # 이미지 메타데이터는 대상에 없을 때만 옮긴다.
            timg = con.execute('SELECT 1 FROM drug_image_cache WHERE code=?', (target,)).fetchone()
            if not timg:
                con.execute('UPDATE drug_image_cache SET code=? WHERE code=?', (target, source))
            else:
                con.execute('DELETE FROM drug_image_cache WHERE code=?', (source,))
            sk = con.execute('SELECT * FROM known_drugs WHERE code=?', (source,)).fetchone()
            tk = con.execute('SELECT * FROM known_drugs WHERE code=?', (target,)).fetchone()
            if sk:
                sd=dict(sk); td=dict(tk) if tk else {}
                first=min([x for x in (td.get('first_seen'),sd.get('first_seen')) if x] or [''])
                last=max(str(td.get('last_seen') or ''),str(sd.get('last_seen') or ''))
                name=td.get('drug_name') or sd.get('drug_name') or trow.get('product_name','')
                src=td.get('source_log') or sd.get('source_log') or ''
                con.execute('''INSERT INTO known_drugs(code,drug_name,first_seen,last_seen,source_log) VALUES(?,?,?,?,?)
                    ON CONFLICT(code) DO UPDATE SET drug_name=excluded.drug_name,first_seen=excluded.first_seen,last_seen=excluded.last_seen,source_log=excluded.source_log''',
                    (target,name,first,last,src))
            con.execute('DELETE FROM known_drugs WHERE code=?', (source,))
            # source에 걸린 모든 과거코드 별칭을 target으로 이동한다.
            con.execute('UPDATE drug_code_aliases SET code=? WHERE code=?', (target, source))
            con.execute('DELETE FROM drug_master WHERE code=?', (source,))
            self._register_code_alias(new_external, target, '현재 보험/식별코드', con=con)
            old_ext = _code_key(trow.get('external_code'))
            if old_ext:
                self._register_code_alias(old_ext, target, '과거 보험/식별코드', con=con)
            con.execute('UPDATE drug_master SET external_code=?,updated_at=? WHERE code=?',
                        (new_external,time.strftime('%Y-%m-%d %H:%M:%S'),target))
        self.recalculate_drug_status(target)
        return {'target':target,'source':source,'merged':True}

    # ---------- 약품 마스터 ----------
    @classmethod
    def _source_priority(cls, source):
        return cls.SOURCE_PRIORITY.get(str(source or '').upper(), 0)

    @staticmethod
    def _status_for(row):
        if not int(row.get('active', 1) or 0):
            return '사용중지'
        missing = []
        checks = [
            ('product_name', '상품명'), ('company', '회사'), ('ingredient_name', '성분'),
            ('main_ingredient_code', '주성분코드'), ('drug_effect_name', '약효'),
        ]
        for field, label in checks:
            if not str(row.get(field) or '').strip():
                missing.append(label)
        return '정상' if not missing else '누락: ' + '·'.join(missing)

    def recalculate_drug_status(self, code):
        code = self.resolve_drug_code(code)
        with self.lock, self._connect(self.drug_path) as con:
            r = con.execute('SELECT * FROM drug_master WHERE code=?', (code,)).fetchone()
            if not r:
                return ''
            status = self._status_for(dict(r))
            con.execute('UPDATE drug_master SET match_status=? WHERE code=?', (status, code))
        return status

    def recalculate_all_drug_statuses(self):
        with self.lock, self._connect(self.drug_path) as con:
            rows = [dict(r) for r in con.execute('SELECT * FROM drug_master')]
            for r in rows:
                con.execute('UPDATE drug_master SET match_status=? WHERE code=?', (self._status_for(r), r['code']))

    def drug_master_get(self, code):
        code = self.resolve_drug_code(code)
        with self.lock, self._connect(self.drug_path) as con:
            r = con.execute('SELECT * FROM drug_master WHERE code=?', (code,)).fetchone()
        return dict(r) if r else None

    def drug_master_upsert(self, code, values=None, source='MANUAL', overwrite=False, field_sources=None):
        raw_code = _code_key(code, strict=True); values = dict(values or {}); now = time.strftime('%Y-%m-%d %H:%M:%S')
        code = self.resolve_drug_code(raw_code)
        source = str(source or 'MANUAL').upper()
        if not code:
            raise ValueError('보험/식별코드를 입력해 주세요. 비급여는 문자·숫자 혼합 내부코드도 사용할 수 있습니다.')
        with self.lock, self._connect(self.drug_path) as con:
            old_row = con.execute('SELECT * FROM drug_master WHERE code=?', (code,)).fetchone()
            old = dict(old_row) if old_row else {}
            try: sources = json.loads(old.get('field_sources_json') or '{}')
            except Exception: sources = {}
            incoming_sources = field_sources or {}; merged = {}
            for f in self.MASTER_FIELDS:
                new = str(values.get(f, '') if values.get(f, '') is not None else '').strip()
                prev = str(old.get(f, '') if old.get(f, '') is not None else '').strip()
                old_source = str(sources.get(f, '') or '').upper()
                can_replace = overwrite or not prev or self._source_priority(source) > self._source_priority(old_source)
                # 약국 내부 짧은 상품명은 외부 공식데이터가 절대 덮어쓰지 않는다.
                if f == 'product_name' and prev and source not in {'MANUAL', 'EXCEL'}:
                    can_replace = False
                # MFDS 허가정보의 성분/함량은 과거 HIRA/로그/API 성분보다 우선한다.
                if f == 'ingredient_name' and source == 'MFDS_PERMIT' and old_source in {'', 'LOG', 'API', 'HIRA', 'HIRA_EXCEL', 'MFDS_PERMIT'}:
                    can_replace = True
                # 동일 공식 출처의 월별/재조회 값은 갱신 가능.
                if source == old_source and source in {'HIRA', 'HIRA_EXCEL', 'MFDS_PERMIT', 'HIRA_EFFECT'}:
                    can_replace = True
                if new and can_replace:
                    merged[f] = new
                    sources[f] = str(incoming_sources.get(f, source)).upper()
                else:
                    merged[f] = prev
            active = int(values.get('active', old.get('active', 1) if old else 1))
            api_checked = str(values.get('api_checked_at') or old.get('api_checked_at') or '')
            src = str(old.get('source') or source)
            status = self._status_for({**old, **merged, 'active': active})
            external_code = str(old.get('external_code') or raw_code or code).strip()
            cols = list(self.MASTER_FIELDS)
            all_cols = cols + ['match_status','source','field_sources_json','api_checked_at','updated_at','active']
            vals = [merged[f] for f in cols] + [status, src, json.dumps(sources, ensure_ascii=False), api_checked, now, active]
            insert_cols = ','.join(['code','external_code'] + all_cols)
            qs = ','.join('?' for _ in range(len(all_cols)+2))
            update_sql = ','.join(f'{c}=excluded.{c}' for c in all_cols)
            con.execute(f'''INSERT INTO drug_master({insert_cols}) VALUES({qs})
                ON CONFLICT(code) DO UPDATE SET {update_sql}''', [code, external_code] + vals)
            self._register_code_alias(raw_code, code, '입력 식별코드', con=con)
            if external_code:
                self._register_code_alias(external_code, code, '현재 보험/식별코드', con=con)
            name = merged.get('product_name','')
            con.execute('''INSERT INTO known_drugs(code,drug_name,first_seen,last_seen,source_log) VALUES(?,?,?,?,?)
                ON CONFLICT(code) DO UPDATE SET drug_name=CASE WHEN excluded.drug_name<>'' THEN excluded.drug_name ELSE known_drugs.drug_name END''',
                (code, name, now, now, ''))
        return self.drug_master_get(code)

    def drug_master_list(self, q='', include_inactive=True):
        args = []; sql = 'SELECT * FROM drug_master WHERE 1=1'
        if not include_inactive:
            sql += ' AND active=1'
        if q:
            # 관리자 검색은 현장에서 실제로 쓰는 4개 항목만 대상으로 한다.
            fields = ('external_code','product_name','ingredient_name','drug_effect_name')
            sql += ' AND (' + ' OR '.join(f'COALESCE({f},\'\') LIKE ?' for f in fields) + ')'
            x = f'%{q}%'; args += [x] * len(fields)
        sql += ' ORDER BY product_name COLLATE NOCASE, code'
        with self.lock, self._connect(self.drug_path) as con:
            rows = [dict(r) for r in con.execute(sql, args).fetchall()]
        # match_status가 구버전 값이면 읽을 때도 중앙 규칙으로 보정한다.
        for r in rows:
            r['match_status'] = self._status_for(r)
        return rows

    def drug_master_delete(self, code):
        """약품 마스터 삭제 시 해당 약의 위치/카세트 자료도 함께 제거한다.

        실제 images 파일과 위치코드 공용 약장사진 영역은 보존한다. 같은 보험코드가
        이후 PAM-Pro 로그에서 다시 발견되면 새 약으로 다시 등록될 수 있다.
        """
        code = self.resolve_drug_code(code)
        if not code:
            return
        # 서로 다른 SQLite 파일이므로 동일 lock 안에서 순서대로 정리한다.
        with self.lock, self._connect(self.location_path) as con:
            con.execute('DELETE FROM drug_location_rules WHERE code=?', (code,))
            con.execute('DELETE FROM known_drug_doses WHERE code=?', (code,))
            con.execute('DELETE FROM cassette_locations WHERE code=?', (code,))
            con.execute('DELETE FROM location_hidden WHERE code=?', (code,))
        with self.lock, self._connect(self.drug_path) as con:
            con.execute('DELETE FROM drug_master WHERE code=?', (code,))
            con.execute('DELETE FROM drug_image_cache WHERE code=?', (code,))
            con.execute('DELETE FROM known_drugs WHERE code=?', (code,))
            con.execute('DELETE FROM drug_code_aliases WHERE code=?', (code,))

    def drug_master_set_active(self, code, active):
        code = self.resolve_drug_code(code); now = time.strftime('%Y-%m-%d %H:%M:%S')
        with self.lock, self._connect(self.drug_path) as con:
            con.execute('UPDATE drug_master SET active=?,updated_at=? WHERE code=?', (1 if active else 0, now, code))
        self.recalculate_drug_status(code)

    # ---------- 이미지 메타데이터 ----------
    def image_get(self, code):
        code = self.resolve_drug_code(code)
        with self.lock, self._connect(self.drug_path) as con:
            r = con.execute('SELECT * FROM drug_image_cache WHERE code=?', (code,)).fetchone()
        return dict(r) if r else None

    def image_set(self, code, status, **kw):
        code = self.resolve_drug_code(code); now = time.strftime('%Y-%m-%d %H:%M:%S')
        old = self.image_get(code) or {}
        vals = {
            'source_url': kw.get('source_url', old.get('source_url','')) or '',
            'error': kw.get('error','') or '',
            'item_seq': kw.get('item_seq', old.get('item_seq','')) or '',
            'drug_name': kw.get('drug_name', old.get('drug_name','')) or '',
            'match_method': kw.get('match_method', old.get('match_method','')) or '',
            'image_hash': kw.get('image_hash', old.get('image_hash','')) or '',
            'saved_at': kw.get('saved_at', old.get('saved_at','')) or '',
            'last_checked_at': kw.get('last_checked_at', old.get('last_checked_at','')) or '',
            'check_status': kw.get('check_status', old.get('check_status','')) or '',
        }
        with self.lock, self._connect(self.drug_path) as con:
            con.execute('''INSERT INTO drug_image_cache(code,status,source_url,last_attempt,error,item_seq,drug_name,match_method,image_hash,saved_at,last_checked_at,check_status)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(code) DO UPDATE SET
                status=excluded.status,source_url=excluded.source_url,last_attempt=excluded.last_attempt,error=excluded.error,
                item_seq=excluded.item_seq,drug_name=excluded.drug_name,match_method=excluded.match_method,image_hash=excluded.image_hash,
                saved_at=excluded.saved_at,last_checked_at=excluded.last_checked_at,check_status=excluded.check_status''',
                (code, status, vals['source_url'], now, vals['error'], vals['item_seq'], vals['drug_name'], vals['match_method'],
                 vals['image_hash'], vals['saved_at'], vals['last_checked_at'], vals['check_status']))

    def image_counts(self):
        with self.lock, self._connect(self.drug_path) as con:
            rows = con.execute('SELECT status,COUNT(*) n FROM drug_image_cache GROUP BY status').fetchall()
        return {r['status']: r['n'] for r in rows}

    def image_inventory(self):
        sql = '''SELECT k.code,k.drug_name,k.first_seen,k.last_seen,k.source_log,
               COALESCE(c.status,'unqueried') status,COALESCE(c.item_seq,'') item_seq,
               COALESCE(c.match_method,'') match_method,COALESCE(c.source_url,'') source_url,
               COALESCE(c.error,'') error,COALESCE(c.saved_at,'') saved_at,
               COALESCE(c.last_checked_at,'') last_checked_at,COALESCE(c.check_status,'') check_status
               FROM known_drugs k LEFT JOIN drug_image_cache c ON c.code=k.code
               ORDER BY k.drug_name COLLATE NOCASE,k.code'''
        with self.lock, self._connect(self.drug_path) as con:
            return [dict(r) for r in con.execute(sql).fetchall()]

    # ---------- 위치 관리 ----------
    @staticmethod
    def split_locations(value):
        return _split_locations(value)

    def set_location(self, code, dose, drug_name, location, note='', source='MANUAL', merge=False):
        code = self.resolve_drug_code(code); dose = _dose_key(dose); now = time.strftime('%Y-%m-%d %H:%M:%S')
        if not code:
            raise ValueError('보험/식별코드를 입력해 주세요.')
        self.remember_drug(code, drug_name, '')
        new_locations = _split_locations(location)
        with self.lock, self._connect(self.location_path) as con:
            con.execute('DELETE FROM location_hidden WHERE code=?', (code,))
            if merge:
                old = con.execute('SELECT location,note,drug_name FROM drug_location_rules WHERE code=? AND dose_key=?', (code,dose)).fetchone()
                if old:
                    new_locations = list(dict.fromkeys(_split_locations(old['location']) + new_locations))
                    if not note: note = old['note'] or ''
                    if not drug_name: drug_name = old['drug_name'] or ''
            con.execute('''INSERT INTO drug_location_rules(code,dose_key,drug_name,location,note,source,updated_at)
                VALUES(?,?,?,?,?,?,?) ON CONFLICT(code,dose_key) DO UPDATE SET
                drug_name=CASE WHEN excluded.drug_name<>'' THEN excluded.drug_name ELSE drug_location_rules.drug_name END,
                location=excluded.location,note=excluded.note,source=excluded.source,updated_at=excluded.updated_at''',
                (code, dose, drug_name or '', _join_locations(new_locations), note or '', source, now))
            con.execute('''INSERT OR IGNORE INTO known_drug_doses(code,dose_key,drug_name,first_seen,last_seen,source_log) VALUES(?,?,?,?,?,?)''',
                        (code, dose, drug_name or '', now, now, ''))

    def delete_location(self, code, dose):
        with self.lock, self._connect(self.location_path) as con:
            con.execute('DELETE FROM drug_location_rules WHERE code=? AND dose_key=?', (self.resolve_drug_code(code), _dose_key(dose)))

    def delete_location_dose(self, code, dose, reason='사용자 삭제'):
        """선택한 복용량 행만 삭제한다.

        0.25/0.5 같은 특수 복용량은 known_drug_doses와 그 복용량의 위치 규칙만 제거한다.
        카세트 정보와 다른 복용량(1T/0.5T 등)은 유지한다.
        과거 로그 재분석으로 바로 되살아나는 것을 막기 위해 삭제 시각을 기록하고,
        삭제 이후의 새로운 로그에서 다시 관찰되면 자동 복구한다.
        기본 1T는 약 DB 활성 품목의 기본 행이므로 행 자체 삭제 대상이 아니다.
        """
        code = self.resolve_drug_code(code); dose_key = _dose_key(dose)
        if not code:
            return {'deleted': False, 'reason': 'invalid_code'}
        if dose_key == '1':
            return {'deleted': False, 'reason': 'base_dose'}
        now = time.strftime('%Y-%m-%d %H:%M:%S')
        with self.lock, self._connect(self.location_path) as con:
            con.execute('DELETE FROM drug_location_rules WHERE code=? AND dose_key=?', (code, dose_key))
            con.execute('DELETE FROM known_drug_doses WHERE code=? AND dose_key=?', (code, dose_key))
            con.execute('''INSERT INTO location_dose_hidden(code,dose_key,hidden_at,reason) VALUES(?,?,?,?)
                ON CONFLICT(code,dose_key) DO UPDATE SET hidden_at=excluded.hidden_at, reason=excluded.reason''',
                (code, dose_key, now, reason or '사용자 삭제'))
        return {'deleted': True, 'dose_key': dose_key}

    def reset_location_drug(self, code):
        """약 DB 품목은 유지하면서 위치/특수복용량/카세트 정보만 초기화한다.
        활성 약품은 location_inventory에서 기본 1T 행이 계속 표시된다.
        """
        code = self.resolve_drug_code(code)
        if not code:
            return
        with self.lock, self._connect(self.location_path) as con:
            con.execute('DELETE FROM drug_location_rules WHERE code=?', (code,))
            con.execute('DELETE FROM known_drug_doses WHERE code=?', (code,))
            con.execute('DELETE FROM cassette_locations WHERE code=?', (code,))
            con.execute('DELETE FROM location_hidden WHERE code=?', (code,))
            con.execute('DELETE FROM location_dose_hidden WHERE code=?', (code,))

    def set_manual_cassette(self, code, drug_name, cassette):
        code = self.resolve_drug_code(code); cassette = str(cassette or '').strip(); now = time.strftime('%Y-%m-%d %H:%M:%S')
        if not code:
            raise ValueError('보험/식별코드를 입력해 주세요.')
        with self.lock, self._connect(self.location_path) as con:
            con.execute('''INSERT INTO cassette_locations(code,drug_name,observed_cassette,observed_at,manual_cassette,manual_updated_at)
                VALUES(?,?,?,?,?,?) ON CONFLICT(code) DO UPDATE SET
                drug_name=CASE WHEN excluded.drug_name<>'' THEN excluded.drug_name ELSE cassette_locations.drug_name END,
                manual_cassette=excluded.manual_cassette,manual_updated_at=excluded.manual_updated_at''',
                (code, drug_name or '', '', '', cassette, now))

    def resolve_location(self, code, dose):
        code = self.resolve_drug_code(code); components = _dose_components(dose) or ['1']
        parts = []; seen_locations = []
        with self.lock, self._connect(self.location_path) as con:
            for comp in components:
                r = con.execute('SELECT * FROM drug_location_rules WHERE code=? AND dose_key=?', (code,comp)).fetchone()
                if r:
                    rr = dict(r); locs = _split_locations(rr.get('location',''))
                    if locs:
                        for x in locs:
                            if x not in seen_locations: seen_locations.append(x)
                        parts.append({'dose':comp,'locations':locs,'source':rr.get('source','')})
            c = con.execute('SELECT * FROM cassette_locations WHERE code=?', (code,)).fetchone()
        cc = dict(c) if c else {}; cassette = (cc.get('manual_cassette') or cc.get('observed_cassette') or '')
        return {
            'location': ' / '.join(seen_locations), 'locations': seen_locations, 'location_parts': parts,
            'location_dose': '+'.join(x['dose'] for x in parts),
            'location_source': ','.join(dict.fromkeys(x['source'] for x in parts if x['source'])),
            'cassette': cassette, 'cassette_manual': bool(cc.get('manual_cassette')),
            'cassette_observed': cc.get('observed_cassette','')
        }

    def location_rule_get(self, code, dose='1'):
        """특정 보험/식별코드 + 복용량의 위치 규칙을 반환한다.

        Excel 추가 가져오기에서 이미 등록된 위치를 덮어쓰지 않기 위한 확인용이다.
        """
        code = self.resolve_drug_code(code); dose = _dose_key(dose)
        if not code:
            return None
        with self.lock, self._connect(self.location_path) as con:
            r = con.execute('SELECT * FROM drug_location_rules WHERE code=? AND dose_key=?', (code, dose)).fetchone()
        return dict(r) if r else None

    def location_inventory(self):
        with self.lock, self._connect(self.location_path) as con:
            doses = [dict(r) for r in con.execute('SELECT * FROM known_drug_doses')]
            rules = [dict(r) for r in con.execute('SELECT * FROM drug_location_rules')]
            cassettes = {r['code']: dict(r) for r in con.execute('SELECT * FROM cassette_locations')}
            hidden = {r['code'] for r in con.execute('SELECT code FROM location_hidden')}
        masters = {r['code']: r for r in self.drug_master_list(include_inactive=False)}
        known = {r['code']: r for r in self.known_drugs()}
        dose_map = {(r['code'], r['dose_key']): r for r in doses}
        rule_map = {(r['code'], r['dose_key']): r for r in rules}
        keys = set(dose_map) | set(rule_map)
        keys |= {(c, '1') for c in known}
        keys |= {(c, '1') for c in masters}
        out = []
        for code, dose_key in keys:
            if code in hidden:
                continue
            r = rule_map.get((code,dose_key), {})
            d = dose_map.get((code,dose_key), {})
            m = masters.get(code, {})
            k = known.get(code, {})
            c = cassettes.get(code, {})
            name = r.get('drug_name') or d.get('drug_name') or m.get('product_name') or k.get('drug_name') or ''
            out.append({
                'code': code, 'external_code': m.get('external_code') or code, 'dose_key': dose_key, 'drug_name': name,
                'location': r.get('location','') or '', 'note': r.get('note','') or '',
                'source': r.get('source','') or '', 'updated_at': r.get('updated_at','') or '',
                'observed_cassette': c.get('observed_cassette','') or '', 'observed_at': c.get('observed_at','') or '',
                'manual_cassette': c.get('manual_cassette','') or '', 'manual_updated_at': c.get('manual_updated_at','') or '',
            })
        def sort_key(r):
            try: dose_num = float(r.get('dose_key') or 0)
            except Exception: dose_num = 9999
            return ((r.get('drug_name') or '').lower(), r.get('code',''), 0 if r.get('dose_key')=='1' else 1, dose_num)
        return sorted(out, key=sort_key)

    def delete_location_drug(self, code, reason='사용자 삭제'):
        """약 DB는 유지하고 위치 관리에서만 해당 보험코드를 제거한다.
        이후 실제 PAM-Pro 로그에서 다시 사용되면 remember_dose/observe_cassette가 자동 복구한다.
        """
        code = self.resolve_drug_code(code)
        if not code:
            return
        now = time.strftime('%Y-%m-%d %H:%M:%S')
        with self.lock, self._connect(self.location_path) as con:
            con.execute('DELETE FROM drug_location_rules WHERE code=?', (code,))
            con.execute('DELETE FROM known_drug_doses WHERE code=?', (code,))
            con.execute('DELETE FROM cassette_locations WHERE code=?', (code,))
            con.execute("""INSERT INTO location_hidden(code,hidden_at,reason) VALUES(?,?,?)
                ON CONFLICT(code) DO UPDATE SET hidden_at=excluded.hidden_at, reason=excluded.reason""",
                (code, now, reason or '사용자 삭제'))

    # ---------- 약장 사진 / 위치 영역 ----------
    def cabinet_photo_add(self, title, file_name, note=''):
        now = time.strftime('%Y-%m-%d %H:%M:%S')
        with self.lock, self._connect(self.location_path) as con:
            cur = con.execute("""INSERT INTO cabinet_photos(title,file_name,note,created_at,updated_at)
                VALUES(?,?,?,?,?)""", (str(title or '약장 사진').strip(), str(file_name or '').strip(), str(note or '').strip(), now, now))
            pid = cur.lastrowid
        return self.cabinet_photo_get(pid)

    def cabinet_photo_list(self):
        with self.lock, self._connect(self.location_path) as con:
            return [dict(r) for r in con.execute('SELECT * FROM cabinet_photos ORDER BY title COLLATE NOCASE,id').fetchall()]

    def cabinet_photo_get(self, photo_id):
        try: pid = int(photo_id)
        except Exception: return None
        with self.lock, self._connect(self.location_path) as con:
            r = con.execute('SELECT * FROM cabinet_photos WHERE id=?', (pid,)).fetchone()
        return dict(r) if r else None

    def cabinet_photo_delete(self, photo_id):
        try: pid = int(photo_id)
        except Exception: return
        with self.lock, self._connect(self.location_path) as con:
            con.execute('DELETE FROM cabinet_photos WHERE id=?', (pid,))

    def location_region_set(self, location_code, photo_id, x1, y1, x2, y2, shape='ellipse'):
        loc = str(location_code or '').strip()
        if not loc:
            raise ValueError('위치코드를 입력해 주세요. 예: A2')
        try: pid = int(photo_id)
        except Exception: raise ValueError('약장 사진을 선택해 주세요.')
        vals = [max(0.0, min(1.0, float(v))) for v in (x1,y1,x2,y2)]
        ax1, ay1, ax2, ay2 = min(vals[0],vals[2]), min(vals[1],vals[3]), max(vals[0],vals[2]), max(vals[1],vals[3])
        if ax2-ax1 < 0.01 or ay2-ay1 < 0.01:
            raise ValueError('사진에서 위치 영역을 조금 더 크게 드래그해 주세요.')
        now = time.strftime('%Y-%m-%d %H:%M:%S')
        with self.lock, self._connect(self.location_path) as con:
            if not con.execute('SELECT 1 FROM cabinet_photos WHERE id=?', (pid,)).fetchone():
                raise ValueError('선택한 약장 사진이 없습니다.')
            con.execute("""INSERT INTO location_photo_regions(location_code,photo_id,shape,x1,y1,x2,y2,updated_at)
                VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(location_code) DO UPDATE SET
                photo_id=excluded.photo_id,shape=excluded.shape,x1=excluded.x1,y1=excluded.y1,x2=excluded.x2,y2=excluded.y2,updated_at=excluded.updated_at""",
                (loc, pid, shape or 'ellipse', ax1, ay1, ax2, ay2, now))

    def location_region_get(self, location_code):
        loc = str(location_code or '').strip()
        if not loc: return None
        with self.lock, self._connect(self.location_path) as con:
            r = con.execute("""SELECT r.*,p.title,p.file_name,p.note photo_note
                FROM location_photo_regions r JOIN cabinet_photos p ON p.id=r.photo_id
                WHERE r.location_code=? COLLATE NOCASE""", (loc,)).fetchone()
        return dict(r) if r else None

    def location_region_delete(self, location_code):
        loc = str(location_code or '').strip()
        with self.lock, self._connect(self.location_path) as con:
            con.execute('DELETE FROM location_photo_regions WHERE location_code=? COLLATE NOCASE', (loc,))

    def rotate_location_regions_for_photo(self, photo_id, clockwise=True):
        """사진을 90도 회전할 때 정규화 좌표(0~1)도 같은 방향으로 변환한다."""
        try:
            pid = int(photo_id)
        except Exception:
            return 0
        now = time.strftime('%Y-%m-%d %H:%M:%S')
        with self.lock, self._connect(self.location_path) as con:
            rows = con.execute('SELECT location_code,x1,y1,x2,y2 FROM location_photo_regions WHERE photo_id=?', (pid,)).fetchall()
            count = 0
            for r in rows:
                x1,y1,x2,y2 = map(float, (r['x1'],r['y1'],r['x2'],r['y2']))
                if clockwise:
                    nx1, ny1, nx2, ny2 = 1.0-y2, x1, 1.0-y1, x2
                else:
                    nx1, ny1, nx2, ny2 = y1, 1.0-x2, y2, 1.0-x1
                con.execute("""UPDATE location_photo_regions
                    SET x1=?,y1=?,x2=?,y2=?,updated_at=? WHERE location_code=?""",
                    (nx1,ny1,nx2,ny2,now,r['location_code']))
                count += 1
            return count

    def location_regions(self):
        with self.lock, self._connect(self.location_path) as con:
            return [dict(r) for r in con.execute("""SELECT r.*,p.title,p.file_name FROM location_photo_regions r
                JOIN cabinet_photos p ON p.id=r.photo_id ORDER BY r.location_code COLLATE NOCASE""").fetchall()]

    def location_rules_for_export(self):
        """Excel 내보내기용 위치 목록.

        과거에는 drug_location_rules에 저장된 drug_name만 그대로 사용해서,
        '수가코드 + 위치' 두 열만으로 Excel 가져오기한 행은 상품명이 비어 보일 수 있었다.
        내보낼 때는 현재 약품 마스터/로그 정보까지 합친 location_inventory()를 기준으로
        상품명·위치·카세트 정보를 완성해서 반환한다.
        """
        rows = []
        for r in self.location_inventory():
            # 실제 위치 규칙 또는 카세트 정보가 있는 행만 '약위치 DB' 내보내기에 포함한다.
            # 약품 마스터에만 있고 아직 위치/카세트가 전혀 없는 기본 1T 행은 제외한다.
            if not (str(r.get('location') or '').strip() or str(r.get('source') or '').strip()
                    or str(r.get('manual_cassette') or '').strip() or str(r.get('observed_cassette') or '').strip()):
                continue
            rows.append(dict(r))
        return sorted(rows, key=lambda r: ((r.get('drug_name') or '').lower(), r.get('code',''), float(r.get('dose_key') or 0) if str(r.get('dose_key') or '').replace('.','',1).isdigit() else 9999))
