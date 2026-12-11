import json
import math
import time
from collections import Counter, defaultdict
from datetime import datetime, date
from decimal import Decimal, InvalidOperation

from .parser import iter_blocks, parse_block


def _dec(v):
    try:
        return Decimal(str(v or '0'))
    except (InvalidOperation, ValueError):
        return Decimal('0')


def _is_integer_qty(v):
    d = _dec(v)
    return d > 0 and d == d.to_integral()


def _days(v):
    try:
        d = int(float(str(v or '1').strip()))
        return max(1, d)
    except Exception:
        return 1


def _hour(ts):
    try:
        return datetime.strptime(str(ts)[:19], '%Y-%m-%d %H:%M:%S').hour
    except Exception:
        return None




def _qty_label(v):
    d = _dec(v)
    if d <= 0:
        return ''
    text = format(d.normalize(), 'f')
    return text.rstrip('0').rstrip('.') if '.' in text else text


def _p90(values):
    """사용이 있었던 날짜의 일별 소모량 90백분위(Nearest-rank)."""
    vals = sorted(float(v) for v in values if float(v) > 0)
    if not vals:
        return 0
    rank = max(1, int(math.ceil(len(vals) * 0.90)))
    return vals[min(len(vals), rank) - 1]


def _ceil_int(v):
    try:
        return int(math.ceil(float(v)))
    except Exception:
        return 0

def _is_syrup(master_row, name=''):
    """시럽제는 ATC 카세트 제작 대상에서 제외한다.

    내부 짧은 상품명만으로 놓칠 수 있어 HIRA 약효정보의 제형(dosage_form)도 같이 본다.
    현재는 사용자가 명확히 제외 요청한 '시럽'만 자동 제외하며 다른 액제는 임의 제외하지 않는다.
    """
    text = ' '.join([
        str(name or ''),
        str((master_row or {}).get('product_name') or ''),
        str((master_row or {}).get('dosage_form') or ''),
    ]).lower()
    return '시럽' in text or 'syrup' in text


