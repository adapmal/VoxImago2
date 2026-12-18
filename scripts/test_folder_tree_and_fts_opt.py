"""Testes automatizados para a otimizacao FTS5 em database.py e varredura assincrona
controlada em FolderFileSystemModel (folder_tree_widget.py).
"""

from __future__ import annotations

import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt6.QtCore import QDir, QTimer
from PyQt6.QtWidgets import QApplication, QMainWindow, QTreeView

from src.database.database import FileIndexer, ensure_local_missing_pending_table
from src.services.thumbnail_service import ThumbnailService
from src.ui.folder_tree_widget import FolderFileSystemModel, FolderTreeWidget
from src.ui.staging_queue import StagingQueue
from src.ui.ui import DriveFileGalleryApp


class DatabaseFtsBulkDeleteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / 'test_fts.db'

    def tearDown(self):
        self.tmp.cleanup()

    def test_01_normalize_local_case_and_duplicates_bulk_fts_and_idempotency(self):
        idx = FileIndexer(str(self.db_path))
        try:
            # Confirma integracao preservada com recursos atuais do banco
            ensure_local_missing_pending_table(idx.conn)
            cols = {r[1] for r in idx.cursor.execute('PRAGMA table_info(files)').fetchall()}
            self.assertTrue({'folder_year', 'exif_date_taken', 'sort_date'}.issubset(cols))

            # Inserir 150 pares duplicados em caixa mista + 100 unicos
            with idx.conn:
                for i in range(150):
                    lo = rf'c:\acervo\2024\foto_{i:03d}.jpg'
                    hi = rf'C:\Acervo\2024\Foto_{i:03d}.jpg'
                    idx.cursor.execute(
                        "INSERT INTO files(file_id, name, path, mimeType, source, description, parentId, size, modifiedTime) "
                        "VALUES (?, ?, ?, 'image/jpeg', 'local', '', ?, 100, 1000)",
                        (lo, f'foto_{i:03d}.jpg', lo, r'c:\acervo\2024'),
                    )
                    idx.cursor.execute(
                        "INSERT INTO search_index(file_id, name, description, source, normalized_name, normalized_description) "
                        "VALUES (?, ?, '', 'local', ?, '')",
                        (lo, f'foto_{i:03d}.jpg', f'foto {i:03d} jpg'),
                    )
                    # A versao em caixa mista tem descricao — deve vencer na deduplicacao!
                    idx.cursor.execute(
                        "INSERT INTO files(file_id, name, path, mimeType, source, description, parentId, size, modifiedTime) "
                        "VALUES (?, ?, ?, 'image/jpeg', 'local', ?, ?, 100, 1000)",
                        (hi, f'Foto_{i:03d}.jpg', hi, f'Missa {i}', r'C:\Acervo\2024'),
                    )
                    idx.cursor.execute(
                        "INSERT INTO search_index(file_id, name, description, source, normalized_name, normalized_description) "
                        "VALUES (?, ?, ?, 'local', ?, ?)",
                        (hi, f'Foto_{i:03d}.jpg', f'Missa {i}', f'foto {i:03d} jpg', f'missa {i}'),
                    )
                for j in range(100):
                    u = rf'c:\acervo\2024\unico_{j:03d}.jpg'
                    idx.cursor.execute(
                        "INSERT INTO files(file_id, name, path, mimeType, source, description, parentId, size, modifiedTime) "
                        "VALUES (?, ?, ?, 'image/jpeg', 'local', 'Unico', ?, 100, 1000)",
                        (u, f'unico_{j:03d}.jpg', u, r'c:\acervo\2024'),
                    )
                    idx.cursor.execute(
                        "INSERT INTO search_index(file_id, name, description, source, normalized_name, normalized_description) "
                        "VALUES (?, ?, 'Unico', 'local', ?, 'unico')",
                        (u, f'unico_{j:03d}.jpg', f'unico {j:03d} jpg'),
                    )

            idx._normalize_local_case_and_duplicates()

            total_files = idx.cursor.execute("SELECT COUNT(*) FROM files WHERE source='local'").fetchone()[0]
            total_fts = idx.cursor.execute("SELECT COUNT(*) FROM search_index WHERE source='local'").fetchone()[0]
            self.assertEqual(total_files, 250)
            self.assertEqual(total_fts, 250)
            ok, reason = idx.search_index_is_consistent()
            self.assertTrue(ok, reason)

            # A descricao da copia vencedora foi preservada e o file_id foi canonizado
            sample_desc = idx.cursor.execute(
                "SELECT description FROM files WHERE file_id = ?",
                (r'c:\acervo\2024\foto_010.jpg',),
            ).fetchone()[0]
            self.assertEqual(sample_desc, 'Missa 10')

            # Reexecucao deve ser idempotente (nenhuma perda nem alteracao)
            idx._normalize_local_case_and_duplicates()
            self.assertEqual(idx.cursor.execute("SELECT COUNT(*) FROM files").fetchone()[0], 250)
            self.assertEqual(idx.cursor.execute("SELECT COUNT(*) FROM search_index").fetchone()[0], 250)
        finally:
            idx.close()

    def test_02_normalize_rollback_preserves_records_on_failure(self):
        idx = FileIndexer(str(self.db_path))
        try:
            lo = r'c:\acervo\2024\dup.jpg'
            hi = r'C:\Acervo\2024\Dup.jpg'
            with idx.conn:
                for fid, desc in ((lo, ''), (hi, 'Guadalupe')):
                    idx.cursor.execute(
                        "INSERT INTO files(file_id, name, path, mimeType, source, description, parentId, size, modifiedTime) "
                        "VALUES (?, 'dup.jpg', ?, 'image/jpeg', 'local', ?, ?, 100, 1000)",
                        (fid, fid, desc, r'c:\acervo\2024'),
                    )
                    idx.cursor.execute(
                        "INSERT INTO search_index(file_id, name, description, source, normalized_name, normalized_description) "
                        "VALUES (?, 'dup.jpg', ?, 'local', 'dup jpg', ?)",
                        (fid, desc, desc.lower()),
                    )

            # Simula falha no meio da transacao (ao deletar da search_index) -> rollback integral!
            orig_cursor = idx.cursor

            class _FailingCursor:
                def __getattr__(self, name):
                    return getattr(orig_cursor, name)

                def execute(self, sql, *args, **kwargs):
                    if 'DELETE FROM search_index' in sql:
                        raise sqlite3.OperationalError('simulated mid-tx error')
                    return orig_cursor.execute(sql, *args, **kwargs)

                def executemany(self, sql, *args, **kwargs):
                    return orig_cursor.executemany(sql, *args, **kwargs)

            idx.cursor = _FailingCursor()
            try:
                idx._normalize_local_case_and_duplicates()
            finally:
                idx.cursor = orig_cursor

            # Ambos os registros devem permanecer intactos apos rollback
            self.assertEqual(idx.cursor.execute("SELECT COUNT(*) FROM files").fetchone()[0], 2)
            self.assertEqual(idx.cursor.execute("SELECT COUNT(*) FROM search_index").fetchone()[0], 2)
        finally:
            idx.close()


class FolderTreeAsyncScanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _active_scan_threads(self) -> list[threading.Thread]:
        return [t for t in threading.enumerate() if t.name == 'VoxImagoFolderScan' and t.is_alive()]

    def test_03_os_path_exists_does_not_block_ui_thread(self):
        root = self.tmp_dir / 'CloudRoot'
        (root / '2024' / 'Evento').mkdir(parents=True)

        ui_tid = threading.get_ident()
        exists_threads: list[int] = []
        entered_exists = threading.Event()
        release_exists = threading.Event()
        real_exists = os.path.exists

        def slow_exists(path):
            if os.path.normcase(str(path)) == os.path.normcase(str(root)):
                exists_threads.append(threading.get_ident())
                entered_exists.set()
                release_exists.wait(timeout=3.0)
            return real_exists(path)

        with patch('src.ui.folder_tree_widget.os.path.exists', side_effect=slow_exists), \
             patch.object(FolderFileSystemModel, '_load_parents_from_db', return_value=None):
            t0 = time.perf_counter()
            model = FolderFileSystemModel(None, root_dir=str(root))
            elapsed = time.perf_counter() - t0
            try:
                # __init__ na thread da UI nao deve esperar slow_exists!
                self.assertLess(elapsed, 0.3)
                self.assertTrue(entered_exists.wait(timeout=2.0))
                self.assertNotIn(ui_tid, exists_threads)
            finally:
                release_exists.set()
                self.assertTrue(model.stop_background_scan(timeout=3.0))
                model.deleteLater()
                self.app.processEvents()

    def test_04_single_worker_no_thread_accumulation_and_refresh_none_invalidates_stale(self):
        root_a = self.tmp_dir / 'RootA'
        (root_a / 'SubA1' / 'LeafA').mkdir(parents=True)
        root_b = self.tmp_dir / 'RootB'
        (root_b / 'SubB1' / 'LeafB').mkdir(parents=True)

        walk_started = threading.Event()
        walk_release = threading.Event()
        real_walk = os.walk

        def gated_walk(top, *args, **kwargs):
            if os.path.normcase(str(top)) == os.path.normcase(str(root_a)):
                walk_started.set()
                walk_release.wait(timeout=3.0)
            yield from real_walk(top, *args, **kwargs)

        with patch('src.ui.folder_tree_widget.os.walk', side_effect=gated_walk), \
             patch.object(FolderFileSystemModel, '_load_parents_from_db', return_value=None):
            model = FolderFileSystemModel(None, root_dir=str(root_a))
            try:
                self.assertTrue(walk_started.wait(timeout=2.0))

                # Varios recarregamentos sucessivos nao podem acumular varias threads!
                for _ in range(4):
                    model.refresh_subdirs_cache(str(root_b))
                self.assertLessEqual(len(self._active_scan_threads()), 1)

                # Chamar refresh_subdirs_cache(None) deve invalidar QUALQUER varredura anterior!
                model.refresh_subdirs_cache(None)
                walk_release.set()

                # Aguarda o worker encerrar e processa sinais Qt pendentes
                deadline = time.monotonic() + 3.0
                while model.is_disk_scan_running() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.app.processEvents()

                # Cache recem-limpo NAO pode ter sido repovoado por RootA nem RootB!
                self.assertEqual(model._known_parent_folders, set())
                self.assertEqual(len(self._active_scan_threads()), 0)
            finally:
                walk_release.set()
                self.assertTrue(model.stop_background_scan(timeout=3.0))
                model.deleteLater()
                self.app.processEvents()

    def test_05_controlled_shutdown_and_treeview_preserves_selection_and_expansion(self):
        root = self.tmp_dir / 'TreeRoot'
        sub1 = root / '2024'
        sub2 = sub1 / 'Guadalupe'
        sub2.mkdir(parents=True)
        (root / '2025' / 'Natal').mkdir(parents=True)

        with patch.object(FolderFileSystemModel, '_load_parents_from_db', return_value=None):
            model = FolderFileSystemModel(None, root_dir=None)
            model.setFilter(QDir.Filter.Dirs | QDir.Filter.NoDotAndDotDot)
            model.setRootPath(str(root))

            view = QTreeView()
            view.setModel(model)
            view.setRootIndex(model.index(str(root)))
            view.show()
            self.app.processEvents()

            try:
                idx_2024 = model.index(str(sub1))
                self.assertTrue(idx_2024.isValid())
                view.expand(idx_2024)
                view.setCurrentIndex(idx_2024)
                self.app.processEvents()
                self.assertTrue(view.isExpanded(idx_2024))

                # Emissao de lote em segundo plano nao deve derrubar selecao nem expansao!
                gen = model._scan_state['gen']
                model._on_disk_parents_loaded(gen, {os.path.normcase(str(root / '2025'))})
                self.app.processEvents()

                self.assertTrue(view.isExpanded(model.index(str(sub1))))
                self.assertEqual(
                    os.path.normcase(model.filePath(view.currentIndex())),
                    os.path.normcase(str(sub1)),
                )
            finally:
                self.assertTrue(model.stop_background_scan(timeout=2.0))
                view.close()
                view.deleteLater()
                model.deleteLater()
                self.app.processEvents()

        # Verificar que FolderTreeWidget mantem prepareFolderThumbnailsRequested e stop_background_scan
        self.assertTrue(hasattr(FolderTreeWidget, 'prepareFolderThumbnailsRequested'))
        self.assertTrue(hasattr(FolderTreeWidget, 'stop_background_scan'))


class MainWindowCloseEventTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _make_harness_window(self, root_dir: str | None = None):
        class _HarnessMainWindow(DriveFileGalleryApp):
            def __init__(self):
                QMainWindow.__init__(self)

        win = _HarnessMainWindow()
        win.setWindowTitle('VoxImago - Teste')
        win.status_bar = win.statusBar()
        win.queue_execution_running = False
        win.maintenance_running = False
        win._closing = False
        win._shutdown_ready = False
        win._folder_sync_active_thread = None
        win._folder_sync_threads = []
        win._folder_sync_pending_request = None
        win.thumbnail_service = ThumbnailService(max_workers=1, parent=win)

        model = FolderFileSystemModel(win, root_dir=root_dir)
        win.folder_tree = type('_TreeStub', (), {
            'model': model,
            'request_stop_background_scan': model.request_stop_background_scan,
            'is_background_scan_running': model.is_disk_scan_running,
            'stop_background_scan': model.stop_background_scan,
        })()
        return win

    def test_06_critical_operation_refuses_close_without_stopping_services(self):
        with patch.object(FolderFileSystemModel, '_load_parents_from_db', return_value=None):
            win = self._make_harness_window(root_dir=None)
            win.maintenance_running = True
            win.show()
            self.app.processEvents()
            try:
                with patch('src.ui.ui.QMessageBox.information') as info_mock:
                    win.close()
                    self.app.processEvents()
                    info_mock.assert_called_once()

                # Janela continua aberta e NENHUM servico foi desligado!
                self.assertTrue(win.isVisible())
                self.assertFalse(win._closing)
                self.assertFalse(win.thumbnail_service._shutdown)
                self.assertFalse(win.thumbnail_service.is_stopped())
                self.assertFalse(win.folder_tree.model._scan_state['closed'])
            finally:
                win.maintenance_running = False
                win.close()
                self.app.processEvents()
                self.assertTrue(win.thumbnail_service.is_stopped())
                win.deleteLater()
                self.app.processEvents()

    def test_07_slow_background_scan_enters_encerrando_and_auto_closes_when_done(self):
        root = self.tmp_dir / 'SlowCloseRoot'
        (root / 'Sub1' / 'Sub2').mkdir(parents=True)

        walk_started = threading.Event()
        walk_release = threading.Event()
        real_walk = os.walk

        def gated_walk(top, *args, **kwargs):
            if os.path.normcase(str(top)) == os.path.normcase(str(root)):
                walk_started.set()
                walk_release.wait(timeout=4.0)
            yield from real_walk(top, *args, **kwargs)

        with patch('src.ui.folder_tree_widget.os.walk', side_effect=gated_walk), \
             patch.object(FolderFileSystemModel, '_load_parents_from_db', return_value=None):
            win = self._make_harness_window(root_dir=str(root))
            win.show()
            self.app.processEvents()
            try:
                self.assertTrue(walk_started.wait(timeout=2.0))

                # 1) Primeiro close(): nao trava a UI, entra em estado explicito "Encerrando..."
                t0 = time.perf_counter()
                win.close()
                elapsed = time.perf_counter() - t0
                self.app.processEvents()

                self.assertLess(elapsed, 0.5)
                self.assertTrue(win.isVisible())
                self.assertTrue(win._closing)
                self.assertFalse(win._shutdown_ready)
                self.assertFalse(win.isEnabled())
                self.assertIn('Encerrando', win.windowTitle())
                self.assertIn('Encerrando', win.status_bar.currentMessage())
                self.assertTrue(win._shutdown_poll_timer.isActive())

                # 2) Segundo close() durante "Encerrando..." e ignorado sem erro nem popup
                with patch('src.ui.ui.QMessageBox.information') as info_mock:
                    win.close()
                    self.app.processEvents()
                    info_mock.assert_not_called()

                # 3) Libera a varredura -> janela fecha AUTOMATICAMENTE com todos os servicos encerrados!
                walk_release.set()
                deadline = time.monotonic() + 4.0
                while win.isVisible() and time.monotonic() < deadline:
                    self.app.processEvents()
                    time.sleep(0.02)

                self.assertFalse(win.isVisible())
                self.assertTrue(win._shutdown_ready)
                self.assertTrue(win.thumbnail_service.is_stopped())
                self.assertFalse(win.folder_tree.is_background_scan_running())
            finally:
                walk_release.set()
                win.thumbnail_service.shutdown(timeout=2.0)
                win.folder_tree.stop_background_scan(timeout=2.0)
                win.deleteLater()
                self.app.processEvents()

    def test_08_idle_main_window_closes_immediately_with_services_stopped(self):
        with patch.object(FolderFileSystemModel, '_load_parents_from_db', return_value=None):
            win = self._make_harness_window(root_dir=None)
            win.show()
            self.app.processEvents()
            try:
                win.close()
                self.app.processEvents()
                self.assertFalse(win.isVisible())
                self.assertTrue(win._shutdown_ready)
                self.assertTrue(win.thumbnail_service.is_stopped())
                self.assertFalse(win.folder_tree.is_background_scan_running())
            finally:
                win.deleteLater()
                self.app.processEvents()

    def test_09_encerrando_blocks_autosave_backup_deferred_and_waits_write_workers(self):
        from types import SimpleNamespace

        root = self.tmp_dir / 'WriteGuardRoot'
        (root / 'SubA' / 'SubB').mkdir(parents=True)

        walk_started = threading.Event()
        walk_release = threading.Event()
        real_walk = os.walk

        def gated_walk(top, *args, **kwargs):
            if os.path.normcase(str(top)) == os.path.normcase(str(root)):
                walk_started.set()
                walk_release.wait(timeout=4.0)
            yield from real_walk(top, *args, **kwargs)

        prev_singleton = StagingQueue._instance
        StagingQueue._instance = None
        queue_db = self.tmp_dir / 'queue.db'
        queue_legacy = self.tmp_dir / 'queue_legacy.json'

        try:
            with patch('src.ui.staging_queue.QueueStore') as store_cls, \
                 patch('src.ui.folder_tree_widget.os.walk', side_effect=gated_walk), \
                 patch.object(FolderFileSystemModel, '_load_parents_from_db', return_value=None):
                fake_store = SimpleNamespace(
                    path=str(queue_db),
                    legacy_path=str(queue_legacy),
                    initialize=lambda: [],
                    autosave=lambda: (_ for _ in ()).throw(AssertionError('autosave NAO pode rodar durante Encerrando!')),
                )
                store_cls.return_value = fake_store
                queue = StagingQueue()
                self.assertTrue(queue.timer.isActive())

                win = self._make_harness_window(root_dir=str(root))
                win.main_bar = SimpleNamespace(staging_queue=queue)
                win.catalog_backup_worker = None
                win._queue_confirmation_worker = None
                win.drive_sync_running = False
                win.inc_sync_thread = None
                win.local_scan_thread = None
                win.full_sync_deferred = True
                win.incremental_sync_deferred = True
                win.incremental_sync_deferred_manual = True
                win.is_authenticated = True
                win.service = object()
                win.indexer = SimpleNamespace(db_name=str(self.tmp_dir / 'idx.db'))
                win.catalog_backup_timer = QTimer(win)
                win.catalog_backup_timer.start(60 * 60 * 1000)
                win._initial_backup_timer = QTimer(win)
                win._initial_backup_timer.setSingleShot(True)
                win._initial_backup_timer.timeout.connect(win._backup_local_catalog)
                win._initial_backup_timer.start(60000)

                win.show()
                self.app.processEvents()
                try:
                    self.assertTrue(walk_started.wait(timeout=2.0))

                    # 1) Inicia fechamento -> entra em "Encerrando..."
                    win.close()
                    self.app.processEvents()
                    self.assertTrue(win._closing)
                    self.assertTrue(win.isVisible())

                    # Timers de backup e autosave foram imediatamente suspensos/parados!
                    self.assertFalse(queue.timer.isActive())
                    self.assertTrue(queue._autosave_suspended)
                    self.assertFalse(win._initial_backup_timer.isActive())
                    self.assertFalse(win.catalog_backup_timer.isActive())
                    self.assertFalse(win.full_sync_deferred)
                    self.assertFalse(win.incremental_sync_deferred)

                    # 2) Disparar callbacks ja agendados durante "Encerrando..." NAO inicia nenhuma gravacao!
                    queue.request_autosave()
                    self.assertIsNone(queue._autosave_worker)
                    queue._autosave_pending = True
                    queue.release()
                    self.app.processEvents()
                    self.assertIsNone(queue._autosave_worker)

                    with patch('src.services.snapshot_management.local_backup',
                               side_effect=AssertionError('backup NAO pode iniciar durante Encerrando!')):
                        win._backup_local_catalog()
                    self.assertIsNone(win.catalog_backup_worker)

                    win.full_sync_deferred = True
                    win.incremental_sync_deferred = True
                    win._run_deferred_incremental_sync()
                    self.assertFalse(win.full_sync_deferred)
                    self.assertFalse(win.incremental_sync_deferred)

                    # 3) Se um worker de gravacao estiver ativo, _all_background_shutdown_done aguarda antes de fechar!
                    fake_write_running = {'alive': True}
                    queue._autosave_worker = SimpleNamespace(isRunning=lambda: fake_write_running['alive'])

                    # Mesmo depois que a varredura de pastas termina, janela aguarda o worker de gravacao!
                    walk_release.set()
                    deadline = time.monotonic() + 3.0
                    while win.folder_tree.is_background_scan_running() and time.monotonic() < deadline:
                        self.app.processEvents()
                        time.sleep(0.02)
                    self.app.processEvents()
                    self.assertFalse(win._all_background_shutdown_done())
                    self.assertTrue(win.isVisible())

                    # Quando o worker de gravacao conclui, fechamento finaliza automaticamente!
                    fake_write_running['alive'] = False
                    deadline = time.monotonic() + 3.0
                    while win.isVisible() and time.monotonic() < deadline:
                        self.app.processEvents()
                        time.sleep(0.02)

                    self.assertFalse(win.isVisible())
                    self.assertTrue(win._shutdown_ready)
                    self.assertTrue(win.thumbnail_service.is_stopped())
                    self.assertFalse(win.folder_tree.is_background_scan_running())
                finally:
                    walk_release.set()
                    queue.suspend_autosave()
                    win.thumbnail_service.shutdown(timeout=2.0)
                    win.folder_tree.stop_background_scan(timeout=2.0)
                    win.deleteLater()
                    self.app.processEvents()
        finally:
            StagingQueue._instance = prev_singleton

    def test_10_active_sync_and_scan_refuse_close_without_stopping_services(self):
        from types import SimpleNamespace

        prev_singleton = StagingQueue._instance
        StagingQueue._instance = None
        queue_db = self.tmp_dir / 'queue_sync.db'
        queue_legacy = self.tmp_dir / 'queue_sync_legacy.json'

        try:
            with patch('src.ui.staging_queue.QueueStore') as store_cls, \
                 patch.object(FolderFileSystemModel, '_load_parents_from_db', return_value=None):
                store_cls.return_value = SimpleNamespace(
                    path=str(queue_db),
                    legacy_path=str(queue_legacy),
                    initialize=lambda: [],
                    autosave=lambda: None,
                )
                queue = StagingQueue()
                win = self._make_harness_window(root_dir=None)
                win.main_bar = SimpleNamespace(staging_queue=queue)
                win.drive_sync_running = False
                win.inc_sync_thread = None
                win.local_scan_thread = None
                win.reconcile_thread = None
                win.exif_cache_thread = None
                win.show()
                self.app.processEvents()

                try:
                    scenarios = [
                        ('inc_sync_thread', SimpleNamespace(isRunning=lambda: True)),
                        ('local_scan_thread', SimpleNamespace(isRunning=lambda: True)),
                        ('drive_sync_running', True),
                    ]
                    for attr, active_val in scenarios:
                        with self.subTest(active=attr):
                            setattr(win, attr, active_val)
                            try:
                                self.assertFalse(win._all_background_shutdown_done())
                                with patch('src.ui.ui.QMessageBox.information') as info_mock:
                                    win.close()
                                    self.app.processEvents()
                                    info_mock.assert_called_once()

                                # Janela permanece aberta e TODOS os servicos continuam intactos!
                                self.assertTrue(win.isVisible())
                                self.assertFalse(win._closing)
                                self.assertFalse(win.thumbnail_service._shutdown)
                                self.assertFalse(win.thumbnail_service.is_stopped())
                                self.assertFalse(win.folder_tree.model._scan_state['closed'])
                                self.assertFalse(queue._autosave_suspended)
                                self.assertTrue(queue.timer.isActive())
                            finally:
                                setattr(win, attr, False if attr == 'drive_sync_running' else None)

                    # Objeto Qt ja deletado (RuntimeError em isRunning) nao impede o fechamento
                    def _deleted():
                        raise RuntimeError('wrapped C/C++ object has been deleted')

                    win.inc_sync_thread = SimpleNamespace(isRunning=_deleted)
                    win.close()
                    self.app.processEvents()
                    self.assertFalse(win.isVisible())
                    self.assertTrue(win._shutdown_ready)
                    self.assertTrue(win.thumbnail_service.is_stopped())
                    self.assertTrue(queue._autosave_suspended)
                finally:
                    queue.suspend_autosave()
                    win.thumbnail_service.shutdown(timeout=2.0)
                    win.folder_tree.stop_background_scan(timeout=2.0)
                    win.deleteLater()
                    self.app.processEvents()
        finally:
            StagingQueue._instance = prev_singleton

    def test_11_background_timers_skip_silently_when_folder_sync_running(self):
        from types import SimpleNamespace

        with patch.object(FolderFileSystemModel, '_load_parents_from_db', return_value=None):
            win = self._make_harness_window(root_dir=None)
            win.drive_sync_running = False
            win.inc_sync_thread = None
            win.local_scan_thread = None
            win.reconcile_thread = None
            win.exif_cache_thread = None
            win.catalog_backup_worker = None
            win._queue_confirmation_worker = None
            win.service = object()
            win.config_mgr = SimpleNamespace(is_read_only=lambda: False)
            win.indexer = SimpleNamespace(db_name=str(self.tmp_dir / 'idx.db'))
            fake_queue = SimpleNamespace(
                busy=False,
                load_error=None,
                _autosave_worker=None,
                items=[SimpleNamespace(operation_id='op-uncertain-1', execution_state='applying')],
                store=SimpleNamespace(path='q.db', legacy_path='q.json'),
            )
            win.main_bar = SimpleNamespace(staging_queue=fake_queue)

            # Simula conferência de pasta em segundo plano ativa
            active_folder_sync = SimpleNamespace(isRunning=lambda: True)
            win._folder_sync_active_thread = active_folder_sync
            win._folder_sync_threads = [active_folder_sync]

            try:
                with patch('src.ui.ui.QMessageBox.warning') as warn_mock, \
                     patch('src.services.snapshot_management.local_backup',
                           side_effect=AssertionError('backup não deve rodar com folder_sync ativo')):
                    # 1) Timer de confirmação da fila (60s): pula silenciosamente sem popup!
                    win._check_queue_confirmations()
                    # 2) Timer de backup automático: pula silenciosamente sem popup!
                    win._backup_local_catalog()
                    warn_mock.assert_not_called()
                    self.assertFalse(win.maintenance_running)
                    self.assertIsNone(win._queue_confirmation_worker)
                    self.assertIsNone(win.catalog_backup_worker)

                    # 3) Chamada explícita de manutenção (silent=False): continua exibindo aviso!
                    self.assertFalse(win.begin_maintenance_operation())
                    warn_mock.assert_called_once()
                    self.assertFalse(win.maintenance_running)
            finally:
                win._folder_sync_active_thread = None
                win._folder_sync_threads = []
                win.thumbnail_service.shutdown(timeout=2.0)
                win.folder_tree.stop_background_scan(timeout=2.0)
                win.deleteLater()
                self.app.processEvents()


if __name__ == '__main__':
    unittest.main(verbosity=2)
