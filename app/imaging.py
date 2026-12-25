import io
import logging
import os
import threading
import time
import warnings

from PIL import Image, ImageFile, ImageOps

# Усечённые/повреждённые файлы всё равно пытаемся прочитать
ImageFile.LOAD_TRUNCATED_IMAGES = True
# Защита от decompression bomb: допускаем очень большие, но конечные изображения
# (сканы/панорамы), при превышении лимита PIL бросит DecompressionBombError.
Image.MAX_IMAGE_PIXELS = 250_000_000
warnings.simplefilter("ignore", Image.DecompressionBombWarning)
warnings.filterwarnings("ignore", module="PIL.TiffImagePlugin")
warnings.filterwarnings("ignore", message=".*Corrupt EXIF data.*")
warnings.filterwarnings("ignore", message=".*Tag data larger than file.*")
import xml.etree.ElementTree as ET
from pathlib import Path

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif", ".tif", ".tiff"}
VIDEO_EXTS = {".mp4", ".avi", ".mkv", ".mov", ".wmv", ".flv"}
# Библиотека работает только с фото и видео; документы не поддерживаются.
ALL_SUPPORTED_EXTS = IMAGE_EXTS | VIDEO_EXTS

# какие расширения сейчас разрешены для показа (по умолчанию — все)
logger = logging.getLogger(__name__)

_ALLOWED_EXTS_LOCK = threading.RLock()
ALLOWED_EXTS: frozenset[str] = frozenset(ALL_SUPPORTED_EXTS)


def set_allowed_exts(exts):
    global ALLOWED_EXTS
    supported = frozenset(ALL_SUPPORTED_EXTS)
    with _ALLOWED_EXTS_LOCK:
        clean = frozenset(str(e).lower() for e in exts) & supported if exts else supported
        # Пустой выбор (например, в старом INI были только документы) — все
        # поддерживаемые фото/видео; документы отфильтровываются всегда.
        ALLOWED_EXTS = clean or supported


def _allowed_exts() -> frozenset[str]:
    # frozenset заменяется целиком под замком, поэтому копия на каждый
    # вызов is_supported (сотни тысяч файлов при скане) не нужна
    return ALLOWED_EXTS


def is_image(name: str) -> bool:
    return Path(name).suffix.lower() in IMAGE_EXTS

def is_video(name: str) -> bool:
    return Path(name).suffix.lower() in VIDEO_EXTS


def is_supported(name: str) -> bool:
    return Path(name).suffix.lower() in _allowed_exts()


def human_size(n: int) -> str:
    size = float(n)
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if size < 1024 or unit == "ГБ":
            if unit == "Б":
                return f"{int(size)} {unit}"
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} ГБ"


def format_exif_dt(s) -> str:
    if not s:
        return ""
    s = str(s).strip()
    if len(s) >= 16 and s[4] == ":":
        return f"{s[0:4]}-{s[5:7]}-{s[8:10]} {s[11:16]}"
    return s


def mtime_str(ts: int) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


def process_image(path: str, dest: str, max_side: int = 256) -> tuple[int, int, str | None]:
    im: Image.Image
    with Image.open(path) as im:
        w0, h0 = im.size
        exif_dt = None
        orientation = None
        try:
            ex = im.getexif()
            orientation = ex.get(0x0112)
            for tag in (36867, 306):
                v = ex.get(tag)
                if v:
                    exif_dt = str(v)
                    break
        except Exception:
            logger.debug("swallowed exception", exc_info=True)
            pass
        # draft до декодирования: JPEG отдаёт уменьшенную версию (масштаб DCT).
        # Поворот по EXIF — уже к уменьшенному изображению, полное не декодируем.
        im.draft("RGB", (max_side * 2, max_side * 2))
        im = ImageOps.exif_transpose(im)
        w, h = (h0, w0) if orientation in (5, 6, 7, 8) else (w0, h0)
        if im.mode != "RGB":
            im = im.convert("RGB")
        im.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
        # атомарная запись: сбой посередине не оставит битый файл кэша,
        # из-за которого карточка навсегда осталась бы без превью
        os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
        ext = os.path.splitext(dest)[1].lower()
        if ext == ".webp":
            fmt = "WEBP"
            save_kw = {"quality": 80, "method": 4}
        else:
            fmt = "JPEG"
            save_kw = {"quality": 86, "optimize": True}
        tmp = f"{dest}.part.{os.getpid()}.{threading.get_ident()}"
        try:
            im.save(tmp, fmt, **save_kw)
            os.replace(tmp, dest)
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
    return w, h, exif_dt