class CassetteAnalyzer:
    """PAM-Pro 로그를 장비 배치 정답으로 학습하지 않고 처방 묶음 자체를 분석한다.

    - 현재 카세트 보유 현황만 장비별 최신 로그에서 추정한다.
    - 신규 제작 추천/배치효율은 과거에 어느 ATC로 보냈는지를 점수 근거로 쓰지 않는다.
    - 0.5T/0.25T 등 분할이 포함된 처방은 별도 집계한다.
    """

    def __init__(self, locator, db):
        self.locator = locator
        self.db = db
        self._analysis_cache = {}
        self._inventory_cache = None
        self._inventory_sig = None

    def _log_sig(self):
        logs = self.locator.all_logs()
        if not logs:
            return (0, '', 0, 0), logs
        last = logs[-1]
        try:
            st = last.stat()
            sig = (len(logs), str(last), int(st.st_mtime), int(st.st_size))
        except Exception:
            sig = (len(logs), str(last), 0, 0)
        return sig, logs

    def current_inventory(self, force=False, progress=None):
        """각 코드/장비의 가장 최근 관찰값을 전체 로그에서 구한다.

        마지막 관찰에서 cassette=0이면 해당 장비에는 현재 카세트가 없는 것으로 본다.
        """
        sig, logs = self._log_sig()
        if not force and self._inventory_cache is not None and sig == self._inventory_sig:
            return self._inventory_cache
        latest = {}  # (internal_code, device) -> {cassette, seen, name}
        total_logs = max(1, len(logs))
        for log_i, p in enumerate(logs, 1):
            if progress and (log_i == 1 or log_i == len(logs) or log_i % 10 == 0):
                progress(min(24, int(24 * log_i / total_logs)), '현재 카세트 현황 확인', f'{log_i}/{len(logs)} 로그')
            try:
                raw = p.read_bytes()
                for txt in iter_blocks(raw):
                    o = parse_block(txt)
                    if not o:
                        continue
                    dev = str(o.get('device') or '')
                    if dev not in {'ATDPS1', 'ATDPS2'}:
                        continue
                    seen = str(o.get('transferred_at') or '')
                    meds = {}
                    for g in o.get('groups', []):
                        for m in g.get('meds', []):
                            raw_code = str(m.get('code') or '').strip()
                            if not raw_code:
                                continue
                            code = self.db.resolve_drug_code(raw_code) or raw_code
                            item = meds.setdefault(code, {'cassette': str(m.get('cassette') or ''), 'name': m.get('name','')})
                            # D행의 카세트 값은 그룹마다 동일하므로 비어있지 않은 값을 우선
                            if str(m.get('cassette') or '').strip():
                                item['cassette'] = str(m.get('cassette') or '').strip()
                    for code, item in meds.items():
                        key = (code, dev)
                        prev = latest.get(key)
                        if prev is None or seen >= prev['seen']:
                            latest[key] = {'cassette': item['cassette'], 'seen': seen, 'name': item['name']}
            except Exception:
                continue
        # 같은 장비에서 동일 카세트 번호가 과거 다른 약에 재사용됐을 수 있다.
        # 슬롯번호별 가장 최근 품목만 현재 소유자로 인정한다.
        slot_owner = {}
        for (code, dev), row in latest.items():
            cas = str(row.get('cassette') or '').strip()
            if cas in {'', '0'}:
                continue
            skey = (dev, cas)
            prev = slot_owner.get(skey)
            if prev is None or row.get('seen','') >= prev[1].get('seen',''):
                slot_owner[skey] = (code, row)
        valid = {(code, dev) for (dev, cas), (code, row) in slot_owner.items()}
        inv = defaultdict(dict)
        for (code, dev), row in latest.items():
            rr = dict(row)
            if str(rr.get('cassette') or '').strip() not in {'','0'} and (code, dev) not in valid:
                rr['cassette'] = '0'
            inv[code][dev] = rr
        self._inventory_cache = dict(inv)
        self._inventory_sig = sig
        return self._inventory_cache

    def _master_map(self):
        rows = self.db.drug_master_list(q='', include_inactive=True)
        out = {}
        by_ing = defaultdict(list)
        for r in rows:
            code = r.get('code','')
            if not code:
                continue
            out[code] = r
            ing = str(r.get('main_ingredient_code') or '').strip()
            if ing:
                by_ing[ing].append(r)
        return out, by_ing

    def analyze(self, start_date, end_date, force=False, progress=None):
        key = (str(start_date), str(end_date))
        if not force and key in self._analysis_cache:
            return self._analysis_cache[key]
        if progress:
            progress(1, '분석 준비', '로그 목록 확인 중')
        logs = self.locator.logs_between(start_date, end_date)
        inventory = self.current_inventory(force=False, progress=progress)
        if progress:
            progress(25, '기간 로그 분석', f'{len(logs)}개 로그 파일')
        master, by_ing = self._master_map()

        stats = defaultdict(lambda: {
            'rx_count': 0, 'benefit_rx': 0, 'split_rx': 0,
            'total_tablets': 0.0, 'sts_tablets': 0.0,
            'days_seen': set(), 'hours': Counter(), 'name': '',
            # 실제 조제일(ATC 전송일)별 준비량. 처방일수 전체를 그날 조제하므로 ndays를 곱한다.
            # daily_whole: 카세트에서 꺼낼 수 있는 온전한 정제 수량
            # daily_split: 0.5T/0.25T/0.33T 등 미리 준비할 분할 조각 개수
            'daily_whole': defaultdict(Decimal),
            'daily_split': defaultdict(lambda: defaultdict(int)),
        })
        pair = defaultdict(Counter)
        orders = []
        total_orders = 0
        hourly_orders = Counter()

        total_period_logs = max(1, len(logs))
        for log_i, p in enumerate(logs, 1):
            if progress and (log_i == 1 or log_i == len(logs) or log_i % 5 == 0):
                progress(25 + min(50, int(50 * log_i / total_period_logs)), '기간 로그 분석', f'{log_i}/{len(logs)} 로그 · 처방 {total_orders:,}건')
            try:
                raw = p.read_bytes()
                for txt in iter_blocks(raw):
                    o = parse_block(txt)
                    if not o:
                        continue
                    total_orders += 1
                    seen = str(o.get('transferred_at') or '')
                    dstr = seen[:10]
                    hr = _hour(seen)
                    if hr is not None:
                        hourly_orders[hr] += 1
                    ndays = _days(o.get('days'))
                    meds = {}
                    for g in o.get('groups', []):
                        for m in g.get('meds', []):
                            raw_code = str(m.get('code') or '').strip()
                            if not raw_code:
                                continue
                            code = self.db.resolve_drug_code(raw_code) or raw_code
                            rec = meds.setdefault(code, {
                                'code': code, 'name': m.get('name',''), 'cassette': str(m.get('cassette') or ''),
                                'qtys': [], 'daily_qty': Decimal('0')
                            })
                            q = _dec(m.get('qty'))
                            if q > 0:
                                rec['qtys'].append(q)
                                rec['daily_qty'] += q
                            if str(m.get('cassette') or '').strip():
                                rec['cassette'] = str(m.get('cassette') or '').strip()
                    if not meds:
                        continue
                    codes = sorted(meds.keys())
                    for i, a in enumerate(codes):
                        for b in codes[i+1:]:
                            pair[a][b] += 1
                            pair[b][a] += 1
                    order_rec = {'codes': codes, 'seen': seen, 'hour': hr}
                    orders.append(order_rec)
                    for code, rec in meds.items():
                        s = stats[code]
                        s['rx_count'] += 1
                        s['name'] = rec['name'] or s['name']
                        if dstr:
                            s['days_seen'].add(dstr)
                        if hr is not None:
                            s['hours'][hr] += 1
                        total_t = float(rec['daily_qty'] * ndays)
                        s['total_tablets'] += total_t
                        # 하루 조제업무 기준 준비량을 계산한다. 예: 30일분 1T bid는 그날 60알 소모.
                        # 1.5T는 온전한 1T + 0.5T 조각 1개로 나누어 집계한다.
                        if dstr:
                            for q in rec['qtys']:
                                whole = int(q // 1)
                                frac = q - Decimal(whole)
                                if whole > 0:
                                    s['daily_whole'][dstr] += Decimal(whole * ndays)
                                if frac > 0:
                                    fkey = _qty_label(frac)
                                    if fkey:
                                        s['daily_split'][fkey][dstr] += ndays
                        cass = str(rec['cassette'] or '').strip()
                        is_sts = (not cass or cass == '0')
                        integer_only = bool(rec['qtys']) and all(q == q.to_integral() for q in rec['qtys'])
                        if is_sts:
                            s['sts_tablets'] += total_t
                            if integer_only:
                                s['benefit_rx'] += 1
                            else:
                                s['split_rx'] += 1
            except Exception:
                continue

        if progress:
            progress(78, '처방 묶음 계산', f'처방 {total_orders:,}건 · 약품 {len(stats):,}종')

        # 현재 장비별 카세트 세트. 과거 장비 선택은 분석점수에 쓰지 않고 현재 물리 배치로만 사용한다.
        inv1 = {c for c,v in inventory.items() if str(v.get('ATDPS1',{}).get('cassette') or '').strip() not in {'','0'}}
        inv2 = {c for c,v in inventory.items() if str(v.get('ATDPS2',{}).get('cassette') or '').strip() not in {'','0'}}
        # 분석기간에 한 번도 나오지 않은 현재 카세트도 시뮬레이터에서 보이고 제거/이동할 수 있어야 한다.
        for c in (inv1 | inv2):
            _ = stats[c]

        # 각 약을 1/2호기에 둔다고 가정했을 때 처방 내 카세트 완결도 평균
        contain_orders = defaultdict(list)
        for idx, o in enumerate(orders):
            for c in o['codes']:
                contain_orders[c].append(idx)

        rows = []
        stat_items = list(stats.items())
        total_stats = max(1, len(stat_items))
        for row_i, (code, s) in enumerate(stat_items, 1):
            if progress and (row_i == 1 or row_i == len(stat_items) or row_i % 50 == 0):
                progress(80 + min(17, int(17 * row_i / total_stats)), '추천 점수 계산', f'{row_i}/{len(stat_items)} 약품')
            master_row = master.get(code)
            rmaster = master_row or {}
            in_drug_db = bool(master_row)
            name = rmaster.get('product_name') or s['name'] or code
            rx_idxs = contain_orders.get(code, [])
            eff1_sum = eff2_sum = 0.0
            for oi in rx_idxs:
                ocodes = orders[oi]['codes']
                n = max(1, len(ocodes))
                c1 = sum(1 for x in ocodes if x in inv1 or x == code)
                c2 = sum(1 for x in ocodes if x in inv2 or x == code)
                eff1_sum += c1 / n
                eff2_sum += c2 / n
            eff1 = round(100 * eff1_sum / len(rx_idxs), 1) if rx_idxs else 0.0
            eff2 = round(100 * eff2_sum / len(rx_idxs), 1) if rx_idxs else 0.0
            d1 = code in inv1
            d2 = code in inv2
            top_pairs = []
            for other, cnt in pair.get(code, Counter()).most_common(4):
                om = master.get(other) or {}
                top_pairs.append({'code': self.db.display_drug_code(other) or other,
                                  'name': om.get('product_name') or stats.get(other,{}).get('name') or other,
                                  'count': cnt})
            ing = str(rmaster.get('main_ingredient_code') or '').strip()
            related = []
            if ing:
                for rr in by_ing.get(ing, []):
                    if rr.get('code') == code:
                        continue
                    related.append({'code': rr.get('external_code') or rr.get('code'), 'name': rr.get('product_name',''),
                                    'company': rr.get('company','')})
            # 신규제작 우선순위: 두 장비 모두 없음 + 정수량 STS + 카세트 제작 가능 제형.
            # 수동 작업 횟수(benefit_rx)를 가장 크게 보고, 꾸준히 사용된 날짜와 총 알수를 보조한다.
            syrup = _is_syrup(rmaster, name)
            cassette_eligible = not syrup
            excluded_reason = '시럽제' if syrup else ''
            new_candidate = (cassette_eligible and not d1 and not d2 and s['benefit_rx'] > 0)
            score = s['benefit_rx'] * 100 + len(s['days_seen']) * 5 + math.log1p(max(0.0, s['sts_tablets']))
            # 중복은 현재 한쪽만 있고 양쪽 처방 친화도가 모두 높은 경우에만 '검토' 표시
            duplicate_hint = bool(d1 ^ d2) and s['rx_count'] >= 10 and min(eff1, eff2) >= 60
            if d1 and d2:
                current = 'both'
            elif d1:
                current = '1'
            elif d2:
                current = '2'
            else:
                current = 'none'
            if new_candidate:
                recommended = '1' if eff1 >= eff2 else '2'
            elif duplicate_hint and min(eff1, eff2) >= 75:
                recommended = 'both'
            else:
                # 현재 배치를 기본으로 유지하되, 없는 약은 더 높은 쪽을 참고 추천
                recommended = current if current != 'none' else ('1' if eff1 >= eff2 else '2')

            # '하루를 무난하게'의 기준은 해당 수량을 실제 사용한 날짜들의 P90으로 둔다.
            # 즉 과거 사용일 10일 중 대략 9일을 커버하는 수량이며, 최대값도 함께 보여준다.
            whole_vals = list(s['daily_whole'].values())
            whole_total = sum((Decimal(str(v)) for v in whole_vals), Decimal('0'))
            whole_days = len([v for v in whole_vals if v > 0])
            whole_avg = float(whole_total / whole_days) if whole_days else 0.0
            whole_p90 = _ceil_int(_p90(whole_vals))
            whole_max = _ceil_int(max(whole_vals)) if whole_vals else 0
            split_prep = []
            split_recommended_total = 0
            for frac_key, by_day in sorted(s['daily_split'].items(), key=lambda x: _dec(x[0])):
                vals = [int(v) for v in by_day.values() if int(v) > 0]
                if not vals:
                    continue
                rec_pieces = _ceil_int(_p90(vals))
                split_recommended_total += rec_pieces
                split_prep.append({
                    'dose': frac_key,
                    'use_days': len(vals),
                    'avg_pieces': round(sum(vals) / len(vals), 1),
                    'recommended_pieces': rec_pieces,
                    'max_pieces': max(vals),
                    'total_pieces': sum(vals),
                })
            rows.append({
                'code': code,
                'display_code': self.db.display_drug_code(code) or code,
                'name': name,
                'in_drug_db': in_drug_db,
                'drug_db_candidate': not in_drug_db,
                'company': rmaster.get('company',''),
                'ingredient': rmaster.get('ingredient_name',''),
                'main_ingredient_code': ing,
                'rx_count': s['rx_count'],
                'benefit_rx': s['benefit_rx'],
                'split_rx': s['split_rx'],
                'total_tablets': round(s['total_tablets'], 2),
                'sts_tablets': round(s['sts_tablets'], 2),
                'days_seen': len(s['days_seen']),
                'whole_use_days': whole_days,
                'whole_daily_avg': round(whole_avg, 1),
                'whole_daily_p90': whole_p90,
                'whole_daily_max': whole_max,
                'split_prep': split_prep,
                'split_recommended_total': split_recommended_total,
                'device1': d1, 'device2': d2,
                'cassette1': str(inventory.get(code,{}).get('ATDPS1',{}).get('cassette') or ''),
                'cassette2': str(inventory.get(code,{}).get('ATDPS2',{}).get('cassette') or ''),
                'eff1': eff1, 'eff2': eff2,
                'new_candidate': new_candidate,
                'cassette_eligible': cassette_eligible,
                'excluded_reason': excluded_reason,
                'dosage_form': rmaster.get('dosage_form',''),
                'duplicate_hint': duplicate_hint,
                'score': round(score, 2),
                'current_assignment': current,
                'recommended_assignment': recommended,
                'top_pairs': top_pairs,
                'same_ingredient_candidates': related[:8],
            })

        rows.sort(key=lambda x: (x['new_candidate'], x['score'], x['rx_count']), reverse=True)
        new_rows = [r for r in rows if r['new_candidate']]
        unregistered_rows = sorted(
            [r for r in rows if not r.get('in_drug_db')],
            key=lambda r: (r.get('rx_count', 0), r.get('days_seen', 0), r.get('name', '')),
            reverse=True,
        )
        # 추천 순위는 UI에서 다른 헤더로 정렬하더라도 유지되는 고정 순위다.
        # 수동 STS 작업횟수를 최우선으로 한 score 내림차순 기준.
        for rank, r in enumerate(new_rows, 1):
            r['recommend_rank'] = rank
        dup_rows = sorted([r for r in rows if r['duplicate_hint']], key=lambda x:(min(x['eff1'],x['eff2']),x['rx_count']), reverse=True)
        for rank, r in enumerate(dup_rows, 1):
            r['duplicate_rank'] = rank
        result = {
            'status': 'ok', 'start': str(start_date), 'end': str(end_date), 'logs': len(logs),
            'orders': total_orders,
            'inventory': {'device1': len(inv1), 'device2': len(inv2)},
            'hourly_orders': [{'hour': h, 'orders': hourly_orders.get(h,0)} for h in range(24)],
            'rows': rows,
            'new_candidates': new_rows,
            'unregistered_drugs': unregistered_rows,
            'duplicate_candidates': dup_rows,
            'stock_rows': sorted(rows, key=lambda r: (r.get('whole_daily_p90', 0), r.get('split_recommended_total', 0), r.get('rx_count', 0)), reverse=True),
            'excluded_syrup_count': sum(1 for r in rows if r.get('excluded_reason') == '시럽제'),
            'stock_method': 'P90',
            'note': '과거에 처방을 1·2호기 중 어디로 보냈는지는 추천점수에 사용하지 않습니다. 현재 카세트 배치는 시뮬레이터의 출발점/잠금 제약으로만 사용합니다. 동일 주성분코드는 참고 후보만 표시하며 자동 통합하지 않습니다. 시럽제는 신규 카세트 후보에서 제외합니다. 1일 권장 준비량은 실제 사용일의 일별 소모량 P90(약 90%의 사용일을 커버)을 올림하여 계산합니다.'
        }
        # 시뮬레이션에 재사용할 내부자료는 외부 응답에 노출하지 않고 캐시에 별도 보관
        if progress:
            progress(100, '분석 완료', f'신규 카세트 후보 {len(new_rows):,}종 · 약 DB 미등록 {len(unregistered_rows):,}종')
        self._analysis_cache[key] = result
        self._analysis_cache[(key, '_orders')] = orders
        self._analysis_cache[(key, '_inv')] = {'1': inv1, '2': inv2}
        return result

    def invalidate_cache(self):
        self._analysis_cache.clear()
        self._inventory_cache = None
        self._inventory_sig = None

    def simulate(self, start_date, end_date, assignments=None):
        data = self.analyze(start_date, end_date)
        key = (str(start_date), str(end_date))
        orders = self._analysis_cache.get((key, '_orders'), [])
        inv = self._analysis_cache.get((key, '_inv'), {'1': set(), '2': set()})
        set1, set2 = set(inv['1']), set(inv['2'])
        assignments = assignments or {}
        # 전달된 코드는 표시코드일 수도 있으므로 내부코드로 정규화
        eligible = {r.get('code'): bool(r.get('cassette_eligible', True)) for r in data.get('rows', [])}
        normalized = {}
        for c, a in assignments.items():
            internal = self.db.resolve_drug_code(c) or c
            # 시럽 등 제작불가 제형을 가상 카세트로 배치하지 않는다.
            if str(a) in {'1','2','both'} and not eligible.get(internal, True):
                continue
            normalized[internal] = str(a)
        for code, a in normalized.items():
            set1.discard(code); set2.discard(code)
            if a in {'1','both'}: set1.add(code)
            if a in {'2','both'}: set2.add(code)

        complete = 0
        total_missing_items = 0
        load1 = Counter(); load2 = Counter(); routed1 = routed2 = 0
        sum_completion = 0.0
        for o in orders:
            codes = o['codes']; n = max(1, len(codes))
            c1 = sum(1 for c in codes if c in set1)
            c2 = sum(1 for c in codes if c in set2)
            # 한 처방을 가능하면 한 장비로 몰아준다는 가정
            if c1 >= c2:
                best = c1; routed1 += 1
                if o.get('hour') is not None: load1[o['hour']] += 1
            else:
                best = c2; routed2 += 1
                if o.get('hour') is not None: load2[o['hour']] += 1
            if best == n: complete += 1
            total_missing_items += n - best
            sum_completion += best / n
        norders = max(1, len(orders))
        return {
            'status': 'ok',
            'slots1': len(set1), 'slots2': len(set2),
            'orders': len(orders),
            'complete_orders': complete,
            'complete_rate': round(100*complete/norders,1),
            'avg_completion': round(100*sum_completion/norders,1),
            'expected_sts_items': int(total_missing_items),
            'routed1': routed1, 'routed2': routed2,
            'hourly1': [{'hour':h,'orders':load1.get(h,0)} for h in range(24)],
            'hourly2': [{'hour':h,'orders':load2.get(h,0)} for h in range(24)],
        }
