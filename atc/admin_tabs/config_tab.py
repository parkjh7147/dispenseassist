import os
import threading
import time
import webbrowser
from pathlib import Path
import tkinter as tk
from tkinter import ttk, messagebox, filedialog

from ..api import hira_effect, mfds_permit
from ..config import save_config, schedule_legacy_import
from ..hira_reference import (
    current_hira_file, resolve_hira_dir, load_hira_file,
    download_latest_hira, HIRA_PAGE,
)


class ConfigTabMixin:
    def _build_config_tab(self):
        container = self.config_tab
        canvas = tk.Canvas(container, bg=self.BG, highlightthickness=0, bd=0)
        sy = ttk.Scrollbar(container, orient='vertical', command=canvas.yview)
        canvas.configure(yscrollcommand=sy.set)
        sy.pack(side='right', fill='y'); canvas.pack(side='left', fill='both', expand=True)
        tab = ttk.Frame(canvas, style='App.TFrame')
        winid = canvas.create_window((0, 0), window=tab, anchor='nw')
        tab.bind('<Configure>', lambda e: canvas.configure(scrollregion=canvas.bbox('all')))
        canvas.bind('<Configure>', lambda e: canvas.itemconfigure(winid, width=e.width))
        def wheel(e):
            try: canvas.yview_scroll(int(-1 * (e.delta / 120)), 'units')
            except Exception: pass
        canvas.bind('<Enter>', lambda e: canvas.bind_all('<MouseWheel>', wheel))
        canvas.bind('<Leave>', lambda e: canvas.unbind_all('<MouseWheel>'))

        server = self._card(tab, '서버 / PAM-Pro 상태')
        self.info = tk.Text(server, height=7, relief='flat', bd=0, bg='#f8fafc', fg=self.TEXT,
                            font=('Consolas', 10), padx=10, pady=9, state='disabled')
        self.info.pack(fill='x')
        row = ttk.Frame(server, style='Card.TFrame'); row.pack(fill='x', pady=(10, 0))
        ttk.Button(row, text='사용자 웹페이지 열기', style='Primary.TButton', command=self.open_user).pack(side='left')
        ttk.Button(row, text='웹 관리자 열기', style='Soft.TButton', command=self.open_web_admin).pack(side='left', padx=7)
        ttk.Button(row, text='PAM-Pro 자동으로 다시 찾기', style='Soft.TButton', command=self.find_pam).pack(side='left', padx=7)
        ttk.Button(row, text='PAM-Pro 폴더 직접 선택', style='Soft.TButton', command=self.select_pam_folder).pack(side='left')

        key = self._card(tab, '공공데이터 API', '하나의 공공데이터포털 서비스키를 사용하며, 승인된 API별 연결 상태를 따로 진단합니다.')
        kr = ttk.Frame(key, style='Card.TFrame'); kr.pack(fill='x')
        self.key_entry = ttk.Entry(kr, textvariable=self.key_var, show='●')
        self.key_entry.pack(side='left', fill='x', expand=True)
        ttk.Checkbutton(kr, text='보기', variable=self.show_key_var, command=self.toggle_key).pack(side='left', padx=8)
        ttk.Button(kr, text='키 저장', style='Primary.TButton', command=self.save_service_key).pack(side='left', padx=(0,6))
        ttk.Button(kr, text='전체 연결 진단', style='Soft.TButton', command=self.run_diagnostics).pack(side='left')
        ttk.Label(key, textvariable=self.key_status, style='Muted.TLabel', wraplength=900, justify='left').pack(anchor='w', pady=(8,0))

        hira = self._card(tab, 'HIRA 기준자료', 'HIRA 급여목록 Excel은 SQLite에 복제하지 않고 원본 파일을 직접 참조합니다.')
        self.hira_status_var = tk.StringVar(value='확인 중...')
        ttk.Label(hira, textvariable=self.hira_status_var, style='Muted.TLabel', wraplength=900, justify='left').pack(anchor='w')
        hr = ttk.Frame(hira, style='Card.TFrame'); hr.pack(fill='x', pady=(8,0))
        ttk.Button(hr, text='최신자료 다운로드', style='Primary.TButton', command=self.download_hira_latest).pack(side='left')
        ttk.Button(hr, text='저장 위치 선택', style='Soft.TButton', command=self.choose_hira_directory).pack(side='left', padx=7)
        ttk.Button(hr, text='파일 직접 선택', style='Soft.TButton', command=self.select_hira_file).pack(side='left')
        ttk.Button(hr, text='HIRA 게시판 열기', style='Soft.TButton', command=lambda: webbrowser.open(HIRA_PAGE)).pack(side='left', padx=7)

        data = self._card(tab, '데이터 / 백업', '약 DB와 약 위치 DB는 서로 다른 SQLite 파일로 저장됩니다. 하루 1회 자동 백업도 생성합니다.')
        self.db_paths_var = tk.StringVar(value='')
        ttk.Label(data, textvariable=self.db_paths_var, style='Muted.TLabel', wraplength=900, justify='left').pack(anchor='w')
        dr = ttk.Frame(data, style='Card.TFrame'); dr.pack(fill='x', pady=(8,0))
        ttk.Button(dr, text='전체 백업 ZIP 만들기', style='Primary.TButton', command=self.manual_backup).pack(side='left')
        ttk.Button(dr, text='백업에서 복원', style='Soft.TButton', command=self.restore_backup).pack(side='left', padx=7)
        ttk.Button(dr, text='기존 v5.0.x 데이터 가져오기', style='Soft.TButton', command=self.import_legacy_folder_ui).pack(side='left')
        dr2 = ttk.Frame(data, style='Card.TFrame'); dr2.pack(fill='x', pady=(7,0))
        ttk.Button(dr2, text='데이터 폴더 열기', style='Soft.TButton', command=self.open_data_folder).pack(side='left')
        ttk.Button(dr2, text='백업 폴더 열기', style='Soft.TButton', command=self.open_backup_folder).pack(side='left', padx=7)
        ttk.Button(dr2, text='오류 로그 열기', style='Soft.TButton', command=self.open_error_log).pack(side='left')

        alert = self._card(tab, '새 처방 등록 알람', 'PAM-Pro OCSDataBackup의 오늘 날짜 폴더에서 새 CopyData-*.txt 파일이 복사 완료되면 ATC 컴퓨터에서 알람을 재생합니다.')
        ar = ttk.Frame(alert, style='Card.TFrame'); ar.pack(fill='x')
        ttk.Checkbutton(ar, text='새 처방 등록 알람 사용', variable=self.alert_enabled_var, command=self.save_alert_settings).pack(side='left')
        ttk.Button(ar, text='WAV 음원 선택', style='Soft.TButton', command=self.choose_alert_sound).pack(side='left', padx=8)
        ttk.Button(ar, text='기본 알림음 사용', style='Soft.TButton', command=self.clear_alert_sound).pack(side='left')
        ttk.Button(ar, text='알람 테스트', style='Primary.TButton', command=self.test_prescription_alert).pack(side='left', padx=8)
        ae = ttk.Frame(alert, style='Card.TFrame'); ae.pack(fill='x', pady=(8,0))
        ttk.Label(ae, text='선택 음원', style='Body.TLabel').pack(side='left')
        ttk.Entry(ae, textvariable=self.alert_sound_var, state='readonly').pack(side='left', fill='x', expand=True, padx=(8,0))
        ttk.Label(alert, textvariable=self.alert_status_var, style='Muted.TLabel', wraplength=900, justify='left').pack(anchor='w', pady=(7,0))

        test = self._card(tab, '테스트 날짜', '과거 PAM-Pro 로그를 테스트할 때만 사용합니다. 실제 운영에서는 테스트 모드를 끄면 오늘 로그만 읽습니다.')
        tr = ttk.Frame(test, style='Card.TFrame'); tr.pack(fill='x')
        ttk.Checkbutton(tr, text='테스트 모드', variable=self.test_var, command=self.apply_test).pack(side='left')
        ttk.Entry(tr, textvariable=self.date_var, width=14).pack(side='left', padx=8)
        ttk.Button(tr, text='적용', style='Soft.TButton', command=self.apply_test).pack(side='left')

    def refresh(self):
        try:
            p = self.app.locator.find(); log = self.app.locator.active_log(); ip = self.app.lan_ip(); port = self.app.cfg.get('port', 5000)
            counts = self.app.db.image_counts(); key_state = '설정됨' if str(self.app.cfg.get('service_key','')).strip() else '미설정'
            text = (
                f'PAM-Pro     : {p or "찾지 못함"}\n'
                f'현재 로그   : {log or "없음"}\n'
                f'태블릿 주소 : http://{ip}:{port}/\n'
                f'웹 관리자   : http://{ip}:{port}/admin\n'
                f'서비스키    : {key_state}\n'
                f'이미지 상태 : {counts}\n'
                f'데이터 폴더 : {self.app.db.data_dir}'
            )
            self.info.config(state='normal'); self.info.delete('1.0','end'); self.info.insert('1.0', text); self.info.config(state='disabled')
            alive = self.app.server_thread.is_alive()
            self.status.set('● 서버 실행 중' if alive else '● 서버 중지')
            self.status_badge.configure(bg='#dcfce7' if alive else '#fee2e2', fg='#166534' if alive else '#991b1b')
            hp = current_hira_file(self.app.base_dir, self.app.cfg)
            if hp:
                try:
                    _, meta = load_hira_file(hp)
                    self.hira_status_var.set(f"현재: {hp.name} · {meta.get('row_count',0):,}개 코드 · {meta.get('sheet','')} 시트")
                except Exception as e:
                    self.hira_status_var.set(f'현재 파일 읽기 오류: {e}')
            else:
                self.hira_status_var.set('HIRA 기준자료 파일이 없습니다.')
            self.db_paths_var.set(
                f"약 DB: {self.app.db.drug_path}\n약 위치 DB: {self.app.db.location_path}\n조제내역 DB: {self.app.db.orders_path}"
            )
            try:
                self.alert_status_var.set(self.app.prescription_watcher.status_text())
            except Exception:
                pass
        finally:
            try:
                old = getattr(self, '_refresh_after', None)
                if old:
                    try: self.root.after_cancel(old)
                    except Exception: pass
                self._refresh_after = self.root.after(3000, self.refresh)
            except Exception:
                pass

    def _api_ready(self):
        if not str(self.app.cfg.get('service_key','')).strip() and not str(self.app.cfg.get('api_proxy_url','')).strip():
            messagebox.showwarning('서비스키 필요', '상태 · 설정 탭에서 공공데이터 서비스키를 먼저 입력해 주세요.')
            self._show_tab('config')
            return False
        return True

    def open_user(self):
        webbrowser.open(f'http://127.0.0.1:{self.app.cfg.get("port",5000)}/')

    def open_web_admin(self):
        webbrowser.open(f'http://127.0.0.1:{self.app.cfg.get("port",5000)}/admin')

    def open_images_folder(self):
        self._open_path(self.app.images.image_dir)

    def _open_path(self, path):
        p = Path(path)
        try:
            if os.name == 'nt': os.startfile(str(p))
            else: webbrowser.open(p.as_uri())
        except Exception as e:
            messagebox.showerror('열기 오류', str(e))

    def find_pam(self):
        self.app.locator.cached = None
        found = self.app.locator.find(force=True)
        self.refresh()
        messagebox.showinfo('PAM-Pro 자동검색', str(found or 'PAM-Pro\\FillLog 폴더를 찾지 못했습니다. 직접 선택을 사용해 주세요.'))

    def select_pam_folder(self):
        p = filedialog.askdirectory(title='PAM-Pro 폴더 선택 · 안에 FillLog 폴더가 있어야 합니다.')
        if not p: return
        if not (Path(p) / 'FillLog').is_dir():
            messagebox.showerror('PAM-Pro 폴더 오류', '선택한 폴더 안에 FillLog 폴더가 없습니다.\nPAM-Pro 프로그램 최상위 폴더를 선택해 주세요.')
            return
        self.app.cfg['pam_pro_path'] = str(Path(p).resolve())
        self.app.locator.cached = Path(p).resolve()
        self.app.tailer.current = None
        save_config(self.app.cfg)
        self.refresh()
        messagebox.showinfo('PAM-Pro 설정 완료', f'다음 폴더를 사용합니다.\n{p}')

    def toggle_key(self):
        self.key_entry.configure(show='' if self.show_key_var.get() else '●')

    def save_service_key(self):
        key = self.key_var.get().strip()
        self.app.cfg['service_key'] = key
        save_config(self.app.cfg)
        self.key_status.set('서비스키를 저장했습니다.' if key else '서비스키를 비웠습니다.')

    def run_diagnostics(self):
        self.save_service_key()
        self.key_status.set('전체 연결 상태를 확인하는 중...')
        def work():
            results = []
            # PAM-Pro / server / HIRA file are local diagnostics
            p = self.app.locator.find()
            results.append(('PAM-Pro', bool(p), str(p or '찾지 못함')))
            results.append(('태블릿 웹서버', self.app.server_thread.is_alive(), f"포트 {self.app.cfg.get('port',5000)}"))
            hp = current_hira_file(self.app.base_dir, self.app.cfg)
            if hp:
                try:
                    _, meta = load_hira_file(hp); results.append(('HIRA 급여목록 Excel', True, f"{hp.name} · {meta.get('row_count',0):,}건"))
                except Exception as e: results.append(('HIRA 급여목록 Excel', False, str(e)))
            else:
                results.append(('HIRA 급여목록 Excel', False, '파일 없음'))
            if not str(self.app.cfg.get('service_key','')).strip() and not str(self.app.cfg.get('api_proxy_url','')).strip():
                for name in ('MFDS 낱알식별','MFDS 제품허가','HIRA 성분약효'):
                    results.append((name, False, '서비스키 미설정'))
            else:
                tests = [
                    ('MFDS 낱알식별', self.app.images.test_api),
                    ('MFDS 제품허가', lambda: mfds_permit.test(self.app.images.api)),
                    ('HIRA 성분약효', lambda: hira_effect.test(self.app.images.api)),
                ]
                for name, fn in tests:
                    try: fn(); results.append((name, True, '정상 응답'))
                    except Exception as e: results.append((name, False, str(e)))
            lines = [f"{'✅' if ok else '❌'} {name}: {detail}" for name,ok,detail in results]
            ok_count = sum(1 for _,ok,_ in results if ok)
            text = '\n'.join(lines)
            self._ui(lambda: self.key_status.set(f'진단 완료 · 정상 {ok_count}/{len(results)}'))
            self._ui(lambda: messagebox.showinfo('전체 연결 진단', text))
        threading.Thread(target=work, daemon=True, name='diagnostics').start()

    def save_alert_settings(self):
        self.app.cfg['prescription_alert_enabled'] = bool(self.alert_enabled_var.get())
        self.app.cfg['prescription_alert_sound'] = self.alert_sound_var.get().strip()
        save_config(self.app.cfg)
        state = '사용' if self.alert_enabled_var.get() else '사용 안 함'
        self.alert_status_var.set(f'알람 설정 저장됨 · {state} · OCSDataBackup 감시 계속 실행 중')

    def choose_alert_sound(self):
        initial = self.alert_sound_var.get().strip()
        kwargs = {'title':'새 처방 알람 WAV 파일 선택', 'filetypes':[('WAV 음원','*.wav'),('모든 파일','*.*')]}
        if initial:
            try: kwargs['initialdir'] = str(Path(initial).expanduser().resolve().parent)
            except Exception: pass
        p = filedialog.askopenfilename(**kwargs)
        if not p: return
        if Path(p).suffix.lower() != '.wav':
            messagebox.showerror('지원하지 않는 음원', 'Windows 로컬 알람은 WAV 파일을 선택해 주세요.')
            return
        self.alert_sound_var.set(str(Path(p).resolve()))
        self.save_alert_settings()
        self.alert_status_var.set(f'선택 음원: {Path(p).name} · [알람 테스트]로 확인할 수 있습니다.')

    def clear_alert_sound(self):
        self.alert_sound_var.set('')
        self.save_alert_settings()
        self.alert_status_var.set('사용자 음원을 비웠습니다. 알람 발생 시 Windows 기본 알림음을 사용합니다.')

    def test_prescription_alert(self):
        self.save_alert_settings()
        ok = self.app.prescription_alert.test()
        if ok:
            self.alert_status_var.set('알람 테스트를 실행했습니다. 실제 접수는 OCSDataBackup 새 파일로 감지합니다.')
        else:
            messagebox.showerror('알람 테스트 실패', '알람 음원을 재생하지 못했습니다. WAV 파일 경로를 확인해 주세요.')

    def apply_test(self):
        self.app.cfg['test_mode'] = bool(self.test_var.get())
        self.app.cfg['test_date'] = self.date_var.get().strip()
        save_config(self.app.cfg)
        self.app.tailer.current = None
        self.refresh()

    def choose_hira_directory(self):
        cur = resolve_hira_dir(self.app.base_dir, self.app.cfg)
        p = filedialog.askdirectory(title='HIRA 최신자료 저장 폴더 선택', initialdir=str(cur))
        if not p: return
        self.app.cfg['hira_directory'] = str(Path(p).resolve())
        self.app.cfg['hira_filename'] = ''
        save_config(self.app.cfg)
        self.refresh()
        messagebox.showinfo('HIRA 저장 위치', f'앞으로 최신자료를 다음 폴더에 저장합니다.\n{p}')

    def select_hira_file(self):
        p = filedialog.askopenfilename(title='HIRA 약제급여목록 Excel 선택', filetypes=[('Excel','*.xlsx *.xlsm')])
        if not p: return
        try:
            _, meta = load_hira_file(p)
            folder = Path(p).resolve().parent
            self.app.cfg['hira_directory'] = str(folder)
            self.app.cfg['hira_filename'] = Path(p).name
            save_config(self.app.cfg)
            self.refresh()
            messagebox.showinfo('HIRA 기준자료 설정', f"{Path(p).name}\n{meta.get('row_count',0):,}개 제품코드를 인식했습니다.")
        except Exception as e:
            messagebox.showerror('HIRA 파일 오류', str(e))

    def download_hira_latest(self):
        folder = resolve_hira_dir(self.app.base_dir, self.app.cfg)
        if not messagebox.askyesno('HIRA 최신자료 다운로드', f'HIRA 공식 게시판에서 최신 약제급여목록 Excel을 찾아 다음 폴더에 저장합니다.\n\n{folder}\n\n계속할까요?'):
            return
        self.hira_status_var.set('HIRA 최신자료 다운로드 중...')
        def work():
            try:
                p = download_latest_hira(folder)
                self.app.cfg['hira_filename'] = p.name
                save_config(self.app.cfg)
                _, meta = load_hira_file(p)
                self._ui(self.refresh)
                self._ui(lambda: messagebox.showinfo('HIRA 다운로드 완료', f"{p.name}\n{meta.get('row_count',0):,}개 제품코드를 인식했습니다."))
            except Exception as e:
                self._ui(lambda e=e: messagebox.showerror('HIRA 다운로드 실패', f'{e}\n\n자동 다운로드가 계속 실패하면 [파일 직접 선택]을 사용해 주세요.'))
        threading.Thread(target=work, daemon=True, name='hira-download').start()

    def manual_backup(self):
        default = f'조제검수_백업_{time.strftime("%Y%m%d_%H%M%S")}.zip'
        p = filedialog.asksaveasfilename(title='전체 백업 ZIP 저장', defaultextension='.zip', initialfile=default, filetypes=[('ZIP 백업','*.zip')])
        if not p: return
        try:
            out = self.app.backups.create_full_backup_zip(p)
            messagebox.showinfo('백업 완료', f'약 DB · 약 위치 DB · 조제내역 DB · 이미지 · 설정을 백업했습니다.\n\n{out}')
        except Exception as e:
            messagebox.showerror('백업 오류', str(e))

    def restore_backup(self):
        p = filedialog.askopenfilename(title='복원할 조제검수 백업 ZIP 선택', filetypes=[('ZIP 백업','*.zip')])
        if not p: return
        if not messagebox.askyesno('백업 복원', '현재 DB를 선택한 백업으로 교체합니다.\n복원 직전 현재 DB도 자동 백업합니다.\n\n복원 후 프로그램이 종료되며 다시 실행해야 합니다.\n계속할까요?'):
            return
        try:
            pre = self.app.backups.restore_from_zip(p)
            messagebox.showinfo('복원 완료', f'복원이 완료되었습니다.\n복원 전 데이터는 다음 폴더에 보관했습니다.\n{pre}\n\n프로그램을 다시 실행해 주세요.')
            self.app.stop()
        except Exception as e:
            messagebox.showerror('복원 오류', str(e))


    def import_legacy_folder_ui(self):
        p = filedialog.askdirectory(title='기존 v5.0.x 프로그램 폴더 선택 · data 폴더가 들어있는 상위 폴더')
        if not p:
            return
        src = Path(p)
        has_split = (src / 'data' / 'drug_master.db').is_file() or (src / 'data' / 'drug_locations.db').is_file()
        has_legacy = (src / 'atc_viewer.db').is_file()
        if not (has_split or has_legacy):
            messagebox.showerror('기존 데이터 없음', r'선택한 폴더에서 data\drug_master.db / data\drug_locations.db 또는 atc_viewer.db를 찾지 못했습니다.')
            return
        if not messagebox.askyesno('기존 데이터 가져오기',
            '선택한 구버전 폴더의 DB와 이미지/설정을 다음 실행 때 userdata로 가져옵니다.\n\n'
            '현재 userdata에 실제 데이터가 이미 있으면 자동으로 덮어쓰지 않습니다.\n'
            '가져오기를 예약하고 프로그램을 완전 종료할까요?'):
            return
        try:
            schedule_legacy_import(src)
            messagebox.showinfo('가져오기 예약 완료', '프로그램을 종료합니다. 다시 실행하면 구버전 데이터를 먼저 가져온 뒤 시작합니다.')
            self.app.stop()
        except Exception as e:
            messagebox.showerror('가져오기 예약 실패', str(e))

    def open_data_folder(self):
        self._open_path(self.app.db.data_dir)

    def open_backup_folder(self):
        self._open_path(self.app.backups.backup_dir)

    def open_error_log(self):
        self._open_path(self.app.log_path)
