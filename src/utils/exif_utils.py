"""Extração leve e cacheada de metadados EXIF essenciais (Date Taken e GPS)."""

from __future__ import annotations

import ctypes
import os
import ntpath
import stat
import sys
from datetime import datetime
from functools import lru_cache
from PIL import Image, ExifTags

PHOTO_EXIF_EXTENSIONS = {
    '.jpg', '.jpeg', '.png', '.webp', '.tiff', '.tif',
    '.heic', '.heif', '.arw', '.cr2', '.nef', '.dng', '.raf', '.orf', '.srw', '.pef',
}

FILE_ATTRIBUTE_OFFLINE = 0x1000
FILE_ATTRIBUTE_RECALL_ON_OPEN = 0x40000
FILE_ATTRIBUTE_PINNED = 0x80000
FILE_ATTRIBUTE_UNPINNED = 0x100000
FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS = 0x400000
_UNAVAILABLE_ATTR_MASK = (
    FILE_ATTRIBUTE_OFFLINE
    | FILE_ATTRIBUTE_RECALL_ON_OPEN
    | FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS
)
_VIRTUAL_VOLUME_LABEL_TOKENS = ('google drive', 'googledrive')
_VIRTUAL_VOLUME_DRIVER_TOKENS = ('googledrive', 'drivefs', 'dokan', 'winfsp', 'cbfs')

_HEIF_REGISTERED = False


@lru_cache(maxsize=64)
def inspect_drive_volume(drive_letter: str) -> tuple[bool, str, str, str]:
    """Retorna (ok, volume_label, fs_name, dos_device) para uma letra no Windows, sem abrir arquivos."""
    drv = (drive_letter or '').strip().rstrip('\\/').upper()
    if sys.platform != 'win32' or len(drv) != 2 or drv[1] != ':':
        return False, '', '', ''
    try:
        k32 = ctypes.windll.kernel32
        vol = ctypes.create_unicode_buffer(261)
        fs = ctypes.create_unicode_buffer(261)
        ok_vol = bool(k32.GetVolumeInformationW(drv + '\\', vol, 261, None, None, None, fs, 261))
        label = vol.value if ok_vol else ''
        fs_name = fs.value if ok_vol else ''
        dos = ctypes.create_unicode_buffer(1024)
        n = k32.QueryDosDeviceW(drv, dos, 1024)
        dos_dev = dos.value if n else ''
        identified = bool((ok_vol and fs_name) or dos_dev)
        return identified, label, fs_name, dos_dev
    except Exception:
        return False, '', '', ''


def is_google_drive_virtual_volume(drive_letter: str) -> bool:
    """Detecta volumes virtuais de stream do Google Drive Desktop (ex.: G:, L:, O:)."""
    drv = (drive_letter or '').strip().rstrip('\\/').upper()
    if not drv:
        return False
    if drv == 'O:':
        return True
    identified, label, fs_name, dos_dev = inspect_drive_volume(drv)
    if not identified:
        return False
    label_low = (label or '').casefold()
    driver_low = f'{fs_name or ""} {dos_dev or ""}'.casefold()
    if any(tok in label_low for tok in _VIRTUAL_VOLUME_LABEL_TOKENS):
        return True
    if any(tok in driver_low for tok in _VIRTUAL_VOLUME_DRIVER_TOKENS):
        return True
    return False


def win_long_path(file_path: str | None) -> str:
    """Adiciona prefixo extended-length (\\\\?\\) no Windows apenas para caminhos >= 248 chars."""
    raw = str(file_path or '')
    if not raw or sys.platform != 'win32':
        return raw
    if raw.startswith('\\\\?\\') or len(raw) < 248:
        return raw
    abs_p = ntpath.abspath(raw)
    if abs_p.startswith('\\\\?\\'):
        return abs_p
    if abs_p.startswith('\\\\'):
        return '\\\\?\\UNC\\' + abs_p[2:]
    return '\\\\?\\' + abs_p


def strip_win_long_path_prefix(file_path: str | None) -> str:
    """Remove prefixo extended-length (\\\\?\\ ou \\\\?\\UNC\\) para normalizacao de chave."""
    raw = str(file_path or '')
    if raw.startswith('\\\\?\\UNC\\'):
        return '\\\\' + raw[8:]
    if raw.startswith('\\\\?\\'):
        return raw[4:]
    return raw


class WalkCancelledError(RuntimeError):
    """Cancelamento explicito da varredura de diretorios (impede tratar arvore parcial como completa)."""


