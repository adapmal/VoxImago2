"""Testes automatizados da arquitetura de miniaturas (cache proprio, Drive Desktop somente-online,
priorizacao, geracao atomica e preparacao cancelavel por pasta).
"""

from __future__ import annotations

from io import BytesIO
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from src.database.database import FileIndexer, to_canonical_id
from src.drive.link_validation import ensure_validation_table
from src.services.thumbnail_prewarm import (
    FolderThumbnailPrewarmWorker,
    collect_folder_thumbnail_items,
    prefetch_folder_thumbnail_links,
)
from src.services.thumbnail_service import (
    PRIORITY_DETAILS,
    PRIORITY_GRID,
    PRIORITY_PREWARM,
    THUMBNAIL_MODE_AUTO,
    THUMBNAIL_MODE_CLOUD_ONLY,
    THUMBNAIL_MODE_LOCAL_ONLY,
    THUMBNAIL_MODE_PREFER_CLOUD,
    ThumbnailService,
    fetch_cloud_thumbnail,
    resolve_thumbnail_for_item,
    resolve_validated_drive_id,
)
from src.ui.details_panel import FileDetailsPanel
from src.ui.thumbnail_prewarm_dialog import ThumbnailPrewarmDialog
from src.ui.thumbnails import ThumbnailCache, ThumbnailManager
from src.utils import exif_utils


def _jpeg_bytes(size=(160, 100), color=(40, 120, 200)) -> bytes:
    buf = BytesIO()
    Image.new('RGB', size, color=color).save(buf, format='JPEG', quality=85)
    return buf.getvalue()


class _FakeHttpResponse:
    def __init__(self, status_code: int, content: bytes = b''):
        self.status_code = status_code
        self.content = content


class _FakeSession:
    def __init__(self, handler):
        self._handler = handler
        self.calls: list[tuple[str, dict]] = []

    def get(self, url, headers=None, timeout=None):
        self.calls.append((url, dict(headers or {})))
        return self._handler(url, headers or {})

    def close(self):
        pass


class _FakeCreds:
    def __init__(self, token='tok_initial', expired=False):
        self.token = token
        self.expired = expired
        self.refresh_token = 'refresh_tok'
        self.refresh_count = 0

    def refresh(self, _req):
        self.refresh_count += 1
        self.token = f'tok_refreshed_{self.refresh_count}'
        self.expired = False


class _FakeDriveExec:
    def __init__(self, fn):
        self._fn = fn

    def execute(self):
        return self._fn()


class _FakeDriveService:
    def __init__(self, meta_by_id=None, list_by_parent=None, creds=None):
        self.meta_by_id = dict(meta_by_id or {})
        self.list_by_parent = dict(list_by_parent or {})
        self.get_calls: list[str] = []
        self.list_calls: list[str] = []
        self._http = SimpleNamespace(credentials=creds or _FakeCreds())

    def files(self):
        parent = self

        class _Files:
            def get(self, **kwargs):
                fid = kwargs['fileId']

                def _run():
                    parent.get_calls.append(fid)
                    return dict(parent.meta_by_id.get(fid, {'id': fid, 'hasThumbnail': False}))

                return _FakeDriveExec(_run)

            def list(self, **kwargs):
                q = kwargs.get('q', '')

                def _run():
                    parent.list_calls.append(q)
                    pid = q.split("'")[1] if "'" in q else ''
                    return {'files': list(parent.list_by_parent.get(pid, []))}

                return _FakeDriveExec(_run)

        return _Files()


class ThumbnailPipelineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self.tmp.name)
        self.cache_dir = self.tmp_dir / 'thumb_cache'
        self.cache_dir.mkdir()
        self.db_path = self.tmp_dir / 'index.db'
        self._cache_patch = patch('src.ui.thumbnails.THUMBNAIL_CACHE_DIR', str(self.cache_dir))
        self._cache_patch.start()
        exif_utils.inspect_drive_volume.cache_clear()

    def tearDown(self):
        self._cache_patch.stop()
        exif_utils.inspect_drive_volume.cache_clear()
        self.tmp.cleanup()

    def _make_item(self, path: Path, **extra) -> dict:
        st = path.stat() if path.exists() else None
        base = {
            'id': to_canonical_id(str(path)),
            'file_id': to_canonical_id(str(path)),
            'name': path.name,
            'path': str(path),
            'mimeType': 'image/jpeg',
            'source': 'local',
            'size': int(st.st_size) if st else 1234,
            'modifiedTime': int(st.st_mtime) if st else 1700000000,
            'thumbnailRotation': 0,
            'webContentLink': '',
            'thumbnailLink': '',
        }
        base.update(extra)
        return base

    def test_01_existing_voximago_png_cache_reused_without_touching_original_or_cloud(self):
        photo = self.tmp_dir / 'photo.jpg'
        Image.new('RGB', (120, 80), color=(10, 20, 30)).save(photo, format='JPEG')
        item = self._make_item(photo, webContentLink='https://drive.google.com/file/d/DRIVEID123456/view')

        # Miniatura .png preexistente no cache proprio do VoxImago
        existing_png = Path(ThumbnailCache.get_thumbnail_cache_path(item, 'png'))
        Image.new('RGB', (64, 64), color=(250, 10, 10)).save(existing_png, format='PNG')

        fake_svc = _FakeDriveService()
        with patch('PIL.Image.open', side_effect=AssertionError('nao deve abrir o original')):
            outcome = resolve_thumbnail_for_item(
                item, service=fake_svc, mode=THUMBNAIL_MODE_AUTO
            )

        self.assertEqual(outcome.status, 'cached')
        self.assertEqual(Path(outcome.cache_path), existing_png)
        self.assertEqual(fake_svc.get_calls, [])
        # Nao converte nem apaga o .png preexistente
        self.assertTrue(existing_png.is_file())
        self.assertFalse(Path(ThumbnailCache.get_thumbnail_cache_path(item, 'jpg')).exists())

    def test_02_exif_orientation_manual_rotation_transparency_and_atomic_save(self):
        # 1) JPEG com EXIF Orientation=6 (90° CW): foto 320x160 com canto superior esquerdo vermelho
        img = Image.new('RGB', (320, 160), color=(20, 20, 20))
        for x in range(60):
            for y in range(60):
                img.putpixel((x, y), (240, 20, 20))
        exif = img.getexif()
        exif[0x0112] = 6
        jpg_path = self.tmp_dir / 'orient6.jpg'
        img.save(jpg_path, format='JPEG', exif=exif, quality=95)

        item0 = self._make_item(jpg_path, thumbnailRotation=0)
        out0 = ThumbnailManager.generate_local_thumbnail(item0, size=(128, 128))
        self.assertIsNotNone(out0)
        self.assertTrue(out0.endswith('.jpg'))
        with Image.open(out0) as th0:
            # Apos Orientation=6 (90° CW), 320x160 vira retrato (altura > largura)
            # e o canto superior esquerdo vermelho vai para o canto superior direito!
            self.assertGreater(th0.height, th0.width)
            r, g, b = th0.getpixel((th0.width - 8, 8))
            self.assertGreater(r, 180)
            self.assertLess(g, 80)

        # 2) Rotacao manual +90° gera outra chave de cache e volta a ser paisagem (largura > altura)
        item90 = self._make_item(jpg_path, thumbnailRotation=90)
        out90 = ThumbnailManager.generate_local_thumbnail(item90, size=(128, 128))
        self.assertIsNotNone(out90)
        self.assertNotEqual(out0, out90)
        with Image.open(out90) as th90:
            self.assertGreater(th90.width, th90.height)

        # 3) PNG com transparencia (RGBA) e PNG palette ('P') com transparency preservam PNG e canal alfa
        rgba_path = self.tmp_dir / 'alpha.png'
        rgba = Image.new('RGBA', (100, 100), color=(0, 0, 0, 0))
        for x in range(40, 60):
            for y in range(40, 60):
                rgba.putpixel((x, y), (10, 200, 30, 255))
        rgba.save(rgba_path, format='PNG')
        out_alpha = ThumbnailManager.generate_local_thumbnail(
            self._make_item(rgba_path, mimeType='image/png'), size=(80, 80)
        )
        self.assertTrue(out_alpha.endswith('.png'))
        with Image.open(out_alpha) as th_a:
            self.assertEqual(th_a.mode, 'RGBA')
            self.assertEqual(th_a.getpixel((2, 2))[3], 0)

        pal_path = self.tmp_dir / 'palette_alpha.png'
        pal = Image.new('P', (64, 64), color=0)
        pal.putpalette([0, 0, 0, 255, 0, 0] + [0] * (768 - 6))
        pal.save(pal_path, format='PNG', transparency=0)
        out_pal = ThumbnailManager.generate_local_thumbnail(
            self._make_item(pal_path, mimeType='image/png'), size=(64, 64)
        )
        self.assertTrue(out_pal.endswith('.png'))
        with Image.open(out_pal) as th_p:
            self.assertEqual(th_p.mode, 'RGBA')
            self.assertEqual(th_p.getpixel((2, 2))[3], 0)

        # Nenhum arquivo temporario .tmp.* remanescente no cache
        tmp_leftovers = [p for p in self.cache_dir.iterdir() if '.tmp.' in p.name]
        self.assertEqual(tmp_leftovers, [])

    def _seed_validated_link(self, db_path: Path, photo: Path, drive_id: str, status: str = 'trusted_metadata',
                             web_drive_id: str | None = None):
        idx = FileIndexer(str(db_path))
        try:
            canon = to_canonical_id(str(photo))
            w_id = web_drive_id if web_drive_id is not None else drive_id
            wlink = f'https://drive.google.com/file/d/{w_id}/view?usp=drivesdk' if w_id else ''
            st = photo.stat() if photo.exists() else None
            idx.save_files_in_batch([{
                'id': canon,
                'name': photo.name,
                'path': str(photo),
                'mimeType': 'image/jpeg',
                'source': 'local',
                'size': int(st.st_size) if st else 1234,
                'modifiedTime': int(st.st_mtime) if st else 1700000000,
                'webContentLink': wlink,
            }], source='local')
            ensure_validation_table(idx.conn)
            idx.cursor.execute(
                "INSERT OR REPLACE INTO drive_link_validation(local_file_id, drive_id, status, validated_at) "
                "VALUES (?, ?, ?, ?)",
                (canon, drive_id, status, int(time.time())),
            )
            idx.conn.commit()
        finally:
            idx.close()

    def test_02b_tiff_exif_orientation_no_double_rotation_and_png_rgb_l_trns(self):
        # 1) TIFF 240x120 com EXIF Orientation=6: deve virar 60x120 (retrato, girado 1x e NAO 2x!)
        im = Image.new('RGB', (240, 120), color=(20, 20, 20))
        for x in range(40):
            for y in range(40):
                im.putpixel((x, y), (240, 10, 10))
        ex = im.getexif()
        ex[0x0112] = 6
        tif_path = self.tmp_dir / 'orient6.tif'
        im.save(tif_path, format='TIFF', exif=ex)

        out_tif = ThumbnailManager.generate_local_thumbnail(
            self._make_item(tif_path, mimeType='image/tiff'), size=(120, 120)
        )
        self.assertIsNotNone(out_tif)
        with Image.open(out_tif) as th_tif:
            self.assertEqual(th_tif.size, (60, 120))
            r, g, _b = th_tif.getpixel((th_tif.width - 5, 5))
            self.assertGreater(r, 180)
            self.assertLess(g, 80)

        # 2) PNG RGB com uma cor transparente (tRNS): deve salvar .png RGBA preservando alpha=0
        png_rgb = self.tmp_dir / 'rgb_trns.png'
        im_rgb = Image.new('RGB', (80, 80), color=(0, 255, 0))
        for x in range(30, 50):
            for y in range(30, 50):
                im_rgb.putpixel((x, y), (200, 10, 10))
        im_rgb.save(png_rgb, format='PNG', transparency=(0, 255, 0))
        out_rgb = ThumbnailManager.generate_local_thumbnail(
            self._make_item(png_rgb, mimeType='image/png'), size=(80, 80)
        )
        self.assertIsNotNone(out_rgb)
        self.assertTrue(out_rgb.endswith('.png'))
        with Image.open(out_rgb) as th_rgb:
            self.assertEqual(th_rgb.mode, 'RGBA')
            self.assertEqual(th_rgb.getpixel((2, 2))[3], 0)
            self.assertEqual(th_rgb.getpixel((40, 40))[3], 255)

        # 3) PNG L (escala de cinza) com transparencia por cor (tRNS): deve salvar .png RGBA preservando alpha=0
        png_l = self.tmp_dir / 'l_trns.png'
        im_l = Image.new('L', (64, 64), color=0)
        for x in range(20, 44):
            for y in range(20, 44):
                im_l.putpixel((x, y), 200)
        im_l.save(png_l, format='PNG', transparency=0)
        out_l = ThumbnailManager.generate_local_thumbnail(
            self._make_item(png_l, mimeType='image/png'), size=(64, 64)
        )
        self.assertIsNotNone(out_l)
        self.assertTrue(out_l.endswith('.png'))
        with Image.open(out_l) as th_l:
            self.assertEqual(th_l.mode, 'RGBA')
            self.assertEqual(th_l.getpixel((2, 2))[3], 0)

    def test_03_residency_detects_cloud_attrs_and_google_drive_desktop_virtual_volume(self):
        photo = self.tmp_dir / 'stream.jpg'
        Image.new('RGB', (80, 80), color=(50, 90, 130)).save(photo, format='JPEG')
        real_stat = os.stat(photo)

        # 1) Atributo FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS -> nao residente
        fake_stat_recall = SimpleNamespace(
            st_mode=real_stat.st_mode,
            st_size=real_stat.st_size,
            st_file_attributes=exif_utils.FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS,
        )
        with patch('src.utils.exif_utils.os.stat', return_value=fake_stat_recall):
            ok, reason = exif_utils.inspect_media_residency(str(photo))
            self.assertFalse(ok)
            self.assertEqual(reason, 'online_only_attr')

        # 2) Google Drive Desktop em L: com st_file_attributes=0 (caso real MB-GUADALUPE!) -> nao residente
        fake_stat_zero = SimpleNamespace(
            st_mode=real_stat.st_mode,
            st_size=real_stat.st_size,
            st_file_attributes=0,
        )
        with patch('src.utils.exif_utils.os.stat', return_value=fake_stat_zero), \
             patch('src.utils.exif_utils.inspect_drive_volume', return_value=(True, 'Google Drive', 'FAT32', r'\Device\GoogleDriveFS0')):
            state, reason = exif_utils.classify_media_residency(r'L:\Drives compartilhados\Banco de Imagens\a.jpg')
            self.assertEqual(state, 'non_resident')
            self.assertEqual(reason, 'google_drive_virtual_volume')

        # 3) Mesmo volume virtual, mas arquivo explicitamente PINNED (disponivel offline) -> residente
        fake_stat_pinned = SimpleNamespace(
            st_mode=real_stat.st_mode,
            st_size=real_stat.st_size,
            st_file_attributes=exif_utils.FILE_ATTRIBUTE_PINNED,
        )
        with patch('src.utils.exif_utils.os.stat', return_value=fake_stat_pinned), \
             patch('src.utils.exif_utils.inspect_drive_volume', return_value=(True, 'Google Drive', 'FAT32', r'\Device\GoogleDriveFS0')):
            state, reason = exif_utils.classify_media_residency(r'L:\Drives compartilhados\Banco de Imagens\a.jpg')
            self.assertEqual(state, 'resident')
            self.assertEqual(reason, 'resident')

        # 4) Falha ao identificar volume no Windows -> 'unknown' (NUNCA 'resident'!)
        with patch('src.utils.exif_utils.os.stat', return_value=fake_stat_zero), \
             patch('src.utils.exif_utils.inspect_drive_volume', return_value=(False, '', '', '')):
            state, reason = exif_utils.classify_media_residency(r'L:\Drives compartilhados\Banco de Imagens\a.jpg')
            self.assertEqual(state, 'unknown')
            self.assertEqual(reason, 'volume_inspection_failed')
            self.assertFalse(exif_utils.media_is_resident(r'L:\Drives compartilhados\Banco de Imagens\a.jpg'))

        # 5) generate_local_thumbnail bloqueia arquivo nao residente por padrao (nao abre o original!)
        item = self._make_item(photo)
        with patch('src.ui.thumbnails.media_is_resident', return_value=False), \
             patch('PIL.Image.open', side_effect=AssertionError('nao deve abrir arquivo somente-online')):
            self.assertIsNone(ThumbnailManager.generate_local_thumbnail(item))

    def test_03b_prefer_cloud_with_unknown_volume_and_cloud_only_never_open_original(self):
        photo = self.tmp_dir / 'never_open.jpg'
        Image.new('RGB', (100, 80), color=(40, 80, 120)).save(photo, format='JPEG')
        item = self._make_item(photo)

        # 1) Falha na identificacao do volume + nuvem indisponivel em 'prefer_cloud' -> NAO abre original!
        with patch('src.utils.exif_utils.inspect_drive_volume', return_value=(False, '', '', '')), \
             patch('PIL.Image.open', side_effect=AssertionError('prefer_cloud nao deve abrir original com volume desconhecido')):
            out = resolve_thumbnail_for_item(
                item, service=None, db_name=str(self.db_path), mode=THUMBNAIL_MODE_PREFER_CLOUD
            )
            self.assertEqual(out.status, 'unavailable_online_only')
            self.assertIn('unknown:volume_inspection_failed', out.detail)

        # 2) Modo 'cloud_only' (Somente miniaturas da nuvem): mesmo em arquivo residente confirmado,
        #    se a nuvem falhar/desconectado, NUNCA recorre ao original local!
        with patch('PIL.Image.open', side_effect=AssertionError('cloud_only NUNCA deve abrir original local')):
            out_co = resolve_thumbnail_for_item(
                item, service=None, db_name=str(self.db_path), mode=THUMBNAIL_MODE_CLOUD_ONLY
            )
            self.assertEqual(out_co.status, 'unavailable_online_only')
            self.assertTrue(out_co.detail.startswith('cloud_only|'))

    def test_04_online_only_fetches_cloud_thumbnail_renews_expired_link_and_works_offline_after(self):
        photo = self.tmp_dir / 'cloud_only.jpg'
        Image.new('RGB', (200, 100), color=(90, 90, 90)).save(photo, format='JPEG')
        drive_id = '1ABCDEF1234567890'
        self._seed_validated_link(self.db_path, photo, drive_id, status='trusted_metadata')
        expired_url = 'https://lh3.googleusercontent.com/drive-storage/EXPIRED=s220'
        fresh_url = 'https://lh3.googleusercontent.com/drive-storage/FRESH_OK=s220'

        item = self._make_item(
            photo,
            webContentLink=f'https://drive.google.com/file/d/{drive_id}/view?usp=drivesdk',
            thumbnailLink=expired_url,
            thumbnailRotation=90,
        )
        fake_svc = _FakeDriveService(
            meta_by_id={drive_id: {'id': drive_id, 'hasThumbnail': True, 'thumbnailLink': fresh_url}},
            creds=_FakeCreds(token='tok_live', expired=False),
        )
        cloud_bytes = _jpeg_bytes(size=(200, 100), color=(15, 180, 90))

        def http_handler(url, headers):
            if 'EXPIRED' in url:
                return _FakeHttpResponse(403, b'expired')
            self.assertEqual(headers.get('Authorization'), 'Bearer tok_live')
            self.assertIn('=s300', url)
            return _FakeHttpResponse(200, cloud_bytes)

        session = _FakeSession(http_handler)

        # Simula arquivo somente-online: nao pode abrir o caminho local!
        real_open = Image.open

        def guarded_open(fp, *args, **kwargs):
            if isinstance(fp, (str, os.PathLike)) and os.path.normcase(str(fp)) == os.path.normcase(str(photo)):
                raise AssertionError('Nao pode abrir o original somente-online!')
            return real_open(fp, *args, **kwargs)

        with patch('src.services.thumbnail_service.classify_media_residency', return_value=('non_resident', 'google_drive_virtual_volume')), \
             patch('PIL.Image.open', side_effect=guarded_open):
            outcome = resolve_thumbnail_for_item(
                item,
                service=fake_svc,
                db_name=str(self.db_path),
                mode=THUMBNAIL_MODE_AUTO,
                size=(300, 300),
                http_session=session,
            )

        self.assertEqual(outcome.status, 'downloaded_cloud')
        self.assertTrue(os.path.isfile(outcome.cache_path))
        self.assertEqual(fake_svc.get_calls, [drive_id])
        self.assertEqual(len(session.calls), 2)
        # Rotacao manual 90° aplicada antes de publicar (200x100 -> 100x200)
        with Image.open(outcome.cache_path) as saved_im:
            self.assertGreater(saved_im.height, saved_im.width)

        # Depois de salva no cache proprio do VoxImago, funciona ate OFFLINE (service=None)!
        offline_outcome = resolve_thumbnail_for_item(item, service=None, mode=THUMBNAIL_MODE_AUTO)
        self.assertEqual(offline_outcome.status, 'cached')
        self.assertEqual(offline_outcome.cache_path, outcome.cache_path)

    def test_05_blocked_link_validation_refuses_cloud_fetch_and_never_guesses_by_name(self):
        idx = FileIndexer(str(self.db_path))
        try:
            photo = self.tmp_dir / 'ambig.jpg'
            Image.new('RGB', (80, 80), color=(80, 80, 80)).save(photo, format='JPEG')
            drive_id = '1BLOCKEDID9876543'
            canon = to_canonical_id(str(photo))
            idx.save_files_in_batch([{
                'id': canon,
                'name': photo.name,
                'path': str(photo),
                'mimeType': 'image/jpeg',
                'source': 'local',
                'size': photo.stat().st_size,
                'modifiedTime': int(photo.stat().st_mtime),
                'webContentLink': f'https://drive.google.com/file/d/{drive_id}/view',
            }], source='local')
            ensure_validation_table(idx.conn)
            idx.cursor.execute(
                "INSERT INTO drive_link_validation(local_file_id, drive_id, status, validated_at) VALUES (?, ?, ?, ?)",
                (canon, drive_id, 'mismatch_hash', int(time.time())),
            )
            idx.conn.commit()
        finally:
            idx.close()

        item = self._make_item(photo, webContentLink=f'https://drive.google.com/file/d/{drive_id}/view')
        resolved_id, _ = resolve_validated_drive_id(item, db_name=str(self.db_path))
        self.assertIsNone(resolved_id)

        fake_svc = _FakeDriveService(
            meta_by_id={drive_id: {'id': drive_id, 'hasThumbnail': True, 'thumbnailLink': 'https://lh3.googleusercontent.com/x=s220'}}
        )
        with patch('src.services.thumbnail_service.classify_media_residency', return_value=('non_resident', 'online_only_attr')):
            outcome = resolve_thumbnail_for_item(
                item, service=fake_svc, db_name=str(self.db_path), mode=THUMBNAIL_MODE_AUTO
            )
        self.assertEqual(outcome.status, 'unavailable_online_only')
        self.assertEqual(fake_svc.get_calls, [])

    def test_05b_strict_validation_blocks_missing_mismatched_and_db_error(self):
        photo_missing = self.tmp_dir / 'no_val.jpg'
        photo_mismatch = self.tmp_dir / 'other_id.jpg'
        photo_ok = self.tmp_dir / 'ok_val.jpg'
        for p in (photo_missing, photo_mismatch, photo_ok):
            Image.new('RGB', (80, 80), color=(70, 70, 70)).save(p, format='JPEG')

        # 1) Arquivo em files com webContentLink, MAS sem nenhuma entrada em drive_link_validation
        idx = FileIndexer(str(self.db_path))
        try:
            canon_m = to_canonical_id(str(photo_missing))
            idx.save_files_in_batch([{
                'id': canon_m, 'name': photo_missing.name, 'path': str(photo_missing),
                'mimeType': 'image/jpeg', 'source': 'local', 'size': 100, 'modifiedTime': 100,
                'webContentLink': 'https://drive.google.com/file/d/1UNVALIDATED0001/view',
            }], source='local')
            ensure_validation_table(idx.conn)
            idx.conn.commit()
        finally:
            idx.close()

        item_missing = self._make_item(
            photo_missing, webContentLink='https://drive.google.com/file/d/1UNVALIDATED0001/view'
        )
        self.assertEqual(resolve_validated_drive_id(item_missing, db_name=str(self.db_path)), (None, ''))

        # 2) Validacao positiva existe, mas para OUTRO ID (1VALID_OTHER001 != 1ITEM_WEB_ID001)
        self._seed_validated_link(
            self.db_path, photo_mismatch, drive_id='1VALID_OTHER001', status='valid_hash',
            web_drive_id='1ITEM_WEB_ID001',
        )
        item_mismatch = self._make_item(
            photo_mismatch, webContentLink='https://drive.google.com/file/d/1ITEM_WEB_ID001/view'
        )
        self.assertEqual(resolve_validated_drive_id(item_mismatch, db_name=str(self.db_path)), (None, ''))

        # 3) Erro ao consultar validacoes (ex.: erro de SQLite ou db_name ausente) -> bloqueia (fail-closed)
        self._seed_validated_link(self.db_path, photo_ok, drive_id='1MATCHED_OK_0001', status='valid_hash')
        item_ok = self._make_item(
            photo_ok, webContentLink='https://drive.google.com/file/d/1MATCHED_OK_0001/view'
        )
        self.assertEqual(resolve_validated_drive_id(item_ok, db_name=None), (None, ''))
        with patch('src.services.thumbnail_service.sqlite3.connect', side_effect=sqlite3.OperationalError('db locked')):
            self.assertEqual(resolve_validated_drive_id(item_ok, db_name=str(self.db_path)), (None, ''))

        # 4) Validacao positiva para o MESMO ID -> aceita!
        self.assertEqual(resolve_validated_drive_id(item_ok, db_name=str(self.db_path))[0], '1MATCHED_OK_0001')

    def test_06_unavailable_cloud_allows_explicit_force_download_original(self):
        photo = self.tmp_dir / 'no_cloud_thumb.jpg'
        Image.new('RGB', (120, 90), color=(200, 140, 30)).save(photo, format='JPEG')
        drive_id = '1NOTHUMB123456789'
        self._seed_validated_link(self.db_path, photo, drive_id, status='trusted_metadata')
        item = self._make_item(photo, webContentLink=f'https://drive.google.com/file/d/{drive_id}/view')
        fake_svc = _FakeDriveService(meta_by_id={drive_id: {'id': drive_id, 'hasThumbnail': False}})

        with patch('src.services.thumbnail_service.classify_media_residency', return_value=('non_resident', 'online_only_attr')), \
             patch('src.ui.thumbnails.media_is_resident', return_value=False):
            out_auto = resolve_thumbnail_for_item(
                item, service=fake_svc, db_name=str(self.db_path), mode=THUMBNAIL_MODE_AUTO
            )
            self.assertEqual(out_auto.status, 'unavailable_online_only')
            self.assertFalse(ThumbnailCache.is_thumbnail_cached(item))

            # Acao explicita do usuario: baixar original e gerar miniatura
            out_forced = resolve_thumbnail_for_item(
                item, service=fake_svc, db_name=str(self.db_path), mode=THUMBNAIL_MODE_AUTO, force_download_original=True
            )
            self.assertEqual(out_forced.status, 'generated_local')
            self.assertTrue(ThumbnailCache.is_thumbnail_cached(item))

    def test_07_priority_queue_ordering_and_inflight_dedup(self):
        items = []
        for i in range(4):
            p = self.tmp_dir / f'p{i}.jpg'
            Image.new('RGB', (90, 90), color=(i * 50, 100, 150)).save(p, format='JPEG')
            items.append(self._make_item(p))

        gate = threading.Event()
        started_first = threading.Event()
        order: list[str] = []
        real_resolve = resolve_thumbnail_for_item

        def tracked_resolve(file_item, **kwargs):
            name = file_item['name']
            if name == 'p0.jpg':
                started_first.set()
                gate.wait(timeout=3.0)
            order.append(name)
            return real_resolve(file_item, **kwargs)

        done_events = [threading.Event() for _ in range(4)]

        with patch('src.services.thumbnail_service.resolve_thumbnail_for_item', side_effect=tracked_resolve):
            svc = ThumbnailService(max_workers=1)
            try:
                # p0 ocupa o unico worker enquanto enfileiramos prewarm, grid e details
                svc.request(items[0], priority=PRIORITY_PREWARM, on_done=lambda _o: done_events[0].set())
                self.assertTrue(started_first.wait(timeout=2.0))

                svc.request(items[1], priority=PRIORITY_PREWARM, on_done=lambda _o: done_events[1].set())
                svc.request(items[2], priority=PRIORITY_GRID, on_done=lambda _o: done_events[2].set())
                svc.request(items[3], priority=PRIORITY_DETAILS, on_done=lambda _o: done_events[3].set())
                gate.set()

                for ev in done_events:
                    self.assertTrue(ev.wait(timeout=5.0))
            finally:
                svc.shutdown(timeout=2.0)

        # Ordem esperada apos p0: details (p3) -> grid (p2) -> prewarm (p1)
        self.assertEqual(order, ['p0.jpg', 'p3.jpg', 'p2.jpg', 'p1.jpg'])

        # Teste de dedup concorrente da MESMA chave: 5 threads simultaneas geram apenas 1 vez!
        p_dup = self.tmp_dir / 'same.jpg'
        Image.new('RGB', (100, 100), color=(70, 130, 180)).save(p_dup, format='JPEG')
        dup_item = self._make_item(p_dup)
        gen_count = {'n': 0}
        real_gen_img = ThumbnailManager.generate_local_image_thumbnail

        def counted_gen(*args, **kwargs):
            gen_count['n'] += 1
            time.sleep(0.03)
            return real_gen_img(*args, **kwargs)

        with patch.object(ThumbnailManager, 'generate_local_image_thumbnail', side_effect=counted_gen):
            threads = [
                threading.Thread(target=ThumbnailManager.generate_local_thumbnail, args=(dup_item,))
                for _ in range(5)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5.0)
        self.assertEqual(gen_count['n'], 1)

    def test_08_details_panel_never_generates_synchronously_and_exposes_explicit_download_btn(self):
        photo = self.tmp_dir / 'detail.jpg'
        Image.new('RGB', (100, 80), color=(12, 34, 56)).save(photo, format='JPEG')
        item = self._make_item(photo)

        requests_made = []

        class _MockParent:
            def __init__(self):
                self.thumbnail_service = SimpleNamespace(get_last_negative_status=lambda _i: None)

            def request_priority_thumbnail(self, file_item, force_download_original=False):
                requests_made.append((file_item['id'], force_download_original))

        panel = FileDetailsPanel(None)
        panel.parent_app = _MockParent()
        panel._inspection_only = False
        panel.current_file_item = item
        panel._is_batch_mode = False
        try:
            with patch('src.ui.details_panel.ThumbnailManager.generate_local_thumbnail',
                       side_effect=AssertionError('NAO deve gerar sincronamente na thread da UI!')):
                panel._load_thumbnail(item)

            self.assertEqual(requests_made, [(item['id'], False)])
            self.assertFalse(panel.btn_download_thumb.isVisible())

            # Quando o servico informa que o arquivo e somente-online sem miniatura na nuvem:
            panel.notify_thumbnail_status(item['id'], 'unavailable_online_only')
            self.assertTrue(panel.btn_download_thumb.isVisibleTo(panel))

            # Clique explicito do usuario solicita download do original em segundo plano:
            panel._force_download_thumbnail_action()
            self.assertEqual(requests_made[-1], (item['id'], True))
        finally:
            panel.staging_queue.timer.stop()
            panel.close()
            panel.deleteLater()
            self.app.processEvents()

    def test_09_prewarm_dialog_defaults_and_worker_mixed_counters_and_cancel(self):
        folder = self.tmp_dir / 'Evento'
        sub = folder / 'Subpasta'
        sub.mkdir(parents=True)

        p_cached = folder / '01_cached.jpg'
        p_local = folder / '02_local.jpg'
        p_cloud = folder / '03_cloud.jpg'
        p_unavail = folder / '04_unavail.jpg'
        p_sub = sub / '05_sub.jpg'
        for p in (p_cached, p_local, p_cloud, p_unavail, p_sub):
            Image.new('RGB', (100, 80), color=(90, 140, 200)).save(p, format='JPEG')

        # Registrar no SQLite + validacao positiva para os itens de nuvem
        idx = FileIndexer(str(self.db_path))
        try:
            rows = [
                self._make_item(p_cached),
                self._make_item(p_local),
                self._make_item(p_cloud, webContentLink='https://drive.google.com/file/d/1CLOUDITEM00001/view'),
                self._make_item(p_unavail, webContentLink='https://drive.google.com/file/d/1UNAVAILITEM001/view'),
                self._make_item(p_sub),
            ]
            idx.save_files_in_batch(rows, source='local')
            ensure_validation_table(idx.conn)
            idx.cursor.executemany(
                "INSERT OR REPLACE INTO drive_link_validation(local_file_id, drive_id, status, validated_at) "
                "VALUES (?, ?, ?, ?)",
                [
                    (to_canonical_id(str(p_cloud)), '1CLOUDITEM00001', 'trusted_metadata', int(time.time())),
                    (to_canonical_id(str(p_unavail)), '1UNAVAILITEM001', 'trusted_metadata', int(time.time())),
                ],
            )
            idx.conn.commit()
        finally:
            idx.close()

        # Pre-popular cache para 01_cached.jpg usando o mesmo path canonico do SQLite
        cached_item = self._make_item(p_cached)
        cached_item['path'] = to_canonical_id(str(p_cached))
        cached_png = Path(ThumbnailCache.get_thumbnail_cache_path(cached_item, 'png'))
        Image.new('RGB', (48, 48), color=(10, 200, 10)).save(cached_png, format='PNG')

        # Verificar que no dialogo 'Incluir subpastas' vem DESMARCADA por padrao!
        dlg = ThumbnailPrewarmDialog(str(folder), db_name=str(self.db_path))
        try:
            self.assertFalse(dlg.subfolders_cb.isChecked())
        finally:
            dlg.close()
            dlg.deleteLater()
            self.app.processEvents()

        # Coleta sem subpastas deve trazer 4 itens (exclui p_sub)
        collected = collect_folder_thumbnail_items(str(folder), db_name=str(self.db_path), include_subfolders=False)
        self.assertEqual(len(collected), 4)

        fake_svc = _FakeDriveService(
            list_by_parent={
                'DRV_FOLDER_1': [
                    {'id': '1CLOUDITEM00001', 'mimeType': 'image/jpeg', 'hasThumbnail': True,
                     'thumbnailLink': 'https://lh3.googleusercontent.com/cloud1=s220'},
                    {'id': '1UNAVAILITEM001', 'mimeType': 'image/jpeg', 'hasThumbnail': False},
                ]
            }
        )
        cloud_jpeg = _jpeg_bytes(size=(120, 90), color=(30, 190, 70))

        def fake_residency(path_str):
            bn = os.path.basename(path_str)
            if bn in ('03_cloud.jpg', '04_unavail.jpg'):
                return 'non_resident', 'google_drive_virtual_volume'
            return 'resident', 'resident'

        thumb_svc = ThumbnailService(
            db_name=str(self.db_path),
            service_provider=lambda: fake_svc,
            max_workers=2,
        )
        results = []
        try:
            worker = FolderThumbnailPrewarmWorker(
                str(folder),
                db_name=str(self.db_path),
                thumbnail_service=thumb_svc,
                service=fake_svc,
                mode=THUMBNAIL_MODE_AUTO,
                include_subfolders=False,
            )
            worker.finished.connect(lambda st: results.append(st))

            with patch('src.services.thumbnail_service.classify_media_residency', side_effect=fake_residency), \
                 patch('src.services.thumbnail_prewarm.classify_media_residency', side_effect=fake_residency), \
                 patch('src.ui.thumbnails.media_is_resident', side_effect=lambda p: fake_residency(p)[0] == 'resident'), \
                 patch('src.utils.utils.resolve_drive_folder_id_by_path', return_value='DRV_FOLDER_1'), \
                 patch('requests.Session.get', return_value=_FakeHttpResponse(200, cloud_jpeg)):
                worker.run()
        finally:
            self.assertTrue(thumb_svc.shutdown(timeout=2.0))

        self.assertEqual(len(results), 1)
        st = results[0]
        self.assertEqual(st['total'], 4)
        self.assertEqual(st['done'], 4)
        self.assertEqual(st['cached'], 1)
        self.assertEqual(st['generated_local'], 1)
        self.assertEqual(st['downloaded_cloud'], 1)
        self.assertEqual(st['unavailable_online_only'], 1)
        self.assertEqual(st['failed'], 0)
        self.assertFalse(st['cancelled'])
        # Prefetch em lote evitou files().get individuais!
        self.assertEqual(fake_svc.get_calls, [])
        # Subpasta nao foi tocada
        self.assertFalse(ThumbnailCache.is_thumbnail_cached(self._make_item(p_sub)))

    def test_10_prewarm_cancel_preserves_completed_thumbnails_without_deadlock(self):
        folder = self.tmp_dir / 'CancelFolder'
        folder.mkdir()
        items = []
        for i in range(12):
            p = folder / f'img_{i:02d}.jpg'
            Image.new('RGB', (120, 80), color=(i * 15, 80, 120)).save(p, format='JPEG')
            items.append(self._make_item(p))

        thumb_svc = ThumbnailService(max_workers=1)
        finished_stats = []
        worker = FolderThumbnailPrewarmWorker(
            str(folder),
            thumbnail_service=thumb_svc,
            mode=THUMBNAIL_MODE_LOCAL_ONLY,
            include_subfolders=False,
            max_inflight=3,
        )
        worker.finished.connect(lambda st: finished_stats.append(st))

        real_gen = ThumbnailManager.generate_local_thumbnail
        count = {'n': 0}

        def slow_gen(file_item, **kwargs):
            out = real_gen(file_item, **kwargs)
            count['n'] += 1
            if count['n'] == 2:
                worker.cancel()
            time.sleep(0.02)
            return out

        try:
            with patch('src.services.thumbnail_service.ThumbnailManager.generate_local_thumbnail', side_effect=slow_gen):
                worker.run()
        finally:
            thumb_svc.shutdown(timeout=2.0)

        self.assertEqual(len(finished_stats), 1)
        st = finished_stats[0]
        self.assertTrue(st['cancelled'])
        self.assertGreaterEqual(st['generated_local'], 2)
        self.assertLess(st['done'], 12)
        # Todas as miniaturas concluidas antes do cancelamento permanecem no cache!
        cached_now = sum(
            1 for it in items
            if ThumbnailCache.is_thumbnail_cached({**it, 'path': to_canonical_id(it['path'])})
        )
        self.assertEqual(cached_now, st['generated_local'])

    def test_11_dialog_esc_triggers_cancel_and_waits_for_qthread_and_shutdown_reports_alive(self):
        folder = self.tmp_dir / 'EscFolder'
        folder.mkdir()
        for i in range(6):
            p = folder / f'esc_{i}.jpg'
            Image.new('RGB', (100, 80), color=(30, 60, 90)).save(p, format='JPEG')

        started_ev = threading.Event()
        release_ev = threading.Event()
        real_gen = ThumbnailManager.generate_local_thumbnail

        def gated_gen(file_item, **kwargs):
            started_ev.set()
            release_ev.wait(timeout=3.0)
            return real_gen(file_item, **kwargs)

        # 1) Pressionar Esc com QThread real rodando deve cancelar e NAO fechar antes do fim da thread!
        dlg = ThumbnailPrewarmDialog(str(folder), db_name=str(self.db_path))
        dlg.mode_combo.setCurrentIndex(dlg.mode_combo.findData(THUMBNAIL_MODE_LOCAL_ONLY))
        dlg.show()
        self.app.processEvents()

        try:
            with patch('src.services.thumbnail_service.ThumbnailManager.generate_local_thumbnail', side_effect=gated_gen):
                dlg._start()
                self.assertTrue(started_ev.wait(timeout=3.0))
                self.assertTrue(dlg._running)

                # Simula tecla Esc -> chama reject() -> deve cancelar e MANTER dialogo aberto ate a thread encerrar!
                QTest.keyClick(dlg, Qt.Key.Key_Escape)
                self.app.processEvents()
                self.assertTrue(dlg._worker.is_cancelled())
                self.assertTrue(dlg.isVisible())
                self.assertTrue(dlg._running)

                # Libera a operacao simulada em andamento -> worker finaliza, QThread encerra e dialogo fecha limpo!
                release_ev.set()
                deadline = time.monotonic() + 5.0
                while dlg.isVisible() and time.monotonic() < deadline:
                    self.app.processEvents()
                    time.sleep(0.02)

                self.assertFalse(dlg.isVisible())
                self.assertFalse(dlg._running)
                self.assertIsNone(dlg._thread)
        finally:
            release_ev.set()
            dlg.close()
            dlg.deleteLater()
            self.app.processEvents()

        # 2) ThumbnailService.shutdown() retorna False se worker continuar vivo apos o timeout,
        #    e True quando todas as threads efetivamente encerrarem!
        block_ev = threading.Event()
        entered_ev = threading.Event()
        photo = self.tmp_dir / 'slow_shutdown.jpg'
        Image.new('RGB', (80, 80), color=(10, 10, 10)).save(photo, format='JPEG')
        item = self._make_item(photo)

        def blocking_resolve(file_item, **kwargs):
            entered_ev.set()
            block_ev.wait(timeout=3.0)
            return resolve_thumbnail_for_item(file_item, **kwargs)

        svc = ThumbnailService(max_workers=1)
        try:
            with patch('src.services.thumbnail_service.resolve_thumbnail_for_item', side_effect=blocking_resolve):
                svc.request(item, priority=PRIORITY_DETAILS)
                self.assertTrue(entered_ev.wait(timeout=2.0))
                self.assertFalse(svc.shutdown(timeout=0.05))
                self.assertFalse(svc.is_stopped())
                block_ev.set()
                self.assertTrue(svc.shutdown(timeout=2.0))
                self.assertTrue(svc.is_stopped())
        finally:
            block_ev.set()
            svc.shutdown(timeout=2.0)


if __name__ == '__main__':
    unittest.main(verbosity=2)
