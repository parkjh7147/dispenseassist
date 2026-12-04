import threading
from datetime import datetime
import tkinter as tk
from tkinter import ttk, messagebox

from .admin_tabs import ConfigTabMixin, DrugTabMixin, LocationTabMixin
from .version import VERSION


class AdminGUI(ConfigTabMixin, DrugTabMixin, LocationTabMixin):
    """관리자 창 공통 shell.

    탭별 동작은 admin_tabs/ 로 분리해 기능 추가 시 서로 영향을 덜 주도록 한다.
    """
    BG = '#f3f6fb'
    CARD = '#ffffff'
    TEXT = '#172033'
    MUTED = '#667085'
    ACCENT = '#2563eb'
    SUCCESS = '#15803d'
    WARN = '#b45309'
    DANGER = '#b42318'

    ATC_GROUPS = {
        'A': '소화관 및 대사', 'B': '혈액 및 조혈기관', 'C': '심혈관계', 'D': '피부과',
        'G': '비뇨생식기계 및 성호르몬', 'H': '전신성 호르몬제', 'J': '전신용 항감염제',
        'L': '항종양제 및 면역조절제', 'M': '근골격계', 'N': '신경계',
        'P': '구충제·살충제·기피제', 'R': '호흡기계', 'S': '감각기관', 'V': '기타',
    }

    def __init__(self, app):
        self.app = app
        self.root = tk.Tk()
        self.root.title(f'조제검수 보조 관리자 v{VERSION}')
        self.root.geometry('1180x790')
        self.root.minsize(1040, 700)
        self.root.configure(bg=self.BG)
        try:
            from PIL import Image, ImageTk
            icon_path = self.app.resource_dir / 'assets' / 'dispensing.png'
            icon_img = Image.open(icon_path).convert('RGBA').resize((64, 64), Image.LANCZOS)
            self._window_icon = ImageTk.PhotoImage(icon_img)
            self.root.iconphoto(True, self._window_icon)
        except Exception:
            self._window_icon = None
        self.root.protocol('WM_DELETE_WINDOW', self.hide)
        self._tray = None; self._tray_error = ''
        self._candidate_images = []
        self._drug_tooltip = None; self._drug_tooltip_cell = None
        self._drug_search_after = None; self._location_search_after = None; self._refresh_after = None
        self._configure_style()

        self.status = tk.StringVar(value='시작 중...')
        self.scan_status = tk.StringVar(value='준비됨')
        self.key_status = tk.StringVar(value='')
        self.test_var = tk.BooleanVar(value=bool(self.app.cfg.get('test_mode')))
        self.date_var = tk.StringVar(value=self.app.cfg.get('test_date') or datetime.now().strftime('%Y-%m-%d'))
        self.key_var = tk.StringVar(value=str(self.app.cfg.get('service_key','')))
        self.alert_enabled_var = tk.BooleanVar(value=bool(self.app.cfg.get('prescription_alert_enabled', True)))
        self.alert_sound_var = tk.StringVar(value=str(self.app.cfg.get('prescription_alert_sound','') or ''))
        self.alert_status_var = tk.StringVar(value='처방 등록 감지 연동 대기 · 알람 설정/테스트 사용 가능')
        self.show_key_var = tk.BooleanVar(value=False)
        self.location_search_var = tk.StringVar(value='')
        self.location_filter_var = tk.StringVar(value='전체')
        self.location_summary_var = tk.StringVar(value='')
        self.location_status_var = tk.StringVar(value='준비됨')
        self.drug_search_var = tk.StringVar(value='')
        self.drug_filter_var = tk.StringVar(value='전체')
        self.drug_image_filter_var = tk.StringVar(value='전체')
        self.drug_summary_var = tk.StringVar(value='')
        self.drug_status_var = tk.StringVar(value='준비됨')
        self.drug_sort_col = 'name'; self.drug_sort_reverse = False
        self.location_sort_col = 'name'; self.location_sort_reverse = False
        self.current_tab = 'config'

        self.build()
        self.setup_tray()
        self.refresh()

    def _configure_style(self):
        st=ttk.Style(self.root)
        try:st.theme_use('clam')
        except Exception:pass
        st.configure('App.TFrame',background=self.BG)
        st.configure('Card.TFrame',background=self.CARD)
        st.configure('Title.TLabel',background=self.BG,foreground=self.TEXT,font=('맑은 고딕',22,'bold'))
        st.configure('Subtitle.TLabel',background=self.BG,foreground=self.MUTED,font=('맑은 고딕',10))
        st.configure('CardTitle.TLabel',background=self.CARD,foreground=self.TEXT,font=('맑은 고딕',12,'bold'))
        st.configure('Body.TLabel',background=self.CARD,foreground=self.TEXT,font=('맑은 고딕',10))
        st.configure('Muted.TLabel',background=self.CARD,foreground=self.MUTED,font=('맑은 고딕',9))
        st.configure('Primary.TButton',font=('맑은 고딕',10,'bold'),padding=(14,9))
        st.configure('Soft.TButton',font=('맑은 고딕',10),padding=(12,8))
        st.configure('Danger.TButton',font=('맑은 고딕',10),padding=(12,8))
        st.configure('TCheckbutton',background=self.CARD,font=('맑은 고딕',10))
        st.configure('TEntry',padding=6)
        st.configure('Image.Treeview',font=('맑은 고딕',10),rowheight=30,background='white',fieldbackground='white')
        st.configure('Image.Treeview.Heading',font=('맑은 고딕',10,'bold'))

    def _card(self,parent,title,subtitle=''):
        outer=tk.Frame(parent,bg=self.CARD,highlightthickness=1,highlightbackground='#e4e7ec');outer.pack(fill='x',pady=(0,12))
        body=ttk.Frame(outer,style='Card.TFrame',padding=16);body.pack(fill='both',expand=True);ttk.Label(body,text=title,style='CardTitle.TLabel').pack(anchor='w')
        if subtitle:ttk.Label(body,text=subtitle,style='Muted.TLabel').pack(anchor='w',pady=(2,10))
        else:ttk.Frame(body,style='Card.TFrame',height=6).pack()
        return body

    def build(self):
        root=ttk.Frame(self.root,style='App.TFrame',padding=18);root.pack(fill='both',expand=True)
        header=ttk.Frame(root,style='App.TFrame');header.pack(fill='x',pady=(0,12));left=ttk.Frame(header,style='App.TFrame');left.pack(side='left',fill='x',expand=True)
        ttk.Label(left,text='조제검수 보조 관리자',style='Title.TLabel').pack(anchor='w')
        ttk.Label(left,text=f'처방 검수 · 약품 DB · 이미지 · 위치 관리  |  v{VERSION}',style='Subtitle.TLabel').pack(anchor='w',pady=(2,0))
        header_right=ttk.Frame(header,style='App.TFrame');header_right.pack(side='right')
        ttk.Button(header_right,text='프로그램 완전 종료',style='Danger.TButton',command=self.confirm_exit).pack(side='right',padx=(8,0))
        self.status_badge=tk.Label(header_right,textvariable=self.status,bg='#dcfce7',fg='#166534',padx=12,pady=7,font=('맑은 고딕',9,'bold'));self.status_badge.pack(side='right')

        self.tab_bar=tk.Frame(root,bg=self.BG);self.tab_bar.pack(fill='x',pady=(2,0));self.tab_buttons={}
        for key,text in [('config','상태 · 설정'),('drug','약 DB 관리'),('location','약 위치 관리')]:
            btn=tk.Button(self.tab_bar,text=text,command=lambda k=key:self._show_tab(k),font=('맑은 고딕',11,'bold'),bd=0,relief='flat',padx=22,pady=12,width=16,cursor='hand2');btn.pack(side='left',padx=(0,6));self.tab_buttons[key]=btn
        self.tab_content=tk.Frame(root,bg=self.BG);self.tab_content.pack(fill='both',expand=True)
        self.config_tab=ttk.Frame(self.tab_content,style='App.TFrame',padding=(2,14,2,2));self.drug_tab=ttk.Frame(self.tab_content,style='App.TFrame',padding=(2,14,2,2));self.location_tab=ttk.Frame(self.tab_content,style='App.TFrame',padding=(2,14,2,2))
        self._build_config_tab();self._build_drug_tab();self._build_location_tab();self._show_tab('config')
        footer=ttk.Frame(root,style='App.TFrame');footer.pack(fill='x',pady=(10,0));ttk.Label(footer,text='X 버튼은 종료가 아니라 Windows 트레이로 숨깁니다. 완전 종료 버튼은 모든 탭의 오른쪽 위에 항상 표시됩니다.',style='Subtitle.TLabel').pack(side='left')

    def _show_tab(self,key):
        for name,btn in self.tab_buttons.items():
            selected=name==key;btn.configure(bg=(self.ACCENT if selected else '#e8eef8'),fg=('#fff' if selected else self.TEXT),activebackground=(self.ACCENT if selected else '#dbe5f4'),activeforeground=('#fff' if selected else self.TEXT))
        self.config_tab.pack_forget();self.drug_tab.pack_forget();self.location_tab.pack_forget()
        if key=='drug':self.drug_tab.pack(fill='both',expand=True);self.refresh_drug_list()
        elif key=='location':self.location_tab.pack(fill='both',expand=True);self.refresh_location_list()
        else:self.config_tab.pack(fill='both',expand=True)
        self.current_tab=key

    def _ui(self,fn):
        try:self.root.after(0,fn)
        except Exception:pass

    def show_update_notice(self, info):
        latest = str((info or {}).get('latest') or '')
        if not latest:
            return
        if messagebox.askyesno('새 버전 확인', f'조제검수 보조 v{latest} 업데이트가 있습니다.\n\n웹 관리자 업데이트 화면을 열까요?'):
            import webbrowser
            webbrowser.open(f'http://127.0.0.1:{self.app.cfg.get("port",5000)}/admin')

    def setup_tray(self):
        if not self.app.cfg.get('enable_tray',True):return
        try:
            import pystray
            from PIL import Image
            icon_path = self.app.resource_dir / 'assets' / 'dispensing.png'
            img = Image.open(icon_path).convert('RGBA').resize((64, 64), Image.LANCZOS)
            menu=pystray.Menu(pystray.MenuItem('관리자 화면 열기',lambda icon,item:self._ui(self.show),default=True),pystray.MenuItem('사용자 웹페이지 열기',lambda icon,item:self._ui(self.open_user)),pystray.Menu.SEPARATOR,pystray.MenuItem('프로그램 종료',lambda icon,item:self._ui(self.confirm_exit)))
            self._tray=pystray.Icon('DispenseAssist',img,f'조제검수 보조 v{VERSION}',menu);threading.Thread(target=self._tray.run,daemon=True,name='dispense-tray').start()
        except Exception as e:self._tray_error=str(e);self._tray=None

    def hide(self):
        if self._tray:self.root.withdraw()
        else:messagebox.showwarning('트레이 기능 없음','트레이 구성요소가 없어 최소화합니다.\n'+self._tray_error);self.root.iconify()
    def show(self):
        self.root.deiconify();self.root.state('normal');self.root.lift();self.root.attributes('-topmost',True);self.root.after(150,lambda:self.root.attributes('-topmost',False));self.root.focus_force()
    def confirm_exit(self):
        if messagebox.askyesno('프로그램 종료','조제검수 보조 프로그램을 완전히 종료할까요?\n\nX 버튼은 트레이로만 숨깁니다.'):self.app.stop()
    def run(self):self.root.mainloop()
    def destroy(self):
        try:
            if self._tray:self._tray.stop()
        except Exception:pass
        try:self.root.destroy()
        except Exception:pass
