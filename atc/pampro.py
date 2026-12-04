import os, re, string, threading, time, logging
from datetime import datetime, date
from pathlib import Path
from .parser import parse_block, iter_blocks
from .code_utils import normalize_drug_code

class PamProLocator:
    def __init__(self,cfg): self.cfg=cfg; self.cached=None; self.last_scan=0.0
    def _valid(self,p): return p and (Path(p)/'FillLog').is_dir()
    def find(self, force=False):
        manual=str(self.cfg.get('pam_pro_path','')).strip()
        if self._valid(manual): self.cached=Path(manual); return self.cached
        if self.cached and self._valid(self.cached): return self.cached
        if not self.cfg.get('auto_find_pampro',True): return None
        # 찾지 못한 상태에서 GUI 3초 갱신마다 드라이브 전체를 다시 훑지 않는다.
        now=time.time()
        if not force and self.last_scan and now-self.last_scan < 60:
            return None
        self.last_scan=now
        roots=[]
        if os.name=='nt':
            for d in string.ascii_uppercase:
                root=Path(f'{d}:\\')
                if root.exists(): roots.append(root)
        else: roots=[Path('/')]
        rels=['PAM-Pro','PAMPro','JVM/PAM-Pro','Program Files/PAM-Pro','Program Files (x86)/PAM-Pro']
        for root in roots:
            for rel in rels:
                p=root/rel
                if self._valid(p): self.cached=p; return p
        # 제한적 탐색: 드라이브 루트에서 깊이 3까지만
        for root in roots:
            try:
                for cur,dirs,_ in os.walk(root):
                    try: depth=len(Path(cur).relative_to(root).parts)
                    except: depth=99
                    if depth>3: dirs[:]=[]; continue
                    dirs[:]=[d for d in dirs if d.lower() not in {'windows','$recycle.bin','system volume information','users'}]
                    if Path(cur).name.lower() in {'pam-pro','pampro'} and (Path(cur)/'FillLog').is_dir():
                        self.cached=Path(cur); return self.cached
            except Exception: pass
        return None
    def log_for_date(self,date):
        base=self.find()
        if not base:return None
        if isinstance(date,str): date=datetime.strptime(date,'%Y-%m-%d').date()
        candidates=[base/'FillLog'/date.strftime('%Y-%m')/f'{date.day}.log', base/'FillLog'/date.strftime('%Y-%m')/f'{date.day:02d}.log']
        return next((p for p in candidates if p.is_file()),None)
    def active_log(self):
        if self.cfg.get('test_mode') and self.cfg.get('test_date'):
            try:return self.log_for_date(self.cfg['test_date'])
            except:return None
        return self.log_for_date(datetime.now().date())
    @staticmethod
    def log_date(path):
        p=Path(path)
        try:
            ym=p.parent.name
            y,m=[int(x) for x in ym.split('-',1)]
            d=int(p.stem)
            return date(y,m,d)
        except Exception:
            return None
    def all_logs(self):
        base=self.find()
        if not base:return []
        return sorted((p for p in (base/'FillLog').rglob('*.log') if p.is_file()), key=lambda p:(self.log_date(p) or date.min,str(p)))
    def logs_between(self,start_date,end_date):
        if isinstance(start_date,str):start_date=datetime.strptime(start_date,'%Y-%m-%d').date()
        if isinstance(end_date,str):end_date=datetime.strptime(end_date,'%Y-%m-%d').date()
        return [p for p in self.all_logs() if (self.log_date(p) is not None and start_date<=self.log_date(p)<=end_date)]

class LogTailer(threading.Thread):
    def __init__(self, locator, db, cfg, on_status=None):
        super().__init__(daemon=True); self.locator=locator; self.db=db; self.cfg=cfg; self.on_status=on_status
        self.current=None; self.offset=0; self.buffer=b''; self.stop_event=threading.Event(); self.log=logging.getLogger('pampro')
    def _emit(self,msg):
        if self.on_status:
            try:self.on_status(msg)
            except:pass
        self.log.info(msg)
    def load_existing(self,path):
        data=path.read_bytes(); self.offset=len(data); self.buffer=b''; self._consume(data)
    def _consume(self,data):
        self.buffer+=data; marker=b'|END|'
        while True:
            idx=self.buffer.find(marker)
            if idx<0:
                if len(self.buffer)>2_000_000:self.buffer=self.buffer[-500_000:]
                return
            chunk=self.buffer[:idx+len(marker)]; self.buffer=self.buffer[idx+len(marker):]
            txt=chunk.decode('cp949',errors='replace')
            if 'Transferred PAM-Pro ==> ATDPS' in txt and '|H|' in txt and '|D|' in txt:
                o=parse_block(txt)
                if o:self.db.upsert_order(o)
    def run(self):
        interval=float(self.cfg.get('poll_interval_seconds',0.5))
        while not self.stop_event.is_set():
            try:
                p=self.locator.active_log()
                if not p: time.sleep(interval); continue
                if self.current!=p:
                    self.current=p; self.offset=0; self.buffer=b''; self._emit(f'[로그] {p}'); self.load_existing(p)
                else:
                    size=p.stat().st_size
                    if size<self.offset:self.offset=0;self.buffer=b''
                    if size>self.offset:
                        with p.open('rb') as f:f.seek(self.offset);data=f.read()
                        self.offset+=len(data);self._consume(data)
            except Exception as e:
                self.log.exception('로그 감시 오류')
                self._emit(f'[로그 감시 오류] {e}')
            time.sleep(interval)

def scan_logs_for_drugs(locator, db, progress=None, start_date=None, end_date=None):
    """PAM-Pro 로그에서 약품을 수집한다.

    start_date/end_date가 주어지면 해당 기간만 분석하고, 둘 다 없으면 전체 로그를 분석한다.
    """
    if start_date is not None and end_date is not None:
        logs = locator.logs_between(start_date, end_date)
    else:
        logs = locator.all_logs()
    found={}
    for i,p in enumerate(logs,1):
        try:
            for txt in iter_blocks(p.read_bytes()):
                o=parse_block(txt)
                if not o:continue
                for g in o.get('groups',[]):
                    for m in g.get('meds',[]):
                        code=normalize_drug_code(m.get('code',''))
                        if code:
                            found[code]=m.get('name',''); db.remember_drug(code,m.get('name',''),str(p))
        except Exception:
            logging.getLogger('pampro').exception('약품 로그 분석 실패: %s', p)
        if progress: progress(i,len(logs),len(found),str(p))
    return found