_FMT = {
    ".jpg": "JPEG",
    ".jpeg": "JPEG",
    ".png": "PNG",
    ".webp": "WEBP",
    ".bmp": "BMP",
    ".gif": "GIF",
    ".tif": "TIFF",
    ".tiff": "TIFF",
}


def _render_edits(
    path: str,
    rotation: float = 0.0,
    flip_h: bool = False,
    flip_v: bool = False,
    crop: tuple[float, float, float, float] | None = None,
):
    """Внутренняя функция: применить правки к изображению, вернуть (im, fmt, src, save_kwargs).

    Оригинал не трогается. Порядок: crop -> rotate -> flip.
    """
    src = Path(path)
    fmt = _FMT.get(src.suffix.lower())
    if fmt is None:
        raise ValueError(f"Unsupported format: {src.suffix}")

    with Image.open(io.BytesIO(src.read_bytes())) as opened:
        opened.load()
        exif_bytes = None
        try:
            ex = opened.getexif()
            if 0x0112 in ex:
                del ex[0x0112]
            exif_bytes = ex.tobytes()
        except Exception:
            logger.debug("swallowed exception", exc_info=True)
            exif_bytes = None
        im = ImageOps.exif_transpose(opened)
        im.load()

    if crop is not None:
        cx, cy, cw, ch = crop
        w, h = im.size
        x0 = max(0, int(round(cx)))
        y0 = max(0, int(round(cy)))
        x1 = min(w, int(round(cx + cw)))
        y1 = min(h, int(round(cy + ch)))
        if x1 - x0 > 0 and y1 - y0 > 0:
            im = im.crop((x0, y0, x1, y1))

    rot = rotation % 360
    if rot:
        if rot % 90 == 0:
            im = im.rotate(-rot, expand=True)
        else:
            im = im.rotate(
                -rot, expand=True, resample=Image.Resampling.BICUBIC, fillcolor=(0, 0, 0)
            )

    if flip_h:
        im = ImageOps.mirror(im)
    if flip_v:
        im = ImageOps.flip(im)

    if fmt == "JPEG" and im.mode not in ("RGB", "L"):
        im = im.convert("RGB")

    save_kwargs: dict = {}
    if exif_bytes and fmt in ("JPEG", "PNG", "WEBP", "TIFF"):
        save_kwargs["exif"] = exif_bytes
    if fmt == "JPEG":
        save_kwargs["quality"] = 95

    return im, fmt, src, save_kwargs


def export_edits(
    path: str,
    rotation: float = 0.0,
    flip_h: bool = False,
    flip_v: bool = False,
    crop: tuple[float, float, float, float] | None = None,
    output_path: str | None = None,
    progress_callback=None,
    cancel_check=None,
) -> tuple[int, int, str]:
    """Non-destructive экспорт правок в НОВЫЙ файл (оригинал не трогается).

    progress_callback(pct) — опциональный колбэк прогресса.
    cancel_check() -> bool — если True, отмена (бросает RuntimeError).
    Возвращает (width, height, output_path).
    """
    if progress_callback:
        progress_callback(10)
    if cancel_check and cancel_check():
        raise RuntimeError("cancelled")
    im, fmt, src, save_kwargs = _render_edits(path, rotation, flip_h, flip_v, crop)

    if output_path is None:
        base = src.with_name(src.stem + "_edited")
        out = base.with_name(base.name + src.suffix)
        n = 2
        while out.exists():  # не перезаписываем предыдущий результат
            out = base.with_name(f"{base.name}-{n}{src.suffix}")
            n += 1
        output_path = str(out)

    out = Path(output_path)
    tmp = out.with_name(out.name + ".pdtmp")
    try:
        if progress_callback:
            progress_callback(40)
        if cancel_check and cancel_check():
            raise RuntimeError("cancelled")
        try:
            im.save(tmp, fmt, **save_kwargs)
        except Exception:
            logger.debug("save with exif failed, retrying plain", exc_info=True)
            im.save(tmp, fmt)
        if cancel_check and cancel_check():
            raise RuntimeError("cancelled")
        os.replace(tmp, out)
        if progress_callback:
            progress_callback(100)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    return im.size[0], im.size[1], str(out)


