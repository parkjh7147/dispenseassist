SERVICE_NAME = 'HIRA 의약품성분약효'
URL = 'https://apis.data.go.kr/B551182/msupCmpnMeftInfoService/getMajorCmpnNmCdList'


def first(item, *keys):
    for k in keys:
        v = (item or {}).get(k)
        if v not in (None, ''):
            return str(v).strip()
    return ''


def by_main_code(client, main_code):
    mc = str(main_code or '').strip()
    if not mc:
        return []
    return client.xml_items(SERVICE_NAME, URL, {'gnlNmCd':mc, 'pageNo':1, 'numOfRows':100}, key_name='ServiceKey')


def summarize(rows):
    names=[]; codes=[]; forms=[]; routes=[]; strengths=[]
    for r in rows or []:
        vals = [
            (first(r,'divNm'), names),
            (first(r,'meftDivNo'), codes),
            (first(r,'fomnTpNm'), forms),
            (first(r,'injcPthNm'), routes),
        ]
        for v, dst in vals:
            if v and v not in dst: dst.append(v)
        qty = first(r,'iqtyTxt','IQTY_TXT'); unit = first(r,'unit','UNIT')
        if qty:
            st = (qty + (f' {unit}' if unit else '')).strip()
            if st and st not in strengths: strengths.append(st)
    return {
        'drug_effect_name':' / '.join(names),
        'drug_effect_code':' / '.join(codes),
        'dosage_form':' / '.join(forms),
        'administration_route':' / '.join(routes),
        '_strengths': strengths,
    }


def test(client):
    # 권한/통신 진단용. 존재 여부와 무관하게 정상 API 응답이면 성공으로 본다.
    client.xml_items(SERVICE_NAME, URL, {'pageNo':1, 'numOfRows':1}, key_name='ServiceKey')
    return True
