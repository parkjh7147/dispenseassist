import logging
import os
import threading
from pathlib import Path


class PrescriptionAlert:
    """ATC PC local notification sound.

    This class deliberately does not decide *when* a prescription is registered.
    The registration detector should call ``play_new_prescription()`` only after a
    real prescription-registration event is confirmed. PAM-Pro FillLog ingestion
    is intentionally not wired to this alert.
    """

    def __init__(self, cfg):
        self.cfg = cfg
        self.log = logging.getLogger('prescription_alert')
        self._lock = threading.Lock()

    def configured_sound(self):
        raw = str(self.cfg.get('prescription_alert_sound', '') or '').strip()
        return Path(raw).expanduser() if raw else None

    def enabled(self):
        return bool(self.cfg.get('prescription_alert_enabled', True))

    def _play_windows(self, sound_path):
        import winsound
        flags = winsound.SND_ASYNC | winsound.SND_NODEFAULT
        if sound_path and sound_path.is_file():
            # winsound/PlaySound natively supports WAV files.
            winsound.PlaySound(str(sound_path), flags | winsound.SND_FILENAME)
        else:
            winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)

    def _play_once(self, force=False):
        if not force and not self.enabled():
            return False
        sound_path = self.configured_sound()
        try:
            if sound_path and sound_path.suffix.lower() != '.wav':
                raise ValueError('알람 음원은 WAV 파일을 선택해 주세요.')
            if sound_path and not sound_path.is_file():
                raise FileNotFoundError(f'알람 음원 파일을 찾을 수 없습니다: {sound_path}')
            if os.name == 'nt':
                self._play_windows(sound_path)
            else:
                # Development fallback. Production target is Windows/ATC PC.
                print('\a', end='', flush=True)
            return True
        except Exception as e:
            self.log.warning('처방 알람 재생 실패: %s', e)
            if os.name == 'nt':
                try:
                    import winsound
                    winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
                    return True
                except Exception:
                    pass
            return False

    def play_new_prescription(self):
        """Play the configured alert for a confirmed prescription registration."""
        with self._lock:
            return self._play_once(force=False)

    def test(self):
        """Play regardless of enabled setting so the selected WAV can be checked."""
        with self._lock:
            return self._play_once(force=True)
