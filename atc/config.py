import json
import os
import shutil
import sqlite3
import sys
from pathlib import Path

from .version import VERSION


def app_dir() -> Path:
    """실행파일이 있는 폴더. ONEFILE에서도 업데이트 대상 EXE와 같은 위치다."""
    if getattr(sys, 'frozen', False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def resource_dir() -> Path:
    """PyInstaller에 포함된 읽기전용 리소스 폴더."""
    if getattr(sys, '_MEIPASS', None):
        return Path(sys._MEIPASS).resolve()
    return app_dir()


APP_DIR = app_dir()
RESOURCE_DIR = resource_dir()
# 프로그램 업데이트와 사용자 데이터를 완전히 분리한다.
USER_DATA_DIR = APP_DIR / 'userdata'
CONFIG_PATH = USER_DATA_DIR / 'config.json'
BASE_DIR = USER_DATA_DIR  # 기존 모듈 호환: 쓰기 가능한 사용자 데이터 루트

DEFAULTS = {
    'pam_pro_path': '',
    'auto_find_pampro': True,
    'test_mode': False,
    'test_date': '',
    'service_key': '',
    'api_proxy_url': '',
    'remote_control_url': '',
    'api_timeout_seconds': 25,
    'api_retries': 2,
    'auto_fetch_images': True,
    'image_workers': 3,
    'host': '0.0.0.0',
    'port': 5000,
    'max_orders': 500,
    'image_directory': 'images',
    'cabinet_image_directory': 'cabinet_images',
    'poll_interval_seconds': 0.5,
    'open_admin_on_start': True,
    'enable_tray': True,
    # 새 처방 등록 알람 + PAM-Pro OCSDataBackup 감시.
    'prescription_alert_enabled': True,
    'prescription_alert_sound': '',
    # 빈 값이면 PAM-Pro 경로 또는 C:\\PAM-Pro\\OCSDataBackup을 자동 사용한다.
    'prescription_ocs_backup_path': '',
    'prescription_watch_interval_seconds': 0.5,
    'prescription_file_stable_checks': 2,
    'hira_directory': 'reference/HIRA',
    'hira_filename': '',
    'auto_daily_backup': True,
    # 네트워크 관리자
    'admin_pin_hash': '',
    'admin_session_secret': '',
    'admin_session_hours': 12,
    # GitHub Releases 자동업데이트. 예: owner/repository
    'github_repo': 'parkjh7147/dispenseassist',
    'github_asset_name': '조제검수_보조.exe',
    'auto_check_updates': True,
    'update_check_hours': 24,
    # ATC 카세트 분석 설정
    'cassette_capacity_device1': 200,
    'cassette_capacity_device2': 200,
    # 0 = 현재 빈 슬롯 수를 우선추천 개수로 자동 사용
    'cassette_recommend_count': 0,
    'version': VERSION,
}


def resource_path(*parts) -> Path:
    return RESOURCE_DIR.joinpath(*parts)


def _copytree_missing(src: Path, dst: Path):
    if not src.exists():
        return
    if src.is_file():
        if not dst.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        return
    dst.mkdir(parents=True, exist_ok=True)
    for p in src.rglob('*'):
        rel = p.relative_to(src)
        out = dst / rel
        if p.is_dir():
            out.mkdir(parents=True, exist_ok=True)
        elif not out.exists():
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, out)


def _db_row_count(path: Path, tables):
    """DB가 실제 사용자 자료를 가지고 있는지 느슨하게 확인한다.

    v5.1.0을 먼저 실행해 빈 DB가 이미 생성된 경우에도 구버전 DB를 복구할 수 있게 한다.
    """
    if not path.exists() or path.stat().st_size == 0:
        return 0
    try:
        con = sqlite3.connect(path)
        try:
            total = 0
            for table in tables:
                try:
                    total += int(con.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0])
                except Exception:
                    pass
            return total
        finally:
            con.close()
    except Exception:
        return 0


def _copy_db_if_target_empty(src: Path, dst: Path, tables):
    if not src.is_file():
        return False
    src_rows = _db_row_count(src, tables)
    if src_rows <= 0:
        return False
    dst_rows = _db_row_count(dst, tables)
    if dst.exists() and dst_rows > 0:
        return False
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    return True


