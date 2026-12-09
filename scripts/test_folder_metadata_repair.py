"""Reparo manual de uma pasta: somente bancos temporarios e Drive simulado."""
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PyQt6.QtWidgets import QApplication, QMessageBox, QWidget

from scripts.test_cache_recovery_and_metadata_validation import FakeDriveAdapter
from src.database.database import FileIndexer, to_canonical_id
from src.services import thumbnail_prewarm as prewarm
from src.services.drive_link_validator import index_local_folder_entries
from src.services.thumbnail_service import diagnose_validated_drive_id
from src.ui.thumbnail_prewarm_dialog import ThumbnailPrewarmDialog
from src.ui.ui import DriveFileGalleryApp
from src.ui.list_update import list_update


class FolderMetadataRepairTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'Banco'
        self.folder = self.root / 'Pasta'
        self.folder.mkdir(parents=True)
        self.photo = self.folder / 'foto.jpg'
        self.photo.write_bytes(b'fake-image-data')
        self.db = Path(self.tmp.name) / 'index.db'
        idx = FileIndexer(str(self.db))
        idx.close()
        self.drive = 'DRIVE_REPAIR_01'
        parent = dict(id='FOLDER_REPAIR_01', name='Pasta', parents=[self.drive],
                      driveId=self.drive, mimeType='application/vnd.google-apps.folder', trashed=False)
        photo = dict(id='IMAGE_REPAIR_01', name=self.photo.name, parents=[parent['id']],
                     driveId=self.drive, mimeType='image/jpeg', trashed=False,
                     size=str(self.photo.stat().st_size), hasThumbnail=True)
        self.adapter = FakeDriveAdapter(
            {parent['id']: parent, photo['id']: photo}, {}, drive_name='Banco',
            children_items_by_parent={self.drive: [parent], parent['id']: [photo]},
        )

    def worker(self, folder=None):
        return prewarm.FolderLinkValidationWorker(
            str(folder or self.folder), db_name=str(self.db), service=object(),
            scan_roots=[str(self.root)], drive_id=self.drive, repair_catalog=True,
        )

    def run_worker(self, worker):
        results = []
        worker.finished.connect(results.append)
        with patch.object(prewarm, 'GoogleApiClientAdapter', return_value=self.adapter):
            worker.run()
        self.assertEqual(len(results), 1)
        return results[0]

    def rows(self):
        with closing(sqlite3.connect(self.db)) as conn:
            return conn.execute('SELECT file_id, webContentLink FROM files').fetchall()

    def test_repair_indexes_links_and_preserves_metadata_and_cache_without_opening_media(self):
        # Existing metadata and FTS must survive the add-only repair, including WAL.
        index_local_folder_entries(db_name=str(self.db), folder_path=str(self.folder))
        fid = to_canonical_id(str(self.photo))
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE files SET description='tags preservadas', thumbnailRotation=90, "
                         "thumbnailPath='cache-antigo.png' WHERE file_id=?", (fid,))
            conn.execute("UPDATE search_index SET description='tags preservadas' WHERE file_id=?", (fid,))
        second = self.folder / 'outra.jpg'
        second.write_bytes(b'other-data')
        remote = dict(self.adapter.items['IMAGE_REPAIR_01'], id='IMAGE_REPAIR_02',
                      name=second.name, size=str(second.stat().st_size))
        self.adapter.items[remote['id']] = remote
        self.adapter.children_items_by_parent['FOLDER_REPAIR_01'].append(remote)
        with patch('PIL.Image.open', side_effect=AssertionError('Original aberto!')):
            result = self.run_worker(self.worker())
        self.assertNotIn('error', result)
        self.assertEqual(result['index_summary']['inserted_files'], 1)
        self.assertEqual(result['linked_count'], 2)
        with closing(sqlite3.connect(result['backup_path'])) as backup:
            self.assertEqual(backup.execute('PRAGMA quick_check').fetchone()[0], 'ok')
            self.assertEqual(backup.execute('SELECT count(*) FROM files').fetchone()[0], 1)
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute('SELECT description, thumbnailRotation, thumbnailPath FROM files '
                                          'WHERE file_id=?', (fid,)).fetchone(),
                             ('tags preservadas', 90, 'cache-antigo.png'))
            self.assertEqual(conn.execute('SELECT count(*) FROM files').fetchone()[0], 2)
            self.assertEqual(conn.execute('SELECT count(*) FROM search_index').fetchone()[0], 2)
        did, _, reason = diagnose_validated_drive_id(
            {'source': 'local', 'file_id': fid, 'path': fid}, db_name=str(self.db))
        self.assertEqual((did, reason), ('IMAGE_REPAIR_01', 'ok'))
        repeat = self.run_worker(self.worker())
        self.assertEqual(repeat['index_summary']['inserted_files'], 0)
        self.assertEqual(repeat['summary']['already_validated'], 2)

    def test_backup_failure_and_excluded_or_outside_scope_never_start_indexing(self):
        with patch.object(prewarm, 'local_backup', side_effect=OSError('Disco cheio')), \
                patch.object(prewarm, 'index_local_folder_entries') as index:
            result = self.run_worker(self.worker())
            self.assertIn('Disco cheio', result['error'])
            index.assert_not_called()
        for folder in (r'O:\Banco\Pasta', self.root.parent / 'BancoExtra'):
            with self.subTest(folder=folder), patch.object(prewarm, 'local_backup') as backup:
                result = self.run_worker(self.worker(folder))
                self.assertIn('error', result)
                backup.assert_not_called()
        self.assertEqual(self.rows(), [])
        with patch('src.services.drive_link_validator.os.path.isdir') as stat:
            with self.assertRaises(ValueError):
                index_local_folder_entries(db_name=str(self.db), folder_path=r'O:\Banco')
            stat.assert_not_called()

    def test_cancel_after_index_commit_keeps_entries_but_never_claims_zero_writes(self):
        worker = self.worker()
        def index_and_cancel(**kwargs):
            result = index_local_folder_entries(**kwargs)
            worker.cancel()
            return result
        with patch.object(prewarm, 'index_local_folder_entries', side_effect=index_and_cancel):
            result = self.run_worker(worker)
        self.assertTrue(result['cancelled'])
        self.assertEqual(result['index_summary']['inserted_files'], 1)
        self.assertEqual(result['applied_counts'], {})
        self.assertEqual(self.rows()[0][1], None)
        dialog = ThumbnailPrewarmDialog(str(self.folder), db_name=str(self.db))
        try:
            dialog._on_validation_finished(result)
            self.assertIn('1 entrada(s) já incluída(s)', dialog.status_label.text())
            self.assertNotIn('nenhuma gravação', dialog.status_label.text())
            self.assertIn(result['backup_path'], dialog.counters_label.text())
        finally:
            dialog.close()

    def test_read_errors_stop_validation_and_cli_reports_pending(self):
        def incomplete_index(**kwargs):
            result = index_local_folder_entries(**kwargs)
            result['read_errors'] = 1
            return result
        with patch.object(prewarm, 'index_local_folder_entries', side_effect=incomplete_index), \
                patch.object(prewarm, 'analyze_metadata_link_validations') as analyze:
            result = self.run_worker(self.worker())
            analyze.assert_not_called()
        self.assertIn('incompleta', result['error'])
        self.assertEqual(result['index_summary']['read_errors'], 1)
        from scripts import validate_drive_links_metadata as cli
        with patch.object(cli, 'index_local_folder_entries', return_value=result['index_summary']):
            self.assertEqual(cli.main(['--mode', 'index-folder', '--db', str(self.db),
                                       '--folder', str(self.folder), '--dry-run']), 1)

    def test_ui_requires_confirmation_and_exclusion_and_releases_lease_on_error(self):
        parent = QWidget()
        parent.begin_maintenance_operation = Mock(return_value=False)
        parent.end_maintenance_operation = Mock()
        dialog = ThumbnailPrewarmDialog(str(self.folder), parent=parent,
                                       db_name=str(self.db), drive_service=object())
        dialog.config_mgr = Mock()
        dialog.config_mgr.get_resolved_scan_paths.return_value = [str(self.root)]
        dialog.config_mgr.get_current_drive_id.return_value = self.drive
        try:
            with patch('src.ui.thumbnail_prewarm_dialog.QMessageBox.question', return_value=QMessageBox.StandardButton.No), \
                    patch('src.ui.thumbnail_prewarm_dialog.FolderLinkValidationWorker') as factory:
                dialog._start_link_validation()
                factory.assert_not_called()
                parent.begin_maintenance_operation.assert_not_called()
            with patch('src.ui.thumbnail_prewarm_dialog.QMessageBox.question', return_value=QMessageBox.StandardButton.Yes), \
                    patch('src.ui.thumbnail_prewarm_dialog.FolderLinkValidationWorker') as factory, \
                    patch('src.ui.thumbnail_prewarm_dialog.QThread'):
                dialog._start_link_validation()
                factory.assert_not_called()
                parent.begin_maintenance_operation.return_value = True
                dialog._start_link_validation()
                self.assertTrue(factory.call_args.kwargs['repair_catalog'])
                self.assertIs(dialog._maintenance_owner, parent)
                dialog._on_validation_finished({'error': 'Falha simulada', 'index_summary': {}})
                parent.end_maintenance_operation.assert_called_once()
                self.assertFalse(dialog._running)
                self.assertIsNone(dialog._maintenance_owner)
        finally:
            dialog.close()
            parent.close()

    def test_maintenance_blocks_active_writers_and_deferred_folder_scans(self):
        queue = SimpleNamespace(busy=False, _autosave_worker=None)
        app = SimpleNamespace(queue_execution_running=False, drive_sync_running=False,
                              maintenance_running=False, main_bar=SimpleNamespace(staging_queue=queue))
        for name in ('inc_sync_thread', 'local_scan_thread', 'reconcile_thread', 'exif_cache_thread',
                     '_folder_sync_active_thread', 'catalog_backup_worker', '_queue_confirmation_worker'):
            setattr(app, name, SimpleNamespace(isRunning=lambda: True))
            with patch('src.ui.ui.QMessageBox.warning'):
                self.assertFalse(DriveFileGalleryApp.begin_maintenance_operation(app))
            self.assertFalse(queue.busy)
            setattr(app, name, None)
        self.assertTrue(DriveFileGalleryApp.begin_maintenance_operation(app))
        self.assertTrue(queue.busy)
        with patch('src.ui.list_update.FolderSyncThread') as thread:
            list_update._schedule_background_folder_sync(app, str(self.folder))
            list_update._launch_folder_sync_worker(app, 1, str(self.db), str(self.folder))
            thread.assert_not_called()

    def test_reconcile_does_not_remove_selected_root_or_other_roots(self):
        from src.services.path_reconciler import reconcile_moved_paths
        indexer = FileIndexer(str(self.db))
        folders = [self.folder, self.root / 'OutraPasta', self.root.parent / 'OutroBanco']
        ids = [to_canonical_id(str(folder)) for folder in folders]
        indexer.save_files_in_batch([
            dict(id=fid, path=fid, name=folder.name, mimeType='folder', source='local',
                 description='preservar') for fid, folder in zip(ids, folders)
        ], source='local')
        indexer.close()
        result = reconcile_moved_paths(str(self.db), [str(self.folder)])
        self.assertEqual(result['removed_folders'], 0)
        self.assertTrue(set(ids).issubset({row[0] for row in self.rows()}))

    def test_repair_at_configured_root_without_subfolders_does_not_validate_descendants(self):
        root_photo = self.root / 'raiz.jpg'
        root_photo.write_bytes(b'root-image')
        remote = dict(self.adapter.items['IMAGE_REPAIR_01'], id='IMAGE_REPAIR_ROOT',
                      name=root_photo.name, parents=[self.drive], size=str(root_photo.stat().st_size))
        self.adapter.items[remote['id']] = remote
        self.adapter.children_items_by_parent[self.drive].append(remote)
        result = self.run_worker(self.worker(self.root))
        self.assertNotIn('error', result)
        self.assertEqual(result['linked_count'], 1)
        self.assertNotIn(to_canonical_id(str(self.photo)), {row[0] for row in self.rows()})

    def test_worker_start_failure_releases_maintenance(self):
        parent = QWidget()
        parent.begin_maintenance_operation = Mock(return_value=True)
        parent.end_maintenance_operation = Mock()
        dialog = ThumbnailPrewarmDialog(str(self.folder), parent=parent,
                                       db_name=str(self.db), drive_service=object())
        dialog.config_mgr = Mock()
        dialog.config_mgr.get_resolved_scan_paths.return_value = [str(self.root)]
        dialog.config_mgr.get_current_drive_id.return_value = self.drive
        try:
            with patch('src.ui.thumbnail_prewarm_dialog.QMessageBox.question', return_value=QMessageBox.StandardButton.Yes), \
                    patch('src.ui.thumbnail_prewarm_dialog.QMessageBox.warning'), \
                    patch('src.ui.thumbnail_prewarm_dialog.FolderLinkValidationWorker', side_effect=RuntimeError('init failed')):
                dialog._start_link_validation()
            parent.end_maintenance_operation.assert_called_once()
            self.assertFalse(dialog._running)
        finally:
            dialog.close()
            parent.close()


if __name__ == '__main__':
    unittest.main()
