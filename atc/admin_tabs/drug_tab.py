import io
import os
import threading
import webbrowser
from datetime import date, datetime, timedelta
from pathlib import Path
import tkinter as tk
from tkinter import ttk, messagebox, filedialog

from ..drug_master import import_drug_file, export_drug_excel, fill_core_one, fill_core_missing, search_info_candidates, apply_info_candidate
from ..hira_reference import current_hira_file, apply_hira_file
from ..pampro import scan_logs_for_drugs


class DrugTabMixin:
    def _build_drug_tab(self):
        tab = self.drug_tab
        paned = tk.PanedWindow(tab, orient='horizontal', sashwidth=6, bg=self.BG, bd=0, relief='flat')
        paned.pack(fill='both', expand=True)
        # 메뉴 글자가 잘리지 않도록 300px. 사용자가 임의로 더 좁히지 못하도록 stretch='never'.
        lo = tk.Frame(paned, bg=self.CARD, highlightthickness=1, highlightbackground='#e4e7ec', width=300)
        ro = tk.Frame(paned, bg=self.CARD, highlightthickness=1, highlightbackground='#e4e7ec')
        paned.add(lo, minsize=290, width=300, stretch='never')
        paned.add(ro, minsize=700, stretch='always')

        canvas = tk.Canvas(lo, bg=self.CARD, highlightthickness=0, bd=0)
        sy = ttk.Scrollbar(lo, orient='vertical', command=canvas.yview)
        canvas.configure(yscrollcommand=sy.set)
        sy.pack(side='right', fill='y'); canvas.pack(side='left', fill='both', expand=True)
        left = ttk.Frame(canvas, style='Card.TFrame', padding=14)
        winid = canvas.create_window((0, 0), window=left, anchor='nw')
        left.bind('<Configure>', lambda e: canvas.configure(scrollregion=canvas.bbox('all')))
        canvas.bind('<Configure>', lambda e: canvas.itemconfigure(winid, width=e.width))
        def wheel(e):
            try: canvas.yview_scroll(int(-1 * (e.delta / 120)), 'units')
            except Exception: pass
        canvas.bind('<Enter>', lambda e: canvas.bind_all('<MouseWheel>', wheel))
        canvas.bind('<Leave>', lambda e: canvas.unbind_all('<MouseWheel>'))

        ttk.Label(left, text='약 DB 작업', style='CardTitle.TLabel').pack(anchor='w')
        ttk.Label(left, text='기준값은 보험/식별코드와 약국 내부 상품명입니다.\n급여는 9자리 EDI, 비급여는 문자·숫자 내부코드도 가능합니다.',
                  style='Muted.TLabel', wraplength=260, justify='left').pack(anchor='w', pady=(3, 12))

        self._drug_accordion_open = None
        sections = {}
        def make_section(key, title, items, open_first=False):
            wrap = ttk.Frame(left, style='Card.TFrame'); wrap.pack(fill='x', pady=(0, 8))
            head = tk.Button(wrap, text=f'▶  {title}', anchor='w', bd=0, relief='flat', cursor='hand2',
                             bg='#eef3fb', fg=self.TEXT, activebackground='#dbe7f7', activeforeground=self.TEXT,
                             font=('맑은 고딕', 10, 'bold'), padx=12, pady=10)
            head.pack(fill='x')
            body = ttk.Frame(wrap, style='Card.TFrame', padding=(7, 6, 7, 2))
            for i, (label, cmd) in enumerate(items):
                ttk.Button(body, text=label, style=('Primary.TButton' if open_first and i == 0 else 'Soft.TButton'), command=cmd).pack(fill='x', pady=3)
            sections[key] = (head, body, title)
            def toggle(k=key):
                old = self._drug_accordion_open
                if old == k:
                    h, b, t = sections[k]; b.pack_forget(); h.configure(text=f'▶  {t}'); self._drug_accordion_open = None
                else:
                    if old in sections:
                        h0, b0, t0 = sections[old]; b0.pack_forget(); h0.configure(text=f'▶  {t0}')
                    h, b, t = sections[k]; b.pack(fill='x', after=h); h.configure(text=f'▼  {t}'); self._drug_accordion_open = k
                left.update_idletasks(); canvas.configure(scrollregion=canvas.bbox('all'))
            head.configure(command=toggle)
            return toggle

        first = make_section('edit', '약 추가 · 수정', [
            ('직접 추가', self.add_drug),
            ('선택약 직접 수정', self.edit_selected_drug),
            ('Excel / CSV 가져오기', self.import_drug_db),
            ('기간 지정 ATC 로그에서 가져오기', self.import_drugs_from_logs),
        ], open_first=True)
        make_section('fill', '자동 정보 채우기', [
            ('빈 정보만 점검', self.check_missing_core),
            ('선택약 자동 정보 채우기', self.fill_selected_core),
            ('선택약 정보 검색 / 매칭', self.match_selected_info),
            ('빈 정보 전체 자동 채우기', self.fill_missing_core),
            ('선택약 상세정보 보기', self.show_selected_permit),
        ])
        make_section('image', '약 이미지', [
            ('선택약 이미지 검색 / 매칭', self.resolve_selected),
            ('선택약 API 이미지 다시 받기', self.refresh_selected),
            ('선택약 이미지 직접 넣기', self.manual_selected),
            ('누락 이미지 일괄 채우기', self.fill_missing_images_master),
            ('보유 이미지 최신점검', self.quick_check_all),
        ])
        first()

        ttk.Separator(left).pack(fill='x', pady=(8, 10))
        ttk.Label(left, text='작업 진행 상황', style='CardTitle.TLabel').pack(anchor='w')
        ttk.Label(left, textvariable=self.scan_status, style='Muted.TLabel', wraplength=260, justify='left').pack(anchor='w', pady=(4, 4))
        self.progress = ttk.Progressbar(left, mode='determinate', maximum=100); self.progress.pack(fill='x', pady=(3, 6))
        ttk.Label(left, textvariable=self.drug_status_var, style='Muted.TLabel', wraplength=260, justify='left').pack(anchor='w')

        right = ttk.Frame(ro, style='Card.TFrame', padding=14); right.pack(fill='both', expand=True)
        top = ttk.Frame(right, style='Card.TFrame'); top.pack(fill='x', pady=(0, 10))
        ttk.Label(top, text='전체 약품 마스터 · 이미지 현황', style='CardTitle.TLabel').pack(side='left')
        ttk.Label(top, textvariable=self.drug_summary_var, style='Muted.TLabel').pack(side='left', padx=10)
        tools = ttk.Menubutton(top, text='도구 ▾', style='Soft.TButton')
        menu = tk.Menu(tools, tearoff=0)
        menu.add_command(label='입력 템플릿 열기', command=self.open_drug_template)
        menu.add_command(label='약 DB Excel로 내보내기', command=self.export_drug_db)
        menu.add_command(label='이미지 폴더 열기', command=self.open_images_folder)
        menu.add_separator()
        menu.add_command(label='선택 약 사용중지 / 복구', command=self.toggle_selected_drug)
        menu.add_command(label='선택 약 DB에서 삭제', command=self.delete_selected_drug)
        menu.add_command(label='목록 새로고침', command=self.refresh_drug_list)
        tools['menu'] = menu; tools.pack(side='right')

        controls = ttk.Frame(right, style='Card.TFrame'); controls.pack(fill='x', pady=(0, 8))
        ttk.Label(controls, text='DB 상태', style='Body.TLabel').pack(side='left')
        cb = ttk.Combobox(controls, textvariable=self.drug_filter_var,
                          values=['전체', '정상', '정보 누락', '사용중지'], state='readonly', width=12)
        cb.pack(side='left', padx=(6, 10)); cb.bind('<<ComboboxSelected>>', lambda e: self.refresh_drug_list())
        ttk.Label(controls, text='이미지', style='Body.TLabel').pack(side='left')
        icb = ttk.Combobox(controls, textvariable=self.drug_image_filter_var,
                           values=['전체', '이미지 있음', '이미지 없음', '이미지 매칭 필요', '이미지 오류', '수동 이미지'],
                           state='readonly', width=16)
        icb.pack(side='left', padx=(6, 10)); icb.bind('<<ComboboxSelected>>', lambda e: self.refresh_drug_list())
        ttk.Label(controls, text='보험/식별코드 · 상품명 · 성분명 · 약효 검색', style='Body.TLabel').pack(side='left')
        ent = ttk.Entry(controls, textvariable=self.drug_search_var)
        ent.pack(side='left', fill='x', expand=True, padx=(6, 0)); ent.bind('<KeyRelease>', self._schedule_drug_refresh)

        box = ttk.Frame(right, style='Card.TFrame'); box.pack(fill='both', expand=True)
        cols = ('code','name','display','company','ingredient','maincode','effect','atc','location','image','noncovered','price','status')
        self.drug_tree = ttk.Treeview(box, columns=cols, show='headings', style='Image.Treeview', selectmode='browse')
        defs = [
            ('code','보험/식별코드',115,'center'), ('name','상품명',175,'w'), ('display','자리명',90,'w'),
            ('company','회사',105,'w'), ('ingredient','성분명(영문/함량)',210,'w'), ('maincode','주성분코드',100,'center'),
            ('effect','약효',155,'w'), ('atc','ATC (계통)',190,'w'), ('location','1알 위치',115,'w'),
            ('image','이미지',100,'center'), ('noncovered','비급여',65,'center'), ('price','비급여가',75,'e'), ('status','DB 상태',150,'center')]
        self._drug_col_defs = {c:(t,w,a) for c,t,w,a in defs}
        for c,t,w,a in defs:
            self.drug_tree.heading(c, text=t, command=lambda x=c:self.sort_drug_tree(x)); self.drug_tree.column(c, width=w, anchor=a)
        self._update_drug_headings()
        # 약 목록 스크롤바는 목록 프레임 안에 grid로 고정한다.
        # pack 배치에서는 창 크기/Windows 테마에 따라 우측·하단 스크롤바가
        # 거의 보이지 않거나 목록에 밀리는 경우가 있어 항상 노출되도록 한다.
        sy2 = tk.Scrollbar(box, orient='vertical', command=self.drug_tree.yview, width=17)
        sx2 = tk.Scrollbar(box, orient='horizontal', command=self.drug_tree.xview, width=17)
        self.drug_tree.configure(yscrollcommand=sy2.set, xscrollcommand=sx2.set)
        box.columnconfigure(0, weight=1)
        box.rowconfigure(0, weight=1)
        self.drug_tree.grid(row=0, column=0, sticky='nsew')
        sy2.grid(row=0, column=1, sticky='ns')
        sx2.grid(row=1, column=0, sticky='ew')
        tk.Frame(box, width=17, height=17, bg=self.CARD).grid(row=1, column=1, sticky='nsew')

        # 마우스 휠도 약 목록 위에서는 목록 자체를 스크롤한다.
        def _drug_tree_wheel(event):
            try:
                self.drug_tree.yview_scroll(int(-1 * (event.delta / 120)), 'units')
                return 'break'
            except Exception:
                return None
        self.drug_tree.bind('<MouseWheel>', _drug_tree_wheel)
        self.drug_tree.tag_configure('incomplete', foreground='#b45309')
        self.drug_tree.tag_configure('inactive', foreground='#98a2b3')
        self.drug_tree.tag_configure('image_need', foreground='#b45309')
        self.drug_tree.bind('<Double-1>', lambda e:self.edit_selected_drug())
        self.drug_tree.bind('<Motion>', self._on_drug_tree_motion)
        self.drug_tree.bind('<Leave>', lambda e:self._hide_drug_tooltip())
        ttk.Label(right, text='※ 보험/식별코드와 약국 내부 상품명은 기준값입니다. 코드가 바뀌어도 과거 코드는 별칭으로 보존되어 위치·이미지·로그 연결이 유지됩니다. 회사/주성분코드는 HIRA, 성분·허가정보는 MFDS, 약효는 HIRA 성분약효, 이미지는 MFDS 낱알식별에서 보완합니다.',
                  style='Muted.TLabel', wraplength=900).pack(anchor='w', pady=(8,0))
        self.refresh_drug_list()

    def _schedule_drug_refresh(self, _event=None):
        if getattr(self, '_drug_search_after', None):
            try: self.root.after_cancel(self._drug_search_after)
            except Exception: pass
        self._drug_search_after = self.root.after(250, self._finish_drug_refresh)

    def _finish_drug_refresh(self):
        self._drug_search_after = None
        self.refresh_drug_list()

    def _set_scan(self, text, pct=None):
        def apply():
            self.scan_status.set(text)
            if pct is not None and hasattr(self, 'progress'): self.progress['value'] = max(0, min(100, pct))
        self._ui(apply)

    def selected_drug(self):
        master = self.selected_master_drug()
        if not master: return None
        code = master['code']; ir = self.app.db.image_get(code) or {}
        return {'code':code, 'drug_name':master.get('product_name',''), 'status':ir.get('status','unqueried'), **ir}

    def resolve_selected(self):
        row = self.selected_drug()
        if row: self._open_candidate_dialog(row)

    def _open_candidate_dialog(self, row):
        if not self._api_ready(): return
        code = row['code']
        master = self.app.db.drug_master_get(code) or {}
        default_name = master.get('image_search_name') or master.get('product_name') or row.get('drug_name') or ''
        win = tk.Toplevel(self.root); win.title(f'이미지 검색 / 매칭 · {master.get("product_name","")}')
        win.geometry('850x700'); win.minsize(760,560); win.transient(self.root); win.configure(bg=self.BG)
        frame = ttk.Frame(win, style='App.TFrame', padding=16); frame.pack(fill='both', expand=True)
        ttk.Label(frame, text=f"{master.get('product_name') or '(상품명 없음)'}  ·  {master.get('external_code') or code}", style='Title.TLabel').pack(anchor='w')
        ttk.Label(frame, text='이미지 검색용 상품명은 자유롭게 바꿀 수 있으며 약 DB의 실제 상품명은 변경되지 않습니다.', style='Subtitle.TLabel').pack(anchor='w', pady=(2,8))
        sr = ttk.Frame(frame, style='App.TFrame'); sr.pack(fill='x')
        search_var = tk.StringVar(value=default_name); remember_var = tk.BooleanVar(value=bool(master.get('image_search_name')))
        link_info_var = tk.BooleanVar(value=True)
        ttk.Label(sr, text='검색 상품명', style='Body.TLabel').pack(side='left')
        search_entry = ttk.Entry(sr, textvariable=search_var); search_entry.pack(side='left', fill='x', expand=True, padx=8)
        status = ttk.Label(frame, text='검색어를 확인한 뒤 [다시 검색]을 누르세요.', style='Subtitle.TLabel'); status.pack(anchor='w', pady=(6,4))
        ttk.Checkbutton(frame, text='이 검색명을 이미지 검색용으로 기억', variable=remember_var).pack(anchor='w')
        ttk.Checkbutton(frame, text='선택한 품목으로 회사·성분·주성분코드·약효 등 공식정보도 함께 연결', variable=link_info_var).pack(anchor='w', pady=(2,0))
        body = ttk.Frame(frame, style='App.TFrame'); body.pack(fill='both', expand=True, pady=(8,0))
        canvas = tk.Canvas(body, bg=self.BG, highlightthickness=0); scroll = ttk.Scrollbar(body, orient='vertical', command=canvas.yview)
        inner = ttk.Frame(canvas, style='App.TFrame'); inner.bind('<Configure>', lambda e:canvas.configure(scrollregion=canvas.bbox('all')))
        inner_id = canvas.create_window((0,0), window=inner, anchor='nw'); canvas.bind('<Configure>', lambda e:canvas.itemconfigure(inner_id,width=e.width))
        canvas.configure(yscrollcommand=scroll.set); canvas.pack(side='left',fill='both',expand=True); scroll.pack(side='right',fill='y')
        bottom = ttk.Frame(frame, style='App.TFrame'); bottom.pack(fill='x', pady=(10,0))
        ttk.Button(bottom, text='닫기', style='Soft.TButton', command=win.destroy).pack(side='right')

        def clear_cards():
            for w in inner.winfo_children(): w.destroy()
            self._candidate_images.clear()

        def remember(term):
            if remember_var.get():
                self.app.db.drug_master_upsert(code, {'image_search_name':term}, source='MANUAL', overwrite=True)

        def choose(c, term):
            link_info = bool(link_info_var.get())
            def work():
                try:
                    self.app.images.select_candidate(code, c['item_seq'], master.get('product_name',''))
                    remember(term)
                    info_note = ''
                    if link_info:
                        try:
                            hp = current_hira_file(self.app.base_dir, self.app.cfg)
                            apply_info_candidate(self.app.db, self.app.images, hp, code, c)
                            info_note = '\n공식정보도 함께 연결했습니다.'
                        except Exception as ie:
                            info_note = f'\n이미지는 저장했지만 공식정보 보완은 실패했습니다: {ie}'
                    def done():
                        win.destroy(); self.refresh_drug_list()
                        messagebox.showinfo('이미지 매칭 완료', f"{master.get('product_name','')}\n선택한 이미지를 식별코드 {master.get('external_code') or code}에 저장했습니다.{info_note}")
                    self._ui(done)
                except Exception as e:
                    self._ui(lambda e=e: messagebox.showerror('이미지 저장 오류', str(e), parent=win))
            threading.Thread(target=work, daemon=True, name='image-select').start()

        def fill(cands, term):
            clear_cards(); status.configure(text=f'검색어: {term} · 후보 {len(cands)}개')
            if not cands:
                ttk.Label(inner, text='검색된 후보가 없습니다. 검색 상품명을 바꿔 다시 검색하거나 이미지 파일을 직접 넣어 주세요.', style='Subtitle.TLabel', wraplength=700).pack(anchor='w', pady=20)
                return
            for c in cands:
                card = tk.Frame(inner, bg='white', highlightthickness=1, highlightbackground='#e4e7ec'); card.pack(fill='x', pady=5, padx=2)
                line = ttk.Frame(card, style='Card.TFrame', padding=10); line.pack(fill='x')
                image_label = tk.Label(line, text='이미지\n불러오는 중', bg='#f8fafc', fg=self.MUTED, width=13, height=5); image_label.pack(side='left', padx=(0,12))
                tf = ttk.Frame(line, style='Card.TFrame'); tf.pack(side='left', fill='x', expand=True)
                ttk.Label(tf, text=c.get('item_name') or '(품목명 없음)', style='CardTitle.TLabel', wraplength=480).pack(anchor='w')
                ttk.Label(tf, text=f"제조사: {c.get('entp_name') or '-'}   ITEM_SEQ: {c.get('item_seq') or '-'}   EDI: {c.get('edi_code') or '없음'}", style='Muted.TLabel').pack(anchor='w', pady=(3,0))
                ttk.Label(tf, text=f"이름 유사도 {round(float(c.get('score') or 0)*100)}%", style='Muted.TLabel').pack(anchor='w')
                ttk.Button(line, text='이 이미지 선택', style='Primary.TButton', command=lambda x=c,t=term:choose(x,t)).pack(side='right', padx=(10,0))
                self._load_candidate_thumb(c.get('image_url',''), image_label)

        def search():
            term = search_var.get().strip()
            if len(term) < 2:
                messagebox.showinfo('검색 상품명', '검색할 상품명을 2글자 이상 입력해 주세요.', parent=win); return
            clear_cards(); status.configure(text=f'“{term}” 후보를 검색 중...')
            def work():
                try:
                    cands = self.app.images.search_candidates(code, term)
                    self._ui(lambda:fill(cands,term))
                except Exception as e:
                    self._ui(lambda e=e:status.configure(text=f'검색 오류: {e}'))
            threading.Thread(target=work, daemon=True, name='image-candidate-search').start()
        ttk.Button(sr, text='다시 검색', style='Primary.TButton', command=search).pack(side='right')
        search_entry.bind('<Return>', lambda e:search()); search_entry.focus_set()
        search()

    def _load_candidate_thumb(self, url, label):
        if not url:
            label.configure(text='이미지 없음'); return
        def work():
            try:
                from PIL import Image, ImageTk
                data, _ = self.app.images.api.download_bytes('MFDS 낱알 이미지 미리보기', url, timeout=20)
                im = Image.open(io.BytesIO(data)); im.thumbnail((105,82)); photo = ImageTk.PhotoImage(im)
                def apply():
                    self._candidate_images.append(photo); label.configure(image=photo, text='', width=105, height=82)
                self._ui(apply)
            except Exception:
                self._ui(lambda:label.configure(text='미리보기\n실패'))
        threading.Thread(target=work, daemon=True, name='image-thumb').start()

    @classmethod
    def _atc_group_name(cls, code):
        c = str(code or '').strip().upper()
        return cls.ATC_GROUPS.get(c[:1], '') if c else ''

    @classmethod
    def _atc_display(cls, code, effect=''):
        c = str(code or '').strip().upper()
        if not c: return ''
        group = cls._atc_group_name(c); effect = ' '.join(str(effect or '').split())
        parts = []
        if group: parts.append(group)
        if effect:
            short = effect if len(effect) <= 22 else effect[:21] + '…'
            if short not in parts: parts.append(short)
        return f"{c} ({' · '.join(parts)})" if parts else c

    @classmethod
    def _atc_tooltip_text(cls, code, effect=''):
        c = str(code or '').strip().upper()
        if not c: return ''
        return f"ATC 코드: {c}\n계통: {cls._atc_group_name(c) or '분류명 미확인'}\n약효분류: {' '.join(str(effect or '').split()) or '약효분류 미확인'}"

    def _hide_drug_tooltip(self):
        if self._drug_tooltip is not None:
            try:self._drug_tooltip.destroy()
            except Exception:pass
        self._drug_tooltip = None; self._drug_tooltip_cell = None

    def _on_drug_tree_motion(self, event):
        if not hasattr(self,'drug_tree'): return
        row_id = self.drug_tree.identify_row(event.y); col_id = self.drug_tree.identify_column(event.x)
        try: target = f"#{list(self.drug_tree['columns']).index('atc')+1}"
        except Exception:return
        cell = (row_id,col_id)
        if self.drug_tree.identify_region(event.x,event.y) != 'cell' or not row_id or col_id != target:
            if self._drug_tooltip_cell is not None:self._hide_drug_tooltip()
            return
        if self._drug_tooltip_cell == cell:return
        self._hide_drug_tooltip(); row = self.app.db.drug_master_get(row_id) or {}
        text = self._atc_tooltip_text(row.get('atc_code'),row.get('drug_effect_name'))
        if not text:return
        tip = tk.Toplevel(self.root); tip.wm_overrideredirect(True)
        try:tip.attributes('-topmost',True)
        except Exception:pass
        tk.Label(tip,text=text,justify='left',bg='#fffbe6',fg=self.TEXT,relief='solid',bd=1,padx=8,pady=6,font=('맑은 고딕',9)).pack()
        tip.geometry(f"+{self.root.winfo_pointerx()+14}+{self.root.winfo_pointery()+14}")
        self._drug_tooltip = tip; self._drug_tooltip_cell = cell

    def _update_drug_headings(self):
        if not hasattr(self,'drug_tree') or not hasattr(self,'_drug_col_defs'): return
        for c,(text,_,_) in self._drug_col_defs.items():
            suffix = (' ▼' if self.drug_sort_reverse else ' ▲') if c == self.drug_sort_col else ''
            self.drug_tree.heading(c,text=text+suffix,command=lambda x=c:self.sort_drug_tree(x))

    def sort_drug_tree(self, col):
        if self.drug_sort_col == col:self.drug_sort_reverse = not self.drug_sort_reverse
        else:self.drug_sort_col = col; self.drug_sort_reverse = True
        self._update_drug_headings(); self.refresh_drug_list()

    @staticmethod
    def _drug_sort_key(row, col, image_label='', location=''):
        m = {'code':row.get('external_code') or row.get('code',''),'name':row.get('product_name',''),'display':row.get('display_name',''),
             'company':row.get('company',''),'ingredient':row.get('ingredient_name',''),'maincode':row.get('main_ingredient_code',''),
             'effect':row.get('drug_effect_name',''),'atc':row.get('atc_code',''),'location':location,'image':image_label,
             'noncovered':row.get('noncovered',''),'price':row.get('noncovered_price',''),'status':row.get('match_status','')}
        v = str(m.get(col,'') or '').strip()
        if col in ('code','price'):
            try:return (0,float(v.replace(',','')))
            except Exception:return (1,v.casefold())
        return v.casefold()

    def refresh_drug_list(self):
        if not hasattr(self,'drug_tree'): return
        rows = self.app.db.drug_master_list(); q = self.drug_search_var.get().strip().lower(); filt = self.drug_filter_var.get(); ifilt = self.drug_image_filter_var.get()
        inv = {r['code']:r for r in self.app.db.image_inventory()}
        # 위치는 한 번에 읽어 N+1 DB 조회를 피한다.
        locmap = {}
        for x in self.app.db.location_inventory():
            if str(x.get('dose_key') or '1') in ('1','*','') and x.get('location') and x['code'] not in locmap:
                locmap[x['code']] = ' / '.join(self.app.db.split_locations(x.get('location','')))
        self.drug_tree.delete(*self.drug_tree.get_children()); prepared=[]
        for r in rows:
            status = r.get('match_status') or ''; active = bool(r.get('active',1))
            if filt == '사용중지' and active:continue
            if filt == '정상' and (not active or status != '정상'):continue
            if filt == '정보 누락' and (not active or not status.startswith('누락:')):continue
            if filt == '전체':pass
            ir = inv.get(r['code'],{}); ist = ir.get('status') or 'unqueried'; method = ir.get('match_method') or ''
            if self.app.images.existing(r['code']):ist='ok'; method=method or 'LOCAL'
            ilabel = ('있음 · 수동' if method=='MANUAL_FILE' else '있음') if ist=='ok' else ('매칭 필요' if ist=='needs_selection' else ('오류' if ist=='error' else '없음'))
            if ifilt=='이미지 있음' and ist!='ok':continue
            if ifilt=='이미지 없음' and ist in ('ok','needs_selection','error'):continue
            if ifilt=='이미지 매칭 필요' and ist!='needs_selection':continue
            if ifilt=='이미지 오류' and ist!='error':continue
            if ifilt=='수동 이미지' and method!='MANUAL_FILE':continue
            loc = locmap.get(r['code'],'')
            # 검색 범위는 보험코드 / 상품명 / 성분명 / 약효만 사용한다.
            # 효능효과·주의사항·메모까지 검색하면 너무 많은 약이 잡히므로 제외한다.
            hay = ' '.join(str(r.get(k,'') or '') for k in ('external_code','product_name','ingredient_name','drug_effect_name')).lower()
            if q and q not in hay:continue
            tag = 'inactive' if not active else ('image_need' if ist=='needs_selection' else ('incomplete' if status!='정상' else ''))
            prepared.append((r,loc,ilabel,tag))
        prepared.sort(key=lambda x:self._drug_sort_key(x[0],self.drug_sort_col,x[2],x[1]), reverse=self.drug_sort_reverse)
        for r,loc,ilabel,tag in prepared:
            status = '사용중지' if not bool(r.get('active',1)) else (r.get('match_status') or '')
            self.drug_tree.insert('', 'end', iid=r['code'], values=(r.get('external_code') or r['code'],r.get('product_name',''),r.get('display_name',''),r.get('company',''),r.get('ingredient_name',''),r.get('main_ingredient_code',''),r.get('drug_effect_name',''),self._atc_display(r.get('atc_code'),r.get('drug_effect_name')),loc,ilabel,r.get('noncovered',''),r.get('noncovered_price',''),status), tags=((tag,) if tag else ()))
        self.drug_summary_var.set(f'전체 {len(rows)}개 · 표시 {len(prepared)}개')

    def selected_master_drug(self, quiet=False):
        sel = self.drug_tree.selection() if hasattr(self,'drug_tree') else ()
        if not sel:
            if not quiet:messagebox.showinfo('약 선택','오른쪽 목록에서 약을 먼저 선택해 주세요.')
            return None
        return self.app.db.drug_master_get(sel[0])

    def _drug_editor(self, row=None):
        """약품 직접 추가/수정 창.

        저장/취소 버튼은 스크롤 영역과 분리해 항상 하단에 고정한다.
        Windows 배율이 125~150%이거나 화면 높이가 낮아도 저장 버튼이
        입력폼 아래로 밀려 보이지 않는 문제를 막는다.
        """
        row = dict(row or {})
        win = tk.Toplevel(self.root)
        win.title('약품 DB 추가 / 수정')
        win.geometry('700x760')
        win.minsize(620,560)
        win.transient(self.root)
        win.configure(bg=self.BG)
        win.grab_set()

        outer = ttk.Frame(win, style='App.TFrame', padding=18)
        outer.pack(fill='both', expand=True)
        ttk.Label(outer, text='약품 기본정보', style='Title.TLabel').pack(anchor='w')
        ttk.Label(
            outer,
            text='보험/식별코드와 약국 내부 상품명은 기준값입니다. 비급여는 문자·숫자 혼합 코드를 사용할 수 있고, 코드 변경 시 기존 연결정보는 유지됩니다.',
            style='Subtitle.TLabel'
        ).pack(anchor='w', pady=(2,10))

        # 하단 버튼을 먼저 배치해 입력항목 수/화면 배율과 무관하게 항상 보이게 한다.
        br = ttk.Frame(outer, style='App.TFrame')
        br.pack(fill='x', side='bottom', pady=(12,0))
        ttk.Label(br, text='Ctrl+S 저장  ·  Esc 취소', style='Subtitle.TLabel').pack(side='left')

        body = ttk.Frame(outer, style='App.TFrame')
        body.pack(fill='both', expand=True)
        canvas = tk.Canvas(body, bg=self.BG, highlightthickness=0)
        sy = ttk.Scrollbar(body, orient='vertical', command=canvas.yview)
        canvas.configure(yscrollcommand=sy.set)
        sy.pack(side='right', fill='y')
        canvas.pack(side='left', fill='both', expand=True)
        form = ttk.Frame(canvas, style='App.TFrame')
        form_id = canvas.create_window((0,0), window=form, anchor='nw')
        form.bind('<Configure>', lambda e: canvas.configure(scrollregion=canvas.bbox('all')))
        canvas.bind('<Configure>', lambda e: canvas.itemconfigure(form_id, width=e.width))

        fields=[
            ('external_code','보험/식별코드 (비급여는 문자·숫자 가능)'),
            ('product_name','상품명(약국 내부 짧은 명칭)'),
            ('display_name','자리명'),
            ('company','회사'),
            ('ingredient_name','성분명(영문/함량)'),
            ('noncovered','비급여 유무'),
            ('noncovered_price','비급여가'),
            ('main_ingredient_code','주성분코드'),
            ('image_search_name','이미지 검색용 상품명'),
        ]
        vars = {}
        entries = {}
        for k,label in fields:
            ttk.Label(form, text=label, style='Subtitle.TLabel').pack(anchor='w', pady=(4,2))
            v = tk.StringVar(value=row.get(k,'') or '')
            vars[k] = v
            e = ttk.Entry(form, textvariable=v)
            e.pack(fill='x')
            entries[k] = e
        ttk.Label(form, text='비고', style='Subtitle.TLabel').pack(anchor='w', pady=(5,2))
        note = tk.Text(form, height=4, wrap='word', font=('맑은 고딕',10), relief='solid', bd=1)
        note.pack(fill='x', pady=(0,4))
        note.insert('1.0', row.get('note','') or '')

        def save():
            try:
                new_external = vars['external_code'].get().strip()
                if not new_external:
                    messagebox.showinfo('식별코드 확인', '보험/식별코드를 입력해 주세요. 비급여는 문자·숫자 혼합 내부코드도 가능합니다.', parent=win)
                    entries['external_code'].focus_set()
                    return
                c = row.get('code') if row else new_external
                if not vars['product_name'].get().strip():
                    messagebox.showinfo('상품명 확인', '약국에서 사용하는 상품명을 입력해 주세요.', parent=win)
                    entries['product_name'].focus_set()
                    return
                if row:
                    old_external = str(row.get('external_code') or row.get('code') or '').strip()
                    if new_external.upper() != old_external.upper():
                        existing_new = self.app.db.drug_master_get(new_external)
                        if existing_new and existing_new.get('code') != c:
                            msg=(f'{new_external} 코드가 이미 별도 약품으로 DB에 있습니다.\n\n'
                                 f'기존: {row.get("product_name") or "(상품명 없음)"} ({old_external})\n'
                                 f'새 코드 행: {existing_new.get("product_name") or "(상품명 없음)"} ({new_external})\n\n'
                                 '동일 약품의 코드 변경으로 보고 두 행을 합칠까요?\n'
                                 '기존 사용자/Excel 값은 우선 보존되고, 위치·복용량·카세트·과거코드 연결도 합쳐집니다.')
                            if not messagebox.askyesno('코드 변경 · 중복행 합치기', msg, parent=win):
                                return
                            source_internal = existing_new.get('code')
                            result = self.app.db.drug_master_merge_for_code_change(c, source_internal, new_external)
                            try:self.app.images.merge_code_files(source_internal, result.get('target') or c)
                            except Exception:pass
                        else:
                            if not messagebox.askyesno('보험/식별코드 변경', f'{old_external} → {new_external}\n\n동일 약품의 코드 변경으로 처리할까요?\n기존 코드도 과거코드로 보존되어 위치·이미지·과거 로그 연결은 유지됩니다.', parent=win):
                                return
                            self.app.db.drug_master_set_external_code(c, new_external)
                vals = {k:v.get().strip() for k,v in vars.items() if k!='external_code'}
                vals['note'] = note.get('1.0','end').strip()
                self.app.db.drug_master_upsert(c, vals, source='MANUAL', overwrite=True)
                win.destroy()
                self.refresh_drug_list()
                self.refresh_location_list()
            except Exception as e:
                messagebox.showerror('저장 오류', str(e), parent=win)

        ttk.Button(br, text='저장', style='Primary.TButton', command=save).pack(side='right')
        ttk.Button(br, text='취소', style='Soft.TButton', command=win.destroy).pack(side='right', padx=8)
        win.bind('<Control-s>', lambda e: save())
        win.bind('<Escape>', lambda e: win.destroy())
        (entries['product_name'] if row else entries['external_code']).focus_set()

    def add_drug(self): self._drug_editor(None)
    def edit_selected_drug(self):
        r=self.selected_master_drug()
        if r:self._drug_editor(r)

    def import_drug_db(self):
        p=filedialog.askopenfilename(title='약품 DB Excel/CSV 선택',filetypes=[('Excel / CSV','*.xlsx *.xlsm *.csv'),('모든 파일','*.*')])
        if not p:return
        try:
            r=import_drug_file(p,self.app.db);self.refresh_drug_list();self.refresh_location_list();self.drug_status_var.set(f"가져오기 완료 · 신규 {r['added']}개")
            messagebox.showinfo('약 DB 가져오기 완료',
                f"신규 약품 추가: {r['added']}개\n"
                f"기존 약품 유지: {r['kept']}개\n"
                f"기존 상품명 보완: {r['filled']}개\n"
                f"건너뜀: {r['skipped']}개\n"
                f"인식: {', '.join(r['details'])}\n\n"
                "약 DB Excel에서는 수가코드(약품코드)와 약품명만 반영합니다.\n"
                "이미 등록된 수가코드는 덮어쓰지 않습니다.")
        except Exception as e:messagebox.showerror('가져오기 오류',str(e))

    def _hira_file_or_warn(self):
        p=current_hira_file(self.app.base_dir,self.app.cfg)
        if not p:
            messagebox.showwarning('HIRA 기준자료 없음','상태 · 설정 탭의 [HIRA 기준자료]에서 최신자료를 다운로드하거나 파일을 직접 선택해 주세요.')
            self._show_tab('config');return None
        return p

    def match_selected_info(self):
        row = self.selected_master_drug()
        if not row or not self._api_ready(): return
        hira_path = self._hira_file_or_warn()
        if not hira_path: return
        win = tk.Toplevel(self.root); win.title(f'공식정보 검색 / 매칭 · {row.get("product_name","")}')
        win.geometry('920x720'); win.minsize(800,580); win.transient(self.root); win.configure(bg=self.BG)
        outer = ttk.Frame(win, style='App.TFrame', padding=16); outer.pack(fill='both', expand=True)
        ttk.Label(outer, text=f"{row.get('product_name') or '(상품명 없음)'} · {row.get('external_code') or row['code']}", style='Title.TLabel').pack(anchor='w')
        ttk.Label(outer, text='EDI로 자동 매칭되지 않은 경우 공식 제품명을 검색해 직접 선택합니다. 내부 약품 연결키와 약국 상품명은 변경하지 않습니다.',
                  style='Subtitle.TLabel', wraplength=850).pack(anchor='w', pady=(2,8))
        sr = ttk.Frame(outer, style='App.TFrame'); sr.pack(fill='x')
        search_var = tk.StringVar(value=row.get('product_name') or '')
        ttk.Label(sr, text='검색 상품명', style='Body.TLabel').pack(side='left')
        ent = ttk.Entry(sr, textvariable=search_var); ent.pack(side='left', fill='x', expand=True, padx=8)
        status = ttk.Label(outer, text='상품명을 확인한 뒤 검색하세요.', style='Subtitle.TLabel'); status.pack(anchor='w', pady=(6,4))
        body = ttk.Frame(outer, style='App.TFrame'); body.pack(fill='both', expand=True)
        canvas = tk.Canvas(body, bg=self.BG, highlightthickness=0)
        sy = ttk.Scrollbar(body, orient='vertical', command=canvas.yview); canvas.configure(yscrollcommand=sy.set)
        inner = ttk.Frame(canvas, style='App.TFrame'); iid = canvas.create_window((0,0), window=inner, anchor='nw')
        inner.bind('<Configure>', lambda e:canvas.configure(scrollregion=canvas.bbox('all')))
        canvas.bind('<Configure>', lambda e:canvas.itemconfigure(iid,width=e.width))
        canvas.pack(side='left', fill='both', expand=True); sy.pack(side='right', fill='y')
        ttk.Button(outer, text='닫기', style='Soft.TButton', command=win.destroy).pack(anchor='e', pady=(10,0))

        def clear():
            for w in inner.winfo_children(): w.destroy()

        def choose(cand):
            if not messagebox.askyesno('공식정보 연결',
                f"내부 약: {row.get('product_name','')} ({row.get('external_code') or row['code']})\n\n선택 공식품목: {cand.get('item_name','')}\n제조사: {cand.get('entp_name','')}\n공식 EDI: {cand.get('edi_code') or '없음'}\nITEM_SEQ: {cand.get('item_seq','')}\n\n이 품목의 회사·성분·ATC·약효·이미지 정보를 연결할까요?",
                parent=win): return
            status.configure(text='선택한 품목의 상세정보·약효·이미지를 채우는 중...')
            def work():
                try:
                    out = apply_info_candidate(self.app.db, self.app.images, hira_path, row['code'], cand)
                    now = self.app.db.drug_master_get(row['code']) or {}
                    def done():
                        self.refresh_drug_list(); self.refresh_location_list()
                        status.configure(text='매칭 완료')
                        messagebox.showinfo('공식정보 매칭 완료',
                            f"{now.get('product_name','')}\n회사: {now.get('company') or '-'}\n성분: {now.get('ingredient_name') or '-'}\n주성분코드: {now.get('main_ingredient_code') or '-'}\n약효: {now.get('drug_effect_name') or '-'}\n참조 EDI: {now.get('reference_edi_code') or '-'}\n이미지: {'있음' if self.app.images.existing(row['code']) else out.get('image_status','없음')}", parent=win)
                    self._ui(done)
                except Exception as e:
                    self._ui(lambda e=e:messagebox.showerror('공식정보 매칭 오류', str(e), parent=win))
            threading.Thread(target=work, daemon=True, name='info-candidate-apply').start()

        def fill(cands, term):
            clear(); status.configure(text=f'검색어: {term} · 후보 {len(cands)}개')
            if not cands:
                ttk.Label(inner, text='검색된 제품허가 후보가 없습니다. 상품명을 더 짧게 바꾸어 다시 검색해 보세요.', style='Subtitle.TLabel').pack(anchor='w', pady=20)
                return
            for c in cands:
                card = tk.Frame(inner, bg='white', highlightthickness=1, highlightbackground='#e4e7ec'); card.pack(fill='x', pady=5, padx=2)
                line = ttk.Frame(card, style='Card.TFrame', padding=12); line.pack(fill='x')
                tf = ttk.Frame(line, style='Card.TFrame'); tf.pack(side='left', fill='x', expand=True)
                ttk.Label(tf, text=c.get('item_name') or '(품목명 없음)', style='CardTitle.TLabel', wraplength=570).pack(anchor='w')
                ttk.Label(tf, text=f"제조사: {c.get('entp_name') or '-'}   공식 EDI: {c.get('edi_code') or '없음'}   ITEM_SEQ: {c.get('item_seq') or '-'}",
                          style='Muted.TLabel', wraplength=600).pack(anchor='w', pady=(3,0))
                ttk.Label(tf, text=f"상품명 유사도 {round(float(c.get('score') or 0)*100)}%", style='Muted.TLabel').pack(anchor='w')
                ttk.Button(line, text='이 품목으로 정보 연결', style='Primary.TButton', command=lambda x=c:choose(x)).pack(side='right', padx=(12,0))

        def search():
            term = search_var.get().strip()
            if len(term) < 2:
                messagebox.showinfo('검색 상품명','2글자 이상 입력해 주세요.',parent=win); return
            clear(); status.configure(text=f'“{term}” 공식 품목 후보 검색 중...')
            def work():
                try: cands = search_info_candidates(self.app.images, term, 30); self._ui(lambda:fill(cands,term))
                except Exception as e: self._ui(lambda e=e:status.configure(text=f'검색 오류: {e}'))
            threading.Thread(target=work, daemon=True, name='info-candidate-search').start()
        ttk.Button(sr, text='검색', style='Primary.TButton', command=search).pack(side='right')
        ent.bind('<Return>', lambda e:search()); ent.focus_set(); search()

    def _missing_core_fields(self, row):
        """외부 API를 부르지 않고 현재 로컬 DB/이미지만 보고 핵심 누락 항목을 반환한다."""
        missing=[]
        checks=[
            ('company','회사'),
            ('ingredient_name','성분명'),
            ('main_ingredient_code','주성분코드'),
            ('drug_effect_name','약효'),
        ]
        for field,label in checks:
            if not str(row.get(field) or '').strip():
                missing.append(label)
        if not self.app.images.existing(row.get('code','')):
            missing.append('이미지')
        return missing

    def check_missing_core(self):
        """인터넷 조회 없이 현재 비어 있는 핵심 정보만 빠르게 점검한다."""
        rows=[]
        all_rows=self.app.db.drug_master_list(include_inactive=False)
        counts={'회사':0,'성분명':0,'주성분코드':0,'약효':0,'이미지':0}
        for r in all_rows:
            miss=self._missing_core_fields(r)
            if not miss:
                continue
            for x in miss:
                counts[x]=counts.get(x,0)+1
            rows.append((r,miss))
        if not rows:
            messagebox.showinfo('빈 정보 점검','현재 사용중인 모든 약의 핵심 정보가 채워져 있습니다.')
            return
        win=tk.Toplevel(self.root);win.title('빈 정보만 점검');win.geometry('820x620');win.minsize(680,480);win.transient(self.root);win.configure(bg=self.BG)
        outer=ttk.Frame(win,style='App.TFrame',padding=16);outer.pack(fill='both',expand=True)
        ttk.Label(outer,text='빈 정보 점검 결과',style='Title.TLabel').pack(anchor='w')
        summary=(f"사용중 약 {len(all_rows)}개 중 누락 {len(rows)}개  ·  "
                 f"회사 {counts['회사']} · 성분 {counts['성분명']} · 주성분코드 {counts['주성분코드']} · "
                 f"약효 {counts['약효']} · 이미지 {counts['이미지']}")
        ttk.Label(outer,text=summary,style='Subtitle.TLabel',wraplength=780).pack(anchor='w',pady=(3,10))
        ttk.Label(outer,text='※ 이 점검은 API를 호출하지 않습니다. 실제로 비어 있는 핵심 항목만 확인합니다.',style='Subtitle.TLabel').pack(anchor='w',pady=(0,8))
        box=ttk.Frame(outer,style='App.TFrame');box.pack(fill='both',expand=True)
        tree=ttk.Treeview(box,columns=('code','name','missing'),show='headings',style='Image.Treeview')
        tree.heading('code',text='보험/식별코드');tree.column('code',width=125,anchor='center')
        tree.heading('name',text='상품명');tree.column('name',width=260,anchor='w')
        tree.heading('missing',text='비어 있는 항목');tree.column('missing',width=360,anchor='w')
        sy=ttk.Scrollbar(box,orient='vertical',command=tree.yview);tree.configure(yscrollcommand=sy.set)
        tree.pack(side='left',fill='both',expand=True);sy.pack(side='right',fill='y')
        for r,miss in rows:
            tree.insert('','end',values=(r.get('external_code') or r.get('code',''),r.get('product_name') or '(상품명 없음)',' · '.join(miss)))
        br=ttk.Frame(outer,style='App.TFrame');br.pack(fill='x',pady=(10,0))
        ttk.Button(br,text='닫기',style='Soft.TButton',command=win.destroy).pack(side='right')
        def run_fill():
            win.destroy();self.fill_missing_core()
        ttk.Button(br,text='누락 항목 자동 채우기',style='Primary.TButton',command=run_fill).pack(side='right',padx=8)

    def fill_selected_core(self):
        row=self.selected_master_drug()
        if not row or not self._api_ready():return
        p=self._hira_file_or_warn()
        if not p:return
        def work():
            try:
                self._ui(lambda:self.drug_status_var.set(f"자동 정보 채우기 · {row.get('product_name','')}"))
                apply_hira_file(p,self.app.db,only_code=row['code'])
                cur=self.app.db.drug_master_get(row['code']) or row
                out=fill_core_one(self.app.db,self.app.images,cur['code'],cur.get('product_name',''),cur.get('item_seq',''),force_full=True)
                now=self.app.db.drug_master_get(row['code']) or {}; self._ui(self.refresh_drug_list)
                lines=[f"{now.get('product_name','')} · {now.get('external_code') or row['code']}", '', f"회사: {now.get('company') or '-'}", f"성분: {now.get('ingredient_name') or '-'}", f"주성분코드: {now.get('main_ingredient_code') or '-'}", f"약효: {now.get('drug_effect_name') or '-'}", f"이미지: {'있음' if self.app.images.existing(row['code']) else ('매칭 필요' if out.get('image_status')=='needs_selection' else '없음')}" ]
                if out.get('errors'):
                    lines += ['', '일부 서비스 연결 실패:'] + [f"- {k}: {v}" for k,v in out['errors'].items()]
                title='자동 정보 채우기 완료' if not out.get('errors') else '자동 정보 채우기 · 일부 연결 실패'
                need_match = (out.get('permit',{}).get('status') == 'needs_selection' or not now.get('ingredient_name') or not now.get('main_ingredient_code'))
                def finish_message():
                    messagebox.showinfo(title,'\n'.join(lines))
                    self.drug_status_var.set(title)
                    if need_match and messagebox.askyesno('공식정보 검색 필요','EDI로 일부 공식정보를 찾지 못했습니다.\n상품명으로 공식 품목을 검색해 직접 매칭할까요?'):
                        self.match_selected_info()
                self._ui(finish_message)
            except Exception as e:self._ui(lambda e=e:messagebox.showerror('자동 정보 채우기 오류',str(e)))
        threading.Thread(target=work,daemon=True,name='fill-one-core').start()

    def fill_missing_core(self):
        if not self._api_ready():return
        p=self._hira_file_or_warn()
        if not p:return
        rows=[r for r in self.app.db.drug_master_list(include_inactive=False) if self._missing_core_fields(r)]
        if not rows:messagebox.showinfo('대상 없음','현재 사용중 약 중 보완할 정보가 없습니다.');return
        if not messagebox.askyesno('빈 정보 전체 자동 채우기',f'{len(rows)}개 약의 빈 공식정보와 이미지를 순서대로 확인할까요?\n\n약국 내부 상품명은 변경하지 않습니다.\nAPI 하나가 실패해도 나머지 서비스는 계속 진행합니다.'):return
        def work():
            try:
                # HIRA Excel은 한 번에 적용해 API 호출 수를 줄인다.
                apply_hira_file(p,self.app.db,only_missing=True)
                def prog(i,n,result,row):
                    self._set_scan(f"자동 채우기 {i}/{n} · 완료 {result['ok']} · 부분 {result['partial']} · 이미지매칭 {result['needs_selection']} · 오류 {result['error']}\n현재: {row.get('product_name','')}",(i/n*100) if n else 100)
                result=fill_core_missing(self.app.db,self.app.images,prog)
                self._ui(self.refresh_drug_list)
                err='없음' if not result.get('service_errors') else ', '.join(f'{k} {v}건' for k,v in result['service_errors'].items())
                msg=(f"대상 {result['total']}개\n완료 {result['ok']}개 · 일부 완료 {result['partial']}개 · 이미지 매칭 필요 {result['needs_selection']}개 · 오류 {result['error']}개\n약효 확인 {result['effect_ok']}개 · 이미지 보유 {result['image_ok']}개\n\n서비스별 연결 실패: {err}")
                self._ui(lambda:messagebox.showinfo('전체 자동 채우기 완료',msg));self._set_scan('전체 자동 채우기 완료',100)
            except Exception as e:self._ui(lambda e=e:messagebox.showerror('전체 자동 채우기 오류',str(e)))
        threading.Thread(target=work,daemon=True,name='fill-all-core').start()

    def show_selected_permit(self):
        row=self.selected_master_drug()
        if not row:return
        win=tk.Toplevel(self.root);win.title(f"약 정보 · {row.get('product_name','')}");win.geometry('820x720');win.minsize(700,560);win.transient(self.root);win.configure(bg=self.BG)
        outer=ttk.Frame(win,style='App.TFrame',padding=16);outer.pack(fill='both',expand=True)
        ttk.Label(outer,text=row.get('product_name') or '(상품명 없음)',style='Title.TLabel').pack(anchor='w')
        ttk.Label(outer,text=f"보험/식별코드 {row.get('external_code') or row['code']} · ITEM_SEQ {row.get('item_seq') or '-'} · {self._atc_display(row.get('atc_code'),row.get('drug_effect_name')) or 'ATC 미확인'}",style='Subtitle.TLabel',wraplength=760).pack(anchor='w',pady=(2,10))
        body=ttk.Frame(outer,style='App.TFrame');body.pack(fill='both',expand=True);txt=tk.Text(body,wrap='word',font=('맑은 고딕',10),relief='solid',bd=1,padx=10,pady=10);sy=ttk.Scrollbar(body,orient='vertical',command=txt.yview);txt.configure(yscrollcommand=sy.set);txt.pack(side='left',fill='both',expand=True);sy.pack(side='right',fill='y')
        aliases=self.app.db.drug_code_aliases(row['code'])
        current_code=str(row.get('external_code') or row['code'])
        past_codes=[str(x.get('alias_code') or '') for x in aliases if str(x.get('alias_code') or '') and str(x.get('alias_code')) != current_code]
        sections=[('과거/연결 식별코드', ' / '.join(past_codes) if past_codes else '-'),('회사',row.get('company')),('성분명 (영문/함량)',row.get('ingredient_name')),('주성분코드',row.get('main_ingredient_code')),('참조 공식 EDI',row.get('reference_edi_code')),('약효분류',row.get('drug_effect_name')),('약효분류번호',row.get('drug_effect_code')),('제형',row.get('dosage_form')),('투여경로',row.get('administration_route')),('ATC',self._atc_display(row.get('atc_code'),row.get('drug_effect_name'))),('전문/일반',row.get('etc_otc_code')),('성상',row.get('chart')),('저장방법',row.get('storage_method')),('유효기간',row.get('valid_term')),('허가상태',row.get('permit_status')),('효능·효과 / 적응증',row.get('efficacy')),('용법·용량',row.get('dosage')),('사용상의 주의사항',row.get('precautions'))]
        for title,value in sections:
            txt.insert('end',f'■ {title}\n','title');txt.insert('end',(str(value).strip() if value else '(데이터 없음)')+'\n\n')
        txt.tag_configure('title',font=('맑은 고딕',10,'bold'));txt.configure(state='disabled');ttk.Button(outer,text='닫기',style='Soft.TButton',command=win.destroy).pack(anchor='e',pady=(10,0))

    def import_drugs_from_logs(self):
        if not self.app.locator.find():
            messagebox.showwarning('PAM-Pro 로그 없음','PAM-Pro 폴더를 찾지 못했습니다. 상태 · 설정에서 경로를 확인해 주세요.');return
        win=tk.Toplevel(self.root);win.title('ATC 로그 분석 기간 선택');win.geometry('520x330');win.transient(self.root);win.configure(bg=self.BG);win.grab_set()
        outer=ttk.Frame(win,style='App.TFrame',padding=18);outer.pack(fill='both',expand=True)
        ttk.Label(outer,text='ATC 로그에서 약 가져오기',style='Title.TLabel').pack(anchor='w')
        ttk.Label(outer,text='선택한 기간의 PAM-Pro FillLog만 분석해 약 DB에 신규 보험/식별코드를 추가합니다. 기존 사용자/Excel 값은 덮어쓰지 않습니다.',style='Subtitle.TLabel',wraplength=470).pack(anchor='w',pady=(3,14))
        today=date.today();start_default=today.replace(day=1)
        start_var=tk.StringVar(value=start_default.isoformat());end_var=tk.StringVar(value=today.isoformat())
        form=ttk.Frame(outer,style='App.TFrame');form.pack(fill='x')
        ttk.Label(form,text='시작일 (YYYY-MM-DD)',style='Subtitle.TLabel').grid(row=0,column=0,sticky='w')
        ttk.Label(form,text='종료일 (YYYY-MM-DD)',style='Subtitle.TLabel').grid(row=0,column=1,sticky='w',padx=(12,0))
        ttk.Entry(form,textvariable=start_var,width=20).grid(row=1,column=0,sticky='ew')
        ttk.Entry(form,textvariable=end_var,width=20).grid(row=1,column=1,sticky='ew',padx=(12,0))
        form.columnconfigure(0,weight=1);form.columnconfigure(1,weight=1)
        quick=ttk.Frame(outer,style='App.TFrame');quick.pack(fill='x',pady=10)
        def set30():start_var.set((today-timedelta(days=29)).isoformat());end_var.set(today.isoformat())
        def setmonth():start_var.set(today.replace(day=1).isoformat());end_var.set(today.isoformat())
        def setyear():start_var.set(today.replace(month=1,day=1).isoformat());end_var.set(today.isoformat())
        ttk.Button(quick,text='최근 30일',style='Soft.TButton',command=set30).pack(side='left')
        ttk.Button(quick,text='이번 달',style='Soft.TButton',command=setmonth).pack(side='left',padx=6)
        ttk.Button(quick,text='올해',style='Soft.TButton',command=setyear).pack(side='left')
        br=ttk.Frame(outer,style='App.TFrame');br.pack(fill='x',side='bottom')
        def start_scan():
            try:
                sd=datetime.strptime(start_var.get().strip(),'%Y-%m-%d').date();ed=datetime.strptime(end_var.get().strip(),'%Y-%m-%d').date()
                if sd>ed:raise ValueError('시작일이 종료일보다 늦습니다.')
            except Exception as e:
                messagebox.showerror('날짜 확인',f'날짜를 YYYY-MM-DD 형식으로 입력해 주세요.\n{e}',parent=win);return
            logs=self.app.locator.logs_between(sd,ed)
            if not logs:
                messagebox.showinfo('분석할 로그 없음',f'{sd} ~ {ed} 기간에 PAM-Pro 로그가 없습니다.',parent=win);return
            before={r['code'] for r in self.app.db.drug_master_list()}
            if not messagebox.askyesno('로그에서 약 가져오기',f'{sd} ~ {ed}\n로그 {len(logs)}개를 분석해 신규 보험/식별코드를 약 DB에 추가할까요?\n\n기존 사용자/Excel 값은 덮어쓰지 않습니다.',parent=win):return
            win.destroy()
            def work():
                try:
                    def prog(i,n,c,path):self._set_scan(f'ATC 로그 {i}/{n} · 고유 약품 {c}개 · {Path(path).name}',(i/n*100) if n else 100)
                    found=scan_logs_for_drugs(self.app.locator,self.app.db,prog,start_date=sd,end_date=ed);after=set(found);new=len(after-before)
                    self._ui(self.refresh_drug_list);self._ui(self.refresh_location_list)
                    self._set_scan(f'ATC 로그 분석 완료 · {sd} ~ {ed}',100)
                    self._ui(lambda:messagebox.showinfo('로그 가져오기 완료',f'{sd} ~ {ed}\n로그 {len(logs)}개 · 고유 약품 {len(after)}개 확인 · 신규 {new}개'))
                except Exception as e:self._ui(lambda e=e:messagebox.showerror('로그 가져오기 오류',str(e)))
            threading.Thread(target=work,daemon=True,name='drug-log-import').start()
        ttk.Button(br,text='분석 시작',style='Primary.TButton',command=start_scan).pack(side='right')
        ttk.Button(br,text='취소',style='Soft.TButton',command=win.destroy).pack(side='right',padx=8)

    def export_drug_db(self):
        p=filedialog.asksaveasfilename(title='약 DB 내보내기',defaultextension='.xlsx',filetypes=[('Excel 파일','*.xlsx')],initialfile='조제검수_약품_DB.xlsx')
        if not p:return
        try:n=export_drug_excel(p,self.app.db);messagebox.showinfo('내보내기 완료',f'{n}개 약품을 저장했습니다.\n{p}')
        except Exception as e:messagebox.showerror('내보내기 오류',str(e))

    def open_drug_template(self):
        p=self.app.base_dir/'약품DB_입력템플릿.xlsx'
        if not p.exists():messagebox.showwarning('템플릿 없음',f'템플릿 파일이 없습니다.\n{p}');return
        try:
            if os.name=='nt':os.startfile(str(p))
            else:webbrowser.open(p.as_uri())
        except Exception as e:messagebox.showerror('템플릿 열기 오류',str(e))

    def delete_selected_drug(self):
        row=self.selected_master_drug()
        if not row:return
        name=row.get('product_name') or '(상품명 없음)';code=row['code']; display_code=row.get('external_code') or code
        if not messagebox.askyesno('약 DB 삭제',f'{name}\n보험/식별코드: {display_code}\n\n약 DB에서 삭제할까요?\n\n이 약의 위치 규칙·복용량 기록·카세트 정보도 함께 삭제합니다.\n실제 약 이미지 파일과 공용 약장사진/위치영역은 보존합니다.\n이후 로그에서 다시 발견되면 신규 약으로 재등록될 수 있습니다.'):return
        self.app.db.drug_master_delete(code);self.refresh_drug_list();self.refresh_location_list();self.drug_status_var.set(f'DB/위치 삭제 완료 · {name} ({display_code})')

    def toggle_selected_drug(self):
        row=self.selected_master_drug()
        if not row:return
        self.app.db.drug_master_set_active(row['code'],not bool(row.get('active',1)));self.refresh_drug_list();self.refresh_location_list()

    def fill_missing_images_master(self):
        if not self._api_ready():return
        rows=[r for r in self.app.db.drug_master_list(include_inactive=False) if not self.app.images.existing(r['code'])]
        if not rows:messagebox.showinfo('누락 이미지','이미지가 없는 사용중 약이 없습니다.');return
        if not messagebox.askyesno('누락 이미지 일괄 채우기',f'이미지 없는 약 {len(rows)}개를 MFDS 낱알식별 API에서 조회할까요?'):return
        def work():
            result={'ok':0,'needs_selection':0,'error':0,'exists':0};total=len(rows)
            for i,r in enumerate(rows,1):
                try:
                    seq=str(r.get('item_seq') or '').strip()
                    st=self.app.images.fetch_item_seq(r['code'],seq,r.get('product_name','')) if seq else self.app.images.fetch_exact(r['code'],r.get('product_name',''),False)
                except Exception as e:
                    st='error';self.app.db.image_set(r['code'],'error',drug_name=r.get('product_name',''),error=str(e)[:500])
                result[st if st in result else 'error']=result.get(st if st in result else 'error',0)+1
                self._set_scan(f"이미지 {i}/{total} · 완료 {result['ok']} · 매칭 필요 {result['needs_selection']} · 오류 {result['error']}",i/total*100)
                if i%5==0 or i==total:self._ui(self.refresh_drug_list)
            msg=f"대상 {total}개 · 다운로드 {result['ok']}개 · 매칭 필요 {result['needs_selection']}개 · 오류 {result['error']}개";self._ui(lambda:messagebox.showinfo('이미지 일괄 조회 완료',msg))
        threading.Thread(target=work,daemon=True,name='image-fill-all').start()

    def refresh_selected(self):
        if not self._api_ready():return
        row=self.selected_drug()
        if not row:return
        def work():
            try:
                r=self.app.images.refresh_one(row['code'],row.get('drug_name',''));self._ui(self.refresh_drug_list)
                if r=='needs_selection':self._ui(lambda:self._open_candidate_dialog(row))
                else:self._ui(lambda:messagebox.showinfo('이미지 갱신',f"{row.get('drug_name','')} ({row.get('external_code') or row['code']})\n{r}"))
            except Exception as e:self._ui(lambda e=e:messagebox.showerror('이미지 갱신 오류',str(e)))
        threading.Thread(target=work,daemon=True,name='image-refresh-one').start()

    def manual_selected(self):
        row=self.selected_drug()
        if not row:return
        p=filedialog.askopenfilename(title=f"{row.get('drug_name','')} 이미지 선택",filetypes=[('이미지','*.jpg *.jpeg *.png *.webp')])
        if not p:return
        try:self.app.images.import_manual(row['code'],p,row.get('drug_name',''));self.refresh_drug_list();messagebox.showinfo('이미지 저장',f"{row.get('external_code') or row['code']} 이미지로 저장했습니다.")
        except Exception as e:messagebox.showerror('이미지 저장 오류',str(e))

    def quick_check_all(self):
        if not self._api_ready():return
        targets=[r for r in self.app.db.drug_master_list(include_inactive=False) if self.app.images.existing(r['code'])]
        if not targets:messagebox.showinfo('최신점검','점검할 이미지가 없습니다.');return
        def work():
            changed=[];errors=0;total=len(targets)
            for i,r in enumerate(targets,1):
                try:
                    st=self.app.images.quick_check(r['code'])
                    if st=='url_changed':changed.append(f"{r.get('product_name','')} ({r.get('external_code') or r['code']})")
                except Exception:errors+=1
                self._set_scan(f'이미지 최신점검 {i}/{total} · URL 변경 {len(changed)} · 오류 {errors}',i/total*100)
            self._ui(self.refresh_drug_list);msg='URL 변경 의심 없음' if not changed else 'URL 변경 의심:\n'+'\n'.join(changed[:30]);self._ui(lambda:messagebox.showinfo('최신점검 결과',msg+f'\n\n조회 오류 {errors}건'))
        threading.Thread(target=work,daemon=True,name='image-quick-check').start()