def walk_long_path(top_dir: str, *, cancel_check=None, onerror=None, raise_on_cancel: bool = True):
    """Percorre diretorios recursivamente suportando caminhos >260 chars no Windows (MAX_PATH).

    Usa somente ``os.scandir(win_long_path(...))`` (nunca abre arquivos originais) e
    devolve ``(clean_root, dir_names, file_names)`` com caminhos limpos (sem prefixo ``\\\\?\\``).
    Modificacoes in-place em ``dir_names`` (ex.: ``dir_names[:] = []``) podam a descida.

    - Se ``cancel_check()`` retornar True e ``raise_on_cancel=True`` (padrao), lanca
      ``WalkCancelledError`` para evitar que chamadores tratem uma varredura parcial como concluida.
    - Se ocorrer ``OSError`` na leitura de um diretorio, invoca ``onerror(clean_dir, exc)`` quando fornecido.
    """
    if not top_dir:
        return
    clean_top = strip_win_long_path_prefix(ntpath.normpath(str(top_dir)))
    stack = [clean_top]
    while stack:
        if cancel_check and cancel_check():
            if raise_on_cancel:
                raise WalkCancelledError('Varredura de diretorios cancelada pelo usuario.')
            return
        cur_clean = stack.pop()
        scan_target = win_long_path(cur_clean)
        dir_names: list[str] = []
        file_names: list[str] = []
        try:
            with os.scandir(scan_target) as it:
                for entry in it:
                    if cancel_check and cancel_check():
                        if raise_on_cancel:
                            raise WalkCancelledError('Varredura de diretorios cancelada pelo usuario.')
                        return
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            dir_names.append(entry.name)
                        elif entry.is_file(follow_symlinks=False):
                            file_names.append(entry.name)
                    except OSError as entry_exc:
                        if onerror is not None:
                            onerror(os.path.join(cur_clean, entry.name), entry_exc)
                        continue
        except OSError as dir_exc:
            if onerror is not None:
                onerror(cur_clean, dir_exc)
            continue
        dir_names.sort(key=str.casefold)
        file_names.sort(key=str.casefold)
        yield cur_clean, dir_names, file_names
        for dname in reversed(dir_names):
            stack.append(os.path.join(cur_clean, dname))


def _compressed_disk_size_windows(file_path: str) -> int | None:
    if sys.platform != 'win32':
        return None
    try:
        k32 = ctypes.windll.kernel32
        high = ctypes.c_ulong(0)
        low = k32.GetCompressedFileSizeW(win_long_path(file_path), ctypes.byref(high))
        if low == 0xFFFFFFFF and ctypes.GetLastError() != 0:
            return None
        return (int(high.value) << 32) + int(low)
    except Exception:
        return None


def classify_media_residency(file_path: str | None) -> tuple[str, str]:
    """Classifica residencia local sem abrir nem hidratar placeholders do Windows.

    Retorna ``(state, reason)``, distinguindo explicitamente:
      - ``'resident'``     : arquivo regular confirmado localmente em volume nao-virtual (ou PINNED).
      - ``'non_resident'`` : placeholder somente-online ou volume virtual do Google Drive Desktop.
      - ``'unknown'``      : nao foi possivel confirmar residencia (ex.: falha na consulta de volume).
    """
    if not file_path:
        return 'unknown', 'empty_path'
    clean_path = strip_win_long_path_prefix(file_path)
    if clean_path.startswith('\\\\'):
        return 'unknown', 'unc_network_path'
    drive_letter = ntpath.splitdrive(clean_path)[0].upper()
    if drive_letter == 'O:':
        return 'non_resident', 'virtual_drive_O'
    stat_target = win_long_path(clean_path)
    try:
        info = os.stat(stat_target)
    except OSError:
        return 'unknown', 'stat_failed'
    if not stat.S_ISREG(info.st_mode):
        return 'unknown', 'not_regular_file'

    attrs = int(getattr(info, 'st_file_attributes', 0) or 0)
    if attrs & _UNAVAILABLE_ATTR_MASK:
        return 'non_resident', 'online_only_attr'

    if (attrs & FILE_ATTRIBUTE_UNPINNED) and info.st_size > 0:
        disk_size = _compressed_disk_size_windows(stat_target)
        if disk_size is None:
            return 'unknown', 'unpinned_disk_size_unknown'
        if disk_size == 0:
            return 'non_resident', 'unpinned_zero_disk_footprint'

    if sys.platform == 'win32' and drive_letter:
        identified, label, fs_name, dos_dev = inspect_drive_volume(drive_letter)
        if not identified:
            # Fail-closed: se nao conseguimos identificar o volume no Windows, nunca assumir residente!
            return 'unknown', 'volume_inspection_failed'
        label_low = (label or '').casefold()
        driver_low = f'{fs_name or ""} {dos_dev or ""}'.casefold()
        is_virtual = (
            any(tok in label_low for tok in _VIRTUAL_VOLUME_LABEL_TOKENS)
            or any(tok in driver_low for tok in _VIRTUAL_VOLUME_DRIVER_TOKENS)
        )
        if is_virtual and not (attrs & FILE_ATTRIBUTE_PINNED):
            return 'non_resident', 'google_drive_virtual_volume'

    return 'resident', 'resident'


def inspect_media_residency(file_path: str | None) -> tuple[bool, str]:
    """Compatibilidade: retorna ``(is_confirmed_resident, reason)`` (fail-closed em 'unknown')."""
    state, reason = classify_media_residency(file_path)
    return (state == 'resident'), reason


