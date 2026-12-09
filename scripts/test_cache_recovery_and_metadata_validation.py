"""Testes completos para recuperacao de cache, validacao por metadados, protecao de volume virtual e diagnostico da UI."""

from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image
from PyQt6.QtWidgets import QApplication

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts import recover_thumbnail_cache as rec_mod
from scripts import revalidate_drive_links as reval_mod
from src.database.database import to_canonical_id
from src.drive.link_validation import ensure_validation_table
from src.services.drive_link_validator import (
    GoogleApiClientAdapter,
    MetadataValidationCancelled,
    analyze_metadata_link_validations,
    apply_metadata_link_validations,
    index_local_folder_entries,
)
from src.services.thumbnail_prewarm import FolderThumbnailPrewarmWorker, collect_folder_thumbnail_items
from src.services.thumbnail_service import (
    THUMBNAIL_MODE_AUTO,
    THUMBNAIL_MODE_CLOUD_ONLY,
    ThumbnailService,
    classify_thumbnail_block_reason,
    diagnose_validated_drive_id,
    resolve_thumbnail_for_item,
    resolve_validated_drive_id,
)
from src.ui import thumbnails as thumbs_mod
from src.ui.details_panel import FileDetailsPanel
from src.ui.thumbnail_prewarm_dialog import ThumbnailPrewarmDialog
from src.ui.thumbnails import ThumbnailCache
from src.utils.exif_utils import strip_win_long_path_prefix, win_long_path


def _create_files_db(db_path: Path, rows: list[dict], *, with_validation_table: bool = False) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            CREATE TABLE files (
                file_id TEXT PRIMARY KEY,
                name TEXT,
                path TEXT,
                parentID TEXT,
                size INTEGER,
                modifiedTime INTEGER,
                mimeType TEXT,
                source TEXT,
                webContentLink TEXT,
                thumbnailLink TEXT,
                thumbnailRotation INTEGER DEFAULT 0
            )
            """
        )
        for r in rows:
            conn.execute(
                """
                INSERT INTO files (
                    file_id, name, path, parentID, size, modifiedTime,
                    mimeType, source, webContentLink, thumbnailLink, thumbnailRotation
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    r['file_id'],
                    r.get('name', os.path.basename(r.get('path', ''))),
                    r.get('path', ''),
                    r.get('parentID', os.path.dirname(r.get('path', ''))),
                    r.get('size', 1000),
                    r.get('modifiedTime', 1700000000),
                    r.get('mimeType', 'image/jpeg'),
                    r.get('source', 'local'),
                    r.get('webContentLink', ''),
                    r.get('thumbnailLink', ''),
                    r.get('thumbnailRotation', 0),
                ),
            )
        if with_validation_table:
            ensure_validation_table(conn)
        conn.commit()
    finally:
        conn.close()


def _png_bytes(color=(30, 120, 220)) -> bytes:
    buf = io.BytesIO()
    Image.new('RGB', (48, 48), color=color).save(buf, format='PNG')
    return buf.getvalue()


class FakeDriveAdapter:
    def __init__(
        self,
        items: dict[str, dict],
        children_by_parent: dict[str, list[str]],
        drive_name: str = 'Banco de Imagens',
        children_items_by_parent: dict[str, list[dict]] | None = None,
    ):
        self.items = items
        self.children_by_parent = children_by_parent
        self.children_items_by_parent = children_items_by_parent
        self.drive_name = drive_name
        self.get_calls: list[str] = []

    def get_item(self, file_id: str):
        self.get_calls.append(file_id)
        item = self.items.get(file_id)
        if isinstance(item, Exception):
            raise item
        return item

    def get_drive_name(self, drive_id: str) -> str:
        return self.drive_name

    def list_children_names(self, parent_id: str, drive_id: str | None = None) -> list[str]:
        if self.children_items_by_parent is not None and parent_id in self.children_items_by_parent:
            return [str(ch.get('name') or '') for ch in self.children_items_by_parent[parent_id]]
        return list(self.children_by_parent.get(parent_id, []))

    def list_children_items(self, parent_id: str, drive_id: str | None = None) -> list[dict]:
        if self.children_items_by_parent is not None:
            return list(self.children_items_by_parent.get(parent_id, []))
        res = []
        for item in self.items.values():
            if isinstance(item, dict) and not item.get('trashed'):
                if parent_id in (item.get('parents') or []):
                    res.append(item)
        return res


class CacheCompatibilityAndRecoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_01_cache_key_case_separator_compatibility_legacy_fallback_and_long_path(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cache_dir = Path(tmpdir) / 'thumb_cache'
            cache_dir.mkdir()
            with patch.object(thumbs_mod, 'THUMBNAIL_CACHE_DIR', str(cache_dir)):
                base_upper = {
                    'source': 'local',
                    'path': r'L:\Drives Compartilhados\Banco de Imagens\2024\Foto_A.JPG',
                    'size': 2048,
                    'modifiedTime': 1700001234,
                    'thumbnailRotation': 90,
                }
                base_lower = {**base_upper, 'path': r'l:\drives compartilhados\banco de imagens\2024\foto_a.jpg'}
                base_slash = {**base_upper, 'path': 'L:/Drives Compartilhados/Banco de Imagens/2024/Foto_A.JPG'}
                base_long_pref = {**base_upper, 'path': r'\\?\L:\Drives Compartilhados\Banco de Imagens\2024\Foto_A.JPG'}

                # 1) Chave canonica e identica independentemente de caixa, barras ou prefixo \\?\
                k_up = ThumbnailCache.get_thumbnail_cache_key(base_upper)
                self.assertEqual(k_up, ThumbnailCache.get_thumbnail_cache_key(base_lower))
                self.assertEqual(k_up, ThumbnailCache.get_thumbnail_cache_key(base_slash))
                self.assertEqual(k_up, ThumbnailCache.get_thumbnail_cache_key(base_long_pref))

                # 2) Rotacao diferente continua gerando chave diferente (preserva rotacao manual)
                self.assertNotEqual(
                    k_up,
                    ThumbnailCache.get_thumbnail_cache_key({**base_upper, 'thumbnailRotation': 0}),
                )

                # 3) Fallback legado: miniatura antiga gravada com hash da caixa mista continua acessivel!
                legacy_key = hashlib.sha1(
                    f"{base_upper['path']}|1700001234|2048|rotation=90".encode()
                ).hexdigest()
                self.assertNotEqual(legacy_key, k_up)
                legacy_png = cache_dir / f'{legacy_key}.png'
                legacy_png.write_bytes(_png_bytes((200, 40, 40)))

                self.assertTrue(ThumbnailCache.is_thumbnail_cached(base_upper))
                self.assertEqual(
                    os.path.normcase(ThumbnailCache.get_existing_thumbnail_cache_path(base_upper)),
                    os.path.normcase(str(legacy_png)),
                )

                # 4) Helper win_long_path protege caminhos >260 chars sem mexer em curtos
                short_p = r'C:\curto\a.jpg'
                self.assertEqual(win_long_path(short_p), short_p)
                long_p = r'L:\Drives Compartilhados\Banco de Imagens\\' + ('subpasta\\' * 30) + 'foto.jpg'
                self.assertGreater(len(long_p), 260)
                if sys.platform == 'win32':
                    lp = win_long_path(long_p)
                    self.assertTrue(lp.startswith('\\\\?\\'))
                    self.assertEqual(strip_win_long_path_prefix(lp), os.path.abspath(long_p))

    def test_02_conservative_cache_recovery_analyze_pilot_apply_and_guards(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            cache_dir = tmp / 'thumbnail_cache'
            cache_dir.mkdir()
            old_db = tmp / 'backup_0212.db'
            cur_db = tmp / 'file_index.db'

            # 6 registros no banco antigo (todos com miniatura no cache):
            #  - f1, f2: apenas mudanca de maiusculas/minusculas (devem ir para case_or_sep_only!)
            #  - f3: ja presente na chave canonica atual (already_present)
            #  - f4: mtime alterado (relocated_or_mtime_changed -> NAO aplicar automaticamente)
            #  - f5: rotacao alterada (ambiguous_or_conflict -> bloqueado)
            #  - f6: drive_id divergente (ambiguous_or_conflict -> bloqueado)
            #  - f7: ausente no banco atual (missing_in_current -> preservado intacto)
            old_rows = [
                {'file_id': r'L:\Drives\2024\Foto1.JPG', 'path': r'L:\Drives\2024\Foto1.JPG', 'size': 1001, 'modifiedTime': 100, 'thumbnailRotation': 90, 'webContentLink': 'https://drive.google.com/uc?id=DRV_ID_00000001'},
                {'file_id': r'L:\Drives\2024\Foto2.tif', 'path': r'L:\Drives\2024\Foto2.tif', 'size': 1002, 'modifiedTime': 200, 'thumbnailRotation': 0, 'webContentLink': 'https://drive.google.com/uc?id=DRV_ID_00000002'},
                {'file_id': r'L:\Drives\2024\Foto3.jpg', 'path': r'L:\Drives\2024\Foto3.jpg', 'size': 1003, 'modifiedTime': 300, 'thumbnailRotation': 0, 'webContentLink': 'https://drive.google.com/uc?id=DRV_ID_00000003'},
                {'file_id': r'L:\Drives\2024\Foto4.jpg', 'path': r'L:\Drives\2024\Foto4.jpg', 'size': 1004, 'modifiedTime': 400, 'thumbnailRotation': 0, 'webContentLink': 'https://drive.google.com/uc?id=DRV_ID_00000004'},
                {'file_id': r'L:\Drives\2024\Foto5.jpg', 'path': r'L:\Drives\2024\Foto5.jpg', 'size': 1005, 'modifiedTime': 500, 'thumbnailRotation': 90, 'webContentLink': 'https://drive.google.com/uc?id=DRV_ID_00000005'},
                {'file_id': r'L:\Drives\2024\Foto6.jpg', 'path': r'L:\Drives\2024\Foto6.jpg', 'size': 1006, 'modifiedTime': 600, 'thumbnailRotation': 0, 'webContentLink': 'https://drive.google.com/uc?id=DRV_ID_00000006'},
                {'file_id': r'L:\Drives\2024\Foto7.jpg', 'path': r'L:\Drives\2024\Foto7.jpg', 'size': 1007, 'modifiedTime': 700, 'thumbnailRotation': 0, 'webContentLink': 'https://drive.google.com/uc?id=DRV_ID_00000007'},
            ]
            cur_rows = [
                {'file_id': r'l:\drives\2024\foto1.jpg', 'path': r'l:\drives\2024\foto1.jpg', 'size': 1001, 'modifiedTime': 100, 'thumbnailRotation': 90, 'webContentLink': 'https://drive.google.com/uc?id=DRV_ID_00000001'},
                {'file_id': r'l:\drives\2024\foto2.tif', 'path': r'l:\drives\2024\foto2.tif', 'size': 1002, 'modifiedTime': 200, 'thumbnailRotation': 0, 'webContentLink': 'https://drive.google.com/uc?id=DRV_ID_00000002'},
                {'file_id': r'l:\drives\2024\foto3.jpg', 'path': r'l:\drives\2024\foto3.jpg', 'size': 1003, 'modifiedTime': 300, 'thumbnailRotation': 0, 'webContentLink': 'https://drive.google.com/uc?id=DRV_ID_00000003'},
                {'file_id': r'l:\drives\2024\foto4.jpg', 'path': r'l:\drives\2024\foto4.jpg', 'size': 1004, 'modifiedTime': 999, 'thumbnailRotation': 0, 'webContentLink': 'https://drive.google.com/uc?id=DRV_ID_00000004'},
                {'file_id': r'l:\drives\2024\foto5.jpg', 'path': r'l:\drives\2024\foto5.jpg', 'size': 1005, 'modifiedTime': 500, 'thumbnailRotation': 180, 'webContentLink': 'https://drive.google.com/uc?id=DRV_ID_00000005'},
                {'file_id': r'l:\drives\2024\foto6.jpg', 'path': r'l:\drives\2024\foto6.jpg', 'size': 1006, 'modifiedTime': 600, 'thumbnailRotation': 0, 'webContentLink': 'https://drive.google.com/uc?id=DRV_ID_OTHER_99'},
            ]
            _create_files_db(old_db, old_rows)
            _create_files_db(cur_db, cur_rows)

            # Criar miniaturas antigas no cache (usando path antigo com maiusculas)
            for idx, r in enumerate(old_rows, 1):
                ok_key = rec_mod._local_thumb_key(r['path'], r['modifiedTime'], r['size'], r['thumbnailRotation'])
                (cache_dir / f'{ok_key}.png').write_bytes(_png_bytes((idx * 25, 80, 150)))

            # Foto3 tambem ja existe na chave canonica atual
            f3_canon_key = rec_mod._local_thumb_key(cur_rows[2]['path'], 300, 1003, 0)
            (cache_dir / f'{f3_canon_key}.jpg').write_bytes(b'already-present-jpg')

            # 1) ANALYZE (somente leitura)
            before_files = set(os.listdir(cache_dir))
            plan = rec_mod.analyze_thumbnail_cache_recovery(
                old_db=str(old_db),
                current_db=str(cur_db),
                cache_dir=str(cache_dir),
            )
            self.assertEqual(set(os.listdir(cache_dir)), before_files)
            s = plan['summary']
            self.assertEqual(s['case_or_sep_only'], 2)
            self.assertEqual(s['already_present'], 1)
            self.assertEqual(s['relocated_or_mtime_changed'], 1)
            self.assertEqual(s['ambiguous_or_conflict'], 2)
            self.assertEqual(s['missing_in_current'], 1)

            # 2) Recusa aplicar grupo nao autorizado ou plano adulterado
            with self.assertRaises(ValueError):
                rec_mod.apply_thumbnail_cache_recovery(plan, group='relocated_or_mtime_changed')
            tampered = dict(plan, plan_sha256='0' * 64)
            with self.assertRaises(ValueError):
                rec_mod.apply_thumbnail_cache_recovery(tampered)

            # 3) PILOTO (--limit 1): copia apenas 1 item, preserva original e nao toca no resto
            pilot = rec_mod.apply_thumbnail_cache_recovery(plan, limit=1)
            self.assertEqual(pilot['counts'].get('copied'), 1)
            first_item = plan['case_or_sep_only'][0]
            self.assertTrue((cache_dir / first_item['old_file']).is_file())   # original preservado!
            self.assertTrue((cache_dir / first_item['target_file']).is_file())  # copia criada!

            # 4) Re-aplicar o lote inteiro: o 1o pula como skipped_target_exists (nunca sobrescreve!) e copia o 2o (TIFF)
            full = rec_mod.apply_thumbnail_cache_recovery(plan)
            self.assertEqual(full['counts'].get('skipped_target_exists'), 1)
            self.assertEqual(full['counts'].get('copied'), 1)

            # 5) ThumbnailCache agora reconhece imediatamente ambos os registros do banco atual!
            with patch.object(thumbs_mod, 'THUMBNAIL_CACHE_DIR', str(cache_dir)):
                self.assertTrue(ThumbnailCache.is_thumbnail_cached({**cur_rows[0], 'source': 'local'}))
                self.assertTrue(ThumbnailCache.is_thumbnail_cached({**cur_rows[1], 'source': 'local'}))

    def test_03_revalidate_drive_links_blocks_virtual_volume_and_unknown_residency(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            sample = Path(tmpdir) / 'foto_virtual.jpg'
            sample.write_bytes(b'JPEG-DATA-TEST')

            # 1) Volume virtual do Google Drive Desktop (atributos=0, sem PINNED) -> online_only_pending, NUNCA abre!
            with patch('scripts.revalidate_drive_links.inspect_drive_volume', return_value=(True, 'Google Drive', 'FAT32', '')), \
                 patch('builtins.open', side_effect=AssertionError('NAO pode abrir arquivo em volume virtual!')):
                online, info, err = reval_mod.is_online_only(str(sample))
                self.assertTrue(online)
                self.assertIsNotNone(info)
                self.assertEqual(err, 'online_only_pending')

                budget = reval_mod.HashBudget(10**7, 10**6, allow_online=False)
                digest, berr = budget.md5(str(sample), sample.stat().st_size)
                self.assertEqual(digest, '')
                self.assertEqual(berr, 'online_only_pending')

            # 2) Falha na inspecao do volume -> residency_unknown_pending (fail-closed mesmo com allow_online=True!)
            with patch('scripts.revalidate_drive_links.inspect_drive_volume', return_value=(False, '', '', '')), \
                 patch('builtins.open', side_effect=AssertionError('NAO pode abrir quando residencia e desconhecida!')):
                online2, _info2, err2 = reval_mod.is_online_only(str(sample))
                self.assertTrue(online2)
                self.assertEqual(err2, 'residency_unknown_pending')

                budget2 = reval_mod.HashBudget(10**7, 10**6, allow_online=True)
                digest2, berr2 = budget2.md5(str(sample), sample.stat().st_size)
                self.assertEqual(digest2, '')
                self.assertEqual(berr2, 'residency_unknown_pending')

    def test_04_metadata_only_validator_approves_coherent_blocks_ambiguities_and_unlocks_cloud_thumb(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            db_path = tmp / 'file_index.db'
            cache_dir = tmp / 'thumb_cache'
            cache_dir.mkdir()

            drive_id = '0AOB-ISqqs76_Uk9PVA'
            scan_root = r'L:\Drives Compartilhados\Banco de Imagens'
            folder_target = r'L:\Drives Compartilhados\Banco de Imagens\2024\Evento'

            rows = [
                # 1) Coerente -> deve aprovar trusted_metadata
                {'file_id': to_canonical_id(rf'{folder_target}\ok1.jpg'), 'name': 'ok1.jpg', 'path': to_canonical_id(rf'{folder_target}\ok1.jpg'), 'size': 5000, 'webContentLink': 'https://drive.google.com/uc?id=DRV_OK_00000001'},
                # 2) Coerente -> tambem aprova (usado para testar --limit 1 no apply)
                {'file_id': to_canonical_id(rf'{folder_target}\ok2.jpg'), 'name': 'ok2.jpg', 'path': to_canonical_id(rf'{folder_target}\ok2.jpg'), 'size': 6000, 'webContentLink': 'https://drive.google.com/uc?id=DRV_OK_00000002'},
                # 3) Homonimo na pasta remota -> BLOQUEADO
                {'file_id': to_canonical_id(rf'{folder_target}\dup_remote.jpg'), 'name': 'dup_remote.jpg', 'path': to_canonical_id(rf'{folder_target}\dup_remote.jpg'), 'size': 7000, 'webContentLink': 'https://drive.google.com/uc?id=DRV_HOMO_000003'},
                # 4) Pasta remota diferente -> BLOQUEADO
                {'file_id': to_canonical_id(rf'{folder_target}\wrong_dir.jpg'), 'name': 'wrong_dir.jpg', 'path': to_canonical_id(rf'{folder_target}\wrong_dir.jpg'), 'size': 8000, 'webContentLink': 'https://drive.google.com/uc?id=DRV_DIR_0000004'},
                # 5) Tamanho divergente -> BLOQUEADO
                {'file_id': to_canonical_id(rf'{folder_target}\bad_size.jpg'), 'name': 'bad_size.jpg', 'path': to_canonical_id(rf'{folder_target}\bad_size.jpg'), 'size': 9000, 'webContentLink': 'https://drive.google.com/uc?id=DRV_SIZE_000005'},
                # 6 & 7) Mesmo drive_id em 2 locais -> BLOQUEADOS
                {'file_id': to_canonical_id(rf'{folder_target}\shared_a.jpg'), 'name': 'shared_a.jpg', 'path': to_canonical_id(rf'{folder_target}\shared_a.jpg'), 'size': 4000, 'webContentLink': 'https://drive.google.com/uc?id=DRV_DUP_0000006'},
                {'file_id': to_canonical_id(rf'{folder_target}\shared_b.jpg'), 'name': 'shared_b.jpg', 'path': to_canonical_id(rf'{folder_target}\shared_b.jpg'), 'size': 4000, 'webContentLink': 'https://drive.google.com/uc?id=DRV_DUP_0000006'},
                # 8) Rejeicao anterior em drive_link_validation -> NUNCA sobrescrever!
                {'file_id': to_canonical_id(rf'{folder_target}\prev_rej.jpg'), 'name': 'prev_rej.jpg', 'path': to_canonical_id(rf'{folder_target}\prev_rej.jpg'), 'size': 3000, 'webContentLink': 'https://drive.google.com/uc?id=DRV_REJ_0000008'},
            ]
            _create_files_db(db_path, rows, with_validation_table=True)
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "INSERT INTO drive_link_validation (local_file_id, drive_id, status, validated_at) "
                "VALUES (?, 'DRV_REJ_0000008', 'hash_mismatch', 1700000000)",
                (rows[7]['file_id'],),
            )
            conn.commit()
            conn.close()

            remote_items = {
                'FOLD_2024': {'id': 'FOLD_2024', 'name': '2024', 'mimeType': 'application/vnd.google-apps.folder', 'parents': [drive_id], 'driveId': drive_id, 'trashed': False},
                'FOLD_EVENTO': {'id': 'FOLD_EVENTO', 'name': 'Evento', 'mimeType': 'application/vnd.google-apps.folder', 'parents': ['FOLD_2024'], 'driveId': drive_id, 'trashed': False},
                'FOLD_OUTRA': {'id': 'FOLD_OUTRA', 'name': 'Outra', 'mimeType': 'application/vnd.google-apps.folder', 'parents': ['FOLD_2024'], 'driveId': drive_id, 'trashed': False},
                'DRV_OK_00000001': {'id': 'DRV_OK_00000001', 'name': 'ok1.jpg', 'size': '5000', 'mimeType': 'image/jpeg', 'parents': ['FOLD_EVENTO'], 'driveId': drive_id, 'trashed': False, 'md5Checksum': 'a' * 32, 'hasThumbnail': True, 'thumbnailLink': 'https://lh3.googleusercontent.com/t1=s220'},
                'DRV_OK_00000002': {'id': 'DRV_OK_00000002', 'name': 'ok2.jpg', 'size': '6000', 'mimeType': 'image/jpeg', 'parents': ['FOLD_EVENTO'], 'driveId': drive_id, 'trashed': False, 'md5Checksum': 'b' * 32, 'hasThumbnail': True, 'thumbnailLink': 'https://lh3.googleusercontent.com/t2=s220'},
                'DRV_HOMO_000003': {'id': 'DRV_HOMO_000003', 'name': 'dup_remote.jpg', 'size': '7000', 'mimeType': 'image/jpeg', 'parents': ['FOLD_EVENTO'], 'driveId': drive_id, 'trashed': False, 'hasThumbnail': True},
                'DRV_DIR_0000004': {'id': 'DRV_DIR_0000004', 'name': 'wrong_dir.jpg', 'size': '8000', 'mimeType': 'image/jpeg', 'parents': ['FOLD_OUTRA'], 'driveId': drive_id, 'trashed': False, 'hasThumbnail': True},
                'DRV_SIZE_000005': {'id': 'DRV_SIZE_000005', 'name': 'bad_size.jpg', 'size': '9999', 'mimeType': 'image/jpeg', 'parents': ['FOLD_EVENTO'], 'driveId': drive_id, 'trashed': False, 'hasThumbnail': True},
                'DRV_REJ_0000008': {'id': 'DRV_REJ_0000008', 'name': 'prev_rej.jpg', 'size': '3000', 'mimeType': 'image/jpeg', 'parents': ['FOLD_EVENTO'], 'driveId': drive_id, 'trashed': False, 'hasThumbnail': True},
            }
            children = {
                drive_id: ['2024'],
                'FOLD_2024': ['Evento', 'Outra'],
                'FOLD_EVENTO': ['ok1.jpg', 'ok2.jpg', 'dup_remote.jpg', 'dup_remote.jpg', 'bad_size.jpg', 'prev_rej.jpg'],
                'FOLD_OUTRA': ['wrong_dir.jpg'],
            }
            adapter = FakeDriveAdapter(remote_items, children)

            # Garantia: ZERO abertura de arquivos de midia (nem em L:\)!
            real_open = open

            def spy_open(file, *args, **kwargs):
                if str(file).lower().startswith('l:'):
                    raise AssertionError(f'NAO pode abrir midia durante validacao por metadados: {file}')
                return real_open(file, *args, **kwargs)

            with patch('builtins.open', side_effect=spy_open):
                plan = analyze_metadata_link_validations(
                    db_name=str(db_path),
                    adapter=adapter,
                    scan_roots=[scan_root],
                    expected_drive_id=drive_id,
                    folder_path=folder_target,
                )

            s = plan['summary']
            self.assertEqual(s['eligible_trusted_metadata'], 2)
            self.assertEqual(s['eligible_with_drive_thumbnail'], 2)
            self.assertEqual(s['blocked'], 6)
            reasons = s['blocked_by_reason']
            self.assertEqual(reasons.get('homonymous_remote_name'), 1)
            self.assertEqual(reasons.get('path_hierarchy_mismatch'), 1)
            self.assertEqual(reasons.get('size_mismatch'), 1)
            self.assertEqual(reasons.get('duplicate_drive_id_in_local_db'), 2)
            self.assertEqual(reasons.get('existing_rejection_preserved'), 1)

            # Antes de aplicar: resolve_validated_drive_id bloqueia ok1.jpg com motivo exato 'unvalidated_link'
            did_before, _t, r_before = diagnose_validated_drive_id(rows[0], db_name=str(db_path))
            self.assertIsNone(did_before)
            self.assertEqual(r_before, 'unvalidated_link')

            # Piloto: aplica somente limit=1 (com revalidacao ao vivo no Drive!)
            res_pilot = apply_metadata_link_validations(plan, adapter=adapter, limit=1)
            self.assertEqual(res_pilot['counts'].get('validated'), 1)

            # Agora ok1.jpg esta validado e ok2.jpg ainda nao!
            did_after, _t2, r_after = diagnose_validated_drive_id(rows[0], db_name=str(db_path))
            self.assertEqual(did_after, 'DRV_OK_00000001')
            self.assertEqual(r_after, 'ok')
            self.assertIsNone(resolve_validated_drive_id(rows[1], db_name=str(db_path))[0])

            # Download da miniatura da nuvem funciona para ok1.jpg sem abrir original!
            class FakeResp:
                status_code = 200
                content = _png_bytes((20, 200, 80))

            class FakeSession:
                def get(self, url, headers=None, timeout=None):
                    return FakeResp()

            class FakeDriveSvc:
                def files(self):
                    return self

                def get(self, **kwargs):
                    fid = kwargs['fileId']
                    return SimpleNamespace(execute=lambda: remote_items[fid])

            with patch.object(thumbs_mod, 'THUMBNAIL_CACHE_DIR', str(cache_dir)), \
                 patch('src.services.thumbnail_service.classify_media_residency', return_value=('non_resident', 'google_drive_virtual_volume')):
                outcome = resolve_thumbnail_for_item(
                    rows[0],
                    service=FakeDriveSvc(),
                    db_name=str(db_path),
                    mode=THUMBNAIL_MODE_AUTO,
                    http_session=FakeSession(),
                )
            self.assertEqual(outcome.status, 'downloaded_cloud')
            self.assertTrue(os.path.isfile(outcome.cache_path))

    def test_05_prewarm_dialog_and_details_panel_distinguish_unvalidated_link_and_pending_reasons(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            db_path = tmp / 'file_index.db'
            cache_dir = tmp / 'thumb_cache'
            cache_dir.mkdir()
            folder = tmp / 'PastaTeste'
            folder.mkdir()

            f_unval = folder / 'sem_validacao.jpg'
            f_nolink = folder / 'sem_link.jpg'
            f_nothumb = folder / 'sem_thumb_drive.jpg'
            f_neterr = folder / 'erro_rede.jpg'
            for p in (f_unval, f_nolink, f_nothumb, f_neterr):
                p.write_bytes(b'placeholder')

            rows = [
                {'file_id': to_canonical_id(str(f_unval)), 'name': f_unval.name, 'path': to_canonical_id(str(f_unval)), 'size': 100, 'webContentLink': 'https://drive.google.com/uc?id=DRV_UNVAL_00001'},
                {'file_id': to_canonical_id(str(f_nolink)), 'name': f_nolink.name, 'path': to_canonical_id(str(f_nolink)), 'size': 100, 'webContentLink': ''},
                {'file_id': to_canonical_id(str(f_nothumb)), 'name': f_nothumb.name, 'path': to_canonical_id(str(f_nothumb)), 'size': 100, 'webContentLink': 'https://drive.google.com/uc?id=DRV_NOTH_000003'},
                {'file_id': to_canonical_id(str(f_neterr)), 'name': f_neterr.name, 'path': to_canonical_id(str(f_neterr)), 'size': 100, 'webContentLink': 'https://drive.google.com/uc?id=DRV_NETE_000004'},
            ]
            _create_files_db(db_path, rows, with_validation_table=True)
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "INSERT INTO drive_link_validation (local_file_id, drive_id, status, validated_at) "
                "VALUES (?, 'DRV_NOTH_000003', 'trusted_metadata', 1700000000)",
                (rows[2]['file_id'],),
            )
            conn.execute(
                "INSERT INTO drive_link_validation (local_file_id, drive_id, status, validated_at) "
                "VALUES (?, 'DRV_NETE_000004', 'trusted_metadata', 1700000000)",
                (rows[3]['file_id'],),
            )
            conn.commit()
            conn.close()

            class FakeSvc:
                def files(self):
                    return self

                def get(self, **kwargs):
                    fid = kwargs['fileId']
                    if fid == 'DRV_NOTH_000003':
                        return SimpleNamespace(execute=lambda: {'id': fid, 'hasThumbnail': False})
                    if fid == 'DRV_NETE_000004':
                        def _boom():
                            raise RuntimeError('401 Unauthorized')
                        return SimpleNamespace(execute=_boom)
                    return SimpleNamespace(execute=lambda: {})

            worker = FolderThumbnailPrewarmWorker(
                str(folder),
                db_name=str(db_path),
                thumbnail_service=None,
                service=FakeSvc(),
                mode=THUMBNAIL_MODE_CLOUD_ONLY,
                include_subfolders=False,
            )
            finished_stats = []
            messages = []
            worker.progress.connect(lambda st, msg: messages.append(msg))
            worker.finished.connect(lambda st: finished_stats.append(st))

            with patch.object(thumbs_mod, 'THUMBNAIL_CACHE_DIR', str(cache_dir)), \
                 patch('src.services.thumbnail_prewarm.prefetch_folder_thumbnail_links', return_value={}):
                worker.run()

            self.assertEqual(len(finished_stats), 1)
            st = finished_stats[0]
            self.assertEqual(st['total'], 4)
            self.assertEqual(st['downloaded_cloud'], 0)
            self.assertEqual(st['blocked_unvalidated_link'], 1)
            self.assertEqual(st['blocked_missing_drive_link'], 1)
            self.assertEqual(st['blocked_no_cloud_thumbnail'], 1)
            self.assertEqual(st['blocked_auth_or_network'], 1)
            self.assertIn('pendências', messages[-1].lower())

            # ThumbnailPrewarmDialog mostra "Preparacao concluida com pendencias" e discrimina cada motivo
            dlg = ThumbnailPrewarmDialog(
                str(folder),
                db_name=str(db_path),
                drive_service=FakeSvc(),
            )
            try:
                dlg._on_finished(st)
                self.assertIn('pendências', dlg.status_label.text().lower())
                self.assertIn('não foi validado', dlg.status_label.text().lower())
                self.assertIn('vínculo ainda não validado', dlg.counters_label.text().lower())
                self.assertIn('sem vínculo com o drive', dlg.counters_label.text().lower())
                self.assertIn('drive sem miniatura disponível', dlg.counters_label.text().lower())
                self.assertIn('autenticação ou rede', dlg.counters_label.text().lower())
            finally:
                dlg.deleteLater()
                self.app.processEvents()

            # DetailsPanel exibe aviso especifico quando o motivo e unvalidated_link
            thumb_svc = ThumbnailService(db_name=str(db_path), service_provider=FakeSvc, max_workers=1)
            try:
                fake_parent = SimpleNamespace(
                    thumbnail_service=thumb_svc,
                    request_priority_thumbnail=lambda *a, **k: None,
                )
                with patch.object(thumbs_mod, 'THUMBNAIL_CACHE_DIR', str(cache_dir)):
                    panel = FileDetailsPanel()
                    panel.parent_app = fake_parent
                    panel.current_file_item = rows[0]
                    panel._show_manual_download_button_if_applicable(
                        rows[0],
                        detail='non_resident:google_drive_virtual_volume|unvalidated_link',
                    )
                    self.assertTrue(panel.lbl_thumb_status.isVisibleTo(panel))
                    self.assertIn('não validado', panel.lbl_thumb_status.text().lower())
                    panel.deleteLater()
                    self.app.processEvents()
            finally:
                thumb_svc.shutdown(timeout=2.0)

            self.assertEqual(classify_thumbnail_block_reason('unavailable_online_only', 'unvalidated_link'), 'unvalidated_link')
            self.assertEqual(classify_thumbnail_block_reason('unavailable_online_only', 'missing_drive_link'), 'missing_drive_link')
            self.assertEqual(classify_thumbnail_block_reason('unavailable_online_only', 'drive_no_thumbnail'), 'drive_no_thumbnail')
            self.assertEqual(classify_thumbnail_block_reason('failed', 'auth_or_network:http_401'), 'auth_or_network')

    def test_06_cli_entrypoints_recover_and_validate_end_to_end(self):
        from scripts import validate_drive_links_metadata as val_cli

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            old_db = tmp / 'old.db'
            cur_db = tmp / 'cur.db'
            cache_dir = tmp / 'cache'
            cache_dir.mkdir()
            plan_rec = tmp / 'plan_rec.json'
            rep_rec = tmp / 'rep_rec.json'

            old_p = r'L:\Drives Compartilhados\Banco de Imagens\2024\FotoCli.JPG'
            cur_p = to_canonical_id(old_p)
            _create_files_db(old_db, [{
                'file_id': old_p, 'name': 'FotoCli.JPG', 'path': old_p,
                'size': 2222, 'modifiedTime': 1700005555, 'thumbnailRotation': 0,
                'webContentLink': 'https://drive.google.com/uc?id=DRV_CLI_00000001',
            }])
            _create_files_db(cur_db, [{
                'file_id': cur_p, 'name': 'FotoCli.JPG', 'path': cur_p,
                'size': 2222, 'modifiedTime': 1700005555, 'thumbnailRotation': 0,
                'webContentLink': 'https://drive.google.com/uc?id=DRV_CLI_00000001',
            }])
            old_k = rec_mod._local_thumb_key(old_p, 1700005555, 2222, 0)
            (cache_dir / f'{old_k}.png').write_bytes(_png_bytes((90, 180, 90)))

            # CLI recover analyze -> apply --limit 5
            rc1 = rec_mod.main([
                '--mode', 'analyze',
                '--old-db', str(old_db),
                '--current-db', str(cur_db),
                '--cache-dir', str(cache_dir),
                '--plan', str(plan_rec),
            ])
            self.assertEqual(rc1, 0)
            self.assertTrue(plan_rec.is_file())

            rc2 = rec_mod.main([
                '--mode', 'apply',
                '--plan', str(plan_rec),
                '--limit', '5',
                '--report', str(rep_rec),
            ])
            self.assertEqual(rc2, 0)
            rep_data = json.loads(rep_rec.read_text(encoding='utf-8'))
            self.assertEqual(rep_data['counts'].get('copied'), 1)

            # CLI validate_drive_links_metadata analyze -> apply (com adapter simulado e backup real)
            drive_id = '0AOB-ISqqs76_Uk9PVA'
            settings_file = tmp / 'settings.json'
            settings_file.write_text(json.dumps({
                'production_drive_id': drive_id,
                'scan_folders': [r'L:\Drives Compartilhados\Banco de Imagens'],
            }), encoding='utf-8')
            token_file = tmp / 'token.json'
            token_file.write_text('{}', encoding='utf-8')
            plan_val = tmp / 'plan_val.json'
            rep_val = tmp / 'rep_val.json'

            fake_adapter = FakeDriveAdapter(
                items={
                    'FOLD_2024': {'id': 'FOLD_2024', 'name': '2024', 'mimeType': 'application/vnd.google-apps.folder', 'parents': [drive_id], 'driveId': drive_id, 'trashed': False},
                    'DRV_CLI_00000001': {'id': 'DRV_CLI_00000001', 'name': 'FotoCli.JPG', 'size': '2222', 'mimeType': 'image/jpeg', 'parents': ['FOLD_2024'], 'driveId': drive_id, 'trashed': False, 'md5Checksum': 'c' * 32, 'hasThumbnail': True},
                },
                children_by_parent={
                    drive_id: ['2024'],
                    'FOLD_2024': ['FotoCli.JPG'],
                },
            )
            with patch.object(val_cli, 'OAuthTokenHttpAdapter', return_value=fake_adapter):
                rc3 = val_cli.main([
                    '--mode', 'analyze',
                    '--db', str(cur_db),
                    '--token', str(token_file),
                    '--settings', str(settings_file),
                    '--folder', r'L:\Drives Compartilhados\Banco de Imagens\2024',
                    '--limit', '5',
                    '--plan', str(plan_val),
                ])
                self.assertEqual(rc3, 0)

                rc4 = val_cli.main([
                    '--mode', 'apply',
                    '--db', str(cur_db),
                    '--token', str(token_file),
                    '--plan', str(plan_val),
                    '--limit', '5',
                    '--report', str(rep_val),
                ])
                self.assertEqual(rc4, 0)
            vrep = json.loads(rep_val.read_text(encoding='utf-8'))
            self.assertEqual(vrep['counts'].get('validated'), 1)
            # Backup SQLite automatico foi criado!
            backups = list((tmp / 'backups').glob('cur_pre_meta_validation_*.db'))
            self.assertEqual(len(backups), 1)
            # Vinculo agora resolve positivo!
            did, _t, reason = diagnose_validated_drive_id(
                {'source': 'local', 'file_id': cur_p, 'path': cur_p, 'webContentLink': 'https://drive.google.com/uc?id=DRV_CLI_00000001'},
                db_name=str(cur_db),
            )
            self.assertEqual(did, 'DRV_CLI_00000001')
            self.assertEqual(reason, 'ok')

    def test_07_homonymous_ancestor_folder_blocks_validation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / 'file_index.db'
            drive_id = '0AOB-ISqqs76_Uk9PVA'
            scan_root = r'L:\Drives Compartilhados\Banco de Imagens'
            folder_target = rf'{scan_root}\2024\Evento'
            row = {
                'file_id': to_canonical_id(rf'{folder_target}\foto.jpg'),
                'name': 'foto.jpg',
                'path': to_canonical_id(rf'{folder_target}\foto.jpg'),
                'size': 5000,
                'webContentLink': 'https://drive.google.com/uc?id=DRV_HOMO_ANC_01',
            }
            _create_files_db(db_path, [row], with_validation_table=True)

            remote_items = {
                'FOLD_2024': {'id': 'FOLD_2024', 'name': '2024', 'mimeType': 'application/vnd.google-apps.folder', 'parents': [drive_id], 'driveId': drive_id, 'trashed': False},
                'FOLD_EVENTO_A': {'id': 'FOLD_EVENTO_A', 'name': 'Evento', 'mimeType': 'application/vnd.google-apps.folder', 'parents': ['FOLD_2024'], 'driveId': drive_id, 'trashed': False},
                'DRV_HOMO_ANC_01': {'id': 'DRV_HOMO_ANC_01', 'name': 'foto.jpg', 'size': '5000', 'mimeType': 'image/jpeg', 'parents': ['FOLD_EVENTO_A'], 'driveId': drive_id, 'trashed': False, 'hasThumbnail': True},
            }
            # Caso 1: duas pastas "Evento" dentro de "2024" -> bloqueado como homonymous_ancestor_folder!
            adapter_mid = FakeDriveAdapter(
                items=remote_items,
                children_by_parent={
                    drive_id: ['2024'],
                    'FOLD_2024': ['Evento', 'Evento'],
                    'FOLD_EVENTO_A': ['foto.jpg'],
                },
            )
            plan_mid = analyze_metadata_link_validations(
                db_name=str(db_path),
                adapter=adapter_mid,
                scan_roots=[scan_root],
                expected_drive_id=drive_id,
                folder_path=folder_target,
            )
            self.assertEqual(plan_mid['summary']['eligible_trusted_metadata'], 0)
            self.assertEqual(plan_mid['summary']['blocked_by_reason'].get('homonymous_ancestor_folder'), 1)

            # Caso 2: duas pastas "2024" na raiz do Shared Drive -> tambem bloqueado!
            adapter_root = FakeDriveAdapter(
                items=remote_items,
                children_by_parent={
                    drive_id: ['2024', '2024'],
                    'FOLD_2024': ['Evento'],
                    'FOLD_EVENTO_A': ['foto.jpg'],
                },
            )
            plan_root = analyze_metadata_link_validations(
                db_name=str(db_path),
                adapter=adapter_root,
                scan_roots=[scan_root],
                expected_drive_id=drive_id,
                folder_path=folder_target,
            )
            self.assertEqual(plan_root['summary']['eligible_trusted_metadata'], 0)
            self.assertEqual(plan_root['summary']['blocked_by_reason'].get('homonymous_ancestor_folder'), 1)

    def test_08_apply_revalidates_live_drive_and_global_local_uniqueness(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / 'file_index.db'
            drive_id = '0AOB-ISqqs76_Uk9PVA'
            scan_root = r'L:\Drives Compartilhados\Banco de Imagens'
            folder_target = rf'{scan_root}\2024\Evento'

            rows = [
                {'file_id': to_canonical_id(rf'{folder_target}\f1.jpg'), 'name': 'f1.jpg', 'path': to_canonical_id(rf'{folder_target}\f1.jpg'), 'size': 1001, 'webContentLink': 'https://drive.google.com/uc?id=DRV_LIVE_000001'},
                {'file_id': to_canonical_id(rf'{folder_target}\f2.jpg'), 'name': 'f2.jpg', 'path': to_canonical_id(rf'{folder_target}\f2.jpg'), 'size': 1002, 'webContentLink': 'https://drive.google.com/uc?id=DRV_LIVE_000002'},
                {'file_id': to_canonical_id(rf'{folder_target}\f3.jpg'), 'name': 'f3.jpg', 'path': to_canonical_id(rf'{folder_target}\f3.jpg'), 'size': 1003, 'webContentLink': 'https://drive.google.com/uc?id=DRV_LIVE_000003'},
                {'file_id': to_canonical_id(rf'{folder_target}\f4.jpg'), 'name': 'f4.jpg', 'path': to_canonical_id(rf'{folder_target}\f4.jpg'), 'size': 1004, 'webContentLink': 'https://drive.google.com/uc?id=DRV_LIVE_000004'},
            ]
            _create_files_db(db_path, rows, with_validation_table=True)

            remote_items = {
                'FOLD_2024': {'id': 'FOLD_2024', 'name': '2024', 'mimeType': 'application/vnd.google-apps.folder', 'parents': [drive_id], 'driveId': drive_id, 'trashed': False},
                'FOLD_EVENTO': {'id': 'FOLD_EVENTO', 'name': 'Evento', 'mimeType': 'application/vnd.google-apps.folder', 'parents': ['FOLD_2024'], 'driveId': drive_id, 'trashed': False},
                'FOLD_OUTRA': {'id': 'FOLD_OUTRA', 'name': 'Outra', 'mimeType': 'application/vnd.google-apps.folder', 'parents': ['FOLD_2024'], 'driveId': drive_id, 'trashed': False},
                'DRV_LIVE_000001': {'id': 'DRV_LIVE_000001', 'name': 'f1.jpg', 'size': '1001', 'mimeType': 'image/jpeg', 'parents': ['FOLD_EVENTO'], 'driveId': drive_id, 'trashed': False, 'hasThumbnail': True},
                'DRV_LIVE_000002': {'id': 'DRV_LIVE_000002', 'name': 'f2.jpg', 'size': '1002', 'mimeType': 'image/jpeg', 'parents': ['FOLD_EVENTO'], 'driveId': drive_id, 'trashed': False, 'hasThumbnail': True},
                'DRV_LIVE_000003': {'id': 'DRV_LIVE_000003', 'name': 'f3.jpg', 'size': '1003', 'mimeType': 'image/jpeg', 'parents': ['FOLD_EVENTO'], 'driveId': drive_id, 'trashed': False, 'hasThumbnail': True},
                'DRV_LIVE_000004': {'id': 'DRV_LIVE_000004', 'name': 'f4.jpg', 'size': '1004', 'mimeType': 'image/jpeg', 'parents': ['FOLD_EVENTO'], 'driveId': drive_id, 'trashed': False, 'hasThumbnail': True},
            }
            children = {
                drive_id: ['2024'],
                'FOLD_2024': ['Evento', 'Outra'],
                'FOLD_EVENTO': ['f1.jpg', 'f2.jpg', 'f3.jpg', 'f4.jpg'],
                'FOLD_OUTRA': [],
            }
            adapter = FakeDriveAdapter(remote_items, children)

            plan = analyze_metadata_link_validations(
                db_name=str(db_path),
                adapter=adapter,
                scan_roots=[scan_root],
                expected_drive_id=drive_id,
                folder_path=folder_target,
            )
            self.assertEqual(plan['summary']['eligible_trusted_metadata'], 4)

            # Aplicar sem adapter deve falhar explicitamente!
            with self.assertRaises(ValueError):
                apply_metadata_link_validations(plan, adapter=None)

            # Mutacoes entre analyze e apply:
            # 1) f1 enviado a Lixeira no Drive
            remote_items['DRV_LIVE_000001'] = {**remote_items['DRV_LIVE_000001'], 'trashed': True}
            # 2) f2 movido para outra pasta no Drive
            remote_items['DRV_LIVE_000002'] = {**remote_items['DRV_LIVE_000002'], 'parents': ['FOLD_OUTRA']}
            children['FOLD_OUTRA'] = ['f2.jpg']
            # 3) Outro registro local surgiu no SQLite compartilhando o drive_id de f3
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "INSERT INTO files (file_id, name, path, parentID, size, modifiedTime, mimeType, source, webContentLink) "
                "VALUES (?, 'copia_f3.jpg', ?, ?, 1003, 1700000000, 'image/jpeg', 'local', 'https://drive.google.com/uc?id=DRV_LIVE_000003')",
                (
                    to_canonical_id(rf'{folder_target}\copia_f3.jpg'),
                    to_canonical_id(rf'{folder_target}\copia_f3.jpg'),
                    to_canonical_id(folder_target),
                ),
            )
            conn.commit()
            conn.close()

            res = apply_metadata_link_validations(plan, adapter=adapter)
            self.assertEqual(res['counts'].get('validated'), 1)
            self.assertEqual(res['counts'].get('skipped_live_drive_remote_trashed'), 1)
            self.assertEqual(res['counts'].get('skipped_live_drive_path_hierarchy_mismatch'), 1)
            self.assertEqual(res['counts'].get('skipped_duplicate_drive_id_in_live_db'), 1)
            self.assertEqual(res['skipped_total'], 3)

            # Apenas f4 foi efetivamente gravado em drive_link_validation!
            conn = sqlite3.connect(str(db_path))
            saved_ids = [r[0] for r in conn.execute("SELECT drive_id FROM drive_link_validation").fetchall()]
            conn.close()
            self.assertEqual(saved_ids, ['DRV_LIVE_000004'])

    def test_09_dialog_reports_skipped_candidates_as_pending_never_false_success(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            dlg = ThumbnailPrewarmDialog(tmpdir, db_name=str(Path(tmpdir) / 'x.db'), drive_service=object())
            try:
                dlg._on_validation_finished({
                    'cancelled': False,
                    'summary': {
                        'already_validated': 0,
                        'eligible_trusted_metadata': 5,
                        'blocked': 0,
                        'blocked_by_reason': {},
                    },
                    'applied_counts': {
                        'skipped_db_changed': 3,
                        'skipped_live_drive_remote_trashed': 2,
                    },
                    'skipped_total': 5,
                    'skipped_by_reason': {
                        'skipped_db_changed': 3,
                        'skipped_live_drive_remote_trashed': 2,
                    },
                })
                status_txt = dlg.status_label.text().lower()
                counters_txt = dlg.counters_label.text().lower()
                self.assertIn('pendências', status_txt)
                self.assertNotIn('já estavam validados', status_txt)
                self.assertIn('5 pulado(s)', status_txt)
                self.assertIn('skipped_db_changed', counters_txt)
                self.assertIn('skipped_live_drive_remote_trashed', counters_txt)
            finally:
                dlg.deleteLater()
                self.app.processEvents()

    def test_10_cancelation_between_children_pages_and_rollback_during_apply(self):
        # 1) Cancelamento entre paginas de list_children_names no GoogleApiClientAdapter
        pages_requested = []
        cancel_flag = {'stop': False}

        class PagedDriveService:
            def files(self):
                return self

            def list(self, **kwargs):
                token = kwargs.get('pageToken')
                pages_requested.append(token)
                if token is None:
                    cancel_flag['stop'] = True  # Usuario cancelou apos a pagina 1!
                    return SimpleNamespace(execute=lambda: {
                        'files': [{'id': '1', 'name': 'a.jpg'}],
                        'nextPageToken': 'PAGE_2',
                    })
                return SimpleNamespace(execute=lambda: {
                    'files': [{'id': '2', 'name': 'b.jpg'}],
                })

        paged_adapter = GoogleApiClientAdapter(
            PagedDriveService(),
            cancel_check=lambda: cancel_flag['stop'],
        )
        with self.assertRaises(MetadataValidationCancelled):
            paged_adapter.list_children_names('FOLD_X')
        # A pagina 2 NUNCA chegou a ser requisitada!
        self.assertEqual(pages_requested, [None])

        # 2) Cancelamento durante a transacao de apply faz rollback completo (zero gravacao parcial!)
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / 'file_index.db'
            drive_id = '0AOB-ISqqs76_Uk9PVA'
            scan_root = r'L:\Drives Compartilhados\Banco de Imagens'
            folder_target = rf'{scan_root}\2024\Evento'
            rows = [
                {'file_id': to_canonical_id(rf'{folder_target}\c1.jpg'), 'name': 'c1.jpg', 'path': to_canonical_id(rf'{folder_target}\c1.jpg'), 'size': 2001, 'webContentLink': 'https://drive.google.com/uc?id=DRV_CAN_0000001'},
                {'file_id': to_canonical_id(rf'{folder_target}\c2.jpg'), 'name': 'c2.jpg', 'path': to_canonical_id(rf'{folder_target}\c2.jpg'), 'size': 2002, 'webContentLink': 'https://drive.google.com/uc?id=DRV_CAN_0000002'},
            ]
            _create_files_db(db_path, rows, with_validation_table=True)
            remote_items = {
                'FOLD_2024': {'id': 'FOLD_2024', 'name': '2024', 'mimeType': 'application/vnd.google-apps.folder', 'parents': [drive_id], 'driveId': drive_id, 'trashed': False},
                'FOLD_EVENTO': {'id': 'FOLD_EVENTO', 'name': 'Evento', 'mimeType': 'application/vnd.google-apps.folder', 'parents': ['FOLD_2024'], 'driveId': drive_id, 'trashed': False},
                'DRV_CAN_0000001': {'id': 'DRV_CAN_0000001', 'name': 'c1.jpg', 'size': '2001', 'mimeType': 'image/jpeg', 'parents': ['FOLD_EVENTO'], 'driveId': drive_id, 'trashed': False, 'hasThumbnail': True},
                'DRV_CAN_0000002': {'id': 'DRV_CAN_0000002', 'name': 'c2.jpg', 'size': '2002', 'mimeType': 'image/jpeg', 'parents': ['FOLD_EVENTO'], 'driveId': drive_id, 'trashed': False, 'hasThumbnail': True},
            }
            adapter = FakeDriveAdapter(
                items=remote_items,
                children_by_parent={
                    drive_id: ['2024'],
                    'FOLD_2024': ['Evento'],
                    'FOLD_EVENTO': ['c1.jpg', 'c2.jpg'],
                },
            )
            plan = analyze_metadata_link_validations(
                db_name=str(db_path),
                adapter=adapter,
                scan_roots=[scan_root],
                expected_drive_id=drive_id,
                folder_path=folder_target,
            )
            self.assertEqual(plan['summary']['eligible_trusted_metadata'], 2)

            # Dispara cancelamento EXATAMENTE apos o 1o INSERT dentro da transacao BEGIN IMMEDIATE (prova rollback real!)
            inserted_one = {'yes': False}
            real_connect = sqlite3.connect

            def traced_connect(*args, **kwargs):
                c = real_connect(*args, **kwargs)
                if kwargs.get('isolation_level') is None:
                    def _trace(sql: str):
                        if 'INSERT INTO drive_link_validation' in sql:
                            inserted_one['yes'] = True
                    c.set_trace_callback(_trace)
                return c

            with patch('src.services.drive_link_validator.sqlite3.connect', side_effect=traced_connect):
                with self.assertRaises(MetadataValidationCancelled):
                    apply_metadata_link_validations(
                        plan,
                        adapter=adapter,
                        cancel_check=lambda: inserted_one['yes'],
                    )

            # Confirmou que o 1o INSERT de fato ocorreu dentro da transacao e foi totalmente revertido via rollback!
            self.assertTrue(inserted_one['yes'])
            conn = sqlite3.connect(str(db_path))
            cnt = conn.execute("SELECT COUNT(*) FROM drive_link_validation").fetchone()[0]
            conn.close()
            self.assertEqual(cnt, 0)

    def test_11_index_local_folder_entries_supports_long_paths_dry_run_and_preserves_existing(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            db_path = tmp / 'file_index.db'
            root_folder = tmp / 'PastaAlvo'
            normal_sub = root_folder / 'SubNormal'
            normal_sub.mkdir(parents=True)

            # Criar subpasta que excede 260 chars (MAX_PATH do Windows)
            deep_parts = ['SubPastaLongaComNomeExtensoParaTestarMaxPath_' + str(i) for i in range(6)]
            deep_dir_str = os.path.join(str(root_folder), *deep_parts)
            self.assertGreater(len(deep_dir_str), 260)
            os.makedirs(win_long_path(deep_dir_str), exist_ok=True)

            existing_file = normal_sub / 'ja_existe.jpg'
            existing_file.write_bytes(b'existing-bytes')
            new_normal_file = normal_sub / 'novo_normal.jpg'
            new_normal_file.write_bytes(b'new-normal-bytes')
            new_deep_file_str = os.path.join(deep_dir_str, 'foto_muito_longa.jpg')
            with open(win_long_path(new_deep_file_str), 'wb') as f:
                f.write(b'deep-bytes-12345')

            # Banco com 1 registro ja existente (com description e webContentLink que NAO podem ser tocados!)
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                """
                CREATE TABLE files (
                    file_id TEXT PRIMARY KEY, name TEXT, path TEXT, mimeType TEXT, source TEXT,
                    description TEXT, thumbnailLink TEXT, thumbnailPath TEXT, size INTEGER,
                    modifiedTime INTEGER, createdTime INTEGER, parentId TEXT, webContentLink TEXT,
                    starred INTEGER DEFAULT 0, thumbnailRotation INTEGER DEFAULT 0
                )
                """
            )
            exist_cid = to_canonical_id(str(existing_file))
            conn.execute(
                "INSERT INTO files (file_id, name, path, mimeType, source, description, size, modifiedTime, createdTime, parentId, webContentLink) "
                "VALUES (?, 'ja_existe.jpg', ?, 'image/jpeg', 'local', 'TagPreservada', 14, 1700000000, 1700000000, ?, 'https://drive.google.com/uc?id=DRV_KEEP_00001')",
                (exist_cid, exist_cid, to_canonical_id(str(normal_sub))),
            )
            conn.commit()
            conn.close()

            # 1) Dry-run: encontra os 2 arquivos novos (incluindo o >260 chars), sem alterar o banco!
            dry = index_local_folder_entries(
                db_name=str(db_path),
                folder_path=str(root_folder),
                include_subfolders=True,
                dry_run=True,
            )
            self.assertEqual(dry['new_files'], 2)
            self.assertEqual(dry['inserted_files'], 0)
            self.assertGreaterEqual(dry['long_path_entries'], 1)

            # 2) Aplicacao: insere apenas os novos com caminhos limpos (sem \\?\), preservando o existente!
            applied = index_local_folder_entries(
                db_name=str(db_path),
                folder_path=str(root_folder),
                include_subfolders=True,
                dry_run=False,
            )
            self.assertEqual(applied['inserted_files'], 2)

            conn = sqlite3.connect(str(db_path))
            rows = dict(
                (r[0], (r[1], r[2], r[3]))
                for r in conn.execute("SELECT file_id, path, description, webContentLink FROM files WHERE source='local'").fetchall()
            )
            conn.close()

            deep_cid = to_canonical_id(new_deep_file_str)
            self.assertIn(deep_cid, rows)
            self.assertFalse(rows[deep_cid][0].startswith('\\\\?\\'))
            # Existente 100% preservado!
            self.assertEqual(rows[exist_cid][1], 'TagPreservada')
            self.assertEqual(rows[exist_cid][2], 'https://drive.google.com/uc?id=DRV_KEEP_00001')

            # 3) collect_folder_thumbnail_items tambem encontra o arquivo em >260 chars!
            collected = collect_folder_thumbnail_items(str(root_folder), db_name=str(db_path), include_subfolders=True)
            collected_paths = {to_canonical_id(it['path']) for it in collected}
            self.assertIn(deep_cid, collected_paths)

    def test_12_discover_missing_links_handles_new_links_candidate_restoration_homonyms_and_live_revalidation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / 'file_index.db'
            drive_id = '0AOB-ISqqs76_Uk9PVA'
            scan_root = r'L:\Drives Compartilhados\Banco de Imagens'
            folder_target = rf'{scan_root}\Teste\PastaMista'

            f_ok = to_canonical_id(rf'{folder_target}\sem_link_ok.jpg')
            f_cand_ok = to_canonical_id(rf'{folder_target}\candidato_33_ok.jpg')
            f_cand_bad = to_canonical_id(rf'{folder_target}\candidato_33_div.jpg')
            f_homo_leaf = to_canonical_id(rf'{folder_target}\homonimo.jpg')
            f_homo_sub = to_canonical_id(rf'{folder_target}\SubHomonima\foto_sub.jpg')
            f_bad_size = to_canonical_id(rf'{folder_target}\tam_errado.jpg')
            f_already_used = to_canonical_id(rf'{folder_target}\ja_usado.jpg')
            f_other_owner = to_canonical_id(rf'{scan_root}\OutroAno\dono.jpg')
            f_subdir_rec = to_canonical_id(rf'{folder_target}\SubHomonima')

            rows = [
                # Registro de pasta (mimeType='folder') deve ser ignorado pelo validador!
                {'file_id': f_subdir_rec, 'name': 'SubHomonima', 'path': f_subdir_rec, 'size': 0, 'mimeType': 'folder', 'webContentLink': ''},
                {'file_id': f_ok, 'name': 'sem_link_ok.jpg', 'path': f_ok, 'size': 5001, 'webContentLink': ''},
                {'file_id': f_cand_ok, 'name': 'candidato_33_ok.jpg', 'path': f_cand_ok, 'size': 5002, 'webContentLink': ''},
                {'file_id': f_cand_bad, 'name': 'candidato_33_div.jpg', 'path': f_cand_bad, 'size': 5003, 'webContentLink': ''},
                {'file_id': f_homo_leaf, 'name': 'homonimo.jpg', 'path': f_homo_leaf, 'size': 5004, 'webContentLink': ''},
                {'file_id': f_homo_sub, 'name': 'foto_sub.jpg', 'path': f_homo_sub, 'size': 5005, 'webContentLink': ''},
                {'file_id': f_bad_size, 'name': 'tam_errado.jpg', 'path': f_bad_size, 'size': 5006, 'webContentLink': ''},
                {'file_id': f_already_used, 'name': 'ja_usado.jpg', 'path': f_already_used, 'size': 5007, 'webContentLink': ''},
                {'file_id': f_other_owner, 'name': 'dono.jpg', 'path': f_other_owner, 'size': 5007, 'webContentLink': 'https://drive.google.com/uc?id=DRV_USED_000007'},
            ]
            _create_files_db(db_path, rows, with_validation_table=True)
            conn = sqlite3.connect(str(db_path))
            # Os 2 casos do tipo "33 arquivos": drive_link_validation positivo mas webContentLink vazio
            conn.execute(
                "INSERT INTO drive_link_validation (local_file_id, drive_id, status, validated_at) "
                "VALUES (?, 'DRV_CAND_OK_002', 'trusted_metadata', 1700000000)",
                (f_cand_ok,),
            )
            conn.execute(
                "INSERT INTO drive_link_validation (local_file_id, drive_id, status, validated_at) "
                "VALUES (?, 'DRV_OLD_MISM_99', 'trusted_metadata', 1700000000)",
                (f_cand_bad,),
            )
            conn.commit()
            conn.close()

            f_teste = {'id': 'F_TESTE', 'name': 'Teste', 'mimeType': 'application/vnd.google-apps.folder', 'parents': [drive_id], 'driveId': drive_id, 'trashed': False}
            f_mista = {'id': 'F_MISTA', 'name': 'PastaMista', 'mimeType': 'application/vnd.google-apps.folder', 'parents': ['F_TESTE'], 'driveId': drive_id, 'trashed': False}
            f_sub_1 = {'id': 'F_SUB_1', 'name': 'SubHomonima', 'mimeType': 'application/vnd.google-apps.folder', 'parents': ['F_MISTA'], 'driveId': drive_id, 'trashed': False}
            f_sub_2 = {'id': 'F_SUB_2', 'name': 'SubHomonima', 'mimeType': 'application/vnd.google-apps.folder', 'parents': ['F_MISTA'], 'driveId': drive_id, 'trashed': False}

            d_ok = {'id': 'DRV_DISC_OK_001', 'name': 'sem_link_ok.jpg', 'size': '5001', 'mimeType': 'image/jpeg', 'parents': ['F_MISTA'], 'driveId': drive_id, 'trashed': False, 'hasThumbnail': True}
            d_cand_ok = {'id': 'DRV_CAND_OK_002', 'name': 'candidato_33_ok.jpg', 'size': '5002', 'mimeType': 'image/jpeg', 'parents': ['F_MISTA'], 'driveId': drive_id, 'trashed': False, 'hasThumbnail': True}
            d_cand_real = {'id': 'DRV_CAND_NEW_03', 'name': 'candidato_33_div.jpg', 'size': '5003', 'mimeType': 'image/jpeg', 'parents': ['F_MISTA'], 'driveId': drive_id, 'trashed': False, 'hasThumbnail': True}
            d_homo_1 = {'id': 'DRV_HOMO_A_0004', 'name': 'homonimo.jpg', 'size': '5004', 'mimeType': 'image/jpeg', 'parents': ['F_MISTA'], 'driveId': drive_id, 'trashed': False}
            d_homo_2 = {'id': 'DRV_HOMO_B_0004', 'name': 'homonimo.jpg', 'size': '5004', 'mimeType': 'image/jpeg', 'parents': ['F_MISTA'], 'driveId': drive_id, 'trashed': False}
            d_sub_file = {'id': 'DRV_SUB_0000005', 'name': 'foto_sub.jpg', 'size': '5005', 'mimeType': 'image/jpeg', 'parents': ['F_SUB_1'], 'driveId': drive_id, 'trashed': False}
            d_bad_size = {'id': 'DRV_SIZE_000006', 'name': 'tam_errado.jpg', 'size': '9999', 'mimeType': 'image/jpeg', 'parents': ['F_MISTA'], 'driveId': drive_id, 'trashed': False}
            d_used = {'id': 'DRV_USED_000007', 'name': 'ja_usado.jpg', 'size': '5007', 'mimeType': 'image/jpeg', 'parents': ['F_MISTA'], 'driveId': drive_id, 'trashed': False}

            items_map = {
                x['id']: x for x in (
                    f_teste, f_mista, f_sub_1, f_sub_2,
                    d_ok, d_cand_ok, d_cand_real, d_homo_1, d_homo_2, d_sub_file, d_bad_size, d_used,
                )
            }
            children_items = {
                drive_id: [f_teste],
                'F_TESTE': [f_mista],
                'F_MISTA': [f_sub_1, f_sub_2, d_ok, d_cand_ok, d_cand_real, d_homo_1, d_homo_2, d_bad_size, d_used],
                'F_SUB_1': [d_sub_file],
            }
            adapter = FakeDriveAdapter(items_map, {}, children_items_by_parent=children_items)

            plan = analyze_metadata_link_validations(
                db_name=str(db_path),
                adapter=adapter,
                scan_roots=[scan_root],
                expected_drive_id=drive_id,
                folder_path=folder_target,
                include_subfolders=True,
                discover_missing_links=True,
            )

            s = plan['summary']
            # 7 arquivos reais avaliados (o registro de pasta SubHomonima foi ignorado!)
            self.assertEqual(s['scanned_candidates'], 7)
            self.assertEqual(s['eligible_trusted_metadata'], 2)
            self.assertEqual(s['eligible_link_and_validate'], 2)
            self.assertEqual(s['eligible_restored_candidate'], 1)
            self.assertEqual(s['blocked'], 5)
            br = s['blocked_by_reason']
            self.assertEqual(br.get('existing_validation_drive_id_mismatch'), 1)
            self.assertEqual(br.get('homonymous_remote_name'), 1)
            self.assertEqual(br.get('homonymous_ancestor_folder'), 1)
            self.assertEqual(br.get('size_mismatch'), 1)
            self.assertEqual(br.get('duplicate_drive_id_in_local_db'), 1)

            # Aplicar com revalidacao ao vivo no Drive -> grava webContentLink + drive_link_validation juntos!
            applied = apply_metadata_link_validations(plan, adapter=adapter)
            self.assertEqual(applied['counts'].get('validated'), 2)
            self.assertEqual(applied['linked_count'], 2)
            self.assertEqual(applied['skipped_total'], 0)

            # Conferir que ambos agora tem webContentLink preenchido E passam em diagnose_validated_drive_id!
            did1, _t1, r1 = diagnose_validated_drive_id({'source': 'local', 'file_id': f_ok, 'path': f_ok}, db_name=str(db_path))
            did2, _t2, r2 = diagnose_validated_drive_id({'source': 'local', 'file_id': f_cand_ok, 'path': f_cand_ok}, db_name=str(db_path))
            self.assertEqual((did1, r1), ('DRV_DISC_OK_001', 'ok'))
            self.assertEqual((did2, r2), ('DRV_CAND_OK_002', 'ok'))

            # Re-aplicar o mesmo plano: agora os 2 ja tem webContentLink preenchido -> pulados como skipped_db_changed (nunca sobrescreve!)
            reapplied = apply_metadata_link_validations(plan, adapter=adapter)
            self.assertEqual(reapplied['counts'].get('validated', 0), 0)
            self.assertEqual(reapplied['counts'].get('skipped_db_changed'), 2)

    def test_13_database_update_never_wipes_webcontentlink_with_empty_string(self):
        from src.database.database import FileIndexer

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / 'idx.db'
            indexer = FileIndexer(str(db_path))
            try:
                p = to_canonical_id(r'L:\Drives Compartilhados\Banco de Imagens\2024\keep_link.jpg')
                indexer.save_files_in_batch([{
                    'id': p,
                    'name': 'keep_link.jpg',
                    'path': p,
                    'mimeType': 'image/jpeg',
                    'source': 'local',
                    'description': 'TagOriginal',
                    'thumbnailLink': 'https://lh3.googleusercontent.com/orig',
                    'thumbnailPath': '',
                    'size': 1234,
                    'modifiedTime': 1700000000,
                    'createdTime': 1700000000,
                    'parentId': to_canonical_id(r'L:\Drives Compartilhados\Banco de Imagens\2024'),
                    'webContentLink': 'https://drive.google.com/file/d/DRV_PRESERVE_01/view',
                }], source='local')

                # Atualizar com webContentLink='' e thumbnailLink='' NAO pode apagar os links existentes!
                indexer.update_description(
                    p,
                    'TagNova',
                    thumbnailLink='',
                    webContentLink='',
                    commit=True,
                )
                row = indexer.cursor.execute(
                    "SELECT description, thumbnailLink, webContentLink FROM files WHERE file_id = ?",
                    (p,),
                ).fetchone()
                self.assertEqual(row[0], 'TagNova')
                self.assertEqual(row[1], 'https://lh3.googleusercontent.com/orig')
                self.assertEqual(row[2], 'https://drive.google.com/file/d/DRV_PRESERVE_01/view')
            finally:
                indexer.close()

    def test_14_cli_index_folder_and_discover_missing_links_end_to_end(self):
        from scripts import validate_drive_links_metadata as val_cli

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            scan_root = tmp / 'BancoDeImagens'
            folder_target = scan_root / 'Teste' / 'PastaNova'
            folder_target.mkdir(parents=True)
            img_file = folder_target / 'foto_nova.jpg'
            img_file.write_bytes(b'JPEG-DATA-123456')

            db_path = tmp / 'file_index.db'
            _create_files_db(db_path, [], with_validation_table=True)
            drive_id = '0AOB-ISqqs76_Uk9PVA'
            settings_file = tmp / 'settings.json'
            settings_file.write_text(json.dumps({
                'production_drive_id': drive_id,
                'scan_folders': [str(scan_root)],
            }), encoding='utf-8')
            token_file = tmp / 'token.json'
            token_file.write_text('{}', encoding='utf-8')
            plan_val = tmp / 'plan_disc.json'
            rep_val = tmp / 'rep_disc.json'

            # 1) index-folder --dry-run (nao grava)
            rc_dry = val_cli.main([
                '--mode', 'index-folder',
                '--db', str(db_path),
                '--folder', str(folder_target),
                '--include-subfolders',
                '--dry-run',
            ])
            self.assertEqual(rc_dry, 0)
            conn = sqlite3.connect(str(db_path))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM files").fetchone()[0], 0)
            conn.close()

            # 2) index-folder (cria backup automatico e insere foto_nova.jpg no banco!)
            rc_idx = val_cli.main([
                '--mode', 'index-folder',
                '--db', str(db_path),
                '--folder', str(folder_target),
                '--include-subfolders',
            ])
            self.assertEqual(rc_idx, 0)
            conn = sqlite3.connect(str(db_path))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM files WHERE source='local'").fetchone()[0], 1)
            conn.close()

            # 3) analyze --discover-missing-links -> apply (descobre, revalida ao vivo e grava link + validacao!)
            f_teste = {'id': 'F_T', 'name': 'Teste', 'mimeType': 'application/vnd.google-apps.folder', 'parents': [drive_id], 'driveId': drive_id, 'trashed': False}
            f_nova = {'id': 'F_N', 'name': 'PastaNova', 'mimeType': 'application/vnd.google-apps.folder', 'parents': ['F_T'], 'driveId': drive_id, 'trashed': False}
            d_img = {'id': 'DRV_NEW_CLI_001', 'name': 'foto_nova.jpg', 'size': str(img_file.stat().st_size), 'mimeType': 'image/jpeg', 'parents': ['F_N'], 'driveId': drive_id, 'trashed': False, 'hasThumbnail': True}
            fake_adapter = FakeDriveAdapter(
                items={x['id']: x for x in (f_teste, f_nova, d_img)},
                children_by_parent={},
                children_items_by_parent={
                    drive_id: [f_teste],
                    'F_T': [f_nova],
                    'F_N': [d_img],
                },
            )
            with patch.object(val_cli, 'OAuthTokenHttpAdapter', return_value=fake_adapter):
                rc_an = val_cli.main([
                    '--mode', 'analyze',
                    '--db', str(db_path),
                    '--token', str(token_file),
                    '--settings', str(settings_file),
                    '--folder', str(folder_target),
                    '--include-subfolders',
                    '--discover-missing-links',
                    '--plan', str(plan_val),
                ])
                self.assertEqual(rc_an, 0)

                rc_ap = val_cli.main([
                    '--mode', 'apply',
                    '--db', str(db_path),
                    '--token', str(token_file),
                    '--plan', str(plan_val),
                    '--report', str(rep_val),
                ])
                self.assertEqual(rc_ap, 0)

            rep = json.loads(rep_val.read_text(encoding='utf-8'))
            self.assertEqual(rep['linked_count'], 1)
            self.assertEqual(rep['counts'].get('validated'), 1)
            cid = to_canonical_id(str(img_file))
            did, _t, reason = diagnose_validated_drive_id({'source': 'local', 'file_id': cid, 'path': cid}, db_name=str(db_path))
            self.assertEqual((did, reason), ('DRV_NEW_CLI_001', 'ok'))

    def test_15_reconcile_cancel_and_read_error_never_delete_existing_folders_or_files(self):
        from src.database.database import FileIndexer
        from src.services.path_reconciler import reconcile_moved_paths

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            root = tmp / 'Acervo'
            sub_a = root / 'SubA'
            sub_b = root / 'SubB'
            sub_a.mkdir(parents=True)
            sub_b.mkdir(parents=True)
            file_a = sub_a / 'foto_a.jpg'
            file_b = sub_b / 'foto_b.jpg'
            file_a.write_bytes(b'AAA12345')
            file_b.write_bytes(b'BBB12345')

            db_path = tmp / 'reconcile.db'
            indexer = FileIndexer(str(db_path))
            cid_sub_a = to_canonical_id(str(sub_a))
            cid_sub_b = to_canonical_id(str(sub_b))
            cid_gone = to_canonical_id(str(root / 'SubApagada'))
            cid_fa = to_canonical_id(str(file_a))
            cid_fb = to_canonical_id(str(file_b))
            try:
                indexer.save_files_in_batch([
                    {'id': cid_sub_a, 'name': 'SubA', 'path': cid_sub_a, 'mimeType': 'folder', 'source': 'local', 'size': 0, 'modifiedTime': 100, 'createdTime': 100, 'parentId': ''},
                    {'id': cid_sub_b, 'name': 'SubB', 'path': cid_sub_b, 'mimeType': 'folder', 'source': 'local', 'size': 0, 'modifiedTime': 100, 'createdTime': 100, 'parentId': ''},
                    {'id': cid_gone, 'name': 'SubApagada', 'path': cid_gone, 'mimeType': 'folder', 'source': 'local', 'size': 0, 'modifiedTime': 100, 'createdTime': 100, 'parentId': ''},
                    {'id': cid_fa, 'name': 'foto_a.jpg', 'path': cid_fa, 'mimeType': 'image/jpeg', 'source': 'local', 'size': 8, 'modifiedTime': 100, 'createdTime': 100, 'parentId': cid_sub_a},
                    {'id': cid_fb, 'name': 'foto_b.jpg', 'path': cid_fb, 'mimeType': 'image/jpeg', 'source': 'local', 'size': 8, 'modifiedTime': 100, 'createdTime': 100, 'parentId': cid_sub_b},
                ], source='local')
            finally:
                indexer.close()

            # 1) Cancelamento durante walk_long_path deve propagar excecao e NAO apagar nenhuma pasta/arquivo!
            checks = {'n': 0}

            def cancel_after_root():
                checks['n'] += 1
                return checks['n'] >= 4

            with self.assertRaises(RuntimeError):
                reconcile_moved_paths(str(db_path), [str(root)], cancel_check=cancel_after_root)

            conn = sqlite3.connect(str(db_path))
            fids_after_cancel = {r[0] for r in conn.execute("SELECT file_id FROM files").fetchall()}
            fts_after_cancel = {r[0] for r in conn.execute("SELECT file_id FROM search_index").fetchall()}
            conn.close()
            for expected_id in (cid_sub_a, cid_sub_b, cid_gone, cid_fa, cid_fb):
                self.assertIn(expected_id, fids_after_cancel)
                self.assertIn(expected_id, fts_after_cancel)

            # 2) Erro de leitura (PermissionError) em SubB marca ramo incompleto -> SubB e foto_b preservados,
            #    enquanto SubApagada (realmente removida fora do ramo com erro) e limpa normalmente!
            real_scandir = os.scandir

            def failing_scandir(path):
                if os.path.normcase(strip_win_long_path_prefix(str(path))) == os.path.normcase(str(sub_b)):
                    raise PermissionError('acesso negado simulado em SubB')
                return real_scandir(path)

            with patch('src.utils.exif_utils.os.scandir', side_effect=failing_scandir):
                reconcile_moved_paths(str(db_path), [str(root)])

            conn = sqlite3.connect(str(db_path))
            fids_after_err = {r[0] for r in conn.execute("SELECT file_id FROM files").fetchall()}
            fts_after_err = {r[0] for r in conn.execute("SELECT file_id FROM search_index").fetchall()}
            conn.close()
            self.assertIn(cid_sub_a, fids_after_err)
            self.assertIn(cid_sub_b, fids_after_err)
            self.assertIn(cid_fb, fids_after_err)
            self.assertIn(cid_fb, fts_after_err)
            self.assertNotIn(cid_gone, fids_after_err)

    def test_16_stale_plan_preserves_post_analysis_rejection_for_other_id_and_blocks_validation_drift(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / 'file_index.db'
            drive_id = '0AOB-ISqqs76_Uk9PVA'
            scan_root = r'L:\Drives Compartilhados\Banco de Imagens'
            folder_target = rf'{scan_root}\2024\Evento'

            f1 = to_canonical_id(rf'{folder_target}\f1.jpg')
            f2 = to_canonical_id(rf'{folder_target}\f2.jpg')
            f3 = to_canonical_id(rf'{folder_target}\f3.jpg')
            rows = [
                {'file_id': f1, 'name': 'f1.jpg', 'path': f1, 'size': 3001, 'webContentLink': 'https://drive.google.com/uc?id=DRV_STALE_00001'},
                {'file_id': f2, 'name': 'f2.jpg', 'path': f2, 'size': 3002, 'webContentLink': 'https://drive.google.com/uc?id=DRV_STALE_00002'},
                {'file_id': f3, 'name': 'f3.jpg', 'path': f3, 'size': 3003, 'webContentLink': 'https://drive.google.com/uc?id=DRV_STALE_00003'},
            ]
            _create_files_db(db_path, rows, with_validation_table=True)

            remote_items = {
                'FOLD_2024': {'id': 'FOLD_2024', 'name': '2024', 'mimeType': 'application/vnd.google-apps.folder', 'parents': [drive_id], 'driveId': drive_id, 'trashed': False},
                'FOLD_EVENTO': {'id': 'FOLD_EVENTO', 'name': 'Evento', 'mimeType': 'application/vnd.google-apps.folder', 'parents': ['FOLD_2024'], 'driveId': drive_id, 'trashed': False},
                'DRV_STALE_00001': {'id': 'DRV_STALE_00001', 'name': 'f1.jpg', 'size': '3001', 'mimeType': 'image/jpeg', 'parents': ['FOLD_EVENTO'], 'driveId': drive_id, 'trashed': False, 'hasThumbnail': True},
                'DRV_STALE_00002': {'id': 'DRV_STALE_00002', 'name': 'f2.jpg', 'size': '3002', 'mimeType': 'image/jpeg', 'parents': ['FOLD_EVENTO'], 'driveId': drive_id, 'trashed': False, 'hasThumbnail': True},
                'DRV_STALE_00003': {'id': 'DRV_STALE_00003', 'name': 'f3.jpg', 'size': '3003', 'mimeType': 'image/jpeg', 'parents': ['FOLD_EVENTO'], 'driveId': drive_id, 'trashed': False, 'hasThumbnail': True},
            }
            adapter = FakeDriveAdapter(
                items=remote_items,
                children_by_parent={
                    drive_id: ['2024'],
                    'FOLD_2024': ['Evento'],
                    'FOLD_EVENTO': ['f1.jpg', 'f2.jpg', 'f3.jpg'],
                },
            )

            # 1) Analise inicial aprova os 3 (drive_link_validation ainda vazia)
            stale_plan = analyze_metadata_link_validations(
                db_name=str(db_path),
                adapter=adapter,
                scan_roots=[scan_root],
                expected_drive_id=drive_id,
                folder_path=folder_target,
            )
            self.assertEqual(stale_plan['summary']['eligible_trusted_metadata'], 3)

            # 2) DEPOIS da analise:
            #    - f1 recebe rejeicao hash_mismatch para OUTRO ID
            #    - f2 recebe valid_hash para OUTRO ID
            #    - f3 recebe valid_hash para o MESMO ID (mudou desde a analise!)
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "INSERT INTO drive_link_validation (local_file_id, drive_id, status, validated_at) "
                "VALUES (?, 'DRV_OUTRO_REJ_9', 'hash_mismatch', 1700000100)",
                (f1,),
            )
            conn.execute(
                "INSERT INTO drive_link_validation (local_file_id, drive_id, status, validated_at) "
                "VALUES (?, 'DRV_OUTRO_VAL_9', 'valid_hash', 1700000100)",
                (f2,),
            )
            conn.execute(
                "INSERT INTO drive_link_validation (local_file_id, drive_id, status, validated_at) "
                "VALUES (?, 'DRV_STALE_00003', 'valid_hash', 1700000100)",
                (f3,),
            )
            conn.commit()
            conn.close()

            # 3) Aplicar o plano antigo NAO pode sobrescrever nenhum dos 3!
            res = apply_metadata_link_validations(stale_plan, adapter=adapter)
            self.assertEqual(res['counts'].get('validated', 0), 0)
            self.assertEqual(res['counts'].get('skipped_existing_rejection'), 1)
            self.assertEqual(res['counts'].get('skipped_validation_drive_id_mismatch'), 1)
            self.assertEqual(res['counts'].get('skipped_validation_changed'), 1)
            self.assertEqual(res['skipped_total'], 3)

            # Confirmar no banco que todas as 3 entradas posteriores foram 100% preservadas!
            conn = sqlite3.connect(str(db_path))
            vals = {
                r[0]: (r[1], r[2])
                for r in conn.execute("SELECT local_file_id, drive_id, status FROM drive_link_validation").fetchall()
            }
            conn.close()
            self.assertEqual(vals[f1], ('DRV_OUTRO_REJ_9', 'hash_mismatch'))
            self.assertEqual(vals[f2], ('DRV_OUTRO_VAL_9', 'valid_hash'))
            self.assertEqual(vals[f3], ('DRV_STALE_00003', 'valid_hash'))

            # 4) Nova analise tambem bloqueia f1 (rejeicao) e f2 (divergencia de ID) e reconhece f3 (ja validado)
            fresh_plan = analyze_metadata_link_validations(
                db_name=str(db_path),
                adapter=adapter,
                scan_roots=[scan_root],
                expected_drive_id=drive_id,
                folder_path=folder_target,
            )
            self.assertEqual(fresh_plan['summary']['eligible_trusted_metadata'], 0)
            self.assertEqual(fresh_plan['summary']['already_validated'], 1)
            self.assertEqual(fresh_plan['summary']['blocked_by_reason'].get('existing_rejection_preserved'), 1)
            self.assertEqual(fresh_plan['summary']['blocked_by_reason'].get('existing_validation_drive_id_mismatch'), 1)


if __name__ == '__main__':
    unittest.main(verbosity=2)
