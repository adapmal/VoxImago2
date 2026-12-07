''' thumbnails.py - Centraliza toda a lógica de thumbnails do Vox Imago

 Responsável por:
 - Gerenciar a renderização de miniaturas (thumbnails) no cache próprio e persistente do VoxImago
 - Gerar thumbnails para imagens, vídeos, PDFs e arquivos RAW (com otimização e proteção contra placeholders)
 - Publicar miniaturas atomicamente (.tmp -> os.replace) já com orientação EXIF e rotação manual aplicadas
 - Evitar gerações simultâneas da mesma miniatura via bloqueio por chave de cache
 - Fornecer ícones genéricos para tipos de arquivo
 - Classes principais: FileListDelegate (delegate para listas), ThumbnailManager (geração), ThumbnailCache (cache)
'''
from contextlib import contextmanager
from io import BytesIO
import hashlib
import logging
import mimetypes
import os
import threading

from PyQt6.QtCore import QObject, QRect, QRunnable, QSize, Qt, pyqtSignal
from PyQt6.QtGui import QBrush, QColor, QFont, QImage, QPainter, QPen, QPixmap, QTransform
from PyQt6.QtWidgets import QStyle, QStyledItemDelegate
import requests

from src.utils.exif_utils import media_is_resident

mimetypes.add_type('video/mp2t', '.mts')
mimetypes.add_type('video/mp2t', '.m2ts')
mimetypes.add_type('video/mp2t', '.ts')
mimetypes.add_type('image/tiff', '.tif')
mimetypes.add_type('image/tiff', '.tiff')

try:
    import pillow_heif
    pillow_heif.register_heif_opener()
except ImportError:
    pass


THUMBNAIL_CACHE_DIR = 'assets/thumbnail_cache'
THUMBNAIL_JPEG_QUALITY = 82

# Lock dedicado apenas a decoders nativos sensiveis a concorrencia (OpenCV/FFmpeg e rawpy).
# Imagens comuns via Pillow rodam em paralelo sem disputar este lock.
_video_raw_lock = threading.Lock()
_media_lock = _video_raw_lock  # alias de compatibilidade

_key_locks_guard = threading.Lock()
_key_locks: dict[str, list] = {}  # cache_key -> [threading.Lock(), refcount]

_thumbnail_failure_lock = threading.Lock()
_thumbnail_failure_counts = {}

SUPPORTED_THUMBNAIL_EXTENSIONS = frozenset({
    '.mp4', '.avi', '.mov', '.mkv', '.wmv', '.flv', '.webm', '.m4v',
    '.3gp', '.mts', '.m2ts', '.ts', '.mpg', '.mpeg', '.vob',
    '.jpg', '.jpeg', '.png', '.gif', '.bmp', '.tif', '.tiff', '.webp',
    '.raw', '.cr2', '.nef', '.arw', '.dng', '.orf', '.rw2', '.pef', '.srw', '.raf',
    '.pdf', '.heic', '.heif',
})


@contextmanager
def _inflight_key_lock(cache_key: str):
    """Serializa apenas geracoes/gravacoes concorrentes da MESMA chave de cache (reentrante na mesma thread)."""
    with _key_locks_guard:
        entry = _key_locks.get(cache_key)
        if entry is None:
            entry = [threading.RLock(), 0]
            _key_locks[cache_key] = entry
        entry[1] += 1
        lock = entry[0]
    lock.acquire()
    try:
        yield
    finally:
        lock.release()
        with _key_locks_guard:
            entry = _key_locks.get(cache_key)
            if entry is not None:
                entry[1] -= 1
                if entry[1] <= 0:
                    _key_locks.pop(cache_key, None)


def _numeric_thumbnail(image, base_size):
    """Converte grayscale numérico respeitando profundidade/faixa, só no preview."""
    import numpy as np
    from PIL import Image
    mode = image.mode
    gray = image.convert('F')
    gray.thumbnail((base_size, base_size), Image.Resampling.LANCZOS)
    values = np.asarray(gray, dtype=np.float32)
    finite = values[np.isfinite(values)]
    if not finite.size:
        return Image.new('RGB', gray.size)
    lo, hi = float(finite.min()), float(finite.max())
    if mode.startswith('I;16'):
        low, high = 0.0, 65535.0
    elif mode == 'F' and 0 <= lo and hi <= 1:
        low, high = 0.0, 1.0
    elif 0 <= lo and hi <= 255:
        low, high = 0.0, 255.0
    elif mode == 'I' and 0 <= lo and hi <= 65535:
        low, high = 0.0, 65535.0
    else:
        low, high = lo, hi
    if high == low:
        scaled = np.full(values.shape, 255.0 if high > 0 else 0.0)
    else:
        scaled = (values - low) * (255.0 / (high - low))
    scaled = np.where(np.isfinite(values), scaled, 0)
    return Image.fromarray(np.clip(np.rint(scaled), 0, 255).astype(np.uint8)).convert('RGB')


def _rotation_degrees(file_item):
    try:
        value = int((file_item or {}).get('thumbnailRotation', 0) or 0) % 360
    except (TypeError, ValueError):
        value = 0
    return value if value in (0, 90, 180, 270) else 0