def apply_edits(
    path: str,
    rotation: float = 0.0,
    flip_h: bool = False,
    flip_v: bool = False,
    crop: tuple[float, float, float, float] | None = None,
    output_path: str | None = None,
    in_place: bool = False,
) -> tuple[int, int, str]:
    """Применить правки.

    По умолчанию (in_place=False) — non-destructive экспорт в новый файл:
    оригинал НЕ перезаписывается. Возвращает (width, height, output_path).

    in_place=True — legacy-режим (перезапись оригинала), deprecated.
    """
    if in_place:
        im, fmt, src, save_kwargs = _render_edits(path, rotation, flip_h, flip_v, crop)
        tmp = src.with_name(src.name + ".pdtmp")
        try:
            try:
                im.save(tmp, fmt, **save_kwargs)
            except Exception:
                logger.debug("save with exif failed, retrying plain", exc_info=True)
                im.save(tmp, fmt)
            os.replace(tmp, src)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
        return im.size[0], im.size[1], str(src)

    return export_edits(path, rotation, flip_h, flip_v, crop, output_path=output_path)


def compress_old_thumbs(thumbs_dir: str, days: int = 30) -> int:
    """Сжать старые JPEG-миниатюры в WebP (T4.9). Возвращает число конвертированных."""
    import time
    from pathlib import Path
    d = Path(thumbs_dir)
    if not d.is_dir():
        return 0
    cutoff = time.time() - days * 24 * 3600
    count = 0
    for fp in d.glob("*.jpg"):
        try:
            if fp.stat().st_mtime >= cutoff:
                continue
            with Image.open(fp) as im:
                im.convert("RGB").save(fp.with_suffix(".webp"), "WEBP", quality=80, method=4)
            fp.unlink()
            count += 1
        except Exception:
            logger.debug("compress failed: %s", fp, exc_info=True)
    return count

def write_xmp_sidecar(
    path: str,
    rotation: float = 0.0,
    flip_h: bool = False,
    flip_v: bool = False,
    crop: tuple[float, float, float, float] | None = None,
) -> str:
    """Записать XMP sidecar рядом с файлом (совместимость с Lightroom/darktable)."""
    src = Path(path)
    sidecar = src.with_suffix(src.suffix + ".xmp")
    rdf = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
    xmp = "http://ns.adobe.com/xap/1.0/"
    tiff = "http://ns.adobe.com/tiff/1.0/"
    # свои поля обязаны быть в пространстве имён: голые flipH/crop
    # внешние XMP-читатели (Lightroom/darktable) игнорируют
    pds = "http://ns.photodesk.org/xmp/1.0/"
    root = ET.Element(f"{{{rdf}}}RDF")
    desc = ET.SubElement(root, f"{{{rdf}}}Description")
    desc.set(f"{{{rdf}}}about", "")
    if rotation:
        # tiff:Orientation — перечисление 1..8, а не градусы. Запись
        # «90» вместо «6» не понимается Lightroom/darktable.
        orientation = {0: 1, 90: 6, 180: 3, 270: 8}.get(int(rotation) % 360)
        if orientation is not None:
            desc.set(f"{{{tiff}}}Orientation", str(orientation))
    if flip_h:
        desc.set(f"{{{pds}}}flipH", "true")
    if flip_v:
        desc.set(f"{{{pds}}}flipV", "true")
    if crop is not None:
        cx, cy, cw, ch = crop
        desc.set(f"{{{pds}}}crop", f"{cx},{cy},{cw},{ch}")
    tree = ET.ElementTree(root)
    ET.register_namespace("rdf", rdf)
    ET.register_namespace("xmp", xmp)
    ET.register_namespace("tiff", tiff)
    ET.register_namespace("pds", pds)
    tmp = sidecar.with_name(sidecar.name + ".pdtmp")
    try:
        tree.write(tmp, encoding="utf-8", xml_declaration=True)
        os.replace(tmp, sidecar)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    return str(sidecar)
