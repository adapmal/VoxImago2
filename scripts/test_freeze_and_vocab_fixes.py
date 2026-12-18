"""Testes automatizados para fim do freeze (async + sem os.walk + preservação de ausentes)
e separação segura de vocab_default.csv vs data/vocab_cache.csv."""
from __future__ import annotations

import os
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt6.QtCore import QCoreApplication, QObject
from PyQt6.QtWidgets import QApplication

from src.database.database import FileIndexer, to_canonical_id
from src.database.search import SearchEngine
from src.services.path_reconciler import resolve_and_heal_local_path
from src.ui import list_update as lu_mod
from src.ui import vocab_panel as vp_mod


class _DummyModel:
    def __init__(self):
        self.items = []

    def rowCount(self):
        return len(self.items)

    def addFiles(self, files):
        self.items.extend(files)

    def setFiles(self, files):
        self.items = list(files)


class _DummyLabel:
    def __init__(self):
        self.text = ''
        self.visible = False

    def setText(self, t):
        self.text = t

    def show(self):
        self.visible = True

    def hide(self):
        self.visible = False

    def setVisible(self, v):
        self.visible = bool(v)


class _DummyStatusBar:
    def __init__(self):
        self.messages = []

    def showMessage(self, msg, timeout=0):
        self.messages.append((msg, timeout))


class _DummyApp(QObject):
    def __init__(self, indexer, search_engine, folder_path):
        super().__init__()
        self.indexer = indexer
        self.search_engine = search_engine
        self.current_folder_path_filter = folder_path
        self.current_folder_id = None
        self.current_filter = 'all'
        self.current_sort = 'name_asc'
        self.current_view = 'local'
        self.search_term = ''
        self.is_authenticated = False
        self.show_drive_metadata = False
        self.explorer_special_active = False
        self.advanced_filters = {}
        self.current_page = 0
        self.page_size = 100
        self.is_loading = False
        self.all_files_loaded = False
        self.file_list_model = _DummyModel()
        self.loading_label = _DummyLabel()
        self.all_loaded_label = _DummyLabel()
        self.progress_bar = None
        self.status_bar = _DummyStatusBar()
        self._closing = False


class FreezeAndPendingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qapp = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.db_path = str(self.base / 'test_index.db')
        self.folder_a = self.base / '2010' / 'PastaA'
        self.folder_b = self.base / '2010' / 'PastaB'
        self.folder_c = self.base / '2010' / 'PastaC'
        for d in (self.folder_a, self.folder_b, self.folder_c):
            d.mkdir(parents=True, exist_ok=True)
        self.indexer = FileIndexer(db_name=self.db_path)
        self.addCleanup(self.indexer.close)

    def _insert_local(self, path: Path, desc='2010, Brasil', rotation=90, starred=1, drive_id=None, link_status='valid_hash'):
        fid = to_canonical_id(str(path))
        parent = to_canonical_id(str(path.parent))
        sz = path.stat().st_size if path.exists() else 12
        mt = int(path.stat().st_mtime) if path.exists() else 1700000000
        wlink = f'https://drive.google.com/file/d/{drive_id}/view' if drive_id else None
        self.indexer.save_files_in_batch([{
            'id': fid,
            'name': path.name,
            'path': fid,
            'mimeType': 'image/jpeg',
            'source': 'local',
            'description': desc,
            'thumbnailLink': '',
            'thumbnailPath': 'thumb.jpg',
            'size': sz,
            'modifiedTime': mt,
            'createdTime': mt,
            'parentId': parent,
            'webContentLink': wlink,
            'starred': starred,
            'thumbnailRotation': rotation,
        }], source='local')
        if drive_id and link_status:
            self.indexer.cursor.execute(
                """INSERT OR REPLACE INTO drive_link_validation
                   (local_file_id, drive_id, status, remote_name, remote_size, remote_md5, local_md5, details, validated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (fid, drive_id, link_status, path.name, sz, 'abc', 'abc', 'ok', 1700000000),
            )
            self.indexer.conn.commit()
        return fid

    def test_resolve_and_heal_never_walks_disk_by_default(self):
        missing = self.folder_a / 'sumida.jpg'
        fid = self._insert_local(missing, drive_id='1DRIVEID_SUMIDA_001')
        with patch('os.walk', side_effect=AssertionError('os.walk não pode rodar por padrão!')):
            res = resolve_and_heal_local_path(
                {'file_id': fid, 'id': fid, 'name': 'sumida.jpg', 'path': str(missing), 'size': 12},
                indexer=self.indexer,
            )
        self.assertIsNone(res)

    def test_resolve_and_heal_requires_proven_drive_identity_and_unambiguous_match(self):
        # A) Sem identidade no Drive: mesmo nome e tamanho em PastaB NÃO pode curar automaticamente
        missing_a = self.folder_a / 'foto.jpg'
        present_b = self.folder_b / 'foto.jpg'
        present_b.write_bytes(b'123456789012')
        fid_a = self._insert_local(missing_a, desc='TagOriginalA', drive_id=None)
        self._insert_local(present_b, desc='', drive_id=None)
        res = resolve_and_heal_local_path(
            {'file_id': fid_a, 'id': fid_a, 'name': 'foto.jpg', 'path': str(missing_a), 'size': 12},
            indexer=self.indexer,
        )
        self.assertIsNone(res)

        # B) Drive ID diferente: bloqueado!
        missing_diff = self.folder_a / 'diff.jpg'
        present_diff = self.folder_b / 'diff.jpg'
        present_diff.write_bytes(b'123456789012')
        fid_diff = self._insert_local(missing_diff, drive_id='1DRIVE_ID_AAAAAA01')
        self._insert_local(present_diff, drive_id='1DRIVE_ID_BBBBBB02')
        res = resolve_and_heal_local_path(
            {'file_id': fid_diff, 'id': fid_diff, 'name': 'diff.jpg', 'path': str(missing_diff), 'size': 12},
            indexer=self.indexer,
        )
        self.assertIsNone(res)

        # C) Dois candidatos com mesmo Drive ID (ambíguo): bloqueado!
        missing_amb = self.folder_a / 'amb.jpg'
        cand1 = self.folder_b / 'amb.jpg'
        cand2 = self.folder_c / 'amb.jpg'
        cand1.write_bytes(b'123456789012')
        cand2.write_bytes(b'123456789012')
        fid_amb = self._insert_local(missing_amb, drive_id='1DRIVE_ID_AMBIG001')
        self._insert_local(cand1, drive_id='1DRIVE_ID_AMBIG001')
        self._insert_local(cand2, drive_id='1DRIVE_ID_AMBIG001')
        res = resolve_and_heal_local_path(
            {'file_id': fid_amb, 'id': fid_amb, 'name': 'amb.jpg', 'path': str(missing_amb), 'size': 12},
            indexer=self.indexer,
        )
        self.assertIsNone(res)

        # D) Identidade comprovada no Drive + candidato único: cura permitida!
        missing_ok = self.folder_a / 'unica.jpg'
        present_ok = self.folder_b / 'unica.jpg'
        present_ok.write_bytes(b'123456789012')
        fid_ok = self._insert_local(missing_ok, desc='TagPreservada', drive_id='1DRIVE_ID_UNICA001')
        self._insert_local(present_ok, desc='', drive_id='1DRIVE_ID_UNICA001')
        res = resolve_and_heal_local_path(
            {'file_id': fid_ok, 'id': fid_ok, 'name': 'unica.jpg', 'path': str(missing_ok), 'size': 12},
            indexer=self.indexer,
        )
        self.assertEqual(to_canonical_id(res), to_canonical_id(str(present_ok)))

    def test_sync_single_folder_preserves_missing_metadata_and_restores_on_reappear(self):
        keep_p = self.folder_a / 'fica.jpg'
        gone_p = self.folder_a / 'saiu.jpg'
        keep_p.write_bytes(b'keep-bytes-123')
        gone_p.write_bytes(b'gone-bytes-456')

        self._insert_local(keep_p, desc='TagFica', rotation=0, starred=0, drive_id='1DRIVE_FICA_00001')
        gone_fid = self._insert_local(
            gone_p,
            desc='2010, Brasil, ViaSacra',
            rotation=270,
            starred=1,
            drive_id='1DRIVE_SAIU_00002',
        )

        # Remove do disco sem passar pela fila
        gone_p.unlink()

        with patch('os.walk', side_effect=AssertionError('os.walk não pode rodar na conferência de pasta!')):
            summary = lu_mod.sync_single_folder_snapshot(self.db_path, str(self.folder_a))

        self.assertEqual(summary['newly_pending'], 1)
        self.assertEqual(summary['total_pending'], 1)
        self.assertTrue(summary['changed'])

        # Registro e metadados continuam 100% preservados em files + search_index
        row = self.indexer.cursor.execute(
            "SELECT description, thumbnailRotation, starred, webContentLink FROM files WHERE file_id = ?",
            (gone_fid,),
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row[0], '2010, Brasil, ViaSacra')
        self.assertEqual(row[1], 270)
        self.assertEqual(row[2], 1)
        self.assertIn('1DRIVE_SAIU_00002', row[3])

        consistent, msg = self.indexer.search_index_is_consistent()
        self.assertTrue(consistent, msg)

        pending_row = self.indexer.cursor.execute(
            "SELECT reason FROM local_missing_pending WHERE file_id = ?",
            (gone_fid,),
        ).fetchone()
        self.assertEqual(pending_row, ('missing_on_disk',))

        # Navegação normal oculta o item pendente sem destruí-lo
        se = SearchEngine(self.indexer)
        visible = se.load_files_paged(
            'local', 0, 50, None, 'name_asc', 'all', None,
            {'path_filter': str(self.folder_a).lower()},
        )
        self.assertEqual([v['name'] for v in visible], ['fica.jpg'])

        # Se o arquivo reaparecer no disco, sai de local_missing_pending e volta com os metadados intactos
        gone_p.write_bytes(b'gone-bytes-456')
        summary2 = lu_mod.sync_single_folder_snapshot(self.db_path, str(self.folder_a))
        self.assertEqual(summary2['cleared_pending'], 1)
        self.assertEqual(summary2['total_pending'], 0)

        se.clear_cache()
        visible2 = se.load_files_paged(
            'local', 0, 50, None, 'name_asc', 'all', None,
            {'path_filter': str(self.folder_a).lower()},
        )
        by_name = {v['name']: v for v in visible2}
        self.assertEqual(set(by_name.keys()), {'fica.jpg', 'saiu.jpg'})
        self.assertEqual(by_name['saiu.jpg']['description'], '2010, Brasil, ViaSacra')
        self.assertEqual(by_name['saiu.jpg']['thumbnailRotation'], 270)
        self.assertTrue(by_name['saiu.jpg']['starred'])

    def test_load_next_batch_does_not_touch_disk_synchronously_and_updates_via_worker(self):
        qapp = self.qapp
        p1 = self.folder_a / 'a.jpg'
        p2 = self.folder_a / 'b.jpg'
        p1.write_bytes(b'aaa')
        p2.write_bytes(b'bbb')
        self._insert_local(p1, desc='TagA')
        self._insert_local(p2, desc='TagB')
        p2.unlink()

        se = SearchEngine(self.indexer)
        app = _DummyApp(self.indexer, se, str(self.folder_a))

        # load_next_batch carrega do SQLite sem chamar os.scandir na thread da UI
        with patch.object(lu_mod.list_update, '_schedule_background_folder_sync') as sched, \
             patch('os.scandir', side_effect=AssertionError('os.scandir não deve rodar na thread da UI!')):
            lu_mod.list_update.load_next_batch(app)
            sched.assert_called_once_with(app, str(self.folder_a))
        self.assertEqual(len(app.file_list_model.items), 2)

        # Agora executa o worker real em segundo plano e espera conclusão
        app.current_page = 0
        app.all_files_loaded = False
        app.file_list_model.setFiles([])
        lu_mod.list_update.load_next_batch(app)
        threads = list(getattr(app, '_folder_sync_threads', []))
        self.assertEqual(len(threads), 1)
        self.assertTrue(threads[0].wait(5000))
        qapp.processEvents()

        # Após a conferência em background, b.jpg fica oculto da pasta mas preservado em files
        self.assertEqual([f['name'] for f in app.file_list_model.items], ['a.jpg'])
        self.assertTrue(any('preservado(s) para conferência' in m for m, _ in app.status_bar.messages))
        app.deleteLater()
        qapp.processEvents()

    def test_worker_preserves_concurrent_metadata_edits_between_read_and_write(self):
        """Regressão Caso 1: edição concorrente entre leitura e gravação do worker não pode ser sobrescrita."""
        p = self.folder_a / 'editada.jpg'
        p.write_bytes(b'0123456789abcde')  # 15 bytes no disco
        # Banco inicialmente com tamanho antigo (10) para forçar atualização de disco pelo worker
        fid = to_canonical_id(str(p))
        parent = to_canonical_id(str(self.folder_a))
        self.indexer.save_files_in_batch([{
            'id': fid, 'name': p.name, 'path': fid, 'mimeType': 'image/jpeg',
            'source': 'local', 'description': 'TAG_ANTIGA', 'thumbnailLink': '',
            'thumbnailPath': 't.jpg', 'size': 10, 'modifiedTime': 1000,
            'createdTime': 1000, 'parentId': parent, 'webContentLink': 'https://drive.google.com/file/d/1ORIG_LINK_0001/view',
            'starred': 1, 'thumbnailRotation': 90,
        }], source='local')

        concurrent_done = {'ran': False}
        from src.utils import utils as utils_mod
        orig_extract = utils_mod.extrair_ano_banco_imagens

        def inject_concurrent_edit(path_arg):
            if not concurrent_done['ran']:
                concurrent_done['ran'] = True
                # Simula edição concorrente gravada entre a leitura inicial e o BEGIN IMMEDIATE do worker
                c2 = sqlite3.connect(self.db_path, timeout=10.0)
                try:
                    c2.execute(
                        "UPDATE files SET description = ?, thumbnailRotation = ?, starred = ? WHERE file_id = ?",
                        ('TAG_NOVA', 270, 0, fid),
                    )
                    c2.execute(
                        "UPDATE search_index SET description = ?, normalized_description = ? WHERE file_id = ?",
                        ('TAG_NOVA', 'tag nova', fid),
                    )
                    c2.commit()
                finally:
                    c2.close()
            return orig_extract(path_arg)

        with patch('src.utils.utils.extrair_ano_banco_imagens', side_effect=inject_concurrent_edit):
            summary = lu_mod.sync_single_folder_snapshot(self.db_path, str(self.folder_a))

        self.assertTrue(concurrent_done['ran'])
        self.assertEqual(summary['saved'], 1)
        row = self.indexer.cursor.execute(
            "SELECT description, thumbnailRotation, starred, size, webContentLink FROM files WHERE file_id = ?",
            (fid,),
        ).fetchone()
        self.assertEqual(row[0], 'TAG_NOVA')
        self.assertEqual(row[1], 270)
        self.assertEqual(row[2], 0)
        self.assertEqual(row[3], 15)  # tamanho de disco atualizado
        self.assertIn('1ORIG_LINK_0001', row[4])
        fts_desc = self.indexer.cursor.execute(
            "SELECT description FROM search_index WHERE file_id = ?", (fid,)
        ).fetchone()[0]
        self.assertEqual(fts_desc, 'TAG_NOVA')
        self.assertTrue(self.indexer.search_index_is_consistent()[0])

    def test_rejected_validation_blocks_webcontentlink_fallback_healing(self):
        """Regressão Caso 2: status rejeitado (hash_mismatch) impede fallback por webContentLink."""
        # A) Origem rejeitada com hash_mismatch, mas webContentLink aponta para o mesmo ID do destino
        missing_a = self.folder_a / 'rejeitada.jpg'
        present_b = self.folder_b / 'rejeitada.jpg'
        present_b.write_bytes(b'123456789012')
        fid_a = self._insert_local(
            missing_a, desc='DescOrigemRejeitada',
            drive_id='1SAME_DRIVE_ID_999', link_status='hash_mismatch',
        )
        fid_b = self._insert_local(
            present_b, desc='DescDestinoOriginal',
            drive_id='1SAME_DRIVE_ID_999', link_status='valid_hash',
        )

        res = resolve_and_heal_local_path(
            {
                'file_id': fid_a, 'id': fid_a, 'name': 'rejeitada.jpg',
                'path': str(missing_a), 'size': 12,
                'webContentLink': 'https://drive.google.com/file/d/1SAME_DRIVE_ID_999/view',
            },
            indexer=self.indexer,
        )
        self.assertIsNone(res)
        # Registro original preservado e destino inalterado
        self.assertEqual(
            self.indexer.cursor.execute("SELECT description FROM files WHERE file_id = ?", (fid_a,)).fetchone()[0],
            'DescOrigemRejeitada',
        )
        self.assertEqual(
            self.indexer.cursor.execute("SELECT description FROM files WHERE file_id = ?", (fid_b,)).fetchone()[0],
            'DescDestinoOriginal',
        )

        # B) Inverso: origem válida e destino com hash_mismatch -> também bloqueado!
        missing_c = self.folder_a / 'rejeitada_dest.jpg'
        present_d = self.folder_b / 'rejeitada_dest.jpg'
        present_d.write_bytes(b'123456789012')
        fid_c = self._insert_local(
            missing_c, desc='DescOrigemValida',
            drive_id='1SAME_DRIVE_ID_888', link_status='valid_hash',
        )
        self._insert_local(
            present_d, desc='DescDestRejeitado',
            drive_id='1SAME_DRIVE_ID_888', link_status='hash_mismatch',
        )
        res2 = resolve_and_heal_local_path(
            {
                'file_id': fid_c, 'id': fid_c, 'name': 'rejeitada_dest.jpg',
                'path': str(missing_c), 'size': 12,
                'webContentLink': 'https://drive.google.com/file/d/1SAME_DRIVE_ID_888/view',
            },
            indexer=self.indexer,
        )
        self.assertIsNone(res2)

    def test_cancelled_worker_aborts_before_db_writes_and_limits_concurrency(self):
        """Regressão Caso 4: cancelamento cooperativo impede gravações, limita a 1 worker e protege closeEvent."""
        # 4A) Cancelar entre leitura e transação -> ZERO gravações no banco
        novo_p = self.folder_a / 'novo_cancelado.jpg'
        novo_p.write_bytes(b'abcde')
        sumido_p = self.folder_a / 'sumido_cancelado.jpg'
        sumido_fid = self._insert_local(sumido_p, desc='TagIntacta')

        cancel_ev = threading.Event()
        from src.utils import utils as utils_mod
        orig_extract = utils_mod.extrair_ano_banco_imagens

        def trigger_cancel(path_arg):
            cancel_ev.set()
            return orig_extract(path_arg)

        with patch('src.utils.utils.extrair_ano_banco_imagens', side_effect=trigger_cancel):
            res = lu_mod.sync_single_folder_snapshot(
                self.db_path, str(self.folder_a), cancel_check=cancel_ev.is_set
            )
        self.assertTrue(res['cancelled'])
        self.assertIsNone(
            self.indexer.cursor.execute(
                "SELECT 1 FROM files WHERE file_id = ?", (to_canonical_id(str(novo_p)),)
            ).fetchone()
        )
        self.assertIsNone(
            self.indexer.cursor.execute(
                "SELECT 1 FROM local_missing_pending WHERE file_id = ?", (sumido_fid,)
            ).fetchone()
        )

        # 4B) Limite estrito de 1 worker simultâneo + coalescência apenas para a última pasta
        qapp = self.qapp
        started = threading.Event()
        release = threading.Event()
        executed_folders = []

        def fake_sync(db_p, folder_p, cancel_check=None):
            executed_folders.append((folder_p, bool(cancel_check and cancel_check())))
            if folder_p == str(self.folder_a):
                started.set()
                release.wait(timeout=5.0)
            return {
                'folder_path': folder_p, 'saved': 0, 'added': 0, 'healed': 0,
                'newly_pending': 0, 'total_pending': 0, 'cleared_pending': 0,
                'structure_changed': False, 'changed': False,
                'cancelled': bool(cancel_check and cancel_check()),
            }

        se = SearchEngine(self.indexer)
        app = _DummyApp(self.indexer, se, str(self.folder_a))
        with patch.object(lu_mod, 'sync_single_folder_snapshot', side_effect=fake_sync):
            lu_mod.list_update._schedule_background_folder_sync(app, str(self.folder_a))
            self.assertTrue(started.wait(timeout=3.0))
            # Dispara várias mudanças de pasta enquanto o worker 1 ainda roda
            lu_mod.list_update._schedule_background_folder_sync(app, str(self.folder_b))
            lu_mod.list_update._schedule_background_folder_sync(app, str(self.folder_c))
            # Nunca mais que 1 thread ativa simultaneamente
            self.assertEqual(len(app._folder_sync_threads), 1)
            self.assertTrue(app._folder_sync_active_thread.is_cancelled())
            self.assertEqual(app._folder_sync_pending_request[2], str(self.folder_c))
            release.set()
            # Aguarda drenar o worker 1 e o único worker coalescido (PastaC)
            for _ in range(100):
                qapp.processEvents()
                if getattr(app, '_folder_sync_active_thread', None) is None and not app._folder_sync_threads:
                    break
                threading.Event().wait(0.02)

        self.assertEqual([f for f, _ in executed_folders], [str(self.folder_a), str(self.folder_c)])
        app.deleteLater()
        qapp.processEvents()

        # 4C) closeEvent bloqueia fechamento se o worker continuar em execução após wait()
        from src.ui.ui import DriveFileGalleryApp
        fake_worker = Mock()
        fake_worker.isRunning.return_value = True
        fake_worker.wait.return_value = False
        fake_win = SimpleNamespace(
            details_panel=SimpleNamespace(_batch_worker=None),
            main_bar=SimpleNamespace(staging_queue=SimpleNamespace(_autosave_worker=None)),
            queue_execution_running=False,
            maintenance_running=False,
            _closing=False,
            _folder_sync_active_thread=fake_worker,
            _folder_sync_threads=[fake_worker],
            _folder_sync_pending_request=('gen', 'db', 'dir'),
        )
        fake_event = Mock()
        with patch('src.ui.ui.QMessageBox.information') as msg_info:
            DriveFileGalleryApp.closeEvent(fake_win, fake_event)
        fake_worker.cancel.assert_called_once()
        fake_worker.wait.assert_called_once_with(3000)
        fake_event.ignore.assert_called_once()
        msg_info.assert_called_once()
        self.assertFalse(fake_win._closing)
        self.assertIsNone(fake_win._folder_sync_pending_request)

    def test_sync_single_folder_uses_single_bulk_fts_delete_and_preserves_consistency(self):
        """Regressão: pasta grande deve fazer no máximo 1 DELETE em lote no FTS5, nunca N varreduras."""
        # Popula alguns registros prévios e uma migração de caixa para cobrir todos os caminhos
        migrated_p = self.folder_a / 'Migrada.jpg'
        migrated_p.write_bytes(b'migrated-bytes')
        old_upper_id = str(migrated_p)  # caixa mista proposital
        parent_lower = to_canonical_id(str(self.folder_a))
        with self.indexer.conn:
            self.indexer.cursor.execute(
                """INSERT INTO files
                   (file_id, name, path, mimeType, source, description, parentId, size, modifiedTime, thumbnailRotation)
                   VALUES (?, ?, ?, 'image/jpeg', 'local', 'TagMigrada', ?, 14, 1700000000, 180)""",
                (old_upper_id, 'Migrada.jpg', old_upper_id, parent_lower),
            )
            self.indexer.cursor.execute(
                """INSERT INTO search_index
                   (name, description, normalized_name, normalized_description, file_id, source)
                   VALUES ('Migrada.jpg', 'TagMigrada', 'migrada jpg', 'tagmigrada', ?, 'local')""",
                (old_upper_id,),
            )

        # Cria 90 arquivos novos na pasta
        for i in range(90):
            (self.folder_a / f'foto_{i:03d}.jpg').write_bytes(b'imgdata')

        fts_deletes = []
        real_connect = sqlite3.connect

        def tracing_connect(*args, **kwargs):
            conn = real_connect(*args, **kwargs)
            conn.set_trace_callback(
                lambda sql: fts_deletes.append(sql) if 'DELETE FROM search_index' in sql else None
            )
            return conn

        with patch('src.ui.list_update.sqlite3.connect', side_effect=tracing_connect):
            res = lu_mod.sync_single_folder_snapshot(self.db_path, str(self.folder_a))

        self.assertFalse(res['cancelled'])
        self.assertEqual(res['added'], 90)
        self.assertEqual(res['saved'], 91)
        # Apenas 1 DELETE em lote na tabela FTS5 (via tabela temporária), não 91+!
        self.assertEqual(len(fts_deletes), 1, f'Esperado 1 DELETE em lote no FTS5, obteve {len(fts_deletes)}')
        self.assertIn('_sync_fts_del', fts_deletes[0])

        # Consistência total entre files e search_index + preservação dos metadados da migração
        ok, msg = self.indexer.search_index_is_consistent()
        self.assertTrue(ok, msg)
        row = self.indexer.cursor.execute(
            "SELECT description, thumbnailRotation FROM files WHERE file_id = ?",
            (to_canonical_id(str(migrated_p)),),
        ).fetchone()
        self.assertEqual(row, ('TagMigrada', 180))
        self.assertIsNone(
            self.indexer.cursor.execute("SELECT 1 FROM files WHERE file_id = ?", (old_upper_id,)).fetchone()
        )

    def test_sync_single_folder_mid_tx_cancel_aborts_early_and_rolls_back_cleanly(self):
        """Regressão: cancelamento no meio do loop de gravação e após TEMP TABLE desfaz tudo atomicamente."""
        # 1) Cancelamento dentro do loop disk_upserts (após 32 itens de 80) -> aborta cedo e dá ROLLBACK
        for i in range(80):
            (self.folder_b / f'item_{i:03d}.jpg').write_bytes(b'payload')

        cancel_ev = threading.Event()
        calls = {'norm': 0}
        from src.database.search import SearchEngine as _SE
        orig_norm = _SE.normalize_text

        def counting_norm(self_se, text):
            calls['norm'] += 1
            if calls['norm'] == 20:
                cancel_ev.set()
            return orig_norm(self_se, text)

        with patch.object(_SE, 'normalize_text', counting_norm):
            res = lu_mod.sync_single_folder_snapshot(
                self.db_path, str(self.folder_b), cancel_check=cancel_ev.is_set
            )

        self.assertTrue(res['cancelled'])
        # Aborta no próximo checkpoint (idx=32: 2 normalize_text/item -> 64 chamadas, contra 160 sem cancelamento)
        self.assertLessEqual(calls['norm'], 64)
        cnt_files = self.indexer.cursor.execute(
            "SELECT COUNT(*) FROM files WHERE parentId = ?",
            (to_canonical_id(str(self.folder_b)),),
        ).fetchone()[0]
        self.assertEqual(cnt_files, 0)
        ok, msg = self.indexer.search_index_is_consistent()
        self.assertTrue(ok, msg)

        # 2) Cancelamento logo após o DELETE FTS5 (já com CREATE TEMP TABLE executado) -> ROLLBACK integral!
        keep_p = self.folder_c / 'existente.jpg'
        keep_p.write_bytes(b'123456')
        keep_fid = self._insert_local(keep_p, desc='Preservada')
        extra_p = self.folder_c / 'nova_rollback.jpg'
        extra_p.write_bytes(b'abcdef')

        cancel_after_temp = threading.Event()
        real_connect = sqlite3.connect

        def cancel_on_fts_delete(*args, **kwargs):
            conn = real_connect(*args, **kwargs)
            def _trace(sql):
                if 'DELETE FROM search_index' in sql:
                    cancel_after_temp.set()
            conn.set_trace_callback(_trace)
            return conn

        with patch('src.ui.list_update.sqlite3.connect', side_effect=cancel_on_fts_delete):
            res2 = lu_mod.sync_single_folder_snapshot(
                self.db_path, str(self.folder_c), cancel_check=cancel_after_temp.is_set
            )

        self.assertTrue(cancel_after_temp.is_set())
        self.assertTrue(res2['cancelled'])
        # Nova linha não pode ter sido gravada e registro antigo + FTS devem estar intactos
        self.assertIsNone(
            self.indexer.cursor.execute(
                "SELECT 1 FROM files WHERE file_id = ?", (to_canonical_id(str(extra_p)),)
            ).fetchone()
        )
        self.assertEqual(
            self.indexer.cursor.execute(
                "SELECT description FROM files WHERE file_id = ?", (keep_fid,)
            ).fetchone(),
            ('Preservada',),
        )
        ok2, msg2 = self.indexer.search_index_is_consistent()
        self.assertTrue(ok2, msg2)


class VocabSeparationTests(unittest.TestCase):
    def setUp(self):
        self._old_vocab_instance = vp_mod.VocabManager._instance
        self.addCleanup(setattr, vp_mod.VocabManager, '_instance', self._old_vocab_instance)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.data_cache = str(self.base / 'data' / 'vocab_cache.csv')
        self.legacy_cache = str(self.base / 'config' / 'vocab_cache.csv')
        self.default_csv = str(self.base / 'config' / 'vocab_default.csv')
        (self.base / 'config').mkdir(parents=True, exist_ok=True)
        Path(self.default_csv).write_text('Ano,Local\r\n2010,Brasil\r\n', encoding='utf-8-sig')

    def _fresh_manager(self):
        vp_mod.VocabManager._instance = None
        mgr = vp_mod.VocabManager.__new__(vp_mod.VocabManager)
        mgr.config_mgr = SimpleNamespace(get=lambda k, d=None: 'https://docs.google.com/spreadsheets/d/FAKE_ID/edit')
        mgr.categories = {}
        mgr.all_tags = set()
        return mgr

    def test_migrates_legacy_without_overwriting_existing_and_falls_back_to_default(self):
        with patch.object(vp_mod, 'VOCAB_CACHE_FILE', self.data_cache), \
             patch.object(vp_mod, 'VOCAB_LEGACY_CACHE_FILE', self.legacy_cache), \
             patch.object(vp_mod, 'VOCAB_DEFAULT_FILE', self.default_csv):
            # 1) Sem cache nem legado -> usa vocab_default.csv somente leitura
            mgr = self._fresh_manager()
            self.assertTrue(mgr.load_vocabulary())
            self.assertEqual(mgr.categories, {'Ano': ['2010'], 'Local': ['Brasil']})
            self.assertFalse(os.path.exists(self.data_cache))

            # 2) Com legado -> migra para data/vocab_cache.csv preservando edição local não enviada
            Path(self.legacy_cache).write_text('Ano,Local\r\n2010,TagLocalNaoEnviada\r\n', encoding='utf-8-sig')
            self.assertTrue(mgr.load_vocabulary())
            self.assertTrue(os.path.isfile(self.data_cache))
            self.assertIn('TagLocalNaoEnviada', mgr.all_tags)

            # 3) Com data/vocab_cache.csv já existente -> NÃO sobrescreve com legado mais antigo
            Path(self.data_cache).write_text('Ano,Local\r\n2010,TagCacheNovo\r\n', encoding='utf-8-sig')
            Path(self.legacy_cache).write_text('Ano,Local\r\n2010,TagLegadoAntigo\r\n', encoding='utf-8-sig')
            self.assertFalse(vp_mod.migrate_legacy_vocab_cache())
            self.assertTrue(mgr.load_vocabulary())
            self.assertIn('TagCacheNovo', mgr.all_tags)
            self.assertNotIn('TagLegadoAntigo', mgr.all_tags)

    def test_sync_from_sheets_rejects_html_and_preserves_valid_cache_atomically(self):
        Path(self.base / 'data').mkdir(parents=True, exist_ok=True)
        valid_initial = 'Ano,Local\r\n2010,TagValidaAnterior\r\n'.encode('utf-8-sig')
        Path(self.data_cache).write_bytes(valid_initial)
        default_before = Path(self.default_csv).read_bytes()

        class _FakeResp:
            def __init__(self, payload: bytes):
                self._payload = payload

            def read(self):
                return self._payload

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        with patch.object(vp_mod, 'VOCAB_CACHE_FILE', self.data_cache), \
             patch.object(vp_mod, 'VOCAB_LEGACY_CACHE_FILE', self.legacy_cache), \
             patch.object(vp_mod, 'VOCAB_DEFAULT_FILE', self.default_csv):
            mgr = self._fresh_manager()
            mgr.load_vocabulary()

            # Resposta HTML (ex: tela de login do Google) -> rejeitada, cache anterior intacto
            with patch('urllib.request.urlopen', return_value=_FakeResp(b'<!DOCTYPE html><html><body>Login</body></html>')):
                self.assertFalse(mgr.sync_from_sheets())
            self.assertEqual(Path(self.data_cache).read_bytes(), valid_initial)
            self.assertIn('TagValidaAnterior', mgr.all_tags)

            # Resposta CSV válida -> grava atomicamente em data/vocab_cache.csv e nunca altera vocab_default.csv
            new_csv = 'Ano,Local\r\n2010,TagDaNuvem\r\n'.encode('utf-8-sig')
            with patch('urllib.request.urlopen', return_value=_FakeResp(new_csv)):
                self.assertTrue(mgr.sync_from_sheets())
            self.assertEqual(Path(self.data_cache).read_bytes(), new_csv)
            self.assertIn('TagDaNuvem', mgr.all_tags)
            self.assertEqual(Path(self.default_csv).read_bytes(), default_before)


class SafeUpdaterScriptTests(unittest.TestCase):
    """Regressão Caso 3: atualizador seguro em repositório Git temporário real."""

    SCRIPT_PATH = Path(r'C:\Aplicativozinhos\VoxImago.MB\scripts\atualizar_maquina_seguro.ps1')

    def _git(self, cwd: Path, *args: str):
        res = subprocess.run(
            ['git', *args], cwd=str(cwd), capture_output=True, text=True, check=True
        )
        return res.stdout.strip()

    def _run_updater(self, repo_dir: Path) -> subprocess.CompletedProcess:
        return subprocess.run(
            [
                'powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass',
                '-File', str(self.SCRIPT_PATH), '-RepoRoot', str(repo_dir),
            ],
            capture_output=True,
            text=True,
        )

    def test_updater_blocks_open_app_rolls_back_on_pull_failure_and_completes_transition(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote = root / 'remote.git'
            seed = root / 'seed'
            clone = root / 'clone'
            self._git(root, 'init', '--bare', str(remote))
            self._git(root, 'clone', str(remote), str(seed))
            self._git(seed, 'config', 'user.email', 'test@example.com')
            self._git(seed, 'config', 'user.name', 'Test')

            # Commit 1: estado antigo com os 4 arquivos mutáveis rastreados no Git
            for rel, content in [
                ('config/vocab_cache.csv', 'Ano,Local\r\n2010,Brasil\r\n'),
                ('config/backups/metadata_backup_real.csv', 'id,desc\r\n1,old\r\n'),
                ('data/insync_suffix_repair/pending_temp.json', '{}'),
                ('data/passo2_journal/pilot_journal.json', '{}'),
                ('.gitignore', 'data/git_migration_backups/\n'),
            ]:
                p = seed / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(content, encoding='utf-8')
            self._git(seed, 'add', '.')
            self._git(seed, 'commit', '-m', 'initial tracked state')
            self._git(seed, 'push', 'origin', 'HEAD')

            # Clona simulando uma outra máquina com diário interrompido e edição local de vocabulário
            self._git(root, 'clone', str(remote), str(clone))
            self._git(clone, 'config', 'user.email', 'test@example.com')
            self._git(clone, 'config', 'user.name', 'Test')
            pending_payload = b'{"1ABC_DRIVE": {"state": "step1_pending", "orig_name": "foto.jpg"}}'
            local_vocab = b'Ano,Local\r\n2010,TagLocalNaoPublicada\r\n'
            (clone / 'data/insync_suffix_repair/pending_temp.json').write_bytes(pending_payload)
            (clone / 'config/vocab_cache.csv').write_bytes(local_vocab)

            # Subteste A: trava voximago-instance.lock aberta (app rodando) -> bloqueia sem mexer em nada
            lock_p = clone / 'data' / 'voximago-instance.lock'
            lock_p.write_text('locked', encoding='utf-8')
            import msvcrt
            with open(lock_p, 'r+b') as fh:
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                try:
                    res_open = self._run_updater(clone)
                finally:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            self.assertNotEqual(res_open.returncode, 0)
            self.assertEqual((clone / 'data/insync_suffix_repair/pending_temp.json').read_bytes(), pending_payload)
            lock_p.unlink()

            # Subteste B: falha no git pull (remoto inacessível) -> restaura diário e vocabulário locais byte-a-byte!
            orig_url = self._git(clone, 'remote', 'get-url', 'origin')
            self._git(clone, 'remote', 'set-url', 'origin', str(root / 'remoto_inexistente.git'))
            res_fail = self._run_updater(clone)
            self.assertNotEqual(res_fail.returncode, 0)
            # Crítico: o diário ativo NÃO pode ter virado '{}' após a falha do pull!
            self.assertEqual((clone / 'data/insync_suffix_repair/pending_temp.json').read_bytes(), pending_payload)
            self.assertEqual((clone / 'config/vocab_cache.csv').read_bytes(), local_vocab)

            # Subteste C: pull bem-sucedido mas transição ainda NÃO existe no remoto -> restaura e retorna código 2
            self._git(clone, 'remote', 'set-url', 'origin', orig_url)
            res_no_trans = self._run_updater(clone)
            self.assertEqual(res_no_trans.returncode, 2)
            self.assertEqual((clone / 'data/insync_suffix_repair/pending_temp.json').read_bytes(), pending_payload)
            self.assertEqual((clone / 'config/vocab_cache.csv').read_bytes(), local_vocab)

            # Subteste D: remoto recebe o commit de transição (untrack dos 4 + vocab_default.csv) -> sucesso limpo!
            (seed / '.gitignore').write_text(
                'config/vocab_cache.csv\nconfig/backups/\ndata/vocab_cache.csv\n'
                'data/insync_suffix_repair/\ndata/passo2_journal/\ndata/git_migration_backups/\n',
                encoding='utf-8',
            )
            (seed / 'config/vocab_default.csv').write_bytes(b'Ano,Local\r\n2010,Brasil\r\n')
            self._git(
                seed, 'rm', '--cached',
                'config/vocab_cache.csv',
                'config/backups/metadata_backup_real.csv',
                'data/insync_suffix_repair/pending_temp.json',
                'data/passo2_journal/pilot_journal.json',
            )
            self._git(seed, 'add', '.gitignore', 'config/vocab_default.csv')
            self._git(seed, 'commit', '-m', 'untrack mutable state and add vocab_default')
            self._git(seed, 'push', 'origin', 'HEAD')

            res_ok = self._run_updater(clone)
            self.assertEqual(res_ok.returncode, 0, f'stdout={res_ok.stdout}\nstderr={res_ok.stderr}')
            # Diário local desta máquina preservado intacto byte-a-byte!
            self.assertEqual((clone / 'data/insync_suffix_repair/pending_temp.json').read_bytes(), pending_payload)
            # Vocabulário local migrado para data/vocab_cache.csv byte-a-byte e vocab_default.csv presente!
            self.assertEqual((clone / 'data/vocab_cache.csv').read_bytes(), local_vocab)
            self.assertTrue((clone / 'config/vocab_default.csv').is_file())
            # Nenhum dos 4 arquivos segue rastreado pelo Git
            tracked_now = self._git(clone, 'ls-files').splitlines()
            for removed in (
                'config/vocab_cache.csv',
                'config/backups/metadata_backup_real.csv',
                'data/insync_suffix_repair/pending_temp.json',
                'data/passo2_journal/pilot_journal.json',
            ):
                self.assertNotIn(removed, tracked_now)


if __name__ == '__main__':
    unittest.main()
