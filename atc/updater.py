import hashlib
import json
import os
import re
import subprocess
import sys
import ssl
import threading
import time
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import URLError

from .config import APP_DIR, save_config
from .version import VERSION, USER_AGENT, UPDATE_REPOSITORY


def _version_tuple(v):
    nums = re.findall(r'\d+', str(v or ''))
    return tuple(int(x) for x in nums[:4]) or (0,)


class UpdateManager:
    """GitHub Releases 기반 업데이트.

    GitHub에는 프로그램 EXE만 올리고 userdata는 절대 건드리지 않는다.
    Windows ONEFILE 실행 중에는 새 EXE를 userdata/updates에 받은 뒤 임시 BAT가
    현재 프로세스 종료를 기다렸다가 EXE만 교체하고 재시작한다.
    """
    def __init__(self, cfg, backup_manager=None):
        self.cfg = cfg
        self.backups = backup_manager
        self.update_dir = Path(APP_DIR) / 'userdata' / 'updates'
        self.update_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self.last_result = None

    @property
    def repo(self):
        return UPDATE_REPOSITORY

    def configured(self):
        return bool(re.fullmatch(r'[^/\s]+/[^/\s]+', self.repo))

    @staticmethod
    def _ssl_context_candidates():
        """GitHub HTTPS용 SSL 컨텍스트 후보.

        Windows에서는 시스템 ROOT/CA 인증서를 OpenSSL 컨텍스트에 명시적으로
        추가한다. 이후 certifi CA 번들, Python 기본 인증서 순서로 재시도한다.
        인증서 검증을 끄는 방식은 사용하지 않는다.
        """
        contexts = []

        if os.name == 'nt' and hasattr(ssl, 'enum_certificates'):
            try:
                ctx = ssl.create_default_context()
                pem = []
                for store_name in ('ROOT', 'CA'):
                    for cert_bytes, encoding, _trust in ssl.enum_certificates(store_name):
                        if encoding == 'x509_asn':
                            pem.append(ssl.DER_cert_to_PEM_cert(cert_bytes))
                if pem:
                    ctx.load_verify_locations(cadata=''.join(pem))
                    contexts.append(('Windows 시스템 인증서 저장소', ctx))
            except Exception:
                pass

        try:
            import certifi
            contexts.append(('certifi CA 번들', ssl.create_default_context(cafile=certifi.where())))
        except Exception:
            pass

        try:
            contexts.append(('Python 기본 인증서', ssl.create_default_context()))
        except Exception:
            pass
        return contexts

    @classmethod
    def _urlopen_secure(cls, req, timeout):
        ssl_errors = []
        contexts = cls._ssl_context_candidates()
        if not contexts:
            return urlopen(req, timeout=timeout)

        for label, ctx in contexts:
            try:
                return urlopen(req, timeout=timeout, context=ctx)
            except ssl.SSLCertVerificationError as e:
                ssl_errors.append(f'{label}: {e}')
            except URLError as e:
                reason = getattr(e, 'reason', None)
                if isinstance(reason, ssl.SSLCertVerificationError) or 'CERTIFICATE_VERIFY_FAILED' in str(e):
                    ssl_errors.append(f'{label}: {e}')
                else:
                    raise

        detail = ' / '.join(ssl_errors[-3:])
        raise RuntimeError(
            'GitHub SSL 인증서 확인에 실패했습니다. '
            'Windows의 날짜/시간과 루트 인증서를 확인해 주세요. '
            '회사·병원·약국 보안프로그램이 HTTPS를 검사하는 환경이면 해당 인증서가 '
            'Windows 신뢰할 수 있는 루트 인증 기관에 설치되어 있어야 합니다.'
            + (f'\n상세: {detail}' if detail else '')
        )

    def _get_json(self, url, timeout=15):
        req = Request(url, headers={'User-Agent': USER_AGENT, 'Accept': 'application/vnd.github+json'})
        with self._urlopen_secure(req, timeout=timeout) as r:
            return json.loads(r.read().decode('utf-8'))

    def check_latest(self, force=False):
        if not self.configured():
            return {'status': 'not_configured', 'current': VERSION, 'message': '배포용 GitHub 저장소 설정을 확인해 주세요.'}
        now = time.time()
        last_at = float(self.cfg.get('update_last_checked_at') or 0)
        hours = float(self.cfg.get('update_check_hours') or 24)
        if not force and self.last_result and now - last_at < hours * 3600:
            return self.last_result
        data = self._get_json(f'https://api.github.com/repos/{self.repo}/releases/latest')
        tag = str(data.get('tag_name') or data.get('name') or '').strip()
        latest = tag.lstrip('vV')
        assets = data.get('assets') or []
        preferred = str(self.cfg.get('github_asset_name') or '조제검수_보조.exe').strip()
        asset = next((a for a in assets if str(a.get('name')) == preferred), None)
        if asset is None:
            asset = next((a for a in assets if str(a.get('name','')).lower().endswith('.exe')), None)
        sha_asset = None
        if asset:
            an = str(asset.get('name') or '')
            sha_asset = next((a for a in assets if str(a.get('name','')) in {an + '.sha256', an + '.sha256.txt'}), None)
        result = {
            'status': 'ok', 'current': VERSION, 'latest': latest, 'tag': tag,
            'available': bool(latest and _version_tuple(latest) > _version_tuple(VERSION)),
            'release_name': data.get('name') or tag,
            'notes': data.get('body') or '',
            'html_url': data.get('html_url') or '',
            'asset': asset,
            'sha_asset': sha_asset,
        }
        self.last_result = result
        self.cfg['update_last_checked_at'] = now
        try: save_config(self.cfg)
        except Exception: pass
        return result

    @classmethod
    def _download(cls, url, out, timeout=120):
        req = Request(url, headers={'User-Agent': USER_AGENT, 'Accept': 'application/octet-stream'})
        with cls._urlopen_secure(req, timeout=timeout) as r, open(out, 'wb') as f:
            while True:
                b = r.read(1024 * 1024)
                if not b: break
                f.write(b)
        return out

    @staticmethod
    def _sha256(path):
        h = hashlib.sha256()
        with open(path, 'rb') as f:
            for b in iter(lambda: f.read(1024 * 1024), b''):
                h.update(b)
        return h.hexdigest()

    def download_latest(self, info=None):
        info = info or self.check_latest(force=True)
        if info.get('status') != 'ok':
            raise RuntimeError(info.get('message') or '업데이트 정보를 가져오지 못했습니다.')
        asset = info.get('asset')
        if not asset:
            raise RuntimeError('GitHub Release에 EXE 파일이 없습니다.')
        name = str(asset.get('name') or '조제검수_보조.exe')
        out = self.update_dir / f"{info.get('latest') or 'latest'}_{name}"
        tmp = out.with_suffix(out.suffix + '.part')
        if tmp.exists(): tmp.unlink()
        self._download(asset.get('browser_download_url'), tmp)
        expected = ''
        sha_asset = info.get('sha_asset')
        if sha_asset:
            sha_tmp = self.update_dir / 'latest.sha256.txt'
            self._download(sha_asset.get('browser_download_url'), sha_tmp, timeout=30)
            text = sha_tmp.read_text(encoding='utf-8', errors='ignore')
            m = re.search(r'\b([0-9a-fA-F]{64})\b', text)
            expected = m.group(1).lower() if m else ''
        actual = self._sha256(tmp)
        if expected and actual != expected:
            tmp.unlink(missing_ok=True)
            raise RuntimeError('업데이트 파일 SHA-256 검증에 실패했습니다.')
        tmp.replace(out)
        return {'path': str(out), 'sha256': actual, 'verified': bool(expected), 'version': info.get('latest')}

    def apply_downloaded(self, downloaded):
        if not getattr(sys, 'frozen', False):
            raise RuntimeError('자동 교체는 EXE 배포본에서만 사용할 수 있습니다.')
        if os.name != 'nt':
            raise RuntimeError('자동 교체는 Windows에서만 지원합니다.')
        src = Path(downloaded['path']).resolve()
        target = Path(sys.executable).resolve()
        if not src.is_file():
            raise FileNotFoundError('다운로드한 업데이트 EXE가 없습니다.')
        if self.backups:
            try:
                self.backups.create_daily_backup()
            except Exception:
                pass
        bat = self.update_dir / 'apply_update.bat'
        pid = os.getpid()
        # 프로그램 코드만 교체. userdata는 손대지 않는다.
        script = f'''@echo off\r\nchcp 65001 >nul\r\n:wait\r\ntasklist /FI "PID eq {pid}" 2>NUL | find "{pid}" >NUL\r\nif not errorlevel 1 (timeout /t 1 /nobreak >nul & goto wait)\r\ncopy /Y "{src}" "{target}" >nul\r\nif errorlevel 1 (\r\n  echo 업데이트 파일 교체 실패.\r\n  pause\r\n  exit /b 1\r\n)\r\nstart "" "{target}"\r\ndel "%~f0"\r\n'''
        bat.write_text(script, encoding='utf-8-sig')
        subprocess.Popen(['cmd.exe', '/c', str(bat)], cwd=str(target.parent), creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        return True