def _read_exif_orientation(pil_image) -> int:
    try:
        exif = pil_image.getexif()
        if exif:
            val = int(exif.get(0x0112, 1) or 1)
            if 1 <= val <= 8:
                return val
    except Exception:
        pass
    return 1


def _apply_exif_orientation_pil(pil_image, orientation: int):
    """Aplica orientacao EXIF (2..8) na imagem ja reduzida, preservando draft() no JPEG."""
    if orientation <= 1:
        return pil_image
    from PIL import Image
    mapping = {
        2: Image.Transpose.FLIP_LEFT_RIGHT,
        3: Image.Transpose.ROTATE_180,
        4: Image.Transpose.FLIP_TOP_BOTTOM,
        5: Image.Transpose.TRANSPOSE,
        6: Image.Transpose.ROTATE_270,
        7: Image.Transpose.TRANSVERSE,
        8: Image.Transpose.ROTATE_90,
    }
    method = mapping.get(orientation)
    if method is not None:
        return pil_image.transpose(method)
    return pil_image


def _apply_manual_rotation_pil(pil_image, file_item):
    rotation = _rotation_degrees(file_item)
    if not rotation:
        return pil_image
    return pil_image.rotate(-rotation, expand=True)


def _apply_manual_rotation_qimage(qimg: QImage, file_item) -> QImage:
    rotation = _rotation_degrees(file_item)
    if not rotation or qimg.isNull():
        return qimg
    return qimg.transformed(
        QTransform().rotate(rotation),
        Qt.TransformationMode.SmoothTransformation,
    )


def _image_has_transparency(pil_image) -> bool:
    if getattr(pil_image, 'has_transparency_data', False):
        return True
    if pil_image.mode in ('RGBA', 'LA', 'PA'):
        return True
    if 'transparency' in (pil_image.info or {}):
        return True
    try:
        return 'A' in pil_image.getbands()
    except Exception:
        return False


def _prepare_pil_thumbnail_image(pil_source, base_size: int):
    """Redimensiona com draft() (JPEG), aplica orientacao EXIF sem duplicar TIFF e preserva transparencia."""
    from PIL import Image, ImageOps
    if pil_source.mode.startswith('I;16') or pil_source.mode in ('I', 'F'):
        pil_source.load()
        post_load_orient = _read_exif_orientation(pil_source)
        pil_img = _numeric_thumbnail(pil_source, base_size)
        return _apply_exif_orientation_pil(pil_img, post_load_orient)

    if _image_has_transparency(pil_source) and pil_source.mode not in ('RGBA', 'LA'):
        pil_source.load()
        post_load_orient = _read_exif_orientation(pil_source)
        pil_img = pil_source.convert('RGBA')
        pil_img.thumbnail((base_size, base_size), Image.Resampling.LANCZOS)
        return _apply_exif_orientation_pil(pil_img, post_load_orient)

    # Caminho rapido: thumbnail() primeiro (habilita draft() no JPEG e executa load() no TIFF),
    # seguido por ImageOps.exif_transpose() na miniatura ja reduzida (nunca duplica orientacao em TIFF!).
    pil_source.thumbnail((base_size, base_size), Image.Resampling.LANCZOS)
    return ImageOps.exif_transpose(pil_source)


def _temp_cache_path(final_path: str) -> str:
    return f'{final_path}.tmp.{os.getpid()}.{threading.get_ident()}'


def _save_pil_thumbnail_atomic(pil_image, file_item) -> str | None:
    """Publica atomicamente a miniatura PIL (ja orientada e rotacionada) no cache do VoxImago."""
    has_alpha = _image_has_transparency(pil_image)
    ext = 'png' if has_alpha else 'jpg'
    final_path = ThumbnailCache.get_thumbnail_cache_path(file_item, ext)
    tmp_path = _temp_cache_path(final_path)
    try:
        if has_alpha:
            out_img = pil_image if pil_image.mode in ('RGBA', 'LA') else pil_image.convert('RGBA')
            with open(tmp_path, 'wb') as f:
                out_img.save(f, format='PNG')
                f.flush()
        else:
            out_img = pil_image if pil_image.mode == 'RGB' else pil_image.convert('RGB')
            with open(tmp_path, 'wb') as f:
                out_img.save(f, format='JPEG', quality=THUMBNAIL_JPEG_QUALITY)
                f.flush()
        os.replace(tmp_path, final_path)
        return final_path
    except Exception as exc:
        _record_thumbnail_failure('gravacao-pil', f'[THUMB][SAVE][ERRO] {final_path}: {exc}')
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        return None


def _save_qimage_thumbnail_atomic(qimg: QImage, file_item, prefer_png: bool = False) -> str | None:
    """Publica atomicamente uma QImage (ja rotacionada) no cache do VoxImago."""
    if qimg is None or qimg.isNull():
        return None
    rotated = _apply_manual_rotation_qimage(qimg, file_item)
    ext = 'png' if prefer_png else 'jpg'
    fmt = 'PNG' if prefer_png else 'JPEG'
    quality = -1 if prefer_png else THUMBNAIL_JPEG_QUALITY
    final_path = ThumbnailCache.get_thumbnail_cache_path(file_item, ext)
    tmp_path = _temp_cache_path(final_path)
    try:
        ok = rotated.save(tmp_path, fmt, quality)
        if not ok or not os.path.exists(tmp_path):
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass
            return None
        os.replace(tmp_path, final_path)
        return final_path
    except Exception as exc:
        _record_thumbnail_failure('gravacao-qimage', f'[THUMB][SAVE][ERRO] {final_path}: {exc}')
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        return None