def import_legacy_folder(source_dir: Path):
    """v5.0.x 프로그램 폴더에서 userdata로 자료를 안전하게 가져온다.

    현재 userdata DB에 실제 자료가 있으면 덮어쓰지 않는다. 빈 DB는 교체 가능하다.
    반환값은 복사된 항목 이름 목록이다.
    """
    source_dir = Path(source_dir).resolve()
    copied = []
    if not source_dir.is_dir():
        return copied

    USER_DATA_DIR.mkdir(parents=True, exist_ok=True)
    old_data = source_dir / 'data'
    db_specs = {
        'drug_master.db': ('drug_master', 'known_drugs', 'drug_image_cache'),
        'drug_locations.db': ('drug_location_rules', 'known_drug_doses', 'cassette_locations'),
        'orders.db': ('orders',),
    }
    for name, tables in db_specs.items():
        if _copy_db_if_target_empty(old_data / name, USER_DATA_DIR / 'data' / name, tables):
            copied.append(f'data/{name}')

    # v5.0.16 이전 단일 DB도 그대로 가져오면 Database가 다음 단계에서 분리 마이그레이션한다.
    legacy_db = source_dir / 'atc_viewer.db'
    target_legacy = USER_DATA_DIR / 'atc_viewer.db'
    if legacy_db.is_file() and not target_legacy.exists():
        shutil.copy2(legacy_db, target_legacy)
        copied.append('atc_viewer.db')

    for name in ('images', 'cabinet_images', 'reference', 'backups', 'logs'):
        src = source_dir / name
        dst = USER_DATA_DIR / name
        if src.exists():
            before = set(str(p.relative_to(dst)) for p in dst.rglob('*') if p.is_file()) if dst.exists() else set()
            _copytree_missing(src, dst)
            after = set(str(p.relative_to(dst)) for p in dst.rglob('*') if p.is_file()) if dst.exists() else set()
            if after - before:
                copied.append(name)

    legacy_cfg = source_dir / 'config.json'
    if legacy_cfg.is_file() and not CONFIG_PATH.exists():
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(legacy_cfg, CONFIG_PATH)
        copied.append('config.json')
    return copied


def schedule_legacy_import(source_dir: Path):
    USER_DATA_DIR.mkdir(parents=True, exist_ok=True)
    marker = USER_DATA_DIR / '.pending_legacy_import'
    marker.write_text(str(Path(source_dir).resolve()), encoding='utf-8')


def prepare_user_data():
    """v5.0.x 휴대형 폴더를 userdata 구조로 자동 이전한다.

    v5.1.1부터는 v5.1.0을 먼저 실행해 빈 userdata DB가 만들어졌더라도,
    EXE 옆에 구버전 data 폴더가 있으면 빈 DB를 실제 구버전 DB로 복구한다.
    또한 사용자가 지정한 구버전 폴더를 다음 실행 시 가져올 수 있다.
    원본은 삭제하지 않는다.
    """
    USER_DATA_DIR.mkdir(parents=True, exist_ok=True)

    pending = USER_DATA_DIR / '.pending_legacy_import'
    if pending.exists():
        try:
            src = Path(pending.read_text(encoding='utf-8').strip())
            import_legacy_folder(src)
        finally:
            try: pending.unlink()
            except Exception: pass

    # marker 유무와 관계없이 매 실행 때 EXE 옆 구버전 폴더를 확인한다.
    # 대상 DB에 실제 자료가 있으면 절대 덮어쓰지 않으므로 안전하다.
    import_legacy_folder(APP_DIR)

    marker = USER_DATA_DIR / '.userdata_v1'
    if not marker.exists():
        marker.write_text(f'created by {VERSION}', encoding='utf-8')

    # 배포 EXE에 포함된 초기 HIRA 기준자료는 사용자 데이터에 없을 때만 복사한다.
    bundled_hira = resource_path('reference', 'HIRA')
    target_hira = USER_DATA_DIR / 'reference' / 'HIRA'
    if bundled_hira.exists() and not any(target_hira.glob('*.xlsx')):
        _copytree_missing(bundled_hira, target_hira)

    # 입력 템플릿도 처음 한 번 userdata에 제공한다.
    for name in ('약품DB_입력템플릿.xlsx', '약위치_입력템플릿.xlsx'):
        src = resource_path(name)
        dst = USER_DATA_DIR / name
        if src.exists() and not dst.exists():
            _copytree_missing(src, dst)


def load_config() -> dict:
    prepare_user_data()
    cfg = dict(DEFAULTS)
    if CONFIG_PATH.exists():
        try:
            data = json.loads(CONFIG_PATH.read_text(encoding='utf-8'))
            if isinstance(data, dict):
                cfg.update(data)
        except Exception:
            pass
    cfg['version'] = VERSION
    # 상대 경로는 userdata 기준. 절대 경로는 그대로 허용한다.
    return cfg


def save_config(cfg: dict):
    prepare_user_data()
    cfg['version'] = VERSION
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding='utf-8')
