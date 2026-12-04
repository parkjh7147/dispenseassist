import re

# 약품의 사용자/로그 식별코드. 급여 EDI는 9자리 숫자지만 비급여는 병원/약국 내부코드가
# 문자·숫자 혼합일 수 있으므로 DB 키 입력 단계에서는 둘 다 허용한다.
_ALLOWED = re.compile(r'^[0-9A-Za-z가-힣._-]{1,64}$')


def normalize_drug_code(value, *, strict=False):
    s = str(value or '').strip()
    if re.fullmatch(r'\d+\.0+', s):
        s = s.split('.')[0]
    # Excel/직접입력에서 실수로 들어간 공백은 식별코드에서 제거한다.
    s = re.sub(r'\s+', '', s).upper()
    if not s:
        return ''
    if not _ALLOWED.fullmatch(s):
        if strict:
            raise ValueError('식별코드는 한글/영문/숫자와 . _ - 만 사용할 수 있습니다. (최대 64자)')
        return ''
    return s


def normalize_edi_code(value):
    s = str(value or '').strip()
    if re.fullmatch(r'\d+\.0+', s):
        s = s.split('.')[0]
    return s if re.fullmatch(r'\d{9}', s) else ''


def is_edi_code(value):
    return bool(normalize_edi_code(value))
