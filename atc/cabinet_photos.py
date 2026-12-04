import re
import shutil
import time
from pathlib import Path


class CabinetPhotoManager:
    """약장 전체사진 파일은 폴더에, 위치별 좌표는 drug_locations.db에 저장한다."""
    ALLOWED = {'.jpg', '.jpeg', '.png', '.webp'}

    def __init__(self, base_dir, cfg, db):
        self.base_dir = Path(base_dir)
        self.cfg = cfg
        self.db = db
        self.photo_dir = (self.base_dir / str(cfg.get('cabinet_image_directory', 'cabinet_images'))).resolve()
        self.photo_dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _safe_stem(text):
        s = re.sub(r'[^0-9A-Za-z가-힣._-]+', '_', str(text or '').strip()).strip('._')
        return s[:60] or '약장'

    def import_photo(self, source, title=''):
        src = Path(source)
        if not src.is_file():
            raise FileNotFoundError('선택한 사진 파일이 없습니다.')
        ext = src.suffix.lower()
        if ext not in self.ALLOWED:
            raise ValueError('JPG / PNG / WEBP 사진만 사용할 수 있습니다.')
        title = str(title or src.stem).strip() or src.stem
        stamp = time.strftime('%Y%m%d_%H%M%S')
        base = f'{stamp}_{self._safe_stem(title)}'
        dst = self.photo_dir / f'{base}{ext}'
        n = 2
        while dst.exists():
            dst = self.photo_dir / f'{base}_{n}{ext}'; n += 1
        # 휴대폰 세로사진은 EXIF Orientation만 회전정보로 들고 있는 경우가 많다.
        # 가능하면 가져올 때 실제 픽셀 방향으로 정규화해 PC/Tk/브라우저에서 동일하게 보이도록 한다.
        normalized = False
        if ext in {'.jpg', '.jpeg', '.webp'}:
            try:
                from PIL import Image, ImageOps
                with Image.open(src) as im:
                    orientation = int((im.getexif() or {}).get(274, 1) or 1)
                    if orientation != 1:
                        out = ImageOps.exif_transpose(im)
                        save_kw = {}
                        if ext in {'.jpg', '.jpeg'}:
                            if out.mode not in ('RGB', 'L'):
                                out = out.convert('RGB')
                            save_kw = {'quality': 95}
                        elif ext == '.webp':
                            save_kw = {'quality': 95}
                        out.save(dst, **save_kw)
                        normalized = True
            except Exception:
                normalized = False
        if not normalized:
            shutil.copy2(src, dst)
        return self.db.cabinet_photo_add(title, dst.name)

    def rotate_photo(self, photo_id, clockwise=True):
        """약장 사진 자체를 90도 회전하고 연결된 위치영역 좌표도 함께 변환한다."""
        row = self.db.cabinet_photo_get(photo_id)
        p = self.path_for(row) if row else None
        if not p:
            raise FileNotFoundError('선택한 약장 사진 파일이 없습니다.')
        try:
            from PIL import Image
            with Image.open(p) as im:
                # 현재 저장된 실제 픽셀을 정확히 90도 회전한다. 저장 시 EXIF 방향태그는 제거된다.
                out = im.rotate(-90 if clockwise else 90, expand=True)
                ext = p.suffix.lower()
                save_kw = {}
                if ext in {'.jpg', '.jpeg'}:
                    if out.mode not in ('RGB', 'L'):
                        out = out.convert('RGB')
                    save_kw = {'quality': 95}
                elif ext == '.webp':
                    save_kw = {'quality': 95}
                tmp = p.with_name(p.stem + '.__rotate_tmp__' + p.suffix)
                out.save(tmp, **save_kw)
            tmp.replace(p)
        except Exception as e:
            try:
                if 'tmp' in locals() and tmp.exists():
                    tmp.unlink()
            except Exception:
                pass
            raise RuntimeError(f'사진 회전 실패: {e}')
        self.db.rotate_location_regions_for_photo(photo_id, clockwise=clockwise)
        return self.db.cabinet_photo_get(photo_id)

    def path_for(self, photo_or_id):
        row = photo_or_id if isinstance(photo_or_id, dict) else self.db.cabinet_photo_get(photo_or_id)
        if not row:
            return None
        p = self.photo_dir / str(row.get('file_name') or '')
        return p if p.is_file() else None

    def delete_photo(self, photo_id):
        row = self.db.cabinet_photo_get(photo_id)
        p = self.path_for(row) if row else None
        self.db.cabinet_photo_delete(photo_id)
        if p and p.exists():
            try: p.unlink()
            except Exception: pass

    def visual_for_location(self, location):
        row = self.db.location_region_get(location)
        if not row:
            return None
        p = self.path_for(row)
        if not p:
            return None
        out = dict(row)
        out['path'] = str(p)
        out['image_url'] = f"/location-images/{out['photo_id']}"
        return out

    def visuals_for_locations(self, locations):
        out = []
        seen = set()
        for loc in locations or []:
            key = str(loc or '').strip().casefold()
            if not key or key in seen:
                continue
            seen.add(key)
            v = self.visual_for_location(loc)
            if v:
                out.append(v)
        return out
