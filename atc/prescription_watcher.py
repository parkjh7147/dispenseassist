import logging
import re
import threading
from datetime import datetime
from pathlib import Path


class OCSBackupWatcher(threading.Thread):
    """OCSDataBackup의 새 CopyData 처방 파일을 감시한다.

    프로그램 시작 전에 이미 존재하던 오늘 파일은 기준선으로만 등록해 알람하지 않는다.
    실행 후 새 파일은 크기와 수정시각이 연속 두 번 동일한지 확인한 뒤 한 번만 알람한다.
    """

    FILE_RE = re.compile(r'^CopyData-(\d+)\.txt$', re.IGNORECASE)

    def __init__(self, cfg, on_new_prescription, pam_locator=None):
        super().__init__(daemon=True, name='ocs-backup-watcher')
        self.cfg = cfg
        self.on_new_prescription = on_new_prescription
        self.pam_locator = pam_locator
        self.stop_event = threading.Event()
        self.log = logging.getLogger('ocs_backup_watcher')
        self.current_date = None
        self.current_dir = None
        self.seen = set()
        self.pending = {}
        self._status_lock = threading.Lock()
        self._status = 'OCSDataBackup 감시 준비 중'
        self._last_alert_file = ''
        self._last_alert_at = ''

    def _root_dir(self):
        configured = str(self.cfg.get('prescription_ocs_backup_path', '') or '').strip()
        if configured:
            return Path(configured).expanduser()
        manual_pam = str(self.cfg.get('pam_pro_path', '') or '').strip()
        if manual_pam:
            return Path(manual_pam).expanduser() / 'OCSDataBackup'
        try:
            if self.pam_locator:
                found = self.pam_locator.find()
                if found:
                    return Path(found) / 'OCSDataBackup'
        except Exception:
            pass
        return Path(r'C:\PAM-Pro\OCSDataBackup')

    def _set_status(self, text):
        with self._status_lock:
            changed = text != self._status
            self._status = text
        if changed:
            self.log.info(text)

    def status_text(self):
        with self._status_lock:
            base = self._status
            last_file = self._last_alert_file
            last_at = self._last_alert_at
        if last_file:
            return f'{base} · 최근 감지 {last_file} ({last_at})'
        return base

    def _matching_files(self, folder):
        if not folder.is_dir():
            return []
        try:
            return [
                p for p in folder.iterdir()
                if p.is_file() and self.FILE_RE.match(p.name)
            ]
        except (FileNotFoundError, PermissionError, OSError):
            return []

    def _switch_day(self, today):
        folder = self._root_dir() / today.isoformat()
        first_start = self.current_date is None
        self.current_date = today
        self.current_dir = folder
        self.pending.clear()

        if first_start:
            existing = self._matching_files(folder)
            self.seen = {p.name.lower() for p in existing}
            self._set_status(
                f'OCSDataBackup 감시 중 · {folder} · 시작 전 파일 {len(self.seen)}개 무시'
            )
        else:
            # 프로그램이 계속 실행된 채 날짜가 바뀐 경우 새 날짜의 파일은 새 접수다.
            self.seen = set()
            self._set_status(f'OCSDataBackup 날짜 전환 · {folder}')

    def _confirm_new_file(self, path, prescription_id):
        key = path.name.lower()
        if key in self.seen:
            return
        self.seen.add(key)
        self.pending.pop(key, None)
        detected_at = datetime.now()
        event = {
            'source': 'OCSDataBackup',
            'prescription_id': prescription_id,
            'filename': path.name,
            'path': str(path),
            'detected_at': detected_at.isoformat(timespec='seconds'),
        }
        with self._status_lock:
            self._last_alert_file = path.name
            self._last_alert_at = detected_at.strftime('%H:%M:%S')
        self._set_status(f'새 처방 감지 · {path.name}')
        self.log.info('새 처방 접수 확인: %s', path)
        try:
            self.on_new_prescription(event)
        except Exception:
            self.log.exception('새 처방 알람 호출 실패: %s', path)

    def _scan_once(self):
        folder = self.current_dir
        if folder is None:
            return
        if not folder.is_dir():
            self._set_status(f'OCSDataBackup 오늘 폴더 대기 중 · {folder}')
            return

        stable_checks = max(2, int(self.cfg.get('prescription_file_stable_checks', 2) or 2))
        current_names = set()
        for path in self._matching_files(folder):
            match = self.FILE_RE.match(path.name)
            if not match:
                continue
            key = path.name.lower()
            current_names.add(key)
            if key in self.seen:
                continue
            try:
                st = path.stat()
            except (FileNotFoundError, PermissionError, OSError):
                continue
            if st.st_size <= 0:
                self.pending.pop(key, None)
                continue

            signature = (st.st_size, st.st_mtime_ns)
            previous = self.pending.get(key)
            if previous and previous['signature'] == signature:
                count = previous['count'] + 1
            else:
                count = 1
            self.pending[key] = {'signature': signature, 'count': count}
            if count >= stable_checks:
                self._confirm_new_file(path, match.group(1))

        for key in list(self.pending):
            if key not in current_names:
                self.pending.pop(key, None)

        if not self._last_alert_file:
            self._set_status(f'OCSDataBackup 감시 중 · {folder}')

    def run(self):
        interval = max(
            0.2,
            float(self.cfg.get('prescription_watch_interval_seconds', 0.5) or 0.5),
        )
        while not self.stop_event.is_set():
            try:
                today = datetime.now().date()
                if self.current_date != today:
                    self._switch_day(today)
                self._scan_once()
            except Exception:
                self.log.exception('OCSDataBackup 감시 오류')
                self._set_status('OCSDataBackup 감시 오류 · 오류 로그를 확인하세요')
            self.stop_event.wait(interval)