def _apply_rotation_override(cache_path, file_item):
    """Compatibilidade: aplica rotacao em um caminho especifico com substituicao atomica."""
    rotation = _rotation_degrees(file_item)
    if not cache_path or not rotation:
        return cache_path
    tmp_path = _temp_cache_path(cache_path)
    try:
        from PIL import Image
        with Image.open(cache_path) as image:
            rotated = image.rotate(-rotation, expand=True)
            is_jpg = os.path.splitext(cache_path)[1].lower() in ('.jpg', '.jpeg')
            with open(tmp_path, 'wb') as f:
                if is_jpg:
                    if rotated.mode not in ('RGB', 'L'):
                        rotated = rotated.convert('RGB')
                    rotated.save(f, format='JPEG', quality=THUMBNAIL_JPEG_QUALITY)
                else:
                    rotated.save(f, format='PNG')
                f.flush()
        os.replace(tmp_path, cache_path)
    except Exception as exc:
        _record_thumbnail_failure(
            'rotacao', f'[THUMB][ROTACAO][ERRO] {cache_path}: {exc}'
        )
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
    return cache_path


def _record_thumbnail_failure(category, message, *args):
    """Mantem o detalhe no DEBUG e resume repeticoes no log normal."""
    logging.debug(message, *args)
    with _thumbnail_failure_lock:
        count = _thumbnail_failure_counts.get(category, 0) + 1
        _thumbnail_failure_counts[category] = count

    if count in (1, 10, 100, 1000) or count % 10000 == 0:
        logging.warning(
            "Falhas de miniatura (%s): %d nesta execucao. "
            "Use VOXIMAGO_LOG_LEVEL=DEBUG para detalhes por arquivo.",
            category,
            count,
        )


def save_cloud_thumbnail_bytes(raw_bytes: bytes, file_item: dict, max_size: int = 300) -> str | None:
    """Valida bytes baixados do Google Drive, aplica EXIF/rotacao manual e publica atomicamente no cache."""
    if not raw_bytes or not file_item:
        return None
    cache_key = ThumbnailCache.get_thumbnail_cache_key(file_item)
    with _inflight_key_lock(cache_key):
        if ThumbnailCache.is_thumbnail_cached(file_item):
            return ThumbnailCache.get_existing_thumbnail_cache_path(file_item)
        try:
            from PIL import Image
            with Image.open(BytesIO(raw_bytes)) as src:
                img = _prepare_pil_thumbnail_image(src, max_size)
                img = _apply_manual_rotation_pil(img, file_item)
                return _save_pil_thumbnail_atomic(img, file_item)
        except Exception as exc:
            _record_thumbnail_failure('nuvem-decodificacao', f'[THUMB][CLOUD][ERRO] {exc}')
            return None


class ThumbnailTask(QRunnable):
    def __init__(self, worker):
        super().__init__()
        self.worker = worker

    def run(self):
        self.worker.run()


class ThumbnailWorker(QObject):
    finished = pyqtSignal(bytes, str)

    def __init__(self, thumbnail_url, file_item, parent=None, headers=None):
        super().__init__(parent)
        self.thumbnail_url = thumbnail_url
        self.file_item = file_item
        self.headers = headers or {}
        os.makedirs(THUMBNAIL_CACHE_DIR, exist_ok=True)

    def run(self):
        try:
            if ThumbnailCache.is_thumbnail_cached(self.file_item):
                existing = ThumbnailCache.get_existing_thumbnail_cache_path(self.file_item)
                with open(existing, 'rb') as f:
                    data = f.read()
                self.finished.emit(data, existing)
                return
            response = requests.get(self.thumbnail_url, headers=self.headers, timeout=(8, 15))
            if response.status_code == 200 and response.content:
                saved = save_cloud_thumbnail_bytes(response.content, self.file_item)
                if saved and os.path.exists(saved):
                    with open(saved, 'rb') as f:
                        rendered_content = f.read()
                    self.finished.emit(rendered_content, saved)
                    return
            self.finished.emit(b'', '')
        except Exception:
            self.finished.emit(b'', '')


