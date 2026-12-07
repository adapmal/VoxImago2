"""Testes automatizados para a classificação por data (pasta raiz de ano > EXIF Date Taken > data do arquivo > desempate estável)."""

from __future__ import annotations

import os
import sqlite3
import struct
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.database.database import FileIndexer
from src.database.search import SearchEngine
from src.services.contextual_queue import QueueCatalog
from src.services.exif_cache_worker import backfill_local_exif_cache
from src.ui.list_update import list_update, sync_single_folder_snapshot
from src.utils.date_sorting import (
    NO_DATE_SENTINEL,
    backfill_folder_year_and_sort_date,
    compute_sort_date,
    date_sort_key,
    extract_exif_date_taken_ts,
    extract_root_year_from_path,
    parse_exif_datetime_to_ts,
)
from src.utils.utils import extrair_ano_banco_imagens


def _ts(year: int, month: int = 1, day: int = 1, hour: int = 0, minute: int = 0, second: int = 0) -> int:
    return int(datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc).timestamp())


def _write_jpeg_with_exif(path: Path, exif_dt: str | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new('RGB', (16, 12), (100, 120, 140))
    if exif_dt:
        exif = img.getexif()
        exif[306] = exif_dt  # DateTime
        exif_ifd = exif.get_ifd(0x8769)
        exif_ifd[36867] = exif_dt  # DateTimeOriginal
        img.save(path, format='JPEG', exif=exif.tobytes())
    else:
        img.save(path, format='JPEG')


def _write_minimal_tiff_raw(path: Path, exif_dt: str) -> None:
    """Cria um arquivo TIFF/ARW mínimo contendo IFD0 -> ExifIFD(34665) -> DateTimeOriginal(36867)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    dt_bytes = exif_dt.encode('ascii') + b'\x00'
    # Header (8 bytes) + IFD0 (2 + 12 + 4 = 18 bytes) -> offset 26
    # ExifIFD at 26: (2 + 12 + 4 = 18 bytes) -> offset 44
    # ASCII string at 44
    header = b'II' + struct.pack('<HI', 42, 8)
    ifd0 = struct.pack('<H', 1) + struct.pack('<HHII', 34665, 4, 1, 26) + struct.pack('<I', 0)
    exif_ifd = struct.pack('<H', 1) + struct.pack('<HHII', 36867, 2, len(dt_bytes), 44) + struct.pack('<I', 0)
    path.write_bytes(header + ifd0 + exif_ifd + dt_bytes)


class DateSortingUnitTests(unittest.TestCase):
    def test_extract_root_year_case_insensitive_and_unbounded(self):
        # Bug original: normcase no Windows deixava 'banco de imagens' em minúsculas
        self.assertEqual(
            2010,
            extract_root_year_from_path(r'l:\drives compartilhados\banco de imagens\2010\2 - casas acolhida\foto.jpg'),
        )
        self.assertEqual(
            2010,
            extrair_ano_banco_imagens(r'l:\drives compartilhados\banco de imagens\2010\2 - casas acolhida\foto.jpg'),
        )
        # Sem limite artificial 1998-2026: anos anteriores e futuros legítimos funcionam
        self.assertEqual(1985, extract_root_year_from_path(r'L:\Drives Compartilhados\Banco de Imagens\1985\antigas\a.jpg'))
        self.assertEqual(1950, extract_root_year_from_path(r'L:\Drives Compartilhados\Banco de Imagens\1950\a.jpg'))
        self.assertEqual(2035, extract_root_year_from_path(r'L:\Drives Compartilhados\Banco de Imagens\2035\futuro\a.jpg'))
        # Sandbox também suportado
        self.assertEqual(2024, extract_root_year_from_path(r'l:\drives compartilhados\_testesbanco\2024\a.jpg'))

        # Fora de pasta raiz de ano -> 0 (mais antigo de todos)
        self.assertEqual(0, extract_root_year_from_path(r'l:\drives compartilhados\banco de imagens\teste\foto.jpg'))
        self.assertEqual(0, extract_root_year_from_path(r'l:\drives compartilhados\banco de imagens\missionários\foto.jpg'))
        self.assertEqual(0, extract_root_year_from_path(r'l:\drives compartilhados\banco de imagens\teste\2024\foto.jpg'))
        self.assertEqual(0, extract_root_year_from_path(r'l:\drives compartilhados\banco de imagens\solto.jpg'))
        self.assertIsNone(extrair_ano_banco_imagens(r'l:\drives compartilhados\banco de imagens\teste\foto.jpg'))

    def test_parse_exif_datetime_and_pre_1970(self):
        self.assertEqual(_ts(2024, 5, 10, 14, 30, 5), parse_exif_datetime_to_ts('2024:05:10 14:30:05'))
        self.assertEqual(_ts(2024, 5, 10, 14, 30, 5), parse_exif_datetime_to_ts('2024-05-10T14:30:05Z'))
        self.assertEqual(_ts(1965, 3, 20, 8, 0, 0), parse_exif_datetime_to_ts('1965:03:20 08:00:00'))
        self.assertIsNone(parse_exif_datetime_to_ts('0000:00:00 00:00:00'))
        self.assertIsNone(parse_exif_datetime_to_ts(''))
        self.assertIsNone(parse_exif_datetime_to_ts(None))

    def test_compute_sort_date_fallback_priority(self):
        exif_ts = _ts(2010, 6, 1)
        mtime = _ts(2025, 4, 5)
        ctime = _ts(2025, 4, 6)
        # 1. EXIF vence modifiedTime e createdTime
        self.assertEqual(exif_ts, compute_sort_date(exif_ts, mtime, ctime))
        # 2. Sem EXIF, vence modifiedTime
        self.assertEqual(mtime, compute_sort_date(None, mtime, ctime))
        # 3. Sem EXIF e sem modifiedTime, cai para createdTime
        self.assertEqual(ctime, compute_sort_date(None, 0, ctime))
        self.assertEqual(ctime, compute_sort_date(None, None, ctime))
        # 4. Nenhuma data -> sentinela estritamente menor que datas pré-1970
        self.assertEqual(NO_DATE_SENTINEL, compute_sort_date(None, 0, 0))
        self.assertLess(NO_DATE_SENTINEL, _ts(1965, 1, 1))


class DateSortingDatabaseAndSearchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, 'test_sort.db')
        self.indexer = FileIndexer(self.db_path)
        self.search = SearchEngine(self.indexer)

    def tearDown(self):
        self.indexer.close()
        self.tmp.cleanup()

    def _seed_items(self):
        base = r'l:\drives compartilhados\banco de imagens'
        items = [
            # Fora de pasta raiz de ano (mesmo com EXIF/mtime de 2026 -> deve ser o MAIS ANTIGO)
            {
                'id': rf'{base}\missionários\sem_ano_2026.jpg',
                'name': 'sem_ano_2026.jpg',
                'path': rf'{base}\missionários\sem_ano_2026.jpg',
                'mimeType': 'image/jpeg',
                'source': 'local',
                'description': 'Missa, teste',
                'size': 100,
                'modifiedTime': _ts(2026, 12, 1),
                'createdTime': _ts(2026, 12, 2),
                'exif_date_taken': _ts(2026, 11, 30),
                'parentId': rf'{base}\missionários',
            },
            # Fora de pasta raiz de ano, sem EXIF (mtime 2020 -> mais antigo que sem_ano_2026)
            {
                'id': rf'{base}\teste\sem_ano_2020.jpg',
                'name': 'sem_ano_2020.jpg',
                'path': rf'{base}\teste\sem_ano_2020.jpg',
                'mimeType': 'image/jpeg',
                'source': 'local',
                'description': 'Missa, teste',
                'size': 100,
                'modifiedTime': _ts(2020, 1, 1),
                'createdTime': _ts(2025, 1, 1),
                'parentId': rf'{base}\teste',
            },
            # Pasta 1995 (antes de 1998!) com mtime de 2025 (download no Windows)
            {
                'id': rf'{base}\1995\foto_1995.jpg',
                'name': 'foto_1995.jpg',
                'path': rf'{base}\1995\foto_1995.jpg',
                'mimeType': 'image/jpeg',
                'source': 'local',
                'description': 'Missa',
                'size': 100,
                'modifiedTime': _ts(2025, 5, 1),
                'createdTime': _ts(2025, 5, 2),
                'parentId': rf'{base}\1995',
            },
            # Pasta 2010: foto A com EXIF 2025 (relogio errado!) -> NUNCA pode passar 2011!
            {
                'id': rf'{base}\2010\sub\foto_2010_exif_2025.jpg',
                'name': 'foto_2010_exif_2025.jpg',
                'path': rf'{base}\2010\sub\foto_2010_exif_2025.jpg',
                'mimeType': 'image/jpeg',
                'source': 'local',
                'description': 'Missa',
                'size': 100,
                'modifiedTime': _ts(2025, 1, 1),
                'createdTime': _ts(2025, 1, 1),
                'exif_date_taken': _ts(2025, 10, 1),
                'parentId': rf'{base}\2010\sub',
            },
            # Pasta 2010: foto B com EXIF 2010-03-01 (mesmo tendo mtime 2025)
            {
                'id': rf'{base}\2010\sub\foto_2010_exif_mar.jpg',
                'name': 'foto_2010_exif_mar.jpg',
                'path': rf'{base}\2010\sub\foto_2010_exif_mar.jpg',
                'mimeType': 'image/jpeg',
                'source': 'local',
                'description': 'Missa',
                'size': 100,
                'modifiedTime': _ts(2025, 8, 1),
                'createdTime': _ts(2025, 8, 2),
                'exif_date_taken': _ts(2010, 3, 1),
                'parentId': rf'{base}\2010\sub',
            },
            # Pasta 2010: foto C sem EXIF, mtime 2010-06-01 (fallback para modifiedTime)
            {
                'id': rf'{base}\2010\sub\foto_2010_noexif_mtime_jun.jpg',
                'name': 'foto_2010_noexif_mtime_jun.jpg',
                'path': rf'{base}\2010\sub\foto_2010_noexif_mtime_jun.jpg',
                'mimeType': 'image/jpeg',
                'source': 'local',
                'description': 'Missa',
                'size': 100,
                'modifiedTime': _ts(2010, 6, 1),
                'createdTime': _ts(2025, 9, 1),
                'parentId': rf'{base}\2010\sub',
            },
            # Pasta 2010: foto D sem EXIF e sem modifiedTime (0), fallback para createdTime 2010-04-01
            {
                'id': rf'{base}\2010\sub\foto_2010_noexif_ctime_abr.jpg',
                'name': 'foto_2010_noexif_ctime_abr.jpg',
                'path': rf'{base}\2010\sub\foto_2010_noexif_ctime_abr.jpg',
                'mimeType': 'image/jpeg',
                'source': 'local',
                'description': 'Missa',
                'size': 100,
                'modifiedTime': 0,
                'createdTime': _ts(2010, 4, 1),
                'parentId': rf'{base}\2010\sub',
            },
            # Pasta 2011 com EXIF 1984 (relogio resetado!) -> ainda vence TODA a pasta 2010!
            {
                'id': rf'{base}\2011\foto_2011_exif_1984.jpg',
                'name': 'foto_2011_exif_1984.jpg',
                'path': rf'{base}\2011\foto_2011_exif_1984.jpg',
                'mimeType': 'image/jpeg',
                'source': 'local',
                'description': 'Missa',
                'size': 100,
                'modifiedTime': _ts(1984, 5, 28),
                'createdTime': _ts(2025, 1, 1),
                'exif_date_taken': _ts(1984, 5, 28),
                'parentId': rf'{base}\2011',
            },
            # Empate exato de ano + sort_date -> desempate estável por nome e file_id
            {
                'id': rf'{base}\2026\b_foto.jpg',
                'name': 'B_foto.jpg',
                'path': rf'{base}\2026\b_foto.jpg',
                'mimeType': 'image/jpeg',
                'source': 'local',
                'description': 'Missa',
                'size': 100,
                'modifiedTime': _ts(2026, 11, 29, 10, 0, 0),
                'createdTime': _ts(2026, 11, 29, 10, 0, 0),
                'exif_date_taken': _ts(2026, 11, 29, 10, 0, 0),
                'parentId': rf'{base}\2026',
            },
            {
                'id': rf'{base}\2026\a_foto.jpg',
                'name': 'a_foto.jpg',
                'path': rf'{base}\2026\a_foto.jpg',
                'mimeType': 'image/jpeg',
                'source': 'local',
                'description': 'Missa',
                'size': 100,
                'modifiedTime': _ts(2026, 11, 29, 10, 0, 0),
                'createdTime': _ts(2026, 11, 29, 10, 0, 0),
                'exif_date_taken': _ts(2026, 11, 29, 10, 0, 0),
                'parentId': rf'{base}\2026',
            },
        ]
        self.indexer.save_files_in_batch(items, source='local')
        self.search.clear_cache()

    def test_hierarchy_navigation_search_and_pagination_identical(self):
        self._seed_items()
        expected_asc = [
            'sem_ano_2020.jpg',              # folder_year=0, sort=2020
            'sem_ano_2026.jpg',              # folder_year=0, sort=2026-11-30 (ainda antes de 1995!)
            'foto_1995.jpg',                 # folder_year=1995
            'foto_2010_exif_mar.jpg',        # folder_year=2010, EXIF 2010-03-01
            'foto_2010_noexif_ctime_abr.jpg',# folder_year=2010, ctime 2010-04-01
            'foto_2010_noexif_mtime_jun.jpg',# folder_year=2010, mtime 2010-06-01
            'foto_2010_exif_2025.jpg',       # folder_year=2010, EXIF 2025-10-01 (preso em 2010!)
            'foto_2011_exif_1984.jpg',       # folder_year=2011, EXIF 1984 (sempre depois de 2010!)
            'a_foto.jpg',                    # folder_year=2026, desempate nome A
            'B_foto.jpg',                    # folder_year=2026, desempate nome B
        ]
        expected_desc = list(reversed(expected_asc))

        # Garantir ZERO acesso a arquivos de mídia (nem open, nem stat em mídia, nem EXIF) durante a ordenação!
        real_stat = os.stat
        def guard_stat(path, *a, **kw):
            if 'banco de imagens' in str(path).lower():
                raise AssertionError(f'Ordenação não pode fazer stat em mídia: {path}')
            return real_stat(path, *a, **kw)

        with patch('builtins.open', side_effect=AssertionError('Ordenação não pode abrir arquivos!')), \
             patch('os.stat', side_effect=guard_stat), \
             patch('src.utils.date_sorting.extract_exif_date_taken_ts', side_effect=AssertionError('Ordenação não pode ler EXIF!')):
            # 1. Navegação sem busca (página cheia)
            nav_asc = [f['name'] for f in self.search.load_files_paged('local', 0, 50, None, 'created_asc')]
            nav_desc = [f['name'] for f in self.search.load_files_paged('local', 0, 50, None, 'created_desc')]
            self.assertEqual(expected_asc, nav_asc)
            self.assertEqual(expected_desc, nav_desc)

            # 2. Busca ("Missa") deve produzir EXATAMENTE a mesma ordem!
            srch_asc = [f['name'] for f in self.search.load_files_paged('local', 0, 50, 'Missa', 'created_asc')]
            srch_desc = [f['name'] for f in self.search.load_files_paged('local', 0, 50, 'Missa', 'created_desc')]
            self.assertEqual(expected_asc, srch_asc)
            self.assertEqual(expected_desc, srch_desc)

            # 3. Paginação (3 por página) ordena o conjunto inteiro ANTES de paginar
            paged_desc = []
            for p in range(4):
                paged_desc.extend(
                    f['name'] for f in self.search.load_files_paged('local', p, 3, 'Missa', 'created_desc')
                )
            self.assertEqual(expected_desc, paged_desc)

            paged_nav_asc = []
            for p in range(4):
                paged_nav_asc.extend(
                    f['name'] for f in self.search.load_files_paged('local', p, 3, None, 'created_asc')
                )
            self.assertEqual(expected_asc, paged_nav_asc)

            # 4. list_update._sort_files bate 100% com o SQLite
            raw_items = self.search.load_files_paged('local', 0, 50, None, 'name_asc')
            self.assertEqual(expected_asc, [f['name'] for f in list_update._sort_files(raw_items, 'created_asc')])
            self.assertEqual(expected_desc, [f['name'] for f in list_update._sort_files(raw_items, 'created_desc')])

    def test_original_created_and_modified_times_never_mutated(self):
        self._seed_items()
        row = self.indexer.cursor.execute(
            "SELECT modifiedTime, createdTime, folder_year, exif_date_taken, sort_date "
            "FROM files WHERE name = 'foto_1995.jpg'"
        ).fetchone()
        self.assertEqual(_ts(2025, 5, 1), row[0])  # modifiedTime original intacto
        self.assertEqual(_ts(2025, 5, 2), row[1])  # createdTime original intacto (sem Jan 1!)
        self.assertEqual(1995, row[2])
        self.assertIsNone(row[3])
        self.assertEqual(_ts(2025, 5, 1), row[4])

    def test_queue_catalog_move_updates_folder_year(self):
        self._seed_items()
        base = r'l:\drives compartilhados\banco de imagens'
        old_path = rf'{base}\2010\sub\foto_2010_exif_mar.jpg'
        new_path = rf'{base}\2014\foto_2010_exif_mar.jpg'
        cat = QueueCatalog(self.db_path)
        try:
            cat.apply({'action': 'move', 'old_path': old_path, 'new_path': new_path})
        finally:
            cat.close()
        row = self.indexer.cursor.execute(
            "SELECT folder_year, exif_date_taken, sort_date FROM files WHERE file_id = ?",
            (new_path,),
        ).fetchone()
        self.assertEqual((2014, _ts(2010, 3, 1), _ts(2010, 3, 1)), row)

    def test_legacy_db_migration_backfills_folder_year_and_sort_date(self):
        legacy_db = os.path.join(self.tmp.name, 'legacy.db')
        conn = sqlite3.connect(legacy_db)
        conn.execute('''
            CREATE TABLE files (
                file_id TEXT PRIMARY KEY, name TEXT, path TEXT, mimeType TEXT,
                source TEXT, description TEXT, thumbnailLink TEXT, thumbnailPath TEXT,
                size INTEGER, modifiedTime INTEGER, createdTime INTEGER, parentId TEXT,
                webContentLink TEXT, starred INTEGER DEFAULT 0
            )
        ''')
        p1 = r'l:\drives compartilhados\banco de imagens\2003\foto.jpg'
        p2 = r'l:\drives compartilhados\banco de imagens\teste\avulsa.jpg'
        conn.execute(
            "INSERT INTO files VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (p1, 'foto.jpg', p1, 'image/jpeg', 'local', '', '', '', 50, _ts(2024, 2, 2), _ts(2025, 1, 1), '', '', 0),
        )
        conn.execute(
            "INSERT INTO files VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (p2, 'avulsa.jpg', p2, 'image/jpeg', 'local', '', '', '', 50, _ts(2026, 2, 2), _ts(2026, 2, 3), '', '', 0),
        )
        conn.commit()
        conn.close()

        idx = FileIndexer(legacy_db)
        try:
            rows = dict(idx.cursor.execute("SELECT name, folder_year FROM files").fetchall())
            self.assertEqual(2003, rows['foto.jpg'])
            self.assertEqual(0, rows['avulsa.jpg'])
            # createdTime original preservado
            ct = idx.cursor.execute("SELECT createdTime FROM files WHERE name='foto.jpg'").fetchone()[0]
            self.assertEqual(_ts(2025, 1, 1), ct)
        finally:
            idx.close()

    def test_drive_update_description_propagates_exif_without_touching_local_mtime(self):
        self._seed_items()
        base = r'l:\drives compartilhados\banco de imagens'
        fid = rf'{base}\2010\sub\foto_2010_noexif_mtime_jun.jpg'
        exif_from_drive = _ts(2010, 2, 15, 9, 30, 0)
        ok = self.indexer.update_description(
            fid,
            'Missa, Brasil',
            commit=True,
            allow_empty_override=False,
            exif_date_taken=exif_from_drive,
        )
        self.assertTrue(ok)
        row = self.indexer.cursor.execute(
            "SELECT modifiedTime, createdTime, exif_date_taken, sort_date, description FROM files WHERE file_id = ?",
            (fid,),
        ).fetchone()
        self.assertEqual(_ts(2010, 6, 1), row[0])      # local modifiedTime intacto
        self.assertEqual(_ts(2025, 9, 1), row[1])      # local createdTime intacto
        self.assertEqual(exif_from_drive, row[2])      # EXIF vindo do Drive salvo
        self.assertEqual(exif_from_drive, row[3])      # sort_date atualizado
        self.assertEqual('Missa, Brasil', row[4])

    def test_mixed_local_and_drive_global_sorting_before_pagination(self):
        self._seed_items()
        # Adicionar pasta raiz '2015' + subpasta + arquivo somente no Drive (sem path local)
        drive_items = [
            {
                'id': 'drv_yr_2015',
                'name': '2015',
                'path': None,
                'mimeType': 'application/vnd.google-apps.folder',
                'source': 'drive',
                'description': '',
                'size': 0,
                'modifiedTime': _ts(2015, 1, 1),
                'createdTime': _ts(2015, 1, 1),
                'parentId': 'shared_drive_root',
            },
            {
                'id': 'drv_file_2015',
                'name': 'somente_drive_2015.jpg',
                'path': None,
                'mimeType': 'image/jpeg',
                'source': 'drive',
                'description': 'Missa',
                'size': 200,
                'modifiedTime': _ts(2025, 1, 1),
                'createdTime': _ts(2025, 1, 1),
                'exif_date_taken': _ts(2015, 8, 10),
                'parentId': 'drv_yr_2015',
            },
            {
                'id': 'drv_file_sem_ano',
                'name': 'somente_drive_sem_ano.jpg',
                'path': None,
                'mimeType': 'image/jpeg',
                'source': 'drive',
                'description': 'Missa',
                'size': 200,
                'modifiedTime': _ts(2026, 12, 5),
                'createdTime': _ts(2026, 12, 5),
                'parentId': 'pasta_desconhecida',
            },
        ]
        self.indexer.save_files_in_batch(drive_items, source='drive')
        backfill_folder_year_and_sort_date(self.indexer.conn)
        self.search.clear_cache()

        # Paginar local+drive juntos (source=None) de 4 em 4 e comparar com lista completa
        full = [f['name'] for f in self.search.load_files_paged(None, 0, 100, None, 'created_desc')]
        paged = []
        for pg in range(5):
            paged.extend(f['name'] for f in self.search.load_files_paged(None, pg, 4, None, 'created_desc'))
        self.assertEqual(full, paged)
        # somente_drive_2015.jpg (ano 2015) deve ficar entre 2026 e 2011!
        self.assertLess(full.index('a_foto.jpg'), full.index('somente_drive_2015.jpg'))
        self.assertLess(full.index('somente_drive_2015.jpg'), full.index('foto_2011_exif_1984.jpg'))
        # somente_drive_sem_ano.jpg (ano 0) deve ficar no bloco mais antigo (depois de 1995 em DESC!)
        self.assertGreater(full.index('somente_drive_sem_ano.jpg'), full.index('foto_1995.jpg'))


class ExifBackfillAndSyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / 'Banco de Imagens'
        self.folder_2010 = self.root / '2010' / 'Missa'
        self.folder_2010.mkdir(parents=True)
        self.db_path = os.path.join(self.tmp.name, 'exif_test.db')
        self.indexer = FileIndexer(self.db_path)

    def tearDown(self):
        self.indexer.close()
        self.tmp.cleanup()

    def test_backfill_reads_jpeg_and_arw_skips_online_only_and_supports_cancel(self):
        jpg_exif = self.folder_2010 / 'com_exif.jpg'
        jpg_noexif = self.folder_2010 / 'sem_exif.jpg'
        arw_exif = self.folder_2010 / 'sony_raw.arw'
        jpg_online = self.folder_2010 / 'somente_online.jpg'

        _write_jpeg_with_exif(jpg_exif, '2010:07:15 16:45:00')
        _write_jpeg_with_exif(jpg_noexif, None)
        _write_minimal_tiff_raw(arw_exif, '2010:07:16 09:00:00')
        _write_jpeg_with_exif(jpg_online, '2010:07:17 11:00:00')

        # Sincronizar pasta no DB
        summary_sync = sync_single_folder_snapshot(self.db_path, str(self.folder_2010))
        self.assertEqual(4, summary_sync['added'])
        # Inserir metadados de usuário para confirmar que o worker EXIF nunca os sobrescreve
        fid_exif = os.path.normcase(os.path.normpath(str(jpg_exif)))
        self.indexer.cursor.execute(
            "UPDATE files SET description = 'TAG_PRESERVADA', starred = 1, thumbnailRotation = 90 WHERE file_id = ?",
            (fid_exif,),
        )
        self.indexer.conn.commit()

        # Simular arquivo somente-online: media_is_resident retorna False para somente_online.jpg
        online_norm = os.path.normcase(os.path.normpath(str(jpg_online)))
        real_resident = __import__('src.utils.exif_utils', fromlist=['media_is_resident']).media_is_resident

        def fake_resident(p):
            if p and os.path.normcase(os.path.normpath(p)) == online_norm:
                return False
            return real_resident(p)

        with patch('src.services.exif_cache_worker.media_is_resident', side_effect=fake_resident), \
             patch('src.utils.date_sorting.media_is_resident', side_effect=fake_resident):
            res = backfill_local_exif_cache(self.db_path, batch_size=2)

        self.assertFalse(res['cancelled'])
        self.assertEqual(3, res['scanned'])
        self.assertEqual(2, res['updated_with_exif'])
        self.assertEqual(1, res['checked_no_exif'])
        self.assertEqual(1, res['skipped_online_only'])

        # Verificar EXIF salvo em JPEG e ARW, metadados preservados e online-only intacto
        row_jpg = self.indexer.cursor.execute(
            "SELECT folder_year, exif_date_taken, sort_date, description, starred, thumbnailRotation "
            "FROM files WHERE file_id = ?",
            (fid_exif,),
        ).fetchone()
        self.assertEqual(
            (2010, _ts(2010, 7, 15, 16, 45, 0), _ts(2010, 7, 15, 16, 45, 0), 'TAG_PRESERVADA', 1, 90),
            row_jpg,
        )

        fid_arw = os.path.normcase(os.path.normpath(str(arw_exif)))
        row_arw = self.indexer.cursor.execute(
            "SELECT folder_year, exif_date_taken, sort_date FROM files WHERE file_id = ?",
            (fid_arw,),
        ).fetchone()
        self.assertEqual((2010, _ts(2010, 7, 16, 9, 0, 0), _ts(2010, 7, 16, 9, 0, 0)), row_arw)

        row_online = self.indexer.cursor.execute(
            "SELECT exif_date_taken, exif_checked_mtime FROM files WHERE file_id = ?",
            (online_norm,),
        ).fetchone()
        self.assertEqual((None, None), row_online)

        # Re-execução pula arquivos já conferidos sem reabrir
        with patch('src.services.exif_cache_worker.media_is_resident', side_effect=fake_resident), \
             patch('src.utils.date_sorting.media_is_resident', side_effect=fake_resident):
            res2 = backfill_local_exif_cache(self.db_path)
        self.assertEqual(0, res2['scanned'])
        self.assertEqual(1, res2['skipped_online_only'])

        # Cancelamento cooperativo imediato
        res_cancel = backfill_local_exif_cache(self.db_path, cancel_check=lambda: True)
        self.assertTrue(res_cancel['cancelled'])
        self.assertEqual(0, res_cancel['scanned'])


if __name__ == '__main__':
    unittest.main()
