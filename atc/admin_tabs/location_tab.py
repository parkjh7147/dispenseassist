import os
import threading
from datetime import date, datetime, timedelta
from pathlib import Path
import tkinter as tk
from tkinter import ttk, messagebox, filedialog

from ..locations import import_location_excel, export_location_excel, scan_logs_for_locations


class LocationTabMixin:
    def _build_location_tab(self):
        tab = self.location_tab
        paned = tk.PanedWindow(tab, orient='horizontal', sashwidth=6, bg=self.BG, bd=0, relief='flat')
        paned.pack(fill='both', expand=True)
        lo = tk.Frame(paned, bg=self.CARD, highlightthickness=1, highlightbackground='#e4e7ec', width=300)
        ro = tk.Frame(paned, bg=self.CARD, highlightthickness=1, highlightbackground='#e4e7ec')
        paned.add(lo, minsize=290, width=300, stretch='never')
        paned.add(ro, minsize=650, stretch='always')

        canvas = tk.Canvas(lo, bg=self.CARD, highlightthickness=0, bd=0)
        sy = ttk.Scrollbar(lo, orient='vertical', command=canvas.yview)
        canvas.configure(yscrollcommand=sy.set); sy.pack(side='right', fill='y'); canvas.pack(side='left', fill='both', expand=True)
        left = ttk.Frame(canvas, style='Card.TFrame', padding=14)
        winid = canvas.create_window((0,0), window=left, anchor='nw')
        left.bind('<Configure>', lambda e:canvas.configure(scrollregion=canvas.bbox('all')))
        canvas.bind('<Configure>', lambda e:canvas.itemconfigure(winid, width=e.width))

        ttk.Label(left, text='약 위치 작업', style='CardTitle.TLabel').pack(anchor='w')
        ttk.Label(left, text='위치 규칙·카세트·약장 사진을 위치코드 기준으로 관리합니다.', style='Muted.TLabel', wraplength=260, justify='left').pack(anchor='w', pady=(3,12))
        self._location_accordion_open = None; sections = {}

        def section(key, title, items, open_first=False):
            wrap = ttk.Frame(left, style='Card.TFrame'); wrap.pack(fill='x', pady=(0,8))
            head = tk.Button(wrap, text=f'▶  {title}', anchor='w', bd=0, relief='flat', cursor='hand2', bg='#eef3fb', fg=self.TEXT,
                             activebackground='#dbe7f7', font=('맑은 고딕',10,'bold'), padx=12, pady=10)
            head.pack(fill='x'); body = ttk.Frame(wrap, style='Card.TFrame', padding=(7,6,7,2))
            for i,(label,cmd) in enumerate(items):
                ttk.Button(body, text=label, style=('Primary.TButton' if open_first and i==0 else 'Soft.TButton'), command=cmd).pack(fill='x', pady=3)
            sections[key] = (head,body,title)
            def toggle(k=key):
                old = self._location_accordion_open
                if old == k:
                    h,b,t=sections[k]; b.pack_forget(); h.configure(text=f'▶  {t}'); self._location_accordion_open=None
                else:
                    if old in sections:
                        h0,b0,t0=sections[old]; b0.pack_forget(); h0.configure(text=f'▶  {t0}')
                    h,b,t=sections[k]; b.pack(fill='x',after=h); h.configure(text=f'▼  {t}'); self._location_accordion_open=k
                left.update_idletasks(); canvas.configure(scrollregion=canvas.bbox('all'))
            head.configure(command=toggle); return toggle

        first = section('edit','위치 등록 · 수정',[
            ('선택약 위치 / 카세트 수정', self.edit_selected_location),
            ('Excel 위치 불러오기', self.import_locations_excel),
            ('선택 위치값만 지우기', self.delete_selected_location),
            ('선택 복용량 항목 삭제', self.delete_selected_location_dose),
            ('선택 약 전체 위치정보 초기화', self.delete_selected_location_drug),
        ], open_first=True)
        section('cass','카세트 · 로그',[
            ('기간 지정 로그 분석 / 카세트 최신화', self.scan_locations),
        ])
        section('photo','약장 사진',[
            ('약장 사진 관리', self.manage_cabinet_photos),
            ('선택 위치 사진영역 지정', self.assign_selected_location_photo),
            ('선택 위치 그림으로 보기', self.view_selected_location_photo),
        ])
        section('data','데이터 관리',[
            ('위치 DB Excel로 내보내기', self.export_locations_excel),
            ('목록 새로고침', self.refresh_location_list),
        ])
        first()

        ttk.Separator(left).pack(fill='x', pady=(8,10))
        ttk.Label(left, text='작업 진행 상황', style='CardTitle.TLabel').pack(anchor='w')
        ttk.Label(left, textvariable=self.location_status_var, style='Muted.TLabel', wraplength=260, justify='left').pack(anchor='w', pady=(5,8))
        self.location_progress = ttk.Progressbar(left, mode='determinate', maximum=100); self.location_progress.pack(fill='x')
        ttk.Separator(left).pack(fill='x', pady=14)
        ttk.Label(left, text='Excel 기본 형식', style='CardTitle.TLabel').pack(anchor='w')
        ttk.Label(left, text='필수: 수가코드 | 위치\n선택: 약품명 | 복용량 | 비고 | 카세트\n\nA2 같은 위치코드 하나에 약장 사진 영역을 한 번 지정하면 그 위치를 쓰는 모든 약에서 같이 사용됩니다.',
                  style='Muted.TLabel', wraplength=260, justify='left').pack(anchor='w', pady=(5,0))

        right = ttk.Frame(ro, style='Card.TFrame', padding=14); right.pack(fill='both', expand=True)
        top = ttk.Frame(right, style='Card.TFrame'); top.pack(fill='x', pady=(0,10))
        ttk.Label(top, text='약 위치 / 카세트 현황', style='CardTitle.TLabel').pack(side='left')
        ttk.Label(top, textvariable=self.location_summary_var, style='Muted.TLabel').pack(side='left', padx=10)
        controls = ttk.Frame(right, style='Card.TFrame'); controls.pack(fill='x', pady=(0,8))
        ttk.Label(controls, text='상태', style='Body.TLabel').pack(side='left')
        cb = ttk.Combobox(controls, textvariable=self.location_filter_var, values=['전체','위치 설정됨','위치 미설정','카세트 수동'], state='readonly', width=15)
        cb.pack(side='left', padx=(6,12)); cb.bind('<<ComboboxSelected>>', lambda e:self.refresh_location_list())
        ttk.Label(controls, text='검색', style='Body.TLabel').pack(side='left')
        ent = ttk.Entry(controls, textvariable=self.location_search_var); ent.pack(side='left', fill='x', expand=True, padx=(6,0)); ent.bind('<KeyRelease>',self._schedule_location_refresh)
        treebox = ttk.Frame(right, style='Card.TFrame'); treebox.pack(fill='both', expand=True)
        cols=('name','code','dose','location','cassette','photo','source')
        self.location_tree = ttk.Treeview(treebox, columns=cols, show='headings', style='Image.Treeview', selectmode='browse')
        defs=[('name','약 이름',220,'w'),('code','보험/식별코드',115,'center'),('dose','복용량',80,'center'),('location','약 위치',190,'w'),('cassette','카세트',90,'center'),('photo','위치사진',80,'center'),('source','위치 출처',90,'center')]
        self._location_col_defs={col:(text,width,anchor) for col,text,width,anchor in defs}
        for col,text,width,anchor in defs:
            self.location_tree.column(col,width=width,anchor=anchor)
        self._update_location_headings()
        y=ttk.Scrollbar(treebox,orient='vertical',command=self.location_tree.yview)
        x=ttk.Scrollbar(right,orient='horizontal',command=self.location_tree.xview)
        self.location_tree.configure(yscrollcommand=y.set,xscrollcommand=x.set)
        self.location_tree.pack(side='left',fill='both',expand=True); y.pack(side='right',fill='y'); x.pack(fill='x')
        self.location_tree.tag_configure('unset',foreground='#b45309'); self.location_tree.tag_configure('manualcass',foreground='#1d4ed8')
        self.location_tree.bind('<Double-1>',lambda e:self.edit_selected_location())
        ttk.Label(right, text='※ 위치 자료와 약장사진 좌표는 data/drug_locations.db에 저장되고, 실제 약장사진 파일은 cabinet_images 폴더에 저장됩니다.',
                  style='Muted.TLabel', wraplength=850).pack(anchor='w', pady=(8,0))
        self.refresh_location_list()

    def _schedule_location_refresh(self,_event=None):
        if getattr(self,'_location_search_after',None):
            try:self.root.after_cancel(self._location_search_after)
            except Exception:pass
        self._location_search_after=self.root.after(250,self._finish_location_refresh)

    def _finish_location_refresh(self):
        self._location_search_after=None; self.refresh_location_list()

    def _set_location_progress(self,text,pct=None):
        def apply():
            self.location_status_var.set(text)
            if pct is not None and hasattr(self,'location_progress'): self.location_progress['value']=max(0,min(100,pct))
        self._ui(apply)

    def _update_location_headings(self):
        if not hasattr(self, 'location_tree') or not hasattr(self, '_location_col_defs'):
            return
        for col, (text, _, _) in self._location_col_defs.items():
            suffix = (' ▼' if self.location_sort_reverse else ' ▲') if col == self.location_sort_col else ''
            self.location_tree.heading(col, text=text + suffix, command=lambda c=col: self.sort_location_tree(c))

    def sort_location_tree(self, col):
        # 약 DB 목록과 동일하게 새 헤더 첫 클릭은 내림차순, 같은 헤더를 다시 누르면 오름차순.
        if self.location_sort_col == col:
            self.location_sort_reverse = not self.location_sort_reverse
        else:
            self.location_sort_col = col
            self.location_sort_reverse = True
        self._update_location_headings()
        self.refresh_location_list()

    @staticmethod
    def _location_sort_key(item, col):
        value = item.get(col, '')
        if col == 'dose':
            try:
                return (0, float(item.get('dose_key') or 0))
            except Exception:
                return (1, str(value).casefold())
        if col in ('code', 'cassette'):
            digits = ''.join(ch for ch in str(item.get('cassette_raw') if col == 'cassette' else value) if ch.isdigit())
            if digits:
                try:
                    return (0, int(digits))
                except Exception:
                    pass
            return (1, str(value or '').casefold())
        if col == 'photo':
            return 1 if str(value) == '있음' else 0
        return str(value or '').casefold()

    def refresh_location_list(self):
        if not hasattr(self,'location_tree'): return
        rows=self.app.db.location_inventory(); q=self.location_search_var.get().strip().lower(); filt=self.location_filter_var.get()
        regions={str(r.get('location_code') or '').strip().casefold() for r in self.app.db.location_regions()}
        self.location_tree.delete(*self.location_tree.get_children()); shown=configured=0; prepared=[]
        for idx,r in enumerate(rows):
            loc=(r.get('location') or '').strip(); locs=self.app.db.split_locations(loc); loc_display=' / '.join(locs)
            manual=r.get('manual_cassette',''); observed=r.get('observed_cassette',''); cass=manual or observed
            if loc: configured += 1
            if filt=='위치 설정됨' and not loc: continue
            if filt=='위치 미설정' and loc: continue
            if filt=='카세트 수동' and not manual: continue
            display_code=r.get('external_code') or r.get('code','')
            if q and q not in f"{r.get('drug_name','')} {display_code} {loc_display} {cass}".lower(): continue
            dose='1알 (기본)' if r.get('dose_key') in ('1','*','') else f"{r.get('dose_key')}알"
            cass_label=(f'{cass} (수동)' if manual else cass) or '-'
            source={'EXCEL':'Excel','MANUAL':'수동'}.get(r.get('source',''),r.get('source','') or '-')
            photo='있음' if any(x.casefold() in regions for x in locs) else '-'
            tag='manualcass' if manual else ('unset' if not loc else '')
            prepared.append({
                'name': r.get('drug_name') or '(약품명 없음)',
                'code': display_code,
                'internal_code': r['code'],
                'dose': dose,
                'dose_key': r.get('dose_key','1'),
                'location': loc_display or '미설정',
                'cassette': cass_label,
                'cassette_raw': cass,
                'photo': photo,
                'source': source,
                'tag': tag,
                '_idx': idx,
            })
        prepared.sort(key=lambda x:self._location_sort_key(x,self.location_sort_col), reverse=self.location_sort_reverse)
        for item in prepared:
            iid=f"{item['internal_code']}|{item.get('dose_key','1')}|{item['_idx']}"
            tag=item.get('tag','')
            self.location_tree.insert('', 'end', iid=iid, values=(item['name'],item['code'],item['dose'],item['location'],item['cassette'],item['photo'],item['source']), tags=((tag,) if tag else ()))
            shown += 1
        self.location_summary_var.set(f'전체 {len(rows)}개 · 위치 설정 {configured}개 · 표시 {shown}개')

    def selected_location(self):
        sel=self.location_tree.selection() if hasattr(self,'location_tree') else ()
        if not sel:
            messagebox.showinfo('항목 선택','오른쪽 목록에서 약을 먼저 선택해 주세요.'); return None
        parts=sel[0].split('|'); code=parts[0]; dose=parts[1] if len(parts)>1 else '1'
        for r in self.app.db.location_inventory():
            if r['code']==code and str(r.get('dose_key','1'))==dose: return r
        return None

    def import_locations_excel(self):
        p=filedialog.askopenfilename(title='약 위치 Excel 선택',filetypes=[('Excel 파일','*.xlsx *.xlsm'),('모든 파일','*.*')])
        if not p:return
        try:
            r=import_location_excel(p,self.app.db); self.refresh_location_list()
            messagebox.showinfo('Excel 가져오기 완료',
                f"Excel 행 읽음: {r['imported']}개\n신규 위치 추가: {r.get('added_rules',0)}개\n기존 위치 유지(건너뜀): {r.get('existing_skipped',0)}개\n형식/빈값 건너뜀: {r['skipped']}개\n인식한 헤더: {', '.join(r.get('headers',[]))}")
        except Exception as e: messagebox.showerror('Excel 가져오기 오류',str(e))

    def export_locations_excel(self):
        p=filedialog.asksaveasfilename(title='약 위치 DB 내보내기',defaultextension='.xlsx',filetypes=[('Excel 파일','*.xlsx')],initialfile='조제검수_약위치_DB.xlsx')
        if not p:return
        try:
            r=export_location_excel(p,self.app.db); messagebox.showinfo('내보내기 완료',f"약 위치 DB를 저장했습니다.\n{r['rows']}행\n{r['path']}")
        except Exception as e: messagebox.showerror('내보내기 오류',str(e))

    def scan_locations(self):
        if not self.app.locator.find():
            messagebox.showwarning('PAM-Pro 없음','PAM-Pro 폴더를 먼저 설정해 주세요.'); return
        win=tk.Toplevel(self.root); win.title('로그 분석 기간 선택'); win.geometry('500x300'); win.transient(self.root); win.configure(bg=self.BG); win.grab_set()
        outer=ttk.Frame(win,style='App.TFrame',padding=18); outer.pack(fill='both',expand=True)
        ttk.Label(outer,text='카세트 로그 분석 기간',style='Title.TLabel').pack(anchor='w')
        ttk.Label(outer,text='선택한 기간의 PAM-Pro FillLog만 분석합니다. 같은 약의 카세트는 기간 안에서 가장 최근 기록으로 갱신됩니다.',style='Subtitle.TLabel',wraplength=450).pack(anchor='w',pady=(3,14))
        today=date.today(); start_default=today.replace(day=1)
        start_var=tk.StringVar(value=start_default.isoformat()); end_var=tk.StringVar(value=today.isoformat())
        form=ttk.Frame(outer,style='App.TFrame'); form.pack(fill='x')
        ttk.Label(form,text='시작일 (YYYY-MM-DD)',style='Subtitle.TLabel').grid(row=0,column=0,sticky='w')
        ttk.Label(form,text='종료일 (YYYY-MM-DD)',style='Subtitle.TLabel').grid(row=0,column=1,sticky='w',padx=(12,0))
        ttk.Entry(form,textvariable=start_var,width=20).grid(row=1,column=0,sticky='ew')
        ttk.Entry(form,textvariable=end_var,width=20).grid(row=1,column=1,sticky='ew',padx=(12,0)); form.columnconfigure(0,weight=1); form.columnconfigure(1,weight=1)
        quick=ttk.Frame(outer,style='App.TFrame'); quick.pack(fill='x',pady=10)
        def set30(): start_var.set((today-timedelta(days=29)).isoformat()); end_var.set(today.isoformat())
        def setmonth(): start_var.set(today.replace(day=1).isoformat()); end_var.set(today.isoformat())
        ttk.Button(quick,text='최근 30일',style='Soft.TButton',command=set30).pack(side='left')
        ttk.Button(quick,text='이번 달',style='Soft.TButton',command=setmonth).pack(side='left',padx=6)
        br=ttk.Frame(outer,style='App.TFrame'); br.pack(fill='x',side='bottom')
        def start_scan():
            try:
                sd=datetime.strptime(start_var.get().strip(),'%Y-%m-%d').date(); ed=datetime.strptime(end_var.get().strip(),'%Y-%m-%d').date()
                if sd>ed: raise ValueError('시작일이 종료일보다 늦습니다.')
            except Exception as e:
                messagebox.showerror('날짜 확인',f'날짜를 YYYY-MM-DD 형식으로 입력해 주세요.\n{e}',parent=win); return
            logs=self.app.locator.logs_between(sd,ed)
            if not logs:
                messagebox.showinfo('분석할 로그 없음',f'{sd} ~ {ed} 기간에 PAM-Pro 로그가 없습니다.',parent=win); return
            win.destroy()
            def work():
                try:
                    self._set_location_progress(f'{sd} ~ {ed} 로그 분석 중...',0)
                    def prog(i,n,count,path): self._set_location_progress(f'로그 {i}/{n} · 약 기록 {count}건 · {Path(path).name}',(i/n*100) if n else 100)
                    r=scan_logs_for_locations(self.app.locator,self.app.db,prog,start_date=sd,end_date=ed)
                    self._ui(self.refresh_location_list); self._set_location_progress(f"완료 · 로그 {r['logs']}개 · 약 기록 {r['med_rows']}건",100)
                    self._ui(lambda:messagebox.showinfo('로그 분석 완료',f"{sd} ~ {ed}\n로그 {r['logs']}개 · 약 기록 {r['med_rows']}건\n복용량과 최신 카세트를 갱신했습니다."))
                except Exception as e:
                    self._set_location_progress(f'오류: {e}',0); self._ui(lambda e=e:messagebox.showerror('로그 분석 오류',str(e)))
            threading.Thread(target=work,daemon=True,name='location-log-scan').start()
        ttk.Button(br,text='분석 시작',style='Primary.TButton',command=start_scan).pack(side='right')
        ttk.Button(br,text='취소',style='Soft.TButton',command=win.destroy).pack(side='right',padx=8)

    def edit_selected_location(self):
        row=self.selected_location()
        if not row:return
        win=tk.Toplevel(self.root);win.title('약 위치 / 카세트 수정');win.geometry('620x650');win.minsize(560,520);win.transient(self.root);win.configure(bg=self.BG);win.grab_set()
        outer=ttk.Frame(win,style='App.TFrame',padding=18);outer.pack(fill='both',expand=True)
        ttk.Label(outer,text=row.get('drug_name') or '(약품명 없음)',style='Title.TLabel').pack(anchor='w')
        ttk.Label(outer,text=f"보험/식별코드 {row.get('external_code') or row['code']}",style='Subtitle.TLabel').pack(anchor='w',pady=(0,12))

        # 저장/취소 버튼은 입력폼과 분리해 작은 화면/고배율에서도 항상 표시한다.
        br=ttk.Frame(outer,style='App.TFrame');br.pack(fill='x',side='bottom',pady=(14,0))
        ttk.Label(br,text='Ctrl+S 저장  ·  Esc 취소',style='Subtitle.TLabel').pack(side='left')
        form=ttk.Frame(outer,style='App.TFrame');form.pack(fill='both',expand=True)
        dose=tk.StringVar(value=row.get('dose_key') or '1');note=tk.StringVar(value=row.get('note',''));cass=tk.StringVar(value=row.get('manual_cassette',''))
        ttk.Label(form,text='복용량',style='Subtitle.TLabel').pack(anchor='w',pady=(6,2));ttk.Entry(form,textvariable=dose).pack(fill='x')
        ttk.Label(form,text='1 또는 빈 값 = 1알 기본 위치 · 예: 0.5, 0.33',style='Subtitle.TLabel').pack(anchor='w',pady=(2,7))
        ttk.Label(form,text='약 위치 (여러 곳 가능)',style='Subtitle.TLabel').pack(anchor='w',pady=(6,2));loc=tk.Text(form,height=6,wrap='word',font=('맑은 고딕',10),relief='solid',bd=1);loc.pack(fill='x');loc.insert('1.0',row.get('location',''))
        ttk.Label(form,text='A2처럼 약장 사진에 연결할 위치코드를 입력할 수 있습니다. 여러 장소는 줄바꿈.',style='Subtitle.TLabel').pack(anchor='w',pady=(2,7))
        ttk.Label(form,text='비고',style='Subtitle.TLabel').pack(anchor='w',pady=(6,2));ttk.Entry(form,textvariable=note).pack(fill='x')
        ttk.Label(form,text='카세트 수동값',style='Subtitle.TLabel').pack(anchor='w',pady=(10,2));ttk.Entry(form,textvariable=cass).pack(fill='x')
        ttk.Label(form,text=f"비우면 로그 자동값 사용 · 현재 로그값: {row.get('observed_cassette') or '-'}",style='Subtitle.TLabel').pack(anchor='w',pady=(2,0))
        def save():
            try:
                nd=dose.get().strip() or '1'; od=row.get('dose_key') or '1'
                if nd!=od and row.get('location'): self.app.db.delete_location(row['code'],od)
                self.app.db.set_location(row['code'],nd,row.get('drug_name',''),loc.get('1.0','end').strip(),note.get().strip(),'MANUAL')
                self.app.db.set_manual_cassette(row['code'],row.get('drug_name',''),cass.get().strip()); win.destroy(); self.refresh_location_list()
            except Exception as e: messagebox.showerror('저장 오류',str(e),parent=win)
        ttk.Button(br,text='저장',style='Primary.TButton',command=save).pack(side='right');ttk.Button(br,text='취소',style='Soft.TButton',command=win.destroy).pack(side='right',padx=8)
        win.bind('<Control-s>',lambda e:save());win.bind('<Escape>',lambda e:win.destroy())

    def delete_selected_location(self):
        row=self.selected_location()
        if not row:return
        if not row.get('location'):
            messagebox.showinfo('위치 없음','선택한 복용량에는 지울 위치값이 없습니다.\n복용량 행 자체를 없애려면 [선택 복용량 항목 삭제]를 사용하세요.');return
        dose='1알 (기본)' if row.get('dose_key') in ('1','*','') else f"{row.get('dose_key')}알"
        if messagebox.askyesno('위치값만 지우기',f"{row.get('drug_name')} · {dose}의 위치값만 지울까요?\n\n복용량 행과 다른 복용량, 카세트 기록은 유지합니다."):
            self.app.db.delete_location(row['code'],row.get('dose_key','1'));self.refresh_location_list()

    def delete_selected_location_dose(self):
        row=self.selected_location()
        if not row:return
        dose_key=str(row.get('dose_key') or '1')
        dose_label='1T (기본)' if dose_key in ('1','*','') else f'{dose_key}T'
        if dose_key in ('1','*',''):
            messagebox.showinfo('기본 1T 항목',
                '1T는 약 DB에 등록된 활성 약품의 기본 위치 항목이라 목록에서 삭제할 수 없습니다.\n\n'
                '1T의 위치만 지우려면 [선택 위치값만 지우기]를 사용하세요.')
            return
        if not messagebox.askyesno('선택 복용량 항목 삭제',
            f"{row.get('drug_name') or '(약품명 없음)'}\n보험/식별코드 {row.get('external_code') or row['code']}\n복용량 {dose_label}\n\n"
            f"{dose_label} 항목만 위치관리 목록에서 삭제할까요?\n\n"
            '1T, 0.5T 등 다른 복용량과 카세트 정보는 그대로 유지됩니다.\n'
            '예전 로그를 다시 분석해도 바로 복구되지 않으며, 삭제 이후 새 로그에서 이 복용량이 다시 관찰되면 자동으로 나타납니다.'):
            return
        result=self.app.db.delete_location_dose(row['code'],dose_key)
        if result.get('deleted'):
            self.refresh_location_list(); self.location_status_var.set(f"복용량 삭제 · {row.get('drug_name','')} {dose_label}")

    def delete_selected_location_drug(self):
        row=self.selected_location()
        if not row:return
        if not messagebox.askyesno('약 전체 위치정보 초기화',
            f"{row.get('drug_name') or '(약품명 없음)'}\n보험/식별코드 {row.get('external_code') or row['code']}\n\n"
            '이 약의 모든 위치 규칙, 0.5T/0.25T 같은 특수 복용량 기록, 카세트 기록을 초기화할까요?\n\n'
            '약 DB와 약 이미지는 삭제하지 않습니다. 활성 약품이면 기본 1T 행은 목록에 계속 남습니다.'):
            return
        self.app.db.reset_location_drug(row['code']); self.refresh_location_list(); self.location_status_var.set(f"전체 위치정보 초기화 · {row.get('drug_name','')} ({row['code']})")

    # ---------- 약장 사진 ----------
    def manage_cabinet_photos(self):
        win=tk.Toplevel(self.root);win.title('약장 사진 관리');win.geometry('920x620');win.minsize(760,520);win.transient(self.root);win.configure(bg=self.BG)
        outer=ttk.Frame(win,style='App.TFrame',padding=16);outer.pack(fill='both',expand=True)
        ttk.Label(outer,text='약장 사진 관리',style='Title.TLabel').pack(anchor='w')
        ttk.Label(outer,text='약장 전체사진을 등록합니다. A2 같은 위치코드의 동그라미 영역은 [선택 위치 사진영역 지정]에서 지정합니다.',style='Subtitle.TLabel').pack(anchor='w',pady=(2,10))
        body=ttk.Frame(outer,style='App.TFrame');body.pack(fill='both',expand=True)
        lf=ttk.Frame(body,style='Card.TFrame',padding=8);lf.pack(side='left',fill='y')
        lst=tk.Listbox(lf,width=30,font=('맑은 고딕',10),exportselection=False);lst.pack(fill='both',expand=True)
        rf=ttk.Frame(body,style='App.TFrame',padding=(12,0,0,0));rf.pack(side='left',fill='both',expand=True)
        preview=tk.Label(rf,text='사진을 선택하세요.',bg='#eef2f6',fg=self.MUTED);preview.pack(fill='both',expand=True)
        rows=[]; refs=[]
        def refresh():
            nonlocal rows
            rows=self.app.db.cabinet_photo_list();lst.delete(0,'end')
            for r in rows: lst.insert('end',str(r.get('title') or '약장 사진'))
            preview.configure(image='',text=('등록된 약장 사진이 없습니다.' if not rows else '사진을 선택하세요.'))
        def show(_=None):
            sel=lst.curselection()
            if not sel:return
            r=rows[sel[0]]; p=self.app.cabinet_photos.path_for(r)
            if not p:preview.configure(image='',text='사진 파일이 없습니다.');return
            try:
                from PIL import Image,ImageTk
                im=Image.open(p);im.thumbnail((580,470));ph=ImageTk.PhotoImage(im);refs[:] = [ph];preview.configure(image=ph,text='')
            except Exception as e:preview.configure(image='',text=f'미리보기 실패\n{e}')
        def add():
            p=filedialog.askopenfilename(title='약장 전체사진 선택',filetypes=[('사진','*.jpg *.jpeg *.png *.webp')],parent=win)
            if not p:return
            try:self.app.cabinet_photos.import_photo(p,Path(p).stem);refresh()
            except Exception as e:messagebox.showerror('사진 추가 오류',str(e),parent=win)
        def delete():
            sel=lst.curselection()
            if not sel:return
            r=rows[sel[0]]
            if messagebox.askyesno('약장 사진 삭제',f"{r['title']} 사진을 삭제할까요?\n이 사진에 연결된 위치 동그라미도 함께 삭제됩니다.",parent=win):
                self.app.cabinet_photos.delete_photo(r['id']);refresh();self.refresh_location_list()
        def rotate(clockwise=True):
            sel=lst.curselection()
            if not sel:
                messagebox.showinfo('사진 선택','회전할 약장 사진을 먼저 선택해 주세요.',parent=win);return
            r=rows[sel[0]]
            direction='오른쪽' if clockwise else '왼쪽'
            if not messagebox.askyesno('약장 사진 회전',f"{r['title']} 사진을 {direction}으로 90° 회전할까요?\n\n이 사진에 연결된 A2/B3 같은 위치 표시도 함께 회전됩니다.",parent=win):return
            try:
                self.app.cabinet_photos.rotate_photo(r['id'],clockwise=clockwise);show();self.refresh_location_list()
            except Exception as e:messagebox.showerror('사진 회전 오류',str(e),parent=win)
        lst.bind('<<ListboxSelect>>',show)
        br=ttk.Frame(outer,style='App.TFrame');br.pack(fill='x',pady=(10,0))
        ttk.Button(br,text='사진 추가',style='Primary.TButton',command=add).pack(side='left')
        ttk.Button(br,text='↶ 왼쪽 90°',style='Soft.TButton',command=lambda:rotate(False)).pack(side='left',padx=(6,0))
        ttk.Button(br,text='↷ 오른쪽 90°',style='Soft.TButton',command=lambda:rotate(True)).pack(side='left',padx=6)
        ttk.Button(br,text='선택 사진 삭제',style='Danger.TButton',command=delete).pack(side='left',padx=(0,6))
        ttk.Button(br,text='사진 폴더 열기',style='Soft.TButton',command=lambda:self._open_cabinet_folder()).pack(side='left')
        ttk.Button(br,text='닫기',style='Soft.TButton',command=win.destroy).pack(side='right');refresh()

    def _open_cabinet_folder(self):
        p=self.app.cabinet_photos.photo_dir; p.mkdir(parents=True,exist_ok=True)
        try:
            if os.name=='nt':os.startfile(str(p))
            else:
                import webbrowser;webbrowser.open(p.as_uri())
        except Exception as e:messagebox.showerror('폴더 열기 오류',str(e))

    def _pick_location_from_row(self,row):
        locs=self.app.db.split_locations(row.get('location',''))
        if not locs:
            messagebox.showinfo('약 위치 없음','선택한 약에 먼저 A2 같은 위치를 등록해 주세요.');return None
        if len(locs)==1:return locs[0]
        win=tk.Toplevel(self.root);win.title('위치 선택');win.geometry('420x190');win.transient(self.root);win.configure(bg=self.BG);win.grab_set()
        out={'value':None};outer=ttk.Frame(win,style='App.TFrame',padding=18);outer.pack(fill='both',expand=True)
        ttk.Label(outer,text='그림으로 사용할 위치 선택',style='CardTitle.TLabel').pack(anchor='w')
        var=tk.StringVar(value=locs[0]);cb=ttk.Combobox(outer,textvariable=var,values=locs,state='readonly');cb.pack(fill='x',pady=12)
        def ok():out['value']=var.get();win.destroy()
        ttk.Button(outer,text='선택',style='Primary.TButton',command=ok).pack(side='right');ttk.Button(outer,text='취소',style='Soft.TButton',command=win.destroy).pack(side='right',padx=8)
        self.root.wait_window(win);return out['value']

    def assign_selected_location_photo(self):
        row=self.selected_location()
        if not row:return
        loc=self._pick_location_from_row(row)
        if not loc:return
        if not self.app.db.cabinet_photo_list():
            if messagebox.askyesno('약장 사진 없음','등록된 약장 사진이 없습니다. 지금 사진을 추가할까요?'):
                self.manage_cabinet_photos()
            return
        self._region_editor(loc)

    def _region_editor(self, location_code):
        photos=self.app.db.cabinet_photo_list()
        if not photos:return
        existing=self.app.db.location_region_get(location_code) or {}
        win=tk.Toplevel(self.root);win.title(f'위치 영역 지정 · {location_code}');win.geometry('1050x800');win.minsize(850,650);win.transient(self.root);win.configure(bg=self.BG)
        outer=ttk.Frame(win,style='App.TFrame',padding=14);outer.pack(fill='both',expand=True)
        ttk.Label(outer,text=f'위치 {location_code} 사진영역 지정',style='Title.TLabel').pack(anchor='w')
        ttk.Label(outer,text='약장 사진을 선택한 뒤 실제 위치를 마우스로 드래그해 동그라미를 만드세요. 저장하면 같은 위치코드를 쓰는 모든 약에 적용됩니다.',style='Subtitle.TLabel').pack(anchor='w',pady=(2,8))
        title_counts={}; names=[]
        for r in photos:
            title=str(r.get('title') or '약장 사진'); title_counts[title]=title_counts.get(title,0)+1
            names.append(title if title_counts[title]==1 else f"{title} ({title_counts[title]})")
        current_idx=0
        if existing:
            for i,r in enumerate(photos):
                if r['id']==existing.get('photo_id'):current_idx=i;break
        var=tk.StringVar(value=names[current_idx]);top=ttk.Frame(outer,style='App.TFrame');top.pack(fill='x')
        ttk.Label(top,text='약장 사진',style='Body.TLabel').pack(side='left');combo=ttk.Combobox(top,textvariable=var,values=names,state='readonly');combo.pack(side='left',fill='x',expand=True,padx=8)
        # 사진 캔버스보다 저장 바를 먼저 배치해 창 높이가 작아져도 [영역 저장]이 항상 보이게 한다.
        br=ttk.Frame(outer,style='App.TFrame');br.pack(fill='x',side='bottom',pady=(10,0))
        ttk.Label(br,text='Ctrl+S 영역 저장  ·  Esc 취소',style='Subtitle.TLabel').pack(side='left')
        canv=tk.Canvas(outer,bg='#111827',highlightthickness=0);canv.pack(fill='both',expand=True,pady=(10,0))
        state={'photo':None,'image':None,'offset':(0,0),'size':(1,1),'start':None,'rect':None,'coords':None,'idx':current_idx}
        def load(idx=None):
            if idx is None:
                try:idx=names.index(var.get())
                except ValueError:idx=0
            state['idx']=idx;r=photos[idx];p=self.app.cabinet_photos.path_for(r);canv.delete('all')
            if not p:return
            from PIL import Image,ImageTk
            im=Image.open(p); win.update_idletasks(); maxw=max(500,canv.winfo_width()-20);maxh=max(420,canv.winfo_height()-20)
            scale=min(maxw/im.width,maxh/im.height,1.0);nw=max(1,int(im.width*scale));nh=max(1,int(im.height*scale));disp=im.resize((nw,nh)) if (nw,nh)!=(im.width,im.height) else im
            ph=ImageTk.PhotoImage(disp);state['photo']=ph;state['image']=disp;ox=max(0,(canv.winfo_width()-nw)//2);oy=max(0,(canv.winfo_height()-nh)//2);state['offset']=(ox,oy);state['size']=(nw,nh)
            canv.create_image(ox,oy,anchor='nw',image=ph,tags='photo')
            reg=self.app.db.location_region_get(location_code)
            if reg and reg.get('photo_id')==r['id']:
                coords=(float(reg['x1']),float(reg['y1']),float(reg['x2']),float(reg['y2']));state['coords']=coords;draw(coords)
            else:state['coords']=None
        def draw(coords):
            canv.delete('region');x1,y1,x2,y2=coords;ox,oy=state['offset'];w,h=state['size'];px=(ox+x1*w,oy+y1*h,ox+x2*w,oy+y2*h)
            canv.create_oval(*px,outline='#ef4444',width=5,tags='region');canv.create_text(px[0]+8,px[1]+8,text=location_code,anchor='nw',fill='white',font=('맑은 고딕',16,'bold'),tags='region')
        def norm(x,y):
            ox,oy=state['offset'];w,h=state['size'];return (max(0,min(1,(x-ox)/w)),max(0,min(1,(y-oy)/h)))
        def press(e):state['start']=norm(e.x,e.y)
        def drag(e):
            if not state['start']:return
            end=norm(e.x,e.y);coords=(state['start'][0],state['start'][1],end[0],end[1]);state['coords']=coords;draw(coords)
        def release(e):drag(e);state['start']=None
        canv.bind('<ButtonPress-1>',press);canv.bind('<B1-Motion>',drag);canv.bind('<ButtonRelease-1>',release);combo.bind('<<ComboboxSelected>>',lambda e:load())
        def save():
            if not state['coords']:messagebox.showinfo('영역 지정','사진에서 위치를 드래그해 동그라미 영역을 지정해 주세요.',parent=win);return
            r=photos[state['idx']]
            try:self.app.db.location_region_set(location_code,r['id'],*state['coords']);self.refresh_location_list();messagebox.showinfo('저장 완료',f'{location_code} 위치 사진영역을 저장했습니다.',parent=win);win.destroy()
            except Exception as e:messagebox.showerror('저장 오류',str(e),parent=win)
        ttk.Button(br,text='영역 저장',style='Primary.TButton',command=save).pack(side='right');ttk.Button(br,text='취소',style='Soft.TButton',command=win.destroy).pack(side='right',padx=8)
        win.bind('<Control-s>',lambda e:save());win.bind('<Escape>',lambda e:win.destroy())
        win.after(150,lambda:load(current_idx))

    def view_selected_location_photo(self):
        row=self.selected_location()
        if not row:return
        loc=self._pick_location_from_row(row)
        if loc:self._view_location_visual(loc)

    def _view_location_visual(self, location_code):
        visual=self.app.cabinet_photos.visual_for_location(location_code)
        if not visual:
            messagebox.showinfo('위치 사진 없음',f'{location_code} 위치에 연결된 약장 사진이 없습니다.\n[선택 위치 사진영역 지정]에서 먼저 등록해 주세요.');return
        p=Path(visual['path']);win=tk.Toplevel(self.root);win.title(f'약 위치 그림 · {location_code}');win.geometry('1050x800');win.minsize(760,560);win.transient(self.root);win.configure(bg=self.BG)
        outer=ttk.Frame(win,style='App.TFrame',padding=14);outer.pack(fill='both',expand=True)
        ttk.Label(outer,text=f'약 위치 · {location_code}',style='Title.TLabel').pack(anchor='w');ttk.Label(outer,text=visual.get('title') or p.name,style='Subtitle.TLabel').pack(anchor='w',pady=(2,8))
        tools=ttk.Frame(outer,style='App.TFrame');tools.pack(fill='x',pady=(0,8))
        canv=tk.Canvas(outer,bg='#111827',highlightthickness=0);canv.pack(fill='both',expand=True)
        state={'rotation':0}
        def region_for_rotation():
            x1,y1,x2,y2=map(float,(visual['x1'],visual['y1'],visual['x2'],visual['y2']))
            steps=(state['rotation']//90)%4
            for _ in range(steps):
                x1,y1,x2,y2=1-y2,x1,1-y1,x2
            return x1,y1,x2,y2
        def load():
            try:
                from PIL import Image,ImageTk
                canv.delete('all');im=Image.open(p)
                if state['rotation']:
                    im=im.rotate(-state['rotation'],expand=True)
                win.update_idletasks();maxw=max(500,canv.winfo_width()-20);maxh=max(400,canv.winfo_height()-20);scale=min(maxw/im.width,maxh/im.height,1.0);nw=max(1,int(im.width*scale));nh=max(1,int(im.height*scale));disp=im.resize((nw,nh)) if (nw,nh)!=(im.width,im.height) else im;ph=ImageTk.PhotoImage(disp);win._location_photo=ph;ox=max(0,(canv.winfo_width()-nw)//2);oy=max(0,(canv.winfo_height()-nh)//2);canv.create_image(ox,oy,anchor='nw',image=ph)
                rx1,ry1,rx2,ry2=region_for_rotation();x1=ox+rx1*nw;y1=oy+ry1*nh;x2=ox+rx2*nw;y2=oy+ry2*nh;canv.create_oval(x1,y1,x2,y2,outline='#ef4444',width=6);canv.create_text(x1+10,y1+10,text=location_code,anchor='nw',fill='white',font=('맑은 고딕',18,'bold'))
            except Exception as e:messagebox.showerror('사진 표시 오류',str(e),parent=win)
        def rotate(delta):
            state['rotation']=(state['rotation']+delta)%360;load()
        ttk.Button(tools,text='↶ 왼쪽 90°',style='Soft.TButton',command=lambda:rotate(-90)).pack(side='left')
        ttk.Button(tools,text='↷ 오른쪽 90°',style='Soft.TButton',command=lambda:rotate(90)).pack(side='left',padx=6)
        ttk.Label(tools,text='보기에서만 회전됩니다. 사진 자체 방향은 [약장 사진 관리]에서 저장 회전할 수 있습니다.',style='Muted.TLabel').pack(side='left',padx=8)
        ttk.Button(outer,text='닫기',style='Soft.TButton',command=win.destroy).pack(anchor='e',pady=(10,0));win.after(120,load)