def media_is_resident(file_path: str | None) -> bool:
    """Consulta atributos, sem abrir/hidratar placeholders do Windows.

    Deve ser chamado fora da thread da interface: até stat pode aguardar rede.
    """
    resident, _reason = inspect_media_residency(file_path)
    return resident


def _ensure_heif_registered():
    global _HEIF_REGISTERED
    if _HEIF_REGISTERED:
        return
    try:
        import pillow_heif
        pillow_heif.register_heif_opener()
    except Exception:
        pass
    _HEIF_REGISTERED = True


def _rational_to_float(value) -> float | None:
    try:
        if isinstance(value, tuple) and len(value) == 2:
            num, den = value
            if not den:
                return None
            return float(num) / float(den)
        return float(value)
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def _dms_to_decimal(dms, ref: str) -> float | None:
    if not dms or len(dms) != 3:
        return None
    deg = _rational_to_float(dms[0])
    minutes = _rational_to_float(dms[1])
    seconds = _rational_to_float(dms[2])
    if deg is None or minutes is None or seconds is None:
        return None
    # Verificar NaN
    if deg != deg or minutes != minutes or seconds != seconds:
        return None
    decimal = abs(deg) + abs(minutes) / 60.0 + abs(seconds) / 3600.0
    if isinstance(ref, bytes):
        ref = ref.decode('ascii', errors='ignore')
    ref_str = str(ref or '').strip().upper()
    if ref_str in ('S', 'W'):
        decimal = -decimal
    return decimal


def _format_exif_datetime(raw_value) -> str | None:
    if raw_value is None:
        return None
    if isinstance(raw_value, bytes):
        raw_value = raw_value.decode('utf-8', errors='ignore')
    text = str(raw_value).strip().rstrip('\x00').strip()
    if not text or text.startswith('0000:00:00'):
        return None
    for fmt in ('%Y:%m:%d %H:%M:%S', '%Y-%m-%d %H:%M:%S', '%Y:%m:%d'):
        try:
            dt = datetime.strptime(text[:19], fmt)
            return dt.strftime('%d/%m/%Y %H:%M:%S' if '%H' in fmt else '%d/%m/%Y')
        except ValueError:
            continue
    return text


@lru_cache(maxsize=512)
def _extract_exif_cached(norm_path: str, file_size: int, mtime_ns: int) -> tuple[str | None, str | None]:
    ext = os.path.splitext(norm_path)[1].lower()
    if ext in ('.heic', '.heif'):
        _ensure_heif_registered()

    try:
        with Image.open(norm_path) as img:
            exif = img.getexif()
            if not exif:
                return None, None

            # Date Taken: prioridade ExifIFD DateTimeOriginal (36867) -> DateTimeDigitized (36868) -> DateTime (306)
            exif_ifd = exif.get_ifd(0x8769) if hasattr(exif, 'get_ifd') else {}
            raw_date = (
                (exif_ifd.get(36867) if exif_ifd else None)
                or (exif_ifd.get(36868) if exif_ifd else None)
                or exif.get(306)
            )
            date_taken = _format_exif_datetime(raw_date)

            # GPS: GPSInfo IFD (0x8825)
            gps_text = None
            gps_raw = exif.get_ifd(0x8825) if hasattr(exif, 'get_ifd') else None
            if gps_raw:
                gps_named = {
                    ExifTags.GPSTAGS.get(k, k): v for k, v in gps_raw.items()
                }
                lat_dms = gps_named.get('GPSLatitude')
                lat_ref = gps_named.get('GPSLatitudeRef', '')
                lon_dms = gps_named.get('GPSLongitude')
                lon_ref = gps_named.get('GPSLongitudeRef', '')
                lat = _dms_to_decimal(lat_dms, lat_ref)
                lon = _dms_to_decimal(lon_dms, lon_ref)
                if (
                    lat is not None
                    and lon is not None
                    and -90.0 <= lat <= 90.0
                    and -180.0 <= lon <= 180.0
                    and not (lat == 0.0 and lon == 0.0)
                ):
                    gps_text = f"{lat:.6f}, {lon:.6f}"

            return date_taken, gps_text
    except Exception:
        return None, None


def extract_exif_summary(file_path: str | None) -> tuple[str | None, str | None]:
    """Retorna ``(date_taken, gps_text)`` apenas com os campos disponíveis no EXIF."""
    if not file_path or not isinstance(file_path, str):
        return None, None
    ext = os.path.splitext(file_path)[1].lower()
    if ext not in PHOTO_EXIF_EXTENSIONS:
        return None, None
    if not media_is_resident(file_path):
        return None, None
    try:
        if not os.path.isfile(file_path):
            return None, None
        st = os.stat(file_path)
    except OSError:
        return None, None
    return _extract_exif_cached(
        os.path.normcase(os.path.normpath(file_path)),
        int(st.st_size),
        int(getattr(st, 'st_mtime_ns', int(st.st_mtime))),
    )
