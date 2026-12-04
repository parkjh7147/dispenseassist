import shutil
import sqlite3
import tempfile
import time
import zipfile
from pathlib import Path


class BackupManager:
    """SQLite를 파일 복사하지 않고 SQLite backup API로 일관된 스냅샷을 만든다."""
    def __init__(self, base_dir, db, cfg):
        self.base_dir = Path(base_dir)
        self.db = db
        self.cfg = cfg
        self.backup_dir = self.base_dir / 'backups'
        self.backup_dir.mkdir(parents=True, exist_ok=True)

    def _db_files(self):
        return [Path(p) for p in self.db.paths.values() if Path(p).is_file()]

    @staticmethod
    def _sqlite_snapshot(src, dst):
        src = Path(src); dst = Path(dst); dst.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(src, timeout=20) as source, sqlite3.connect(dst, timeout=20) as target:
            source.backup(target)
        return dst

    def create_daily_backup(self):
        today = time.strftime('%Y-%m-%d')
        target = self.backup_dir / 'daily' / today
        marker = target / '.done'
        if marker.exists(): return target
        target.mkdir(parents=True, exist_ok=True)
        for p in self._db_files(): self._sqlite_snapshot(p, target / p.name)
        marker.write_text(time.strftime('%Y-%m-%d %H:%M:%S'), encoding='utf-8')
        self._prune_daily(14)
        return target

    def _prune_daily(self, keep=14):
        root = self.backup_dir / 'daily'
        if not root.exists(): return
        dirs = sorted([p for p in root.iterdir() if p.is_dir()], reverse=True)
        for p in dirs[keep:]: shutil.rmtree(p, ignore_errors=True)

    def create_full_backup_zip(self, out_path):
        out_path = Path(out_path); out_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='dispense_backup_') as td:
            td = Path(td)
            snapshots=[]
            for p in self._db_files(): snapshots.append(self._sqlite_snapshot(p, td / p.name))
            with zipfile.ZipFile(out_path, 'w', zipfile.ZIP_DEFLATED) as z:
                for p in snapshots: z.write(p, f'data/{p.name}')
                cfg = self.base_dir / 'config.json'
                if cfg.exists(): z.write(cfg, 'config.json')
                image_dir = (self.base_dir / str(self.cfg.get('image_directory','images'))).resolve()
                if image_dir.exists():
                    for f in image_dir.rglob('*'):
                        if f.is_file(): z.write(f, f'images/{f.relative_to(image_dir)}')
                cabinet_dir = (self.base_dir / str(self.cfg.get('cabinet_image_directory','cabinet_images'))).resolve()
                if cabinet_dir.exists():
                    for f in cabinet_dir.rglob('*'):
                        if f.is_file(): z.write(f, f'cabinet_images/{f.relative_to(cabinet_dir)}')
        return out_path

    def restore_from_zip(self, zip_path):
        zip_path = Path(zip_path)
        if not zipfile.is_zipfile(zip_path): raise ValueError('조제검수 보조 백업 ZIP 파일이 아닙니다.')
        staging = self.backup_dir / '_restore_staging'; shutil.rmtree(staging, ignore_errors=True); staging.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zip_path) as z:
            for name in z.namelist():
                parts = Path(name).parts
                if Path(name).is_absolute() or '..' in parts:
                    raise ValueError('안전하지 않은 경로가 포함된 백업 ZIP입니다.')
            z.extractall(staging)
        data = staging / 'data'; required={'drug_master.db','drug_locations.db'}; found={p.name for p in data.glob('*.db')} if data.exists() else set()
        if not required.issubset(found): raise ValueError('백업 ZIP에 약 DB/약 위치 DB가 없습니다.')
        pre = self.backup_dir / 'before_restore' / time.strftime('%Y%m%d_%H%M%S'); pre.mkdir(parents=True, exist_ok=True)
        # 복원 중 프로그램 내부 DB 작업과 충돌하지 않도록 공통 DB 잠금을 잡는다.
        with self.db.lock:
            for p in self._db_files(): self._sqlite_snapshot(p, pre / p.name)
            for name,dst in [('orders.db',self.db.orders_path),('drug_master.db',self.db.drug_path),('drug_locations.db',self.db.location_path)]:
                src=data/name
                if src.exists(): Path(dst).parent.mkdir(parents=True,exist_ok=True); shutil.copy2(src,dst)
        cfg=staging/'config.json'
        if cfg.exists(): shutil.copy2(cfg,self.base_dir/'config.json')
        img=staging/'images'
        if img.exists():
            target=(self.base_dir/str(self.cfg.get('image_directory','images'))).resolve();target.mkdir(parents=True,exist_ok=True)
            for f in img.rglob('*'):
                if f.is_file():
                    out=target/f.relative_to(img);out.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(f,out)
        cab=staging/'cabinet_images'
        if cab.exists():
            target=(self.base_dir/str(self.cfg.get('cabinet_image_directory','cabinet_images'))).resolve();target.mkdir(parents=True,exist_ok=True)
            for f in cab.rglob('*'):
                if f.is_file():
                    out=target/f.relative_to(cab);out.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(f,out)
        shutil.rmtree(staging,ignore_errors=True);return pre
