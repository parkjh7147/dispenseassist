import logging
import socket
import threading

from .backup import BackupManager
from .alerts import PrescriptionAlert
from .cabinet_photos import CabinetPhotoManager
from .config import APP_DIR, BASE_DIR, RESOURCE_DIR, load_config
from .database import Database
from .images import ImageManager
from .logging_setup import setup_logging
from .pampro import PamProLocator, LogTailer
from .prescription_watcher import OCSBackupWatcher
from .server import WebServer
from .updater import UpdateManager


class ATCApplication:
    def __init__(self):
        # base_dir는 v5.1부터 업데이트와 분리된 userdata 폴더다.
        self.base_dir = BASE_DIR
        self.app_dir = APP_DIR
        self.resource_dir = RESOURCE_DIR
        self.log_path = setup_logging(self.base_dir)
        self.log = logging.getLogger('app')
        self.cfg = load_config()
        self.db = Database(self.base_dir)
        self.locator = PamProLocator(self.cfg)
        self.images = ImageManager(self.base_dir, self.cfg, self.db)
        self.cabinet_photos = CabinetPhotoManager(self.base_dir, self.cfg, self.db)
        self.backups = BackupManager(self.base_dir, self.db, self.cfg)
        self.updater = UpdateManager(self.cfg, self.backups)
        self.prescription_alert = PrescriptionAlert(self.cfg)
        self.prescription_watcher = OCSBackupWatcher(
            self.cfg, self.notify_new_prescription, pam_locator=self.locator
        )
        self.server = WebServer(
            self.resource_dir, self.base_dir, self.cfg, self.db, self.locator,
            self.images, self.cabinet_photos, app=self,
        )
        self.tailer = LogTailer(self.locator, self.db, self.cfg)
        self.server_thread = threading.Thread(target=self.server.serve_forever, daemon=True, name='web-server')
        self.gui = None
        if self.cfg.get('auto_daily_backup', True):
            try:
                self.backups.create_daily_backup()
            except Exception:
                self.log.exception('자동 일일 백업 실패')

    def lan_ip(self):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(('8.8.8.8', 80))
            ip = s.getsockname()[0]
            s.close()
            return ip
        except Exception:
            return '127.0.0.1'

    def start_services(self):
        self.images.start()
        self.tailer.start()
        self.prescription_watcher.start()
        self.server_thread.start()

    def run(self):
        self.start_services()
        from .admin_gui import AdminGUI
        self.gui = AdminGUI(self)
        if self.cfg.get('auto_check_updates', True) and self.updater.configured():
            def _check_update():
                try:
                    info = self.updater.check_latest(force=False)
                    if info.get('available'):
                        self.gui._ui(lambda: self.gui.show_update_notice(info))
                except Exception:
                    self.log.exception('GitHub 업데이트 확인 실패')
            threading.Thread(target=_check_update, daemon=True, name='update-check').start()
        self.gui.run()

    def notify_new_prescription(self, prescription=None):
        """OCSDataBackup에서 확인된 새 접수에 대해 ATC PC 알람을 재생한다."""
        try:
            if prescription:
                self.log.info(
                    '새 처방 접수 감지 · %s · %s',
                    prescription.get('prescription_id') or '',
                    prescription.get('path') or '',
                )
            return self.prescription_alert.play_new_prescription()
        except Exception:
            self.log.exception('새 처방 등록 알람 실패')
            return False

    def stop(self):
        try:
            self.tailer.stop_event.set()
        except Exception:
            pass
        try:
            self.prescription_watcher.stop_event.set()
        except Exception:
            pass
        try:
            self.server.shutdown()
        except Exception:
            pass
        if self.gui:
            self.gui.destroy()
