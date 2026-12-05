"""Testes offline do reparador de sufixos '(n)' deixados pelo InSync."""
from __future__ import annotations

import hashlib
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from googleapiclient.errors import HttpError
from httplib2 import Response

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scripts.test_hash_dedup import Request
from src.database.database import FileIndexer
from src.services.insync_suffix_repair import (
    InsyncSuffixRepairWorker,
    PendingTempJournal,
    _resolve_active_roots_and_drive,
    execute_insync_suffix_repair,
    restore_pending_temp_names,
    scan_insync_suffix_candidates,
    strip_single_trailing_copy_suffix,
)
from src.utils.config_manager import ConfigManager


class InsyncSuffixRepairTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / 'Banco de Imagens'
        self.root.mkdir(parents=True)
        self.db_path = str(Path(self.tmp.name) / 'file_index.db')
        self.drive_id = 'drv_root'

        # Inicializa o schema REAL do FileIndexer (files + FTS5 search_index + drive_link_validation)
        indexer = FileIndexer(self.db_path)
        indexer.close()

    def tearDown(self):
        self.tmp.cleanup()

    @staticmethod
    def _folder(fid, name, parent, drive_id='drv_root'):
        return {
            'id': fid, 'name': name, 'mimeType': 'application/vnd.google-apps.folder',
            'parents': [parent], 'driveId': drive_id, 'trashed': False, 'version': '1',
        }

    @staticmethod
    def _file(fid, name, parent, content: bytes, drive_id='drv_root', can_edit=True, version='1'):
        return {
            'id': fid, 'name': name, 'mimeType': 'image/jpeg',
            'parents': [parent], 'driveId': drive_id, 'trashed': False,
            'size': str(len(content)),
            'md5Checksum': hashlib.md5(content).hexdigest(),
            'description': '',
            'version': str(version),
            'webViewLink': f'https://drive.google.com/file/d/{fid}/view',
            'capabilities': {'canEdit': can_edit},
        }

    def test_strip_single_trailing_copy_suffix_rules(self):
        self.assertEqual(('foto.jpg', 2), strip_single_trailing_copy_suffix('foto (2).jpg'))
        self.assertEqual(('fernando nunes (2).jpg', 2), strip_single_trailing_copy_suffix('fernando nunes (2) (2).jpg'))
        self.assertEqual(('photo (3).JPG', 2), strip_single_trailing_copy_suffix('photo (3) (2).JPG'))
        self.assertIsNone(strip_single_trailing_copy_suffix('evento (2021).jpg'))
        self.assertIsNone(strip_single_trailing_copy_suffix('foto.jpg'))

    def test_scan_classifies_eligible_double_paren_homonym_local_conflict_and_md5_mismatch(self):
        b_ok = b'conteudo-igual-unico'
        b_dbl = b'conteudo-duplo-paren'
        b_hom = b'conteudo-homonimo'
        b_loc = b'conteudo-ja-existe-local'
        b_diff = b'conteudo-diferente-local'

        f_2020 = self.root / '2020'
        f_2020.mkdir(parents=True)
        (f_2020 / 'unica (2).jpg').write_bytes(b_ok)
        (f_2020 / 'fernando (2) (2).jpg').write_bytes(b_dbl)
        (f_2020 / 'homonima (2).jpg').write_bytes(b_hom)
        (f_2020 / 'conflito.jpg').write_bytes(b_loc)
        (f_2020 / 'conflito (2).jpg').write_bytes(b_loc)
        (f_2020 / 'md5diff (2).jpg').write_bytes(b_diff)

        drive_items = [
            self._folder('p2020', '2020', self.drive_id),
            self._file('d_ok', 'unica.jpg', 'p2020', b_ok),
            self._file('d_dbl', 'fernando (2).jpg', 'p2020', b_dbl),
            self._file('d_h1', 'homonima.jpg', 'p2020', b_hom),
            self._file('d_h2', 'homonima.jpg', 'p2020', b_hom),
            self._file('d_loc', 'conflito.jpg', 'p2020', b_loc),
            self._file('d_diff', 'md5diff.jpg', 'p2020', b'conteudo-diferente-drive'),
        ]

        results = scan_insync_suffix_candidates(
            roots=[str(self.root)],
            drive_id=self.drive_id,
            drive_items=drive_items,
        )
        by_name = {r.local_name: r for r in results}
        self.assertEqual('eligible', by_name['unica (2).jpg'].status)
        self.assertEqual('d_ok', by_name['unica (2).jpg'].drive_id)
        self.assertEqual('unica.jpg', by_name['unica (2).jpg'].drive_name)

        # Remove apenas UM (2) no caso '(2) (2)'
        self.assertEqual('eligible', by_name['fernando (2) (2).jpg'].status)
        self.assertEqual('fernando (2).jpg', by_name['fernando (2) (2).jpg'].drive_name)

        # 2 arquivos no Drive -> direciona para Desambiguar nomes
        self.assertEqual('needs_disambiguation', by_name['homonima (2).jpg'].status)
        # Base ja existe localmente -> bloqueado
        self.assertEqual('blocked', by_name['conflito (2).jpg'].status)
        # MD5 diferente -> bloqueado
        self.assertEqual('blocked', by_name['md5diff (2).jpg'].status)

    def test_execute_two_step_rename_syncs_and_updates_real_file_indexer_schema(self):
        content = b'foto-teste-insync-ok'
        folder = self.root / '2010'
        folder.mkdir(parents=True)
        old_path = folder / 'img_101 (2).JPG'
        old_path.write_bytes(content)

        # Insere pelo FileIndexer real (schema real de produção + FTS5)
        indexer = FileIndexer(self.db_path)
        try:
            indexer.save_files_in_batch([{
                'id': str(old_path),
                'name': old_path.name,
                'path': str(old_path),
                'mimeType': 'image/jpeg',
                'source': 'local',
                'description': '2010, Brasil, Missa',
                'size': len(content),
                'modifiedTime': 100,
                'createdTime': 100,
            }], 'local')
        finally:
            indexer.close()

        drive_state = {
            'p2010': self._folder('p2010', '2010', self.drive_id),
            'd1': self._file('d1', 'img_101.JPG', 'p2010', content),
        }
        results = scan_insync_suffix_candidates(
            roots=[str(self.root)],
            drive_id=self.drive_id,
            drive_items=list(drive_state.values()),
        )
        self.assertEqual(1, len(results))
        self.assertEqual('eligible', results[0].status)

        rename_log = []

        def fake_rename(target, new_name):
            self.assertIsInstance(target, dict)
            fid = target['id']
            rename_log.append((fid, new_name, target.get('version')))
            drive_state[fid]['name'] = new_name
            drive_state[fid]['version'] = str(int(drive_state[fid]['version']) + 1)
            current_files = list(folder.iterdir())
            self.assertEqual(1, len(current_files))
            current_files[0].rename(folder / new_name)
            return dict(drive_state[fid])

        stats = execute_insync_suffix_repair(
            results,
            db_name=self.db_path,
            drive_id=self.drive_id,
            get_item_fn=lambda fid: dict(drive_state[fid]),
            list_children_fn=lambda pid: [v for v in drive_state.values() if pid in (v.get('parents') or [])],
            rename_item_fn=fake_rename,
            wait_timeout_sec=5.0,
            poll_interval_sec=0.02,
            create_backup=False,
        )
        self.assertEqual(1, stats['completed'])
        self.assertEqual(0, stats['failed'])
        self.assertEqual('Corrigido com sucesso no Drive, InSync, índice local e histórico de nomes.', results[0].reason)
        self.assertEqual(2, len(rename_log))
        self.assertIn('.__insync_fix__', rename_log[0][1])
        self.assertEqual('1', rename_log[0][2])
        self.assertEqual('img_101.JPG', rename_log[1][1])
        self.assertEqual('2', rename_log[1][2])
        self.assertTrue((folder / 'img_101.JPG').exists())
        self.assertFalse(old_path.exists())
        self.assertEqual({}, PendingTempJournal(self.db_path).load())

        # Confere atualização real em files, FTS5 search_index e drive_link_validation
        conn = sqlite3.connect(self.db_path)
        rows = conn.execute(
            "SELECT file_id, name, path, description, webContentLink, name_normalized, name_aggressive "
            "FROM files WHERE source='local'"
        ).fetchall()
        si_rows = conn.execute(
            "SELECT file_id, name, description, source FROM search_index WHERE source='local'"
        ).fetchall()
        val_rows = conn.execute(
            "SELECT local_file_id, drive_id, status, remote_name FROM drive_link_validation"
        ).fetchall()
        conn.close()

        expected_new_id = os.path.normcase(os.path.normpath(str(folder / 'img_101.JPG')))
        self.assertEqual(1, len(rows))
        self.assertEqual(expected_new_id, rows[0][0])
        self.assertEqual('img_101.JPG', rows[0][1])
        self.assertEqual('2010, Brasil, Missa', rows[0][3])
        self.assertIn('d1', rows[0][4])
        self.assertIn('img_101', rows[0][5])
        self.assertTrue(rows[0][6])

        self.assertEqual([(expected_new_id, 'img_101.JPG', '2010, Brasil, Missa', 'local')], si_rows)
        self.assertEqual([(expected_new_id, 'd1', 'valid_hash', 'img_101.JPG')], val_rows)

        # Verifica consistência nativa do índice FTS5 no FileIndexer
        check_idx = FileIndexer(self.db_path)
        try:
            ok, reason = check_idx.search_index_is_consistent()
            self.assertTrue(ok, reason)
        finally:
            check_idx.close()

    def test_timeout_in_step1_automatically_rolls_back_drive_name(self):
        content = b'foto-timeout-insync'
        folder = self.root / '2011'
        folder.mkdir(parents=True)
        old_path = folder / 'travada (2).jpg'
        old_path.write_bytes(content)

        drive_state = {
            'p2011': self._folder('p2011', '2011', self.drive_id),
            'd2': self._file('d2', 'travada.jpg', 'p2011', content),
        }
        results = scan_insync_suffix_candidates(
            roots=[str(self.root)],
            drive_id=self.drive_id,
            drive_items=list(drive_state.values()),
        )

        # InSync pausado: rename no Drive funciona, mas disco local NAO muda!
        def silent_drive_rename(target, new_name):
            fid = target['id'] if isinstance(target, dict) else target
            drive_state[fid]['name'] = new_name
            drive_state[fid]['version'] = str(int(drive_state[fid]['version']) + 1)
            return dict(drive_state[fid])

        stats = execute_insync_suffix_repair(
            results,
            db_name=self.db_path,
            drive_id=self.drive_id,
            get_item_fn=lambda fid: dict(drive_state[fid]),
            list_children_fn=lambda pid: [v for v in drive_state.values() if pid in (v.get('parents') or [])],
            rename_item_fn=silent_drive_rename,
            wait_timeout_sec=0.1,
            poll_interval_sec=0.02,
            create_backup=False,
        )
        self.assertEqual(0, stats['completed'])
        self.assertEqual(1, stats['rolled_back'])
        self.assertEqual('rolled_back', results[0].status)
        self.assertEqual('travada.jpg', drive_state['d2']['name'])
        self.assertEqual({}, PendingTempJournal(self.db_path).load())

    def test_step1_uncertain_timeout_retains_journal_while_explicit_http_rejection_clears_it(self):
        content = b'foto-journal-incerta'
        folder = self.root / '2013'
        folder.mkdir(parents=True)
        (folder / 'incerta (2).jpg').write_bytes(content)
        drive_state = {
            'p2013': self._folder('p2013', '2013', self.drive_id),
            'd3': self._file('d3', 'incerta.jpg', 'p2013', content),
        }
        results = scan_insync_suffix_candidates(
            roots=[str(self.root)],
            drive_id=self.drive_id,
            drive_items=list(drive_state.values()),
        )

        # 1) Timeout (resposta incerta) preserva registro no PendingTempJournal para restauração
        def fail_timeout(_target, _new_name):
            raise TimeoutError('sem resposta após renomear')

        stats1 = execute_insync_suffix_repair(
            results,
            db_name=self.db_path,
            drive_id=self.drive_id,
            get_item_fn=lambda fid: dict(drive_state[fid]),
            list_children_fn=lambda pid: [v for v in drive_state.values() if pid in (v.get('parents') or [])],
            rename_item_fn=fail_timeout,
            create_backup=False,
        )
        self.assertEqual(1, stats1['failed'])
        self.assertIn('d3', PendingTempJournal(self.db_path).load())

        # 2) Rejeição HTTP explícita (412 Precondition Failed) limpa o diário pois nada foi gravado
        def fail_412(_target, _new_name):
            raise HttpError(Response({'status': 412}), b'{"error":{"message":"Precondition Failed"}}')

        stats2 = execute_insync_suffix_repair(
            results,
            db_name=self.db_path,
            drive_id=self.drive_id,
            get_item_fn=lambda fid: dict(drive_state[fid]),
            list_children_fn=lambda pid: [v for v in drive_state.values() if pid in (v.get('parents') or [])],
            rename_item_fn=fail_412,
            create_backup=False,
        )
        self.assertEqual(1, stats2['failed'])
        self.assertNotIn('d3', PendingTempJournal(self.db_path).load())

    def test_restore_pending_temp_names_recovers_interrupted_run(self):
        journal = PendingTempJournal(self.db_path)
        journal.add('d9', 'original.jpg', 'original.__insync_fix__.jpg', str(self.root), parent_id='p9')
        drive_state = {
            'd9': {
                'id': 'd9', 'name': 'original.__insync_fix__.jpg', 'parents': ['p9'],
                'trashed': False, 'version': '2',
            }
        }

        def fake_rename(target, new_name):
            self.assertIsInstance(target, dict)
            fid = target['id']
            drive_state[fid]['name'] = new_name
            return dict(drive_state[fid])

        res = restore_pending_temp_names(
            self.db_path,
            get_item_fn=lambda fid: dict(drive_state[fid]),
            rename_item_fn=fake_rename,
            list_children_fn=lambda pid: [dict(v) for v in drive_state.values() if pid in (v.get('parents') or [])],
        )
        self.assertEqual(1, res['restored'])
        self.assertEqual(0, res['remaining'])
        self.assertEqual('original.jpg', drive_state['d9']['name'])

    def test_restore_and_step2_block_when_sibling_occupies_orig_name_or_parent_changed(self):
        # 1) Colisão na Etapa 2: outro arquivo passa a ocupar o nome original após Etapa 1
        content = b'foto-colisao-step2'
        folder = self.root / '2014'
        folder.mkdir(parents=True)
        old_path = folder / 'colisao (2).jpg'
        old_path.write_bytes(content)

        drive_state = {
            'p2014': self._folder('p2014', '2014', self.drive_id),
            'd_col': self._file('d_col', 'colisao.jpg', 'p2014', content),
        }
        results = scan_insync_suffix_candidates(
            roots=[str(self.root)],
            drive_id=self.drive_id,
            drive_items=list(drive_state.values()),
        )
        self.assertEqual('eligible', results[0].status)

        def rename_then_inject_sibling(target, new_name):
            fid = target['id']
            drive_state[fid]['name'] = new_name
            drive_state[fid]['version'] = str(int(drive_state[fid]['version']) + 1)
            cur = list(folder.iterdir())
            cur[0].rename(folder / new_name)
            if '.__insync_fix__' in new_name:
                # Outro cliente/usuário cria um irmão com o nome original no Drive!
                drive_state['d_intruder'] = self._file('d_intruder', 'colisao.jpg', 'p2014', b'outro-conteudo')
            return dict(drive_state[fid])

        stats = execute_insync_suffix_repair(
            results,
            db_name=self.db_path,
            drive_id=self.drive_id,
            get_item_fn=lambda fid: dict(drive_state[fid]),
            list_children_fn=lambda pid: [dict(v) for v in drive_state.values() if pid in (v.get('parents') or [])],
            rename_item_fn=rename_then_inject_sibling,
            wait_timeout_sec=5.0,
            poll_interval_sec=0.02,
            create_backup=False,
        )
        self.assertEqual(0, stats['completed'])
        self.assertEqual(1, stats['failed'])
        self.assertIn('já ocupa o nome', results[0].reason)
        # Não recriou homônimo no Drive e manteve registro no diário para conferência
        self.assertIn('.__insync_fix__', drive_state['d_col']['name'])
        self.assertIn('d_col', PendingTempJournal(self.db_path).load())

        # 2) restore_pending_temp_names também bloqueia se houver irmão colidindo ou pasta alterada
        rename_called = []
        res_col = restore_pending_temp_names(
            self.db_path,
            get_item_fn=lambda fid: dict(drive_state[fid]),
            rename_item_fn=lambda t, n: rename_called.append((t['id'], n)),
            list_children_fn=lambda pid: [dict(v) for v in drive_state.values() if pid in (v.get('parents') or [])],
        )
        self.assertEqual(0, res_col['restored'])
        self.assertEqual(1, res_col['remaining'])
        self.assertEqual([], rename_called)
        self.assertIn('já ocupa o nome', res_col['errors'][0])

        # Removido o intruso, mas se o arquivo mudou de pasta pai -> continua bloqueado!
        del drive_state['d_intruder']
        drive_state['d_col']['parents'] = ['p_outra']
        res_moved = restore_pending_temp_names(
            self.db_path,
            get_item_fn=lambda fid: dict(drive_state[fid]),
            rename_item_fn=lambda t, n: rename_called.append((t['id'], n)),
            list_children_fn=lambda pid: [dict(v) for v in drive_state.values() if pid in (v.get('parents') or [])],
        )
        self.assertEqual(0, res_moved['restored'])
        self.assertEqual([], rename_called)
        self.assertIn('mudou de pasta', res_moved['errors'][0])

        # 3) Rollback da Etapa 1 também bloqueia se surgir irmão com o nome original
        folder_rb = self.root / '2015'
        folder_rb.mkdir(parents=True)
        (folder_rb / 'rb (2).jpg').write_bytes(b'rollback-col')
        ds_rb = {
            'p2015': self._folder('p2015', '2015', self.drive_id),
            'd_rb': self._file('d_rb', 'rb.jpg', 'p2015', b'rollback-col'),
        }
        res_scan_rb = scan_insync_suffix_candidates(
            roots=[str(self.root / '2015')],
            drive_id=self.drive_id,
            drive_items=list(ds_rb.values()),
        )
        # Re-scan na raiz correta para encontrar p2015
        res_scan_rb = [
            r for r in scan_insync_suffix_candidates(
                roots=[str(self.root)],
                drive_id=self.drive_id,
                drive_items=list(ds_rb.values()),
            )
            if r.local_name == 'rb (2).jpg'
        ]

        def step1_only_then_intruder(target, new_name):
            fid = target['id']
            ds_rb[fid]['name'] = new_name
            if '.__insync_fix__' in new_name:
                ds_rb['d_rb_intruder'] = self._file('d_rb_intruder', 'rb.jpg', 'p2015', b'outro')
            return dict(ds_rb[fid])

        stats_rb = execute_insync_suffix_repair(
            res_scan_rb,
            db_name=self.db_path,
            drive_id=self.drive_id,
            get_item_fn=lambda fid: dict(ds_rb[fid]),
            list_children_fn=lambda pid: [dict(v) for v in ds_rb.values() if pid in (v.get('parents') or [])],
            rename_item_fn=step1_only_then_intruder,
            wait_timeout_sec=0.05,
            poll_interval_sec=0.01,
            create_backup=False,
        )
        self.assertEqual(0, stats_rb['rolled_back'])
        self.assertEqual(1, stats_rb['failed'])
        self.assertIn('já ocupa o nome', res_scan_rb[0].reason)
        self.assertIn('.__insync_fix__', ds_rb['d_rb']['name'])

    def test_db_update_preserves_metadata_consistently_when_new_row_already_exists(self):
        from src.services.insync_suffix_repair import _update_local_db_path_and_link

        folder = self.root / '2016'
        folder.mkdir(parents=True)
        old_p = str(folder / 'meta (2).jpg')
        new_p = str(folder / 'meta.jpg')

        # Caso 1: new_row existe com descrição vazia, starred=0, rotation=0; old_row tem metadados locais ricos
        indexer = FileIndexer(self.db_path)
        try:
            indexer.save_files_in_batch([
                {
                    'id': old_p, 'name': 'meta (2).jpg', 'path': old_p, 'mimeType': 'image/jpeg',
                    'source': 'local', 'description': '2016, Brasil, Missa', 'size': 123,
                    'modifiedTime': 100, 'createdTime': 100, 'starred': 1,
                    'thumbnailRotation': 90, 'thumbnailPath': '/cache/old_thumb.jpg',
                },
                {
                    'id': new_p, 'name': 'meta.jpg', 'path': new_p, 'mimeType': 'image/jpeg',
                    'source': 'local', 'description': '', 'size': 123,
                    'modifiedTime': 100, 'createdTime': 100, 'starred': 0,
                    'thumbnailRotation': 0, 'thumbnailPath': '',
                },
            ], 'local')
        finally:
            indexer.close()

        _update_local_db_path_and_link(
            self.db_path,
            old_local_path=old_p,
            new_local_path=new_p,
            new_name='meta.jpg',
            drive_id='d_meta',
            drive_link='https://drive.google.com/file/d/d_meta/view',
            size=123,
            md5_hex='a' * 32,
        )

        conn = sqlite3.connect(self.db_path)
        files_rows = conn.execute(
            "SELECT file_id, name, description, starred, thumbnailRotation, thumbnailPath "
            "FROM files WHERE source='local'"
        ).fetchall()
        si_rows = conn.execute(
            "SELECT file_id, name, description FROM search_index WHERE source='local'"
        ).fetchall()
        conn.close()

        new_cid = os.path.normcase(os.path.normpath(new_p))
        self.assertEqual([(new_cid, 'meta.jpg', '2016, Brasil, Missa', 1, 90, '/cache/old_thumb.jpg')], files_rows)
        self.assertEqual([(new_cid, 'meta.jpg', '2016, Brasil, Missa')], si_rows)

        # Caso 2: ambos têm descrições diferentes -> soma aditiva preservada em files E search_index
        old_p2 = str(folder / 'merge (2).jpg')
        new_p2 = str(folder / 'merge.jpg')
        indexer = FileIndexer(self.db_path)
        try:
            indexer.save_files_in_batch([
                {
                    'id': old_p2, 'name': 'merge (2).jpg', 'path': old_p2, 'mimeType': 'image/jpeg',
                    'source': 'local', 'description': '2016, Brasil, Missa', 'size': 123,
                    'modifiedTime': 100, 'createdTime': 100,
                },
                {
                    'id': new_p2, 'name': 'merge.jpg', 'path': new_p2, 'mimeType': 'image/jpeg',
                    'source': 'local', 'description': '2016, Jundiaí', 'size': 123,
                    'modifiedTime': 100, 'createdTime': 100,
                },
            ], 'local')
        finally:
            indexer.close()

        _update_local_db_path_and_link(
            self.db_path,
            old_local_path=old_p2,
            new_local_path=new_p2,
            new_name='merge.jpg',
            drive_id='d_merge',
            drive_link='https://drive.google.com/file/d/d_merge/view',
            size=123,
            md5_hex='b' * 32,
        )

        new_cid2 = os.path.normcase(os.path.normpath(new_p2))
        conn = sqlite3.connect(self.db_path)
        f_desc = conn.execute("SELECT description FROM files WHERE file_id=?", (new_cid2,)).fetchone()[0]
        s_desc = conn.execute("SELECT description FROM search_index WHERE file_id=?", (new_cid2,)).fetchone()[0]
        conn.close()
        self.assertEqual('2016, Jundiaí, Brasil, Missa', f_desc)
        self.assertEqual(f_desc, s_desc)

        check_idx = FileIndexer(self.db_path)
        try:
            ok, reason = check_idx.search_index_is_consistent()
            self.assertTrue(ok, reason)
        finally:
            check_idx.close()

    def test_restore_blocks_legacy_journal_without_parent_id_and_already_restored_in_wrong_folder(self):
        # 1) Diário antigo sem parent_id -> bloqueado (não permite renomear em pasta arbitrária)
        journal = PendingTempJournal(self.db_path)
        journal.save({
            'd_legacy': {
                'drive_id': 'd_legacy',
                'orig_name': 'antiga.jpg',
                'temp_name': 'antiga.__insync_fix__.jpg',
                'folder_path': str(self.root),
                'recorded_at': 1.0,
            }
        })
        drive_state = {
            'd_legacy': {
                'id': 'd_legacy', 'name': 'antiga.__insync_fix__.jpg',
                'parents': ['p_outra'], 'trashed': False, 'version': '2',
            }
        }
        renamed = []
        res_leg = restore_pending_temp_names(
            self.db_path,
            get_item_fn=lambda fid: dict(drive_state[fid]),
            rename_item_fn=lambda t, n: renamed.append((t['id'], n)),
            list_children_fn=lambda pid: [dict(v) for v in drive_state.values() if pid in (v.get('parents') or [])],
        )
        self.assertEqual(0, res_leg['restored'])
        self.assertEqual(1, res_leg['remaining'])
        self.assertEqual([], renamed)
        self.assertIn('parent_id', res_leg['errors'][0])

        # 2) Arquivo já está com o nome original, MAS foi movido para outra pasta -> bloqueia e mantém pendência
        journal.save({
            'd_moved': {
                'drive_id': 'd_moved',
                'orig_name': 'foto.jpg',
                'temp_name': 'foto.__insync_fix__.jpg',
                'folder_path': str(self.root),
                'parent_id': 'p_orig',
                'recorded_at': 1.0,
            }
        })
        ds_moved = {
            'd_moved': {
                'id': 'd_moved', 'name': 'foto.jpg',
                'parents': ['p_outra'], 'trashed': False, 'version': '3',
            }
        }
        res_mv = restore_pending_temp_names(
            self.db_path,
            get_item_fn=lambda fid: dict(ds_moved[fid]),
            rename_item_fn=lambda t, n: renamed.append((t['id'], n)),
            list_children_fn=lambda pid: [dict(v) for v in ds_moved.values() if pid in (v.get('parents') or [])],
        )
        self.assertEqual(0, res_mv['restored'])
        self.assertEqual(1, res_mv['remaining'])
        self.assertIn('mudou de pasta', res_mv['errors'][0])

        # 3) Arquivo já está com o nome original na pasta certa, MAS há irmão colidindo -> bloqueia e mantém pendência
        ds_col = {
            'd_moved': {
                'id': 'd_moved', 'name': 'foto.jpg',
                'parents': ['p_orig'], 'trashed': False, 'version': '3',
            },
            'd_sib': {
                'id': 'd_sib', 'name': 'foto.jpg',
                'parents': ['p_orig'], 'trashed': False, 'version': '1',
            },
        }
        res_col = restore_pending_temp_names(
            self.db_path,
            get_item_fn=lambda fid: dict(ds_col[fid]),
            rename_item_fn=lambda t, n: renamed.append((t['id'], n)),
            list_children_fn=lambda pid: [dict(v) for v in ds_col.values() if pid in (v.get('parents') or [])],
        )
        self.assertEqual(0, res_col['restored'])
        self.assertEqual(1, res_col['remaining'])
        self.assertIn('já ocupa o nome', res_col['errors'][0])

    def test_corrupted_pending_temp_journal_raises_and_is_not_overwritten(self):
        journal = PendingTempJournal(self.db_path)
        corrupt_text = '{corrompido-sem-fechar'
        journal.path.write_text(corrupt_text, encoding='utf-8')

        with self.assertRaisesRegex(RuntimeError, 'ilegível ou corrompido'):
            journal.load()

        # execute_insync_suffix_repair deve falhar antes de qualquer escrita e preservar o arquivo intacto
        with self.assertRaisesRegex(RuntimeError, 'ilegível ou corrompido'):
            execute_insync_suffix_repair(
                [],
                db_name=self.db_path,
                drive_id=self.drive_id,
                get_item_fn=lambda _fid: None,
                list_children_fn=lambda _pid: [],
                rename_item_fn=lambda _t, _n: None,
                create_backup=False,
            )
        self.assertEqual(corrupt_text, journal.path.read_text(encoding='utf-8'))

        # JSON válido mas formato não-dict também falha sem sobrescrever
        journal.path.write_text('[]', encoding='utf-8')
        with self.assertRaisesRegex(RuntimeError, 'formato inválido'):
            journal.load()
        self.assertEqual('[]', journal.path.read_text(encoding='utf-8'))

    def test_resolve_active_roots_and_drive_uses_real_config_manager(self):
        old_inst = ConfigManager._instance
        try:
            ConfigManager._instance = None
            cfg = ConfigManager()
            cfg.settings['sandbox_mode'] = True
            cfg.settings['sandbox_path'] = str(self.root)
            cfg.settings['sandbox_drive_id'] = 'sbx_123'
            roots, did = _resolve_active_roots_and_drive(cfg)
            self.assertEqual('sbx_123', did)
            self.assertEqual([os.path.normpath(str(self.root))], roots)
        finally:
            ConfigManager._instance = old_inst

    def test_worker_scan_and_execute_enforces_etag_if_match_and_blocks_412(self):
        content = b'worker-e2e-content'
        folder = self.root / '2012'
        folder.mkdir(parents=True)
        old_path = folder / 'e2e (2).jpg'
        old_path.write_bytes(content)

        # Popula FileIndexer real para testar E2E até o SQLite final
        indexer = FileIndexer(self.db_path)
        try:
            indexer.save_files_in_batch([{
                'id': str(old_path),
                'name': old_path.name,
                'path': str(old_path),
                'mimeType': 'image/jpeg',
                'source': 'local',
                'description': '2012, Teste',
                'size': len(content),
                'modifiedTime': 100,
                'createdTime': 100,
            }], 'local')
        finally:
            indexer.close()

        drive_state = {
            'p2012': self._folder('p2012', '2012', 'sbx_e2e', drive_id='sbx_e2e'),
            'd_e2e': self._file('d_e2e', 'e2e.jpg', 'p2012', content, drive_id='sbx_e2e', version='1'),
        }
        seen_if_match = []
        bump_before_update = {'active': False}

        class _FilesApi:
            def list(self, **kwargs):
                q = kwargs.get('q', '')

                def _do(_req):
                    if 'in parents' in q:
                        pid = q.split("'")[1]
                        return {'files': [dict(v) for v in drive_state.values() if pid in (v.get('parents') or [])]}
                    return {'files': [dict(v) for v in drive_state.values()]}

                return Request(_do)

            def get(self, **kwargs):
                fid = kwargs['fileId']
                item = dict(drive_state[fid])
                return Request(lambda _req, it=item: dict(it), etag='"' + item['version'] + '"')

            def update(self, **kwargs):
                fid = kwargs['fileId']
                new_name = kwargs['body']['name']

                def _do(req):
                    if bump_before_update['active']:
                        drive_state[fid]['version'] = str(int(drive_state[fid]['version']) + 10)
                    expected_etag = '"' + drive_state[fid]['version'] + '"'
                    got_etag = req.headers.get('If-Match')
                    seen_if_match.append((new_name, got_etag))
                    if got_etag != expected_etag:
                        raise HttpError(Response({'status': 412}), b'{"error":{"message":"Precondition Failed"}}')
                    drive_state[fid]['name'] = new_name
                    drive_state[fid]['version'] = str(int(drive_state[fid]['version']) + 1)
                    cur = list(folder.iterdir())
                    cur[0].rename(folder / new_name)
                    return dict(drive_state[fid])

                return Request(_do)

        class _FakeService:
            def files(self):
                return _FilesApi()

        old_inst = ConfigManager._instance
        try:
            ConfigManager._instance = None
            cfg = ConfigManager()
            cfg.settings['sandbox_mode'] = True
            cfg.settings['sandbox_path'] = str(self.root)
            cfg.settings['sandbox_drive_id'] = 'sbx_e2e'
            cfg.settings['read_only_mode'] = False

            fake_svc = _FakeService()
            scan_out, scan_err = [], []
            with patch('src.services.insync_suffix_repair.private_service', return_value=fake_svc):
                w_scan = InsyncSuffixRepairWorker(self.db_path, fake_svc, mode='scan')
                w_scan.finished.connect(scan_out.append)
                w_scan.failed.connect(scan_err.append)
                w_scan.run()
            self.assertEqual([], scan_err)
            items = scan_out[0]['items']
            self.assertEqual(1, len(items))
            self.assertEqual('eligible', items[0].status)

            # 1) Alteração concorrente antes do update deve ser bloqueada por 412 (If-Match)
            bump_before_update['active'] = True
            exec_412_out, exec_412_err = [], []
            with (
                patch('src.services.insync_suffix_repair.private_service', return_value=fake_svc),
                patch('src.services.insync_suffix_repair.assert_queue_empty'),
                patch('src.services.insync_suffix_repair.local_backup'),
            ):
                w_412 = InsyncSuffixRepairWorker(
                    self.db_path, fake_svc, mode='execute', items=items, wait_timeout_sec=5.0,
                )
                w_412.finished.connect(exec_412_out.append)
                w_412.failed.connect(exec_412_err.append)
                w_412.run()
            self.assertEqual([], exec_412_err)
            self.assertEqual(0, exec_412_out[0]['completed'])
            self.assertEqual(1, exec_412_out[0]['failed'])
            self.assertEqual('e2e.jpg', drive_state['d_e2e']['name'])
            self.assertTrue(old_path.exists())
            self.assertEqual({}, PendingTempJournal(self.db_path).load())

            # 2) Sem edição concorrente, envia If-Match fresco na Etapa 1 e na Etapa 2 e conclui tudo
            bump_before_update['active'] = False
            seen_if_match.clear()
            exec_out, exec_err = [], []
            with (
                patch('src.services.insync_suffix_repair.private_service', return_value=fake_svc),
                patch('src.services.insync_suffix_repair.assert_queue_empty'),
                patch('src.services.insync_suffix_repair.local_backup'),
            ):
                w_exec = InsyncSuffixRepairWorker(
                    self.db_path, fake_svc, mode='execute', items=items, wait_timeout_sec=5.0,
                )
                w_exec.finished.connect(exec_out.append)
                w_exec.failed.connect(exec_err.append)
                w_exec.run()
            self.assertEqual([], exec_err)
            self.assertEqual(1, exec_out[0]['completed'])
            self.assertEqual(2, len(seen_if_match))
            self.assertEqual('"11"', seen_if_match[0][1])
            self.assertEqual('"12"', seen_if_match[1][1])
            self.assertTrue((folder / 'e2e.jpg').exists())
            self.assertFalse(old_path.exists())

            check_idx = FileIndexer(self.db_path)
            try:
                ok, reason = check_idx.search_index_is_consistent()
                self.assertTrue(ok, reason)
            finally:
                check_idx.close()
        finally:
            ConfigManager._instance = old_inst

    def test_execute_with_real_local_backup_succeeds(self):
        # Garante que create_backup=True chama local_backup(db_name) com assinatura válida e cria backup real
        stats = execute_insync_suffix_repair(
            [],
            db_name=self.db_path,
            drive_id=self.drive_id,
            get_item_fn=lambda fid: {},
            list_children_fn=lambda pid: [],
            rename_item_fn=lambda t, n: t,
            create_backup=True,
        )
        self.assertEqual(0, stats['failed'])
        backup_dir = Path(self.db_path).resolve().parent / 'catalog_backups' / Path(self.db_path).stem
        self.assertTrue(backup_dir.is_dir())
        backups = list(backup_dir.glob('before-restore-*.db'))
        self.assertEqual(1, len(backups))

    def test_execute_records_old_names_and_extra_variants_in_name_history_searchable(self):
        from src.database.database import to_canonical_id
        from src.services.name_history import historical_file_ids, history_path

        content = b'foto-historico-nomes'
        folder = self.root / '2016' / 'SMA'
        folder.mkdir(parents=True)
        old_path = folder / 'missa ws 1 (2).jpeg'
        old_path.write_bytes(content)

        indexer = FileIndexer(self.db_path)
        try:
            indexer.save_files_in_batch([{
                'id': str(old_path),
                'name': old_path.name,
                'path': str(old_path),
                'mimeType': 'image/jpeg',
                'source': 'local',
                'description': '2016, Missa',
                'size': len(content),
                'modifiedTime': 100,
                'createdTime': 100,
            }], 'local')
        finally:
            indexer.close()

        drive_state = {
            'p2016': self._folder('p2016', '2016', self.drive_id),
            'p_sma': self._folder('p_sma', 'SMA', 'p2016'),
            'd_hist1': self._file('d_hist1', 'missa ws 1.jpeg', 'p_sma', content),
        }
        results = scan_insync_suffix_candidates(
            roots=[str(self.root)],
            drive_id=self.drive_id,
            drive_items=list(drive_state.values()),
        )
        self.assertEqual(1, len(results))
        results[0].extra_old_names = ['missa ws 1 (3).jpeg', 'missa ws 1 (2).jpeg']

        def fake_rename(target, new_name):
            fid = target['id']
            drive_state[fid]['name'] = new_name
            drive_state[fid]['version'] = str(int(drive_state[fid]['version']) + 1)
            cur = list(folder.iterdir())
            cur[0].rename(folder / new_name)
            return dict(drive_state[fid])

        stats = execute_insync_suffix_repair(
            results,
            db_name=self.db_path,
            drive_id=self.drive_id,
            get_item_fn=lambda fid: dict(drive_state[fid]),
            list_children_fn=lambda pid: [dict(v) for v in drive_state.values() if pid in (v.get('parents') or [])],
            rename_item_fn=fake_rename,
            wait_timeout_sec=5.0,
            poll_interval_sec=0.02,
            create_backup=False,
        )
        self.assertEqual(1, stats['completed'])
        self.assertTrue(history_path(self.db_path).exists())

        # Tanto '(2)' quanto '(3)' precisam aparecer na busca histórica apontando para o arquivo limpo
        check_idx = FileIndexer(self.db_path)
        try:
            expected_fid = to_canonical_id(str(folder / 'missa ws 1.jpeg'))
            self.assertIn(expected_fid, historical_file_ids(check_idx, '"missa ws 1 (2).jpeg"'))
            self.assertIn(expected_fid, historical_file_ids(check_idx, '"missa ws 1 (3).jpeg"'))
        finally:
            check_idx.close()

    def test_history_failure_does_not_mark_completed_preserves_journal_and_recovers_without_renaming(self):
        from src.database.database import to_canonical_id
        from src.services.name_history import historical_file_ids

        content = b'foto-falha-historico'
        folder = self.root / '2016' / 'SMA'
        folder.mkdir(parents=True)
        old_path = folder / 'falha hist (2).jpg'
        old_path.write_bytes(content)

        indexer = FileIndexer(self.db_path)
        try:
            indexer.save_files_in_batch([{
                'id': str(old_path),
                'name': old_path.name,
                'path': str(old_path),
                'mimeType': 'image/jpeg',
                'source': 'local',
                'description': '2016, SMA',
                'size': len(content),
                'modifiedTime': 100,
                'createdTime': 100,
            }], 'local')
        finally:
            indexer.close()

        drive_state = {
            'p2016': self._folder('p2016', '2016', self.drive_id),
            'p_sma': self._folder('p_sma', 'SMA', 'p2016'),
            'd_hfail': self._file('d_hfail', 'falha hist.jpg', 'p_sma', content),
        }
        results = scan_insync_suffix_candidates(
            roots=[str(self.root)],
            drive_id=self.drive_id,
            drive_items=list(drive_state.values()),
        )
        results[0].extra_old_names = ['falha hist (3).jpg']

        rename_calls = []

        def fake_rename(target, new_name):
            fid = target['id']
            rename_calls.append((fid, new_name))
            drive_state[fid]['name'] = new_name
            drive_state[fid]['version'] = str(int(drive_state[fid]['version']) + 1)
            cur = list(folder.iterdir())
            cur[0].rename(folder / new_name)
            return dict(drive_state[fid])

        with patch('src.services.insync_suffix_repair.record_suffix_repair_history', side_effect=RuntimeError('disco cheio')):
            stats = execute_insync_suffix_repair(
                results,
                db_name=self.db_path,
                drive_id=self.drive_id,
                get_item_fn=lambda fid: dict(drive_state[fid]),
                list_children_fn=lambda pid: [dict(v) for v in drive_state.values() if pid in (v.get('parents') or [])],
                rename_item_fn=fake_rename,
                wait_timeout_sec=5.0,
                poll_interval_sec=0.02,
                create_backup=False,
            )

        # Não pode marcar completed nem limpar o diário; Drive e HD continuam no nome final limpo!
        self.assertEqual(0, stats['completed'])
        self.assertEqual(1, stats['failed'])
        self.assertEqual('failed', results[0].status)
        self.assertEqual('falha hist.jpg', drive_state['d_hfail']['name'])
        self.assertTrue((folder / 'falha hist.jpg').exists())
        pending = PendingTempJournal(self.db_path).load()
        self.assertIn('d_hfail', pending)
        self.assertEqual('pending_finalize', pending['d_hfail']['stage'])
        self.assertEqual(['falha hist (2).jpg', 'falha hist (3).jpg'], pending['d_hfail']['old_names'])

        # Recuperação posterior conclui catálogo + histórico SEM chamar rename no Drive!
        rename_calls.clear()
        res = restore_pending_temp_names(
            self.db_path,
            get_item_fn=lambda fid: dict(drive_state[fid]),
            rename_item_fn=fake_rename,
            list_children_fn=lambda pid: [dict(v) for v in drive_state.values() if pid in (v.get('parents') or [])],
        )
        self.assertEqual([], rename_calls)
        self.assertEqual(1, res['restored'])
        self.assertEqual(0, res['remaining'])
        self.assertEqual([], res['errors'])
        self.assertEqual({}, PendingTempJournal(self.db_path).load())

        check_idx = FileIndexer(self.db_path)
        try:
            expected_fid = to_canonical_id(str(folder / 'falha hist.jpg'))
            self.assertIn(expected_fid, historical_file_ids(check_idx, '"falha hist (2).jpg"'))
            self.assertIn(expected_fid, historical_file_ids(check_idx, '"falha hist (3).jpg"'))
        finally:
            check_idx.close()

    def test_restore_does_not_discard_missing_or_trashed_pending_finalize_entry(self):
        journal = PendingTempJournal(self.db_path)
        journal.add(
            'd_trash',
            'foto.jpg',
            'foto.__insync_fix__.jpg',
            str(self.root),
            parent_id='p1',
            stage='pending_finalize',
            old_names=['foto (2).jpg', 'foto (3).jpg'],
            old_local_path=str(self.root / 'foto (2).jpg'),
            rel_folder='2016',
            shared_drive_id=self.drive_id,
            remote_md5='abc',
            size=100,
        )

        # 1) Arquivo na Lixeira do Drive: mantém bloqueado no diário sem descartar old_names
        res_trashed = restore_pending_temp_names(
            self.db_path,
            get_item_fn=lambda fid: {'id': fid, 'name': 'foto.jpg', 'trashed': True, 'parents': ['p1']},
            rename_item_fn=lambda _t, _n: self.fail('Não deveria renomear item na Lixeira'),
            list_children_fn=lambda _pid: [],
        )
        self.assertEqual(0, res_trashed['restored'])
        self.assertEqual(1, res_trashed['remaining'])
        self.assertTrue(res_trashed['errors'])
        saved = journal.load()
        self.assertIn('d_trash', saved)
        self.assertEqual(['foto (2).jpg', 'foto (3).jpg'], saved['d_trash']['old_names'])
        self.assertIn('blocked_reason', saved['d_trash'])

        # 2) Arquivo ausente (None): também mantém bloqueado sem descartar histórico
        res_missing = restore_pending_temp_names(
            self.db_path,
            get_item_fn=lambda _fid: None,
            rename_item_fn=lambda _t, _n: self.fail('Não deveria renomear item ausente'),
            list_children_fn=lambda _pid: [],
        )
        self.assertEqual(0, res_missing['restored'])
        self.assertEqual(1, res_missing['remaining'])
        self.assertIn('d_trash', journal.load())

    def test_discover_xray_variant_candidates_validates_strictly_and_separates_from_verified(self):
        import gzip
        import json
        from src.database.database import to_canonical_id
        from src.services.insync_suffix_repair import (
            confirm_other_pc_variants,
            discover_xray_variant_candidates,
        )
        from src.services.name_history import historical_file_ids

        content = b'foto-enriquecimento-pausa'
        folder = self.root / '2016' / 'SMA'
        folder.mkdir(parents=True)
        old_path = folder / 'evento (2).jpg'
        old_path.write_bytes(content)

        indexer = FileIndexer(self.db_path)
        try:
            indexer.save_files_in_batch([{
                'id': str(old_path),
                'name': old_path.name,
                'path': str(old_path),
                'mimeType': 'image/jpeg',
                'source': 'local',
                'description': '2016, SMA',
                'size': len(content),
                'modifiedTime': 100,
                'createdTime': 100,
            }], 'local')
        finally:
            indexer.close()

        drive_state = {
            'p2016': self._folder('p2016', '2016', self.drive_id),
            'p_sma': self._folder('p_sma', 'SMA', 'p2016'),
            'd_enr': self._file('d_enr', 'evento.jpg', 'p_sma', content),
        }
        results = scan_insync_suffix_candidates(
            roots=[str(self.root)],
            drive_id=self.drive_id,
            drive_items=list(drive_state.values()),
        )

        # 1) Relatório truncado, dir duplicado e dir.file_count divergente são rejeitados pelo validador único
        def _write_v2(path, rows):
            with gzip.open(path, 'wt', encoding='utf-8') as f:
                for r in rows:
                    f.write(json.dumps(r) + '\n')

        trunc_path = self.root.parent / 'raiox_trunc.jsonl.gz'
        _write_v2(trunc_path, [
            {'type': 'header', 'schema_version': 2, 'root_path': r'L:\Banco', 'started_at_utc': '2026-12-02T00:00:00Z'},
        ])
        with self.assertRaises(ValueError):
            discover_xray_variant_candidates(results, [trunc_path])

        dup_dir_path = self.root.parent / 'raiox_dup_dir.jsonl.gz'
        _write_v2(dup_dir_path, [
            {'type': 'header', 'schema_version': 2, 'root_path': r'L:\Banco', 'started_at_utc': '2026-12-02T00:00:00Z'},
            {'type': 'dir', 'rel': r'2016\SMA', 'file_count': 1},
            {'type': 'dir', 'rel': r'2016\SMA', 'file_count': 1},
            {'type': 'file', 'rel_folder': r'2016\SMA', 'name': 'evento (3).jpg', 'size': len(content)},
            {'type': 'summary', 'finished_at_utc': '2026-12-02T00:00:01Z', 'totals': {'total_folders': 1, 'total_files': 1, 'paren_files': 1, 'access_errors': 0}},
        ])
        with self.assertRaises(ValueError):
            discover_xray_variant_candidates(results, [dup_dir_path])

        bad_cnt_path = self.root.parent / 'raiox_bad_cnt.jsonl.gz'
        _write_v2(bad_cnt_path, [
            {'type': 'header', 'schema_version': 2, 'root_path': r'L:\Banco', 'started_at_utc': '2026-12-02T00:00:00Z'},
            {'type': 'dir', 'rel': r'2016\SMA', 'file_count': 99},
            {'type': 'file', 'rel_folder': r'2016\SMA', 'name': 'evento (3).jpg', 'size': len(content)},
            {'type': 'summary', 'finished_at_utc': '2026-12-02T00:00:01Z', 'totals': {'total_folders': 1, 'total_files': 1, 'paren_files': 1, 'access_errors': 0}},
        ])
        with self.assertRaises(ValueError):
            discover_xray_variant_candidates(results, [bad_cnt_path])

        # 2) Tamanho divergente, irmão-base presente, ambiguidade no mesmo PC e pasta incomplete:true são rejeitados
        bad_size_v2 = self.root.parent / 'raiox_bad_size.jsonl.gz'
        _write_v2(bad_size_v2, [
            {'type': 'header', 'schema_version': 2, 'root_path': r'L:\Banco', 'started_at_utc': '2026-12-02T00:00:00Z'},
            {'type': 'dir', 'rel': r'2016\SMA', 'file_count': 1},
            {'type': 'file', 'rel_folder': r'2016\SMA', 'name': 'evento (9).jpg', 'size': len(content) + 1},
            {'type': 'summary', 'finished_at_utc': '2026-12-02T00:00:01Z', 'totals': {'total_folders': 1, 'total_files': 1, 'paren_files': 1, 'access_errors': 0}},
        ])
        self.assertEqual(0, discover_xray_variant_candidates(results, [bad_size_v2]))

        has_base_v2 = self.root.parent / 'raiox_has_base.jsonl.gz'
        _write_v2(has_base_v2, [
            {'type': 'header', 'schema_version': 2, 'root_path': r'L:\Banco', 'started_at_utc': '2026-12-02T00:00:00Z'},
            {'type': 'dir', 'rel': r'2016\SMA', 'file_count': 2},
            {'type': 'file', 'rel_folder': r'2016\SMA', 'name': 'evento.jpg', 'size': len(content)},
            {'type': 'file', 'rel_folder': r'2016\SMA', 'name': 'evento (8).jpg', 'size': len(content)},
            {'type': 'summary', 'finished_at_utc': '2026-12-02T00:00:01Z', 'totals': {'total_folders': 1, 'total_files': 2, 'paren_files': 1, 'access_errors': 0}},
        ])
        self.assertEqual(0, discover_xray_variant_candidates(results, [has_base_v2]))

        ambig_v2 = self.root.parent / 'raiox_ambig.jsonl.gz'
        _write_v2(ambig_v2, [
            {'type': 'header', 'schema_version': 2, 'root_path': r'L:\Banco', 'started_at_utc': '2026-12-02T00:00:00Z'},
            {'type': 'dir', 'rel': r'2016\SMA', 'file_count': 2},
            {'type': 'file', 'rel_folder': r'2016\SMA', 'name': 'evento (6).jpg', 'size': len(content)},
            {'type': 'file', 'rel_folder': r'2016\SMA', 'name': 'evento (7).jpg', 'size': len(content)},
            {'type': 'summary', 'finished_at_utc': '2026-12-02T00:00:01Z', 'totals': {'total_folders': 1, 'total_files': 2, 'paren_files': 2, 'access_errors': 0}},
        ])
        self.assertEqual(0, discover_xray_variant_candidates(results, [ambig_v2]))

        inc_dir_v2 = self.root.parent / 'raiox_inc_dir.jsonl.gz'
        _write_v2(inc_dir_v2, [
            {'type': 'header', 'schema_version': 2, 'root_path': r'L:\Banco', 'started_at_utc': '2026-12-02T00:00:00Z'},
            {'type': 'dir', 'rel': r'2016\SMA', 'file_count': 1, 'incomplete': True},
            {'type': 'file', 'rel_folder': r'2016\SMA', 'name': 'evento (4).jpg', 'size': len(content)},
            {'type': 'error', 'path': r'L:\Banco\2016\SMA', 'message': 'acesso negado'},
            {'type': 'summary', 'finished_at_utc': '2026-12-02T00:00:01Z', 'totals': {'total_folders': 1, 'total_files': 1, 'paren_files': 1, 'access_errors': 1}},
        ])
        self.assertEqual(0, discover_xray_variant_candidates(results, [inc_dir_v2]))

        # 3) Relatórios válidos v2 e v1: preenche APENAS candidate_other_pc_names (NÃO extra_old_names!)
        v2_ok = self.root.parent / 'raiox_v2_ok.jsonl.gz'
        _write_v2(v2_ok, [
            {'type': 'header', 'schema_version': 2, 'root_path': r'L:\Banco', 'started_at_utc': '2026-12-02T00:00:00Z'},
            {'type': 'dir', 'rel': r'2016\SMA', 'file_count': 1},
            {'type': 'file', 'rel_folder': r'2016\SMA', 'name': 'evento (3).jpg', 'size': len(content)},
            {'type': 'summary', 'finished_at_utc': '2026-12-02T00:00:01Z', 'totals': {'total_folders': 1, 'total_files': 1, 'paren_files': 1, 'access_errors': 0}},
        ])
        v1_ok = self.root.parent / 'raiox_v1_ok.json'
        v1_ok.write_text(json.dumps({
            'schema_version': 1,
            'root_path': r'E:\Banco',
            'finished_at_utc': '2026-12-02T00:00:00Z',
            'totals': {'paren_files': 2, 'access_errors': 0},
            'errors': [],
            'paren_files': [
                {'rel_folder': r'2016\SMA', 'name': 'evento (1).jpg', 'size': len(content), 'has_base_sibling': False},
                {'rel_folder': r'2016\SMA', 'name': 'evento (5).jpg', 'size': len(content), 'has_base_sibling': False},
            ],
        }), encoding='utf-8')

        # v1_ok tem 2 variantes ambíguas na mesma pasta -> ignorado; v2_ok tem 1 variante inequívoca -> candidata!
        added = discover_xray_variant_candidates(results, [v2_ok, v1_ok])
        self.assertEqual(1, added)
        self.assertEqual(['evento (3).jpg'], results[0].candidate_other_pc_names)
        self.assertEqual([], results[0].extra_old_names)

        def fake_rename(target, new_name):
            fid = target['id']
            drive_state[fid]['name'] = new_name
            drive_state[fid]['version'] = str(int(drive_state[fid]['version']) + 1)
            cur = list(folder.iterdir())
            cur[0].rename(folder / new_name)
            return dict(drive_state[fid])

        # Pausa após Etapa 1: diário guarda APENAS local_name verificado (NÃO candidata não confirmada!)
        stats = execute_insync_suffix_repair(
            results,
            db_name=self.db_path,
            drive_id=self.drive_id,
            get_item_fn=lambda fid: dict(drive_state[fid]),
            list_children_fn=lambda pid: [dict(v) for v in drive_state.values() if pid in (v.get('parents') or [])],
            rename_item_fn=fake_rename,
            wait_timeout_sec=5.0,
            poll_interval_sec=0.02,
            pause_before_step2_cb=lambda _synced: False,
            create_backup=False,
        )
        self.assertTrue(stats['paused'])
        jdata = PendingTempJournal(self.db_path).load()
        self.assertEqual(['evento (2).jpg'], jdata['d_enr']['old_names'])

        # Após confirmação causal no outro PC (viu .__insync_fix__), promove a candidata para extra_old_names + diário
        self.assertEqual(1, confirm_other_pc_variants(results[0], ['evento (3).jpg'], db_name=self.db_path))
        self.assertEqual(['evento (2).jpg', 'evento (3).jpg'], PendingTempJournal(self.db_path).load()['d_enr']['old_names'])

        # Retomada restaura nome final no Drive, grava ambas as variantes verificadas no history.db e limpa diário
        res = restore_pending_temp_names(
            self.db_path,
            get_item_fn=lambda fid: dict(drive_state[fid]),
            rename_item_fn=fake_rename,
            list_children_fn=lambda pid: [dict(v) for v in drive_state.values() if pid in (v.get('parents') or [])],
        )
        self.assertEqual(1, res['restored'])
        self.assertEqual(0, res['remaining'])
        check_idx = FileIndexer(self.db_path)
        try:
            expected_fid = to_canonical_id(str(folder / 'evento.jpg'))
            self.assertIn(expected_fid, historical_file_ids(check_idx, '"evento (2).jpg"'))
            self.assertIn(expected_fid, historical_file_ids(check_idx, '"evento (3).jpg"'))
        finally:
            check_idx.close()


if __name__ == '__main__':
    unittest.main()