class FileListDelegate(QStyledItemDelegate):
    requestThumbnail = pyqtSignal(dict)

    def __init__(self, parent=None, indexer=None):
        super().__init__(parent)
        self.indexer = indexer

    def paint(self, painter, option, index):
        file_item = index.data(Qt.ItemDataRole.UserRole)
        if not file_item:
            return super().paint(painter, option, index)

        painter.save()
        rect = option.rect
        if option.state & QStyle.StateFlag.State_Selected:
            painter.fillRect(rect, option.palette.highlight())
        else:
            painter.fillRect(rect, option.palette.base())

        from src.ui.staging_queue import StagingQueue
        queue = StagingQueue()
        raw_fid = file_item.get('file_id') or file_item.get('id') or ''
        raw_path = file_item.get('path', '')
        norm_fid = os.path.normcase(os.path.normpath(raw_fid)) if raw_fid else ''
        norm_path = os.path.normcase(os.path.normpath(raw_path)) if raw_path else ''

        is_deleted = False
        is_staged_green = False
        staged_text = ""

        for it in queue.items:
            it_fid = os.path.normcase(os.path.normpath(it.file_id)) if it.file_id else ''
            it_path = os.path.normcase(os.path.normpath(it.path)) if it.path else ''
            matches = (it_fid and (it_fid == norm_fid or it_fid == norm_path)) or (it_path and (it_path == norm_path or it_path == norm_fid))

            if matches:
                if it.action_type == 'delete':
                    is_deleted = True
                elif it.action_type == 'move':
                    is_staged_green = True
                    staged_text = "🟢 Mover (Fila)"
                elif it.action_type in ('set_description', 'add_tags', 'remove_tags', 'rename'):
                    is_staged_green = True
                    staged_text = "🟢 Em Fila"

        if is_deleted:
            painter.setOpacity(0.3)

        parent_view = self.parent()
        is_grid = hasattr(parent_view, 'viewMode') and parent_view.viewMode() == parent_view.ViewMode.IconMode

        pixmap = None
        is_dir = file_item.get('mimeType') in ('folder', 'application/vnd.google-apps.folder')
        if not is_dir:
            local_path = file_item.get('physical_path') or file_item.get('orig_path') or file_item.get('path') or ''
            name_for_ext = local_path or file_item.get('name') or ''
            extension = os.path.splitext(name_for_ext)[1].lower() if name_for_ext else ''
            mime_low = (file_item.get('mimeType') or '').lower()
            supports_thumb = (
                extension in SUPPORTED_THUMBNAIL_EXTENSIONS
                or mime_low.startswith(('image/', 'video/'))
                or mime_low == 'application/pdf'
            )

            if supports_thumb:
                if ThumbnailCache.is_thumbnail_cached(file_item):
                    cached = ThumbnailCache.get_existing_thumbnail_cache_path(file_item)
                    p = QPixmap(cached)
                    if not p.isNull():
                        pixmap = p
                else:
                    try:
                        self.requestThumbnail.emit(file_item)
                    except Exception:
                        pass

        if pixmap is None:
            pixmap = ThumbnailManager.get_generic_thumbnail(
                file_item.get('mimeType'))

        source = file_item.get('source', 'local')
        source_name = "Cloud" if source == 'drive' else "Local"

        if is_grid:
            icon_size = parent_view.iconSize().width()
            pixmap = pixmap.scaled(
                icon_size, icon_size, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
            x_icon = rect.left() + (rect.width() - icon_size) // 2
            y_icon = rect.top() + 12
            painter.drawPixmap(x_icon, y_icon, pixmap)

            name = file_item.get('name', 'Nome Desconhecido')
            max_name_width = rect.width() - 16
            font = QFont("Arial", 10, QFont.Weight.Bold)
            painter.setFont(font)
            metrics = painter.fontMetrics()
            elided_name = metrics.elidedText(
                name, Qt.TextElideMode.ElideRight, max_name_width)
            name_height = metrics.height()
            name_bg_rect = QRect(
                rect.left() + 8, rect.bottom() - name_height - 12, rect.width() - 16, name_height + 6)
            painter.setBrush(Qt.GlobalColor.black)
            painter.setOpacity(0.45)
            painter.setPen(Qt.GlobalColor.transparent)
            painter.drawRect(name_bg_rect)
            painter.setOpacity(1.0)
            painter.setPen(Qt.GlobalColor.white)
            painter.drawText(
                name_bg_rect, Qt.AlignmentFlag.AlignCenter, elided_name)

            painter.setFont(QFont("Arial", 8))
            painter.setPen(Qt.GlobalColor.gray)
            painter.drawText(rect.left() + 8, rect.bottom() - 6, source_name)
        else:
            icon_size = 48
            pixmap = pixmap.scaled(
                icon_size, icon_size, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
            x_icon = rect.left() + 8
            y_icon = rect.top() + (rect.height() - icon_size) // 2
            painter.drawPixmap(x_icon, y_icon, pixmap)

            name = file_item.get('name', 'Nome Desconhecido')
            font = QFont("Arial", 10)
            painter.setFont(font)
            painter.setPen(option.palette.text().color())
            painter.drawText(rect.left() + 64, rect.top() + 22, name)

            painter.setFont(QFont("Arial", 8))
            painter.setPen(Qt.GlobalColor.gray)
            painter.drawText(rect.left() + 64, rect.top() + 38, f"({source_name})")

        # Desenhar borda verde e badge de status para itens na Fila
        if is_staged_green:
            pen = QPen(QColor("#28A745"), 2)
            painter.setPen(pen)
            painter.setBrush(Qt.GlobalColor.transparent)
            painter.drawRoundedRect(rect.adjusted(1, 1, -1, -1), 4, 4)

            if staged_text:
                badge_w = 96
                badge_rect = QRect(rect.right() - badge_w - 4, rect.top() + 4, badge_w, 18)
                painter.setBrush(QColor("#28A745"))
                painter.setPen(Qt.GlobalColor.transparent)
                painter.drawRoundedRect(badge_rect, 4, 4)
                painter.setPen(QColor("#FFFFFF"))
                painter.setFont(QFont("Arial", 8, QFont.Weight.Bold))
                painter.drawText(badge_rect, Qt.AlignmentFlag.AlignCenter, staged_text)

        painter.restore()

    def editorEvent(self, event, model, option, index):
        return super().editorEvent(event, model, option, index)

    def sizeHint(self, option, index):
        parent_view = self.parent()
        if hasattr(parent_view, 'viewMode') and parent_view.viewMode() == parent_view.ViewMode.IconMode:
            grid_size = parent_view.gridSize()
            return grid_size
        return QSize(option.rect.width(), 60)


class ThumbnailManager:

    @staticmethod
    def _resolve_local_path(file_item) -> str | None:
        if not file_item:
            return None
        from src.utils.exif_utils import win_long_path
        local_path = file_item.get('physical_path') or file_item.get('orig_path') or file_item.get('path') or ''
        if local_path:
            probe = win_long_path(local_path)
            if os.path.exists(probe) and not os.path.isdir(probe):
                return probe
        orig = file_item.get('orig_path') or ''
        if orig and orig != local_path:
            probe_orig = win_long_path(orig)
            if os.path.exists(probe_orig) and not os.path.isdir(probe_orig):
                return probe_orig
        return None

    @staticmethod
    def generate_local_thumbnail(file_item, size=(256, 256), allow_non_resident=False):
        if not file_item:
            return None

        # Regra 1: consultar cache proprio do VoxImago antes de tocar no original.
        if ThumbnailCache.is_thumbnail_cached(file_item):
            return ThumbnailCache.get_existing_thumbnail_cache_path(file_item)

        local_path = ThumbnailManager._resolve_local_path(file_item)
        if not local_path:
            return None

        if not allow_non_resident and not media_is_resident(local_path):
            return None

        cache_key = ThumbnailCache.get_thumbnail_cache_key(file_item)
        with _inflight_key_lock(cache_key):
            # Re-checar apos obter o lock por chave para evitar geracao duplicada.
            if ThumbnailCache.is_thumbnail_cached(file_item):
                return ThumbnailCache.get_existing_thumbnail_cache_path(file_item)

            extension = os.path.splitext(local_path)[1].lower()
            video_extensions = {
                '.mp4', '.avi', '.mov', '.mkv', '.wmv', '.flv', '.webm', '.m4v',
                '.3gp', '.mts', '.m2ts', '.ts', '.mpg', '.mpeg', '.vob',
            }
            image_extensions = {
                '.jpg', '.jpeg', '.png', '.gif', '.bmp', '.tif', '.tiff',
                '.webp', '.heic', '.heif',
            }
            raw_extensions = {
                '.raw', '.cr2', '.nef', '.arw', '.dng', '.orf', '.rw2',
                '.pef', '.srw', '.raf',
            }
            pdf_extensions = {'.pdf'}

            if extension in raw_extensions:
                return ThumbnailManager.generate_local_raw_thumbnail(
                    file_item, size[0], allow_non_resident=allow_non_resident
                )

            if extension in image_extensions:
                return ThumbnailManager.generate_local_image_thumbnail(
                    file_item, size[0], allow_non_resident=allow_non_resident
                )

            if extension in pdf_extensions:
                return ThumbnailManager.generate_local_pdf_thumbnail(
                    file_item, size[0], allow_non_resident=allow_non_resident
                )

            if extension in video_extensions:
                return ThumbnailManager.generate_local_video_thumbnail(
                    file_item, size[0], allow_non_resident=allow_non_resident
                )

            return None

    @staticmethod
    def generate_local_video_thumbnail(file_item, base_size=256, allow_non_resident=False):
        try:
            local_path = ThumbnailManager._resolve_local_path(file_item)
            if not local_path:
                return None
            if not allow_non_resident and not media_is_resident(local_path):
                return None

            if ThumbnailCache.is_thumbnail_cached(file_item):
                return ThumbnailCache.get_existing_thumbnail_cache_path(file_item)

            logging.debug(
                f"[THUMB][VIDEO] Tentando gerar thumbnail para: {local_path}")
            _, ext = os.path.splitext(local_path)
            ext = ext.lower()
            image_exts = {
                '.jpg', '.jpeg', '.png', '.gif', '.bmp', '.tif', '.tiff', '.webp',
                '.heic', '.arw', '.cr2', '.nef', '.dng', '.raf', '.orf', '.srw',
            }
            if ext == '.lnk' or ext in image_exts:
                return None
            mime = (file_item.get('mimeType') or '').lower()
            guessed, _ = mimetypes.guess_type(local_path)
            is_video = (mime.startswith('video/')
                        or (guessed and guessed.startswith('video/')))
            video_exts = {
                '.mp4', '.mov', '.avi', '.mkv', '.wmv', '.flv', '.webm', '.m4v',
                '.3gp', '.mts', '.m2ts', '.ts', '.mpg', '.mpeg', '.vob',
            }
            if not is_video and ext not in video_exts:
                return None
            try:
                os.environ['OPENCV_FFMPEG_CAPTURE_OPTIONS'] = '-loglevel quiet'
                import cv2
                import numpy as np
                try:
                    if hasattr(cv2, 'setLogLevel'):
                        cv2.setLogLevel(getattr(cv2, 'LOG_LEVEL_SILENT', 0))
                    elif hasattr(cv2, 'utils') and hasattr(cv2.utils, 'logging') and hasattr(cv2.utils.logging, 'setLogLevel'):
                        cv2.utils.logging.setLogLevel(0)
                except Exception as log_e:
                    _record_thumbnail_failure(
                        "video-opencv-logging",
                        f"[THUMB][VIDEO][WARN] Não foi possível silenciar logs do OpenCV: {log_e}")
            except Exception as e:
                _record_thumbnail_failure(
                    "video-dependencias",
                    f"[THUMB][VIDEO][ERRO] Falha ao importar OpenCV/numpy: {e}")
                return None

            with _video_raw_lock:
                cap = cv2.VideoCapture(local_path)
                if not cap.isOpened():
                    _record_thumbnail_failure(
                        "video-abertura",
                        f"[THUMB][VIDEO][ERRO] Não foi possível abrir o vídeo: {local_path}")
                    return None
                ret, frame = cap.read()
                if not ret or frame is None or frame.size == 0 or frame.mean() < 8.0:
                    for _step in range(15):
                        r_next, f_next = cap.read()
                        if r_next and f_next is not None and f_next.size > 0:
                            ret, frame = r_next, f_next
                            if frame.mean() >= 8.0:
                                break
                if not ret or frame is None or frame.size == 0:
                    cap.set(cv2.CAP_PROP_POS_MSEC, 500)
                    ret, frame = cap.read()
                    if not ret:
                        _record_thumbnail_failure(
                            "video-frame",
                            f"[THUMB][VIDEO][ERRO] Não foi possível ler frame do vídeo: {local_path}")
                        cap.release()
                        return None
                cap.release()
                if frame is None or frame.size == 0:
                    return None
                try:
                    frame_rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                    frame_rgb = np.ascontiguousarray(frame_rgb)
                except Exception as e:
                    _record_thumbnail_failure(
                        "video-conversao",
                        f"[THUMB][VIDEO][ERRO] Falha ao converter frame para RGB: {e}")
                    return None
                h, w, ch = frame_rgb.shape
                bytes_per_line = ch * w
                try:
                    img = QImage(frame_rgb.data, w, h, bytes_per_line,
                                 QImage.Format.Format_RGB888).copy()
                except Exception as e:
                    _record_thumbnail_failure(
                        "video-qimage",
                        f"[THUMB][VIDEO][ERRO] Falha ao criar QImage: {e}")
                    return None

            img = img.scaled(base_size, base_size, Qt.AspectRatioMode.KeepAspectRatio,
                             Qt.TransformationMode.SmoothTransformation)
            return _save_qimage_thumbnail_atomic(img, file_item, prefer_png=False)
        except Exception as e:
            _record_thumbnail_failure("video", f'[THUMB][VIDEO][ERRO] {e}')
            return None

    @staticmethod
    def generate_local_pdf_thumbnail(file_item, base_size=256, allow_non_resident=False):
        try:
            local_path = ThumbnailManager._resolve_local_path(file_item)
            if not local_path:
                return None
            if not allow_non_resident and not media_is_resident(local_path):
                return None
            if ThumbnailCache.is_thumbnail_cached(file_item):
                return ThumbnailCache.get_existing_thumbnail_cache_path(file_item)
            _, ext = os.path.splitext(local_path)
            if (file_item.get('mimeType') or '').lower() != 'application/pdf' and ext.lower() != '.pdf':
                return None
            try:
                import fitz
            except Exception:
                return None
            from PIL import Image
            with fitz.open(local_path) as doc:
                if doc.page_count == 0:
                    return None
                page = doc.load_page(0)
                pix = page.get_pixmap(matrix=fitz.Matrix(1.5, 1.5), alpha=False)
                pil_img = Image.frombytes('RGB', (pix.width, pix.height), pix.samples)
            pil_img.thumbnail((base_size, base_size), Image.Resampling.LANCZOS)
            pil_img = _apply_manual_rotation_pil(pil_img, file_item)
            return _save_pil_thumbnail_atomic(pil_img, file_item)
        except Exception as e:
            _record_thumbnail_failure("pdf", f'[THUMB][PDF][ERRO] {e}')
            return None

    @staticmethod
    def generate_local_image_thumbnail(file_item, base_size=256, allow_non_resident=False):
        try:
            if not file_item:
                return None
            if ThumbnailCache.is_thumbnail_cached(file_item):
                return ThumbnailCache.get_existing_thumbnail_cache_path(file_item)

            local_path = ThumbnailManager._resolve_local_path(file_item)
            if not local_path:
                return None
            if not allow_non_resident and not media_is_resident(local_path):
                return None

            mime = (file_item.get('mimeType') or '').lower()
            if not mime.startswith('image/'):
                guessed, _ = mimetypes.guess_type(local_path)
                _, ext = os.path.splitext(local_path)
                if not (guessed and guessed.startswith('image/')) and ext.lower() not in ('.heic', '.heif', '.webp', '.tif', '.tiff'):
                    return None

            # Caminho principal via Pillow (sem _video_raw_lock -> paralelo entre threads!).
            # 1) Le tag EXIF Orientation ANTES de carregar os pixels.
            # 2) Chama thumbnail() primeiro (habilita draft() nativo do JPEG sem decodificar 24MP!).
            # 3) Aplica orientacao EXIF e rotacao manual na miniatura pequena antes de publicar atomicamente.
            try:
                from PIL import Image
                with Image.open(local_path) as pil_source:
                    pil_img = _prepare_pil_thumbnail_image(pil_source, base_size)
                    pil_img = _apply_manual_rotation_pil(pil_img, file_item)
                    saved = _save_pil_thumbnail_atomic(pil_img, file_item)
                    if saved:
                        return saved
            except Exception as pil_err:
                logging.debug(f'[THUMB][IMG][PIL fallback] {local_path}: {pil_err}')

            # Fallback via QImage (para formatos que o Pillow eventualmente nao abra)
            img = QImage(local_path)
            if img.isNull():
                return None
            img = img.scaled(base_size, base_size, Qt.AspectRatioMode.KeepAspectRatio,
                             Qt.TransformationMode.SmoothTransformation)
            prefer_png = img.hasAlphaChannel()
            return _save_qimage_thumbnail_atomic(img, file_item, prefer_png=prefer_png)
        except Exception as e:
            _record_thumbnail_failure("imagem", f'[THUMB][IMG][ERRO] {e}')
            return None

    @staticmethod
    def generate_local_raw_thumbnail(file_item, base_size=256, allow_non_resident=False):
        try:
            import rawpy
            from PIL import Image

            local_path = ThumbnailManager._resolve_local_path(file_item)
            if not local_path:
                _record_thumbnail_failure(
                    "raw-caminho",
                    f'[THUMB][RAW][ERRO] Caminho inválido ou arquivo não existe: {file_item.get("path") if file_item else None}')
                return None
            if not allow_non_resident and not media_is_resident(local_path):
                return None
            if ThumbnailCache.is_thumbnail_cached(file_item):
                return ThumbnailCache.get_existing_thumbnail_cache_path(file_item)

            raw_exts = ('.raw', '.arw', '.cr2', '.nef',
                        '.dng', '.raf', '.orf', '.srw', '.rw2', '.pef')
            if not local_path.lower().endswith(raw_exts):
                _record_thumbnail_failure(
                    "raw-extensao",
                    f'[THUMB][RAW][ERRO] Extensão não suportada para RAW: {local_path}')
                return None

            pil_img = None
            try:
                with _video_raw_lock:
                    try:
                        with rawpy.imread(local_path) as raw:
                            thumb = raw.extract_thumb()
                            if thumb.format == rawpy.ThumbFormat.JPEG:
                                with Image.open(BytesIO(thumb.data)) as emb:
                                    pil_img = _prepare_pil_thumbnail_image(emb, base_size)
                            elif thumb.format == rawpy.ThumbFormat.BITMAP:
                                with Image.open(BytesIO(thumb.data)) as emb:
                                    pil_img = _prepare_pil_thumbnail_image(emb, base_size).convert('RGB')
                            else:
                                raise ValueError("Formato de miniatura embutido nao suportado pelo rawpy")
                    except Exception as raw_err:
                        logging.debug(
                            f"[THUMB][RAW][INFO] Falha ao extrair miniatura com rawpy ({raw_err}). Tentando Pillow para: {local_path}"
                        )
                        try:
                            with Image.open(local_path) as fallback_img:
                                pil_img = _prepare_pil_thumbnail_image(fallback_img, base_size)
                        except Exception as pil_err:
                            _record_thumbnail_failure(
                                "raw-decodificacao",
                                f"[THUMB][RAW][ERRO] Falha em todos os metodos (rawpy e Pillow) para {local_path}: {pil_err}",
                            )
                            return None

                if pil_img is None:
                    return None
                pil_img = _apply_manual_rotation_pil(pil_img, file_item)
                return _save_pil_thumbnail_atomic(pil_img, file_item)
            except Exception as raw_e:
                _record_thumbnail_failure(
                    "raw-leitura",
                    f'[THUMB][RAW][ERRO] Falha ao ler arquivo RAW: {raw_e} | arquivo: {local_path}')
                return None
        except Exception as e:
            _record_thumbnail_failure(
                "raw",
                f'[THUMB][RAW][ERRO] {e} | arquivo: {file_item.get("path") if file_item else None}')
            return None

    @staticmethod
    def get_generic_thumbnail(mime_type, size=(48, 48)):
        icon_dir = os.path.abspath(os.path.join(
            os.path.dirname(__file__), '..', '..', 'assets', 'icons'))

        icon_map = {
            'folder': 'folder.png',
            'application/vnd.google-apps.folder': 'folder.png',
            'application/pdf': 'pdf.png',
            'application/vnd.google-apps.document': 'doc.png',
            'application/msword': 'doc.png',
            'application/vnd.openxmlformats-officedocument.wordprocessingml.document': 'doc.png',
            'application/vnd.google-apps.spreadsheet': 'xls.png',
            'application/vnd.ms-excel': 'xls.png',
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet': 'xls.png',
            'application/vnd.google-apps.presentation': 'ppt.png',
            'application/vnd.ms-powerpoint': 'ppt.png',
            'application/vnd.openxmlformats-officedocument.presentationml.presentation': 'ppt.png',
            'raw': 'raw.png',
            'image/x-raw': 'raw.png',
        }
        raw_mimes = [
            'image/x-raw', 'image/arw', 'image/cr2', 'image/nef', 'image/dng', 'image/raf', 'image/orf', 'image/srw'
        ]
        mime_type = mime_type or ''
        if mime_type in raw_mimes:
            icon_file = 'raw.png'
        elif mime_type.startswith('image/'):
            icon_file = 'image.png'
        else:
            icon_file = icon_map.get(mime_type, 'file.png')

        icon_path = os.path.join(icon_dir, icon_file)
        if os.path.exists(icon_path):
            pixmap = QPixmap(icon_path)
            return pixmap.scaled(size[0], size[1], Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        else:
            pixmap = QPixmap(size[0], size[1])
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setBrush(QBrush(QColor(100, 100, 100)))
            painter.drawRect(0, 0, size[0], size[1])
            painter.end()
            return pixmap


class ThumbnailCache:
    @staticmethod
    def normalize_cache_path(path: str) -> str:
        """Normaliza caminho para chave canonica imune a caixa e separadores (/ vs \\)."""
        if not path:
            return ''
        from src.utils.exif_utils import strip_win_long_path_prefix
        cleaned = strip_win_long_path_prefix(str(path))
        return os.path.normcase(os.path.normpath(cleaned))

    @staticmethod
    def _hash_local_key(path: str, mtime: str, size: str, rotation: int) -> str:
        # Renovação seletiva: TIFFs antigos podem estar pretos por escala incorreta.
        # Preserva a preferência de rotação e todas as outras chaves de cache.
        renderer = '|tiff-tones-v2' if os.path.splitext(path)[1].lower() in ('.tif', '.tiff') else ''
        return hashlib.sha1(
            f"{path}|{mtime}|{size}|rotation={rotation}{renderer}".encode()
        ).hexdigest()

    @staticmethod
    def get_thumbnail_cache_key(file_item):
        rotation = _rotation_degrees(file_item)
        if file_item.get('source') == 'local':
            raw_path = file_item.get('physical_path') or file_item.get('orig_path') or file_item.get('path') or ''
            canon_path = ThumbnailCache.normalize_cache_path(raw_path)
            mtime = str(file_item.get('modifiedTime', ''))
            size = str(file_item.get('size', ''))
            return ThumbnailCache._hash_local_key(canon_path, mtime, size, rotation)
        file_id = file_item.get('id') or file_item.get('file_id') or ''
        modified_time = str(file_item.get('modifiedTime', ''))
        return hashlib.sha1(
            f"{file_id}|{modified_time}|rotation={rotation}".encode()
        ).hexdigest()

    @staticmethod
    def get_candidate_thumbnail_cache_keys(file_item) -> list[str]:
        """Retorna [chave_canonica, chaves_legadas...] preservando acesso a miniaturas antigas."""
        rotation = _rotation_degrees(file_item)
        if file_item.get('source') != 'local':
            return [ThumbnailCache.get_thumbnail_cache_key(file_item)]

        raw_path = str(
            file_item.get('physical_path')
            or file_item.get('orig_path')
            or file_item.get('path')
            or ''
        )
        mtime = str(file_item.get('modifiedTime', ''))
        size = str(file_item.get('size', ''))

        from src.utils.exif_utils import strip_win_long_path_prefix
        stripped = strip_win_long_path_prefix(raw_path)
        canon_path = os.path.normcase(os.path.normpath(stripped)) if stripped else ''
        norm_only = os.path.normpath(stripped) if stripped else ''

        keys: list[str] = []
        seen: set[str] = set()
        for candidate_path in (canon_path, stripped, norm_only):
            key = ThumbnailCache._hash_local_key(candidate_path, mtime, size, rotation)
            if key not in seen:
                seen.add(key)
                keys.append(key)
        return keys

    @staticmethod
    def ensure_thumbnail_cache_dir():
        try:
            if not os.path.exists(THUMBNAIL_CACHE_DIR):
                os.makedirs(THUMBNAIL_CACHE_DIR, exist_ok=True)
        except Exception as e:
            print(f"❌ Erro criando diretório de cache: {e}")
        return THUMBNAIL_CACHE_DIR

    @staticmethod
    def get_thumbnail_cache_path(file_item, ext='png'):
        ThumbnailCache.ensure_thumbnail_cache_dir()
        key = ThumbnailCache.get_thumbnail_cache_key(file_item)
        return os.path.join(THUMBNAIL_CACHE_DIR, f"{key}.{ext}")

    @staticmethod
    def is_thumbnail_cached(file_item):
        ThumbnailCache.ensure_thumbnail_cache_dir()
        for key in ThumbnailCache.get_candidate_thumbnail_cache_keys(file_item):
            if os.path.exists(os.path.join(THUMBNAIL_CACHE_DIR, f"{key}.png")):
                return True
            if os.path.exists(os.path.join(THUMBNAIL_CACHE_DIR, f"{key}.jpg")):
                return True
        return False

    @staticmethod
    def get_existing_thumbnail_cache_path(file_item):
        ThumbnailCache.ensure_thumbnail_cache_dir()
        keys = ThumbnailCache.get_candidate_thumbnail_cache_keys(file_item)
        for key in keys:
            path_png = os.path.join(THUMBNAIL_CACHE_DIR, f"{key}.png")
            if os.path.exists(path_png):
                return path_png
            path_jpg = os.path.join(THUMBNAIL_CACHE_DIR, f"{key}.jpg")
            if os.path.exists(path_jpg):
                return path_jpg
        return os.path.join(THUMBNAIL_CACHE_DIR, f"{keys[0]}.png")
