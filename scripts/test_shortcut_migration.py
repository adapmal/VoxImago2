"""Migração de usuários: API simulada e diário temporário, sem acervo real."""
import copy
import json
import os
import re
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from googleapiclient.errors import HttpError
from httplib2 import Response

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from scripts.test_hash_dedup import Request
from src.services.shortcut_migration import (
    ShortcutMigration, MigrationJournal, FOLDER_MIME, SHORTCUT, MARKER, folder_id,
    _is_uncertain_create_error,
)


class Config:
    readonly = False
    sandbox = False

    def get(self, key, default=None):
        return {'production_drive_id': 'bank', 'sandbox_drive_id': 'archive'}.get(key, default)

    def is_read_only(self):
        return self.readonly

    def is_sandbox(self):
        return self.sandbox


class Drive:
    def __init__(self):
        self.items, self.writes, self.reads = {}, [], []
        self.fail_create_after = False
        self.fail_move_after = False
        self.fail_move_before = False
        self.incomplete = False
        self.cancel_hook = None
        self.folder('bank', 'Banco de Imagens', None, 'bank')
        self.folder('archive', '_TestesBanco', None, 'archive')
        self.folder('destination', 'Recebidos', 'bank', 'bank')
        self.folder('myroot', 'Meu Drive', None, None)
        self.items['root'] = self.items['myroot']
        self.folder('source', 'Fotos Maria', 'myroot', None)
        self.folder('nested', 'Viagens', 'source', None)
        self.photo('photo', 'foto.jpg', 'source')
        self.photo('child', 'outra.jpg', 'nested', md5='b' * 32)

    def folder(self, fid, name, parent, drive, *, can_list=True, can_add=True):
        self.items[fid] = dict(id=fid, name=name, mimeType=FOLDER_MIME, parents=[parent] if parent else [],
                               driveId=drive, trashed=False, version='1',
                               capabilities={'canAddChildren': can_add, 'canListChildren': can_list})

    def photo(self, fid, name, parent, md5='a' * 32):
        drive_id = self.items[parent].get('driveId')
        if drive_id is None:
            caps = {'canMoveItemIntoTeamDrive': True, 'canEdit': True}
        else:
            caps = {'canMoveItemOutOfDrive': True, 'canEdit': True}
        self.items[fid] = dict(id=fid, name=name, mimeType='image/jpeg', parents=[parent],
                               driveId=drive_id, trashed=False, version='1',
                               size='100', md5Checksum=md5, sha256Checksum=md5 * 2, description='tags origem',
                               createdTime='2020-01-01T00:00:00Z',
                               capabilities=caps)

    def files(self):
        return self

    def get(self, fileId, **kwargs):
        self.reads.append(('get', fileId))
        if fileId not in self.items:
            raise ValueError('File not found: ' + fileId)
        return Request(lambda _: copy.deepcopy(self.items[fileId]), '"' + self.items[fileId]['version'] + '"')

    def list(self, q, corpora=None, driveId=None, pageToken=None, **kwargs):
        self.reads.append(('list', q, driveId))
        parent = re.search(r"'([^']+)' in parents", q)
        marker = re.search(r"value='([^']+)'", q)
        rows = [v for v in self.items.values() if not v.get('trashed')
                and (not driveId or v.get('driveId') == driveId)
                and (not parent or parent.group(1) in v.get('parents', []))
                and (not marker or v.get('appProperties', {}).get(MARKER) == marker.group(1))]
        start = int(pageToken or 0)
        result = dict(files=copy.deepcopy(rows[start:start + 2]), incompleteSearch=self.incomplete)
        if start + 2 < len(rows):
            result['nextPageToken'] = str(start + 2)
        return Request(lambda _: result)

    def create(self, body, **kwargs):
        def perform(request):
            fid = 'created-' + str(len(self.items))
            self.items[fid] = dict(copy.deepcopy(body), id=fid, version='1', trashed=False,
                                   driveId=self.items[body['parents'][0]].get('driveId'),
                                   capabilities={'canAddChildren': True})
            self.writes.append(('create', fid, copy.deepcopy(body)))
            if self.fail_create_after:
                self.fail_create_after = False
                raise TimeoutError('criado, resposta perdida')
            return {'id': fid}
        return Request(perform)

    def update(self, fileId, addParents, removeParents, body, **kwargs):
        def perform(request):
            item = self.items[fileId]
            if self.fail_move_before:
                raise PermissionError('403: movimentação negada')
            if request.headers.get('If-Match') != '"' + item['version'] + '"':
                raise RuntimeError('412: editado por outra pessoa')
            if item['parents'] != [removeParents]:
                raise RuntimeError('pai mudou')
            item.update(body)
            item['parents'] = [addParents]
            item['driveId'] = self.items[addParents].get('driveId')
            item['version'] = str(int(item['version']) + 1)
            self.writes.append(('move', fileId, addParents))
            if self.fail_move_after:
                self.fail_move_after = False
                raise TimeoutError('movido, resposta perdida')
            if self.cancel_hook:
                self.cancel_hook()
            return copy.deepcopy(item)
        return Request(perform)


class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = str(Path(self.tmp.name) / 'data' / 'file_index.db')
        self.drive, self.cfg = Drive(), Config()
        self.cancelled = False
        self.engine = ShortcutMigration(self.drive, self.db, self.cfg, lambda: self.cancelled)
        self.queue = patch('src.services.shortcut_migration.assert_queue_empty')
        self.queue.start()
        self.addCleanup(self.queue.stop)

    def scan(self, **kwargs):
        return self.engine.scan('source', 'destination', **kwargs)

    def execute(self, plan, ids=None):
        return self.engine.execute(plan['id'], ids if ids is not None else [r['source']['id'] for r in plan['items']])

    def load(self, plan):
        journal = MigrationJournal(self.db)
        try:
            return journal.load(plan['id'])
        finally:
            journal.close()

    def shortcuts(self):
        return [v for v in self.drive.items.values() if v['mimeType'] == SHORTCUT]

    def test_analysis_read_only_and_recursive_hash_comparison(self):
        self.drive.photo('existing', 'nome diferente.jpg', 'destination')
        p = self.scan()
        self.assertEqual([], self.drive.writes)
        self.assertEqual(['duplicate', 'import'], [r['action'] for r in p['items']])
        self.assertEqual('existing', p['items'][0]['target_id'])
        self.assertEqual(['Fotos Maria', 'Viagens', 'outra.jpg'], p['items'][1]['parts'])

    def test_files_moved_same_id_shortcuts_left_and_tree_mirrored(self):
        p = self.scan()
        r = self.execute(p)
        self.assertEqual([], r['errors'])
        self.assertEqual(2, r['imported'])
        self.assertEqual(2, len(self.shortcuts()))
        for fid, origin in [('photo', 'source'), ('child', 'nested')]:
            self.assertEqual('bank', self.drive.items[fid]['driveId'])
            shortcut = next(s for s in self.shortcuts() if s['shortcutDetails']['targetId'] == fid)
            self.assertEqual([origin], shortcut['parents'])
            self.assertEqual('tags origem', self.drive.items[fid]['description'])
        parent = self.drive.items[self.drive.items['child']['parents'][0]]
        self.assertEqual('Viagens', parent['name'])
        self.assertEqual('Fotos Maria', self.drive.items[parent['parents'][0]]['name'])
        self.assertEqual('completed', self.load(p)['items'][0]['state'])

    def test_duplicate_goes_to_apagar_shortcut_points_to_bank(self):
        self.drive.photo('existing', 'original.jpg', 'destination')
        p = self.scan()
        r = self.execute(p)
        self.assertEqual([], r['errors'])
        self.assertEqual(1, r['duplicates'])
        archived = self.drive.items['photo']
        self.assertEqual('archive', archived['driveId'])
        parent = self.drive.items[archived['parents'][0]]
        self.assertEqual('APAGAR', parent['name'])
        self.assertEqual('Banco_Apagado', self.drive.items[parent['parents'][0]]['name'])
        shortcut = next(s for s in self.shortcuts() if s['parents'] == ['source'])
        self.assertEqual('existing', shortcut['shortcutDetails']['targetId'])
        self.assertFalse(any(w[0] == 'move' and w[1] == 'existing' for w in self.drive.writes))

    def test_existing_shortcut_and_folder_shortcut_not_followed(self):
        self.drive.items['old-shortcut'] = dict(id='old-shortcut', name='atalho', mimeType=SHORTCUT,
                                                parents=['source'], shortcutDetails={'targetId': 'nested'}, version='1')
        p = self.scan()
        self.assertEqual(1, p['skipped_shortcuts'])
        self.assertEqual(2, len(p['items']))
        self.execute(p)
        self.assertEqual(['source'], self.drive.items['old-shortcut']['parents'])

    def test_duplicate_within_source_depends_on_first_import(self):
        self.drive.items['child'].update(md5Checksum='a' * 32, sha256Checksum='a' * 64)
        p = self.scan()
        self.assertEqual('photo', p['items'][1]['target_id'])
        r = self.execute(p)
        self.assertEqual((1, 1), (r['imported'], r['duplicates']))
        self.assertEqual({'photo'}, {s['shortcutDetails']['targetId'] for s in self.shortcuts()})

    def test_unselected_dependency_never_archived(self):
        self.drive.items['child'].update(md5Checksum='a' * 32, sha256Checksum='a' * 64)
        p = self.scan()
        r = self.execute(p, ['child'])
        self.assertTrue(r['errors'])
        self.assertEqual(['nested'], self.drive.items['child']['parents'])

    def test_move_timeout_reconciles_without_second_move(self):
        p = self.scan()
        self.drive.fail_move_after = True
        r = self.execute(p)
        self.assertTrue(r['errors'])
        self.assertEqual('bank', self.drive.items['photo']['driveId'])
        r = self.execute(p)
        self.assertEqual([], r['errors'])
        self.assertEqual(2, len([w for w in self.drive.writes if w[0] == 'move']))
        self.assertEqual(2, len(self.shortcuts()))

    def test_create_timeout_reconciles_without_duplicate_folder(self):
        p = self.scan()
        self.drive.fail_create_after = True
        with self.assertRaises(TimeoutError):
            self.execute(p)
        r = self.execute(p)
        self.assertEqual([], r['errors'])
        self.assertEqual(1, len([v for v in self.drive.items.values()
                                if v['name'] == 'Fotos Maria' and v.get('driveId') == 'bank']))

    def test_resume_rechecks_destination_name_occupied_after_failure(self):
        plan = self.scan()
        self.drive.fail_move_before = True
        self.assertTrue(self.execute(plan)['errors'])
        row = self.load(plan)['items'][0]
        self.drive.photo('external', row['destination_name'], row['destination_parent'], md5='c' * 32)
        self.drive.fail_move_before = False
        result = self.execute(plan)
        self.assertIn('ocupado', result['errors'][0])
        self.assertEqual(['source'], self.drive.items['photo']['parents'])

    def test_archive_names_revalidated_before_each_move_and_collisions_reserved(self):
        self.drive.photo('existing', 'preservada.jpg', 'destination')
        self.drive.items['child'].update(name='foto.jpg', md5Checksum='a' * 32, sha256Checksum='a' * 64)
        self.drive.folder('archived', 'Banco_Apagado', 'archive', 'archive')
        self.drive.folder('apagar', 'APAGAR', 'archived', 'archive')
        plan = self.scan()
        self.drive.reads.clear()
        result = self.execute(plan)
        self.assertEqual([], result['errors'])
        self.assertEqual(2, result['duplicates'])
        self.assertNotEqual(self.drive.items['photo']['name'], self.drive.items['child']['name'])
        listings = [r for r in self.drive.reads if r[0] == 'list'
                    and r[1] == "'apagar' in parents and trashed = false"]
        self.assertEqual(4, len(listings))  # Pré-verificação + imediatamente antes de cada movimento.

    def test_shortcut_create_timeout_keeps_original_and_resumes(self):
        p = self.scan()
        original_create = self.drive.create
        def create(body, **kw):
            if body['mimeType'] == SHORTCUT:
                self.drive.fail_create_after = True
            return original_create(body, **kw)
        with patch.object(self.drive, 'create', side_effect=create):
            r = self.execute(p)
        self.assertTrue(r['errors'])
        self.assertEqual(['source'], self.drive.items['photo']['parents'])
        self.assertEqual(1, len(self.shortcuts()))
        r = self.execute(p)
        self.assertEqual([], r['errors'])
        self.assertEqual(2, len(self.shortcuts()))

    def test_unknown_create_errors_remain_uncertain(self):
        for error in (ValueError('resposta inválida'), RuntimeError('falha desconhecida'),
                      json.JSONDecodeError('JSON inválido', '', 0), TimeoutError(),
                      ConnectionError(), PermissionError('origem da falha desconhecida')):
            with self.subTest(error=type(error).__name__):
                self.assertTrue(_is_uncertain_create_error(error))
        for status in (200, 302, 408, 409, 429, 500, 503):
            with self.subTest(status=status):
                self.assertTrue(_is_uncertain_create_error(HttpError(Response({'status': status}), b'{}')))
        for status in (400, 401, 403, 404):
            with self.subTest(status=status):
                self.assertFalse(_is_uncertain_create_error(HttpError(Response({'status': status}), b'{}')))

    def test_invalid_create_response_preserves_intent_and_prevents_duplicate(self):
        plan = self.scan()
        real_create = self.drive.create

        def invalid_response(body, **kwargs):
            request = real_create(body, **kwargs)
            if body['mimeType'] != SHORTCUT:
                return request

            def perform(_):
                request.execute()
                raise json.JSONDecodeError('Resposta inválida após criar', '', 0)
            return Request(perform)

        with patch.object(self.drive, 'create', side_effect=invalid_response):
            result = self.execute(plan, ['photo'])
        self.assertTrue(result['errors'])
        self.assertEqual(1, len(self.shortcuts()))
        key = self.engine.key('shortcut', 'photo', 'source', 'photo')
        journal = MigrationJournal(self.db)
        try:
            recorded = journal.object(key)
            self.assertIsNotNone(recorded)
            self.assertEqual((None, 'creating'), recorded[1:])
        finally:
            journal.close()

        real_listing = self.engine.api.listing

        def marker_not_visible(query, drive=None):
            if "'source' in parents" in query and 'appProperties has' in query:
                return iter([])
            return real_listing(query, drive)

        with patch.object(self.engine.api, 'listing', side_effect=marker_not_visible):
            result = self.execute(plan, ['photo'])
        self.assertEqual([key], result['uncertain_creates'])
        self.assertEqual(1, len(self.shortcuts()))
        self.assertEqual(['source'], self.drive.items['photo']['parents'])
        # Quando o marcador volta a ser encontrado, reutiliza o mesmo atalho.
        result = self.execute(plan, ['photo'])
        self.assertEqual([], result['errors'])
        self.assertEqual(1, result['completed'])
        self.assertEqual(1, len(self.shortcuts()))

    def test_explicit_http_rejection_allows_create_retry(self):
        plan = self.scan()
        real_create = self.drive.create

        def rejected(body, **kwargs):
            if body['mimeType'] != SHORTCUT:
                return real_create(body, **kwargs)

            def perform(_):
                raise HttpError(Response({'status': 403}), b'{"error":{"message":"Forbidden"}}')
            return Request(perform)

        with patch.object(self.drive, 'create', side_effect=rejected):
            result = self.execute(plan, ['photo'])
        self.assertTrue(result['errors'])
        journal = MigrationJournal(self.db)
        try:
            self.assertIsNone(journal.object(self.engine.key('shortcut', 'photo', 'source', 'photo')))
        finally:
            journal.close()
        self.assertEqual([], self.execute(plan, ['photo'])['errors'])
        self.assertEqual(1, len(self.shortcuts()))

    def test_ancestor_collection_covers_entire_selected_branch(self):
        self.drive.folder('deep', 'Europa', 'nested', None)
        self.drive.items['child']['parents'] = ['deep']
        plan = self.scan()
        rows = [r for r in plan['items'] if r['source']['id'] == 'child']
        writable, checked, mirrored = self.engine._folders_needed_for_rows(plan, rows)
        self.assertEqual({'deep'}, writable)
        self.assertEqual(['source', 'nested', 'deep'], [f['meta']['id'] for f in checked])
        self.assertEqual(['source', 'nested', 'deep'], [f['meta']['id'] for f in mirrored])

    def test_renamed_ancestor_blocks_selected_nested_file_before_writes(self):
        plan = self.scan()
        self.drive.items['source']['name'] = 'Renomeada depois da análise'
        with self.assertRaisesRegex(ValueError, 'pasta da origem mudou'):
            self.execute(plan, ['child'])
        self.assertEqual([], self.drive.writes)

    def test_moved_ancestor_blocks_duplicate_without_mirroring(self):
        self.drive.photo('existing', 'preservada.jpg', 'destination', md5='b' * 32)
        plan = self.scan()
        self.drive.folder('elsewhere', 'Outro local', 'myroot', None)
        self.drive.items['source']['parents'] = ['elsewhere']
        with self.assertRaisesRegex(ValueError, 'pasta da origem mudou'):
            self.execute(plan, ['child'])
        self.assertEqual([], self.drive.writes)

    def test_readonly_ancestor_does_not_require_shortcut_permission(self):
        plan = self.scan()
        self.drive.items['source']['capabilities']['canAddChildren'] = False
        result = self.execute(plan, ['child'])
        self.assertEqual([], result['errors'])
        self.assertEqual(1, result['imported'])

    def test_changed_source_is_not_moved(self):
        p = self.scan()
        self.drive.items['photo']['description'] = 'editada por outro usuário'
        r = self.execute(p)
        self.assertTrue(r['errors'])
        self.assertEqual([], self.shortcuts())
        self.assertEqual(['source'], self.drive.items['photo']['parents'])

    def test_changed_target_is_not_archived(self):
        self.drive.photo('existing', 'original.jpg', 'destination')
        p = self.scan()
        self.drive.items['existing']['trashed'] = True
        r = self.execute(p)
        self.assertTrue(r['errors'])
        self.assertEqual(['source'], self.drive.items['photo']['parents'])

    def test_new_bank_duplicate_after_analysis_blocks_import(self):
        p = self.scan()
        self.drive.photo('new-bank-file', 'novo.jpg', 'destination')
        r = self.execute(p)
        self.assertTrue(r['errors'])
        self.assertEqual(['source'], self.drive.items['photo']['parents'])

    def test_native_or_missing_hash_blocked(self):
        self.drive.items['photo'].pop('md5Checksum')
        p = self.scan()
        self.assertIn('Sem MD5', p['items'][0]['error'])
        r = self.execute(p)
        self.assertEqual(1, r['completed'])
        self.assertEqual(['source'], self.drive.items['photo']['parents'])

    def test_sha256_conflict_blocked(self):
        self.drive.photo('existing', 'original.jpg', 'destination')
        self.drive.items['existing']['sha256Checksum'] = 'f' * 64
        self.assertIn('SHA-256', self.scan()['items'][0]['error'])

    def test_incomplete_catalog_aborts_analysis(self):
        self.drive.incomplete = True
        with self.assertRaises(ValueError):
            self.scan()
        self.assertEqual([], self.drive.writes)

    def test_wrong_source_or_destination_blocked(self):
        with self.assertRaises(ValueError):
            self.engine.scan('destination', 'destination')
        with self.assertRaises(ValueError):
            self.engine.scan('source', 'archive')
        self.assertEqual([], self.drive.writes)

    def test_no_move_permission_blocked(self):
        self.drive.items['photo']['capabilities']['canMoveItemIntoTeamDrive'] = False
        p = self.scan()
        self.assertIn('permissão', p['items'][0]['error'])
        self.execute(p)
        self.assertEqual(['source'], self.drive.items['photo']['parents'])

    def test_readonly_prevents_all_writes(self):
        p = self.scan()
        self.cfg.readonly = True
        with self.assertRaises(ValueError):
            self.execute(p)
        self.assertEqual([], self.drive.writes)

    def test_cancel_keeps_completed_and_pending_for_resume(self):
        p = self.scan()
        self.drive.cancel_hook = lambda: setattr(self, 'cancelled', True)
        r = self.execute(p)
        self.assertTrue(r['cancelled'])
        self.assertEqual(1, r['completed'])
        self.assertEqual('completed', self.load(p)['items'][0]['state'])
        self.assertEqual(['nested'], self.drive.items['child']['parents'])

    def test_name_collision_never_overwrites(self):
        self.drive.folder('other-source', 'Fotos Maria', 'destination', 'bank')
        p = self.scan()
        r = self.execute(p)
        self.assertEqual([], r['errors'])
        self.assertEqual('Fotos Maria', self.drive.items['other-source']['name'])
        parent = self.drive.items[self.drive.items['photo']['parents'][0]]
        self.assertIn('[origem source]', parent['name'])

    def test_existing_archive_ambiguity_blocks(self):
        self.drive.photo('existing', 'original.jpg', 'destination')
        self.drive.folder('archive1', 'Banco_Apagado', 'archive', 'archive')
        self.drive.folder('archive2', 'Banco_Apagado', 'archive', 'archive')
        with self.assertRaises(ValueError):
            self.execute(self.scan())
        self.assertEqual([], self.shortcuts())

    def test_ids_not_local_paths(self):
        self.assertEqual('abc_123', folder_id('https://drive.google.com/drive/u/0/folders/abc_123'))
        for value in ('O:\\Fotos', 'root', '../file', 'https://example.org/folders/abc'):
            with self.assertRaises(ValueError):
                folder_id(value)

    def test_invalid_destination_reports_destination_not_my_drive_root(self):
        with self.assertRaisesRegex(ValueError, 'Destino:.*link ou ID'):
            self.engine.scan('source', 'Teste\\MyDriveDiario5')
        self.assertEqual([], self.drive.writes)

    def test_planned_file_names_visible_before_any_write(self):
        self.drive.photo('sibling', 'foto.jpg', 'source', md5='e' * 32)
        plan = self.scan()
        rows = [r for r in plan['items'] if r['source']['parents'] == ['source']]
        self.assertEqual(['foto.jpg', 'foto [sibling].jpg'], [r['destination_name'] for r in rows])
        self.assertTrue(all(r['destination_parts'][-1] == r['destination_name'] for r in rows))
        self.assertEqual([], self.drive.writes)
        self.assertEqual([], self.execute(plan)['errors'])
        for row in rows:
            self.assertEqual(row['destination_name'], self.drive.items[row['source']['id']]['name'])

    def test_file_folder_name_collision_is_in_preview(self):
        self.drive.items['photo']['name'] = 'Viagens'
        plan = self.scan()
        row = next(r for r in plan['items'] if r['source']['id'] == 'photo')
        self.assertEqual('Viagens [photo]', row['destination_name'])
        self.assertEqual([], self.execute(plan)['errors'])

    def test_lowercase_archive_folder_reused_without_duplicate(self):
        self.drive.photo('existing', 'original.jpg', 'destination')
        self.drive.folder('archived', 'banco_apagado', 'archive', 'archive')
        self.drive.folder('apagar', 'apagar', 'archived', 'archive')
        result = self.execute(self.scan())
        self.assertEqual([], result['errors'])
        self.assertEqual(['apagar'], self.drive.items['photo']['parents'])

    def test_new_folder_collision_after_plan_blocks_instead_of_choosing_suffix(self):
        plan = self.scan()
        self.drive.folder('someone', 'Fotos Maria', 'destination', 'bank')
        with self.assertRaisesRegex(ValueError, 'ocupado'):
            self.execute(plan)
        self.assertEqual([], self.drive.writes)

    def test_legacy_plan_without_final_names_requires_new_analysis(self):
        plan = self.scan()
        journal = MigrationJournal(self.db)
        try:
            payload = json.loads(journal.conn.execute('SELECT plan FROM jobs WHERE id=?', (plan['id'],)).fetchone()[0])
            payload.pop('name_plan_version')
            with journal.conn:
                journal.conn.execute('UPDATE jobs SET plan=? WHERE id=?', (json.dumps(payload), plan['id']))
        finally:
            journal.close()
        with self.assertRaisesRegex(ValueError, 'prévia'):
            self.execute(plan)
        self.assertEqual([], self.drive.writes)

    def test_concurrent_execute_blocked_by_journal_lock(self):
        plan = self.scan()
        entered = threading.Event()
        release = threading.Event()
        real_create = self.drive.create
        first_create = {'done': False}

        def slow_create(body, **kwargs):
            req = real_create(body, **kwargs)
            if not first_create['done']:
                first_create['done'] = True

                def perform(r):
                    entered.set()
                    release.wait(timeout=5)
                    return req.execute()

                return Request(perform)
            return req

        engine2 = ShortcutMigration(self.drive, self.db, self.cfg)
        second_error = []
        first_result = []

        def run_first():
            with patch.object(self.drive, 'create', side_effect=slow_create):
                first_result.append(self.execute(plan))

        t1 = threading.Thread(target=run_first)
        t1.start()
        self.assertTrue(entered.wait(timeout=5))
        try:
            engine2.execute(plan['id'], ['photo', 'child'])
        except ValueError as exc:
            second_error.append(str(exc))
        finally:
            release.set()
            t1.join(timeout=5)

        self.assertTrue(second_error)
        self.assertIn('andamento', second_error[0])
        self.assertEqual(1, len(first_result))
        self.assertEqual([], first_result[0]['errors'])
        self.assertEqual(2, first_result[0]['completed'])
        bank_roots = [
            v for v in self.drive.items.values()
            if v.get('name') == 'Fotos Maria' and v.get('driveId') == 'bank'
        ]
        self.assertEqual(1, len(bank_roots))
        self.assertEqual(['completed', 'completed'], [r['state'] for r in self.load(plan)['items']])

    def test_qlockfile_contention_blocks_execute_without_writes(self):
        plan = self.scan()
        with patch('src.services.shortcut_migration.QLockFile.tryLock', return_value=False):
            with self.assertRaisesRegex(ValueError, 'andamento'):
                self.execute(plan)
        self.assertEqual([], self.drive.writes)

    def test_resume_reconciles_already_moved_item_even_if_new_bank_duplicate_appears(self):
        plan = self.scan()
        self.drive.fail_move_after = True
        r1 = self.execute(plan, ['photo'])
        self.assertTrue(r1['errors'])
        self.assertEqual('bank', self.drive.items['photo']['driveId'])
        self.assertEqual('error', self.load(plan)['items'][0]['state'])

        # Outra cópia idêntica aparece no Banco após o movimento ter ocorrido.
        self.drive.photo('new-bank-copy', 'outra_copia.jpg', 'destination', md5='a' * 32)
        moves_before = len([w for w in self.drive.writes if w[0] == 'move'])
        r2 = self.execute(plan, ['photo'])
        self.assertEqual([], r2['errors'])
        self.assertEqual(1, r2['completed'])
        self.assertEqual(moves_before, len([w for w in self.drive.writes if w[0] == 'move']))
        self.assertEqual('completed', self.load(plan)['items'][0]['state'])

        # Já um item AINDA NÃO movido continua bloqueado se surgir cópia nova no Banco.
        self.drive.photo('new-bank-copy-child', 'outra_child.jpg', 'destination', md5='b' * 32)
        r3 = self.execute(plan, ['child'])
        self.assertTrue(r3['errors'])
        self.assertIn('Surgiu outra cópia', r3['errors'][0])
        self.assertEqual(['nested'], self.drive.items['child']['parents'])

    def test_external_unrecorded_move_to_destination_still_blocked(self):
        plan = self.scan()
        # Cria pasta destino igual à planejada e move o arquivo fora do diário.
        self.drive.folder('ext_dest', 'Fotos Maria', 'destination', 'bank')
        dest_key = self.engine.key('folder', 'source', 'destination')
        self.drive.items['ext_dest']['appProperties'] = {MARKER: dest_key}
        self.drive.items['photo']['parents'] = ['ext_dest']
        self.drive.items['photo']['driveId'] = 'bank'
        r = self.execute(plan, ['photo'])
        self.assertTrue(r['errors'])
        self.assertIn('Movimentação externa não registrada', r['errors'][0])

    def test_version_only_change_does_not_block_import_while_etag_still_protects_write(self):
        plan = self.scan()
        # Incremento interno de `version` entre análise e execução (sem alterar metadados relevantes)
        self.drive.items['photo']['version'] = '7'
        # E novo incremento de `version` entre criação do atalho e leitura pré-movimento
        real_create = self.drive.create

        def bump_version_on_shortcut(body, **kwargs):
            req = real_create(body, **kwargs)
            if body.get('mimeType') == SHORTCUT and body.get('name') == 'foto.jpg':
                def perform(r):
                    res = req.execute()
                    self.drive.items['photo']['version'] = '8'
                    return res
                return Request(perform)
            return req

        with patch.object(self.drive, 'create', side_effect=bump_version_on_shortcut):
            r = self.execute(plan, ['photo'])
        self.assertEqual([], r['errors'])
        self.assertEqual(1, r['imported'])
        self.assertEqual('bank', self.drive.items['photo']['driveId'])

        # Alteração concorrente APÓS a última leitura (ETag obsoleto) continua bloqueada por 412.
        real_update = self.drive.update

        def stale_etag_update(fileId, addParents, removeParents, body, **kwargs):
            req = real_update(fileId, addParents, removeParents, body, **kwargs)
            def perform(r):
                self.drive.items[fileId]['version'] = '99'
                return req.execute()
            return Request(perform)

        with patch.object(self.drive, 'update', side_effect=stale_etag_update):
            r2 = self.execute(plan, ['child'])
        self.assertTrue(r2['errors'])
        self.assertIn('412', r2['errors'][0])
        self.assertEqual(['nested'], self.drive.items['child']['parents'])

    def test_no_shortcuts_mode_imports_and_archives_duplicates_without_creating_shortcuts(self):
        self.drive.photo('existing', 'original.jpg', 'destination')
        plan = self.scan(create_shortcuts=False)
        self.assertFalse(plan['create_shortcuts'])
        self.drive.writes.clear()
        result = self.execute(plan)
        self.assertEqual([], result['errors'])
        self.assertEqual((1, 1), (result['imported'], result['duplicates']))
        self.assertEqual([], self.shortcuts())
        self.assertFalse(any(w[0] == 'create' and w[2].get('mimeType') == SHORTCUT for w in self.drive.writes))
        self.assertEqual('archive', self.drive.items['photo']['driveId'])
        self.assertEqual('bank', self.drive.items['child']['driveId'])
        self.assertEqual('tags origem', self.drive.items['child']['description'])
        self.assertEqual(['completed', 'completed'], [r['state'] for r in self.load(plan)['items']])

    def test_no_shortcuts_mode_does_not_require_source_can_add_children(self):
        self.drive.items['source']['capabilities']['canAddChildren'] = False
        self.drive.items['nested']['capabilities']['canAddChildren'] = False
        with self.assertRaisesRegex(ValueError, 'criar arquivos nesta pasta'):
            self.scan(create_shortcuts=True)
        plan = self.scan(create_shortcuts=False)
        self.assertTrue(all(not r.get('error') for r in plan['items']))
        res = self.execute(plan)
        self.assertEqual([], res['errors'])
        self.assertEqual(2, res['imported'])
        self.assertEqual([], self.shortcuts())

    def test_no_shortcuts_mode_timeout_reconciles_and_blocks_external_unrecorded_move(self):
        plan = self.scan(create_shortcuts=False)
        self.drive.fail_move_after = True
        r1 = self.execute(plan, ['photo'])
        self.assertTrue(r1['errors'])
        self.assertEqual('bank', self.drive.items['photo']['driveId'])
        moves_after_first = len([w for w in self.drive.writes if w[0] == 'move'])
        r2 = self.execute(plan, ['photo'])
        self.assertEqual([], r2['errors'])
        self.assertEqual(1, r2['completed'])
        self.assertEqual(moves_after_first, len([w for w in self.drive.writes if w[0] == 'move']))
        self.assertEqual([], self.shortcuts())

        # Movimentação externa não registrada (move_attempted ausente) continua bloqueada!
        source_dest = next(
            v['id'] for v in self.drive.items.values()
            if v.get('name') == 'Fotos Maria' and v.get('driveId') == 'bank'
        )
        self.drive.folder('ext_nested', 'Viagens', source_dest, 'bank')
        self.drive.items['ext_nested']['appProperties'] = {
            MARKER: self.engine.key('folder', 'nested', source_dest)
        }
        self.drive.items['child']['parents'] = ['ext_nested']
        self.drive.items['child']['driveId'] = 'bank'
        r3 = self.execute(plan, ['child'])
        self.assertTrue(r3['errors'])
        self.assertIn('Movimentação externa não registrada', r3['errors'][0])

    def test_no_shortcuts_mode_preserves_change_duplicate_and_etag_guards(self):
        plan = self.scan(create_shortcuts=False)
        # 1) Alteração na origem bloqueia
        self.drive.items['photo']['description'] = 'editada'
        r1 = self.execute(plan, ['photo'])
        self.assertTrue(r1['errors'])
        self.assertEqual(['source'], self.drive.items['photo']['parents'])
        # 2) Nova duplicata no Banco após a análise bloqueia
        self.drive.photo('new-copy', 'nova.jpg', 'destination', md5='b' * 32)
        r2 = self.execute(plan, ['child'])
        self.assertTrue(r2['errors'])
        self.assertIn('Surgiu outra cópia', r2['errors'][0])
        self.assertEqual(['nested'], self.drive.items['child']['parents'])
        # 3) Explicit HTTP 412 rejection clears move_attempted so later external move stays blocked
        plan2 = self.scan(create_shortcuts=False)
        real_update = self.drive.update
        def fail_412(fileId, addParents, removeParents, body, **kwargs):
            def perform(_):
                raise HttpError(Response({'status': 412}), b'{"error":{"message":"Precondition Failed"}}')
            return Request(perform)
        with patch.object(self.drive, 'update', side_effect=fail_412):
            r3 = self.execute(plan2, ['photo'])
        self.assertTrue(r3['errors'])
        self.assertEqual([], r3['uncertain_moves'])
        reloaded = self.load(plan2)['items'][0]
        self.assertFalse(reloaded.get('move_attempted'))
        self.assertFalse(reloaded.get('move_uncertain'))
        self.assertEqual('rejected', reloaded.get('move_error_phase'))

    def test_no_shortcuts_duplicate_blocks_before_move_if_keeper_trashed_during_preparation(self):
        # 1) Cópia preservada enviada à Lixeira durante consultas preparatórias (destination_names)
        self.drive.photo('existing', 'original.jpg', 'destination')
        plan = self.scan(create_shortcuts=False)
        self.drive.writes.clear()
        real_dest_names = self.engine.destination_names

        def trash_keeper_during_dest_names(parent, drive, refresh=False):
            names = real_dest_names(parent, drive, refresh=refresh)
            if drive == 'archive':
                self.drive.items['existing']['trashed'] = True
            return names

        with patch.object(self.engine, 'destination_names', side_effect=trash_keeper_during_dest_names):
            r1 = self.execute(plan, ['photo'])
        self.assertTrue(r1['errors'])
        self.assertIn('Movimento bloqueado', r1['errors'][0])
        self.assertEqual([], r1['uncertain_moves'])
        self.assertEqual([], [w for w in self.drive.writes if w[0] == 'move'])
        self.assertEqual(['source'], self.drive.items['photo']['parents'])
        self.assertIsNone(self.drive.items['photo']['driveId'])
        reloaded1 = self.load(plan)['items'][0]
        self.assertFalse(reloaded1.get('move_attempted'))
        self.assertEqual('prepare', reloaded1.get('move_error_phase'))

        # 2) Cópia preservada enviada à Lixeira durante a preparação do ETag (prepare_write)
        self.drive.items['existing']['trashed'] = False
        real_prepare = self.engine.api.prepare_write

        def trash_keeper_during_prepare_write(item):
            guarded = real_prepare(item)
            self.drive.items['existing']['trashed'] = True
            return guarded

        with patch.object(self.engine.api, 'prepare_write', side_effect=trash_keeper_during_prepare_write):
            r2 = self.execute(plan, ['photo'])
        self.assertTrue(r2['errors'])
        self.assertIn('Movimento bloqueado', r2['errors'][0])
        self.assertEqual([], [w for w in self.drive.writes if w[0] == 'move'])
        self.assertEqual(['source'], self.drive.items['photo']['parents'])

    def test_no_shortcuts_preparatory_etag_failure_distinguished_and_blocks_external_move(self):
        plan = self.scan(create_shortcuts=False)
        self.drive.writes.clear()

        # Falha preparatória ao obter ETag: nenhuma escrita enviada -> move_attempted permanece False
        with patch.object(
            self.engine.api,
            'prepare_write',
            side_effect=ValueError('Drive não forneceu ETag; operação bloqueada.'),
        ):
            r1 = self.execute(plan, ['photo'])
        self.assertTrue(r1['errors'])
        self.assertEqual([], r1['uncertain_moves'])
        self.assertEqual([], [w for w in self.drive.writes if w[0] == 'move'])
        reloaded = self.load(plan)['items'][0]
        self.assertEqual('error', reloaded['state'])
        self.assertFalse(reloaded.get('move_attempted'))
        self.assertFalse(reloaded.get('move_uncertain'))
        self.assertEqual('prepare', reloaded.get('move_error_phase'))

        # Movimentação externa posterior NÃO pode ser reconciliada como tentativa própria
        mirrored_root = next(
            v['id'] for v in self.drive.items.values()
            if v.get('name') == 'Fotos Maria' and v.get('driveId') == 'bank'
        )
        self.drive.items['photo']['parents'] = [mirrored_root]
        self.drive.items['photo']['driveId'] = 'bank'
        r2 = self.execute(plan, ['photo'])
        self.assertEqual(0, r2['completed'])
        self.assertTrue(r2['errors'])
        self.assertIn('Movimentação externa não registrada', r2['errors'][0])
        self.assertEqual('error', self.load(plan)['items'][0]['state'])

        # Em contraste, timeout APÓS envio real marca move_attempted/move_uncertain e reconcilia na retomada
        self.drive.fail_move_after = True
        r3 = self.execute(plan, ['child'])
        self.assertTrue(r3['errors'])
        self.assertEqual(['child'], r3['uncertain_moves'])
        child_row = self.load(plan)['items'][1]
        self.assertTrue(child_row.get('move_attempted'))
        self.assertTrue(child_row.get('move_uncertain'))
        self.assertEqual('uncertain_send', child_row.get('move_error_phase'))

        moves_before = len([w for w in self.drive.writes if w[0] == 'move'])
        r4 = self.execute(plan, ['child'])
        self.assertEqual([], r4['errors'])
        self.assertEqual([], r4['uncertain_moves'])
        self.assertEqual(1, r4['completed'])
        self.assertEqual(moves_before, len([w for w in self.drive.writes if w[0] == 'move']))
        child_done = self.load(plan)['items'][1]
        self.assertEqual('completed', child_done['state'])
        self.assertFalse(child_done.get('move_uncertain'))

    def test_no_shortcuts_retry_with_file_still_at_source_clears_stale_move_attempted_on_prepare_error(self):
        plan = self.scan(create_shortcuts=False)
        # 1) Timeout pós-envio sem que o movimento tenha chegado ao Drive (arquivo permanece na origem)
        def timeout_before_move(fileId, addParents, removeParents, body, **kwargs):
            return Request(lambda _: (_ for _ in ()).throw(TimeoutError('rede caiu antes do servidor')))

        with patch.object(self.drive, 'update', side_effect=timeout_before_move):
            r1 = self.execute(plan, ['photo'])
        self.assertEqual(['photo'], r1['uncertain_moves'])
        self.assertTrue(self.load(plan)['items'][0].get('move_attempted'))
        self.assertEqual(['source'], self.drive.items['photo']['parents'])

        # 2) Retomada confirma arquivo ainda na origem e falha na preparação do ETag -> limpa move_attempted
        with patch.object(self.engine.api, 'prepare_write', side_effect=TimeoutError('etag falhou')):
            r2 = self.execute(plan, ['photo'])
        self.assertEqual([], r2['uncertain_moves'])
        reloaded = self.load(plan)['items'][0]
        self.assertFalse(reloaded.get('move_attempted'))
        self.assertFalse(reloaded.get('move_uncertain'))
        self.assertEqual('prepare', reloaded.get('move_error_phase'))

        # 3) Movimentação externa posterior fica bloqueada
        mirrored_root = next(
            v['id'] for v in self.drive.items.values()
            if v.get('name') == 'Fotos Maria' and v.get('driveId') == 'bank'
        )
        self.drive.items['photo']['parents'] = [mirrored_root]
        self.drive.items['photo']['driveId'] = 'bank'
        r3 = self.execute(plan, ['photo'])
        self.assertTrue(r3['errors'])
        self.assertIn('Movimentação externa não registrada', r3['errors'][0])

    def test_other_shared_drive_origin_with_shortcuts_moves_and_verifies_drive_scope(self):
        self.drive.folder('other_drive', 'BancoImagens_Apoio', None, 'other_drive')
        self.drive.folder('sd_movendo', 'Movendo', 'other_drive', 'other_drive')
        self.drive.folder('sd_sub', 'Evento', 'sd_movendo', 'other_drive')
        self.drive.photo('sd_dup', 'duplicada.jpg', 'sd_movendo', md5='c' * 32)
        self.drive.photo('sd_new', 'nova.jpg', 'sd_sub', md5='d' * 32)
        self.drive.photo('bank_copy', 'ja_no_banco.jpg', 'destination', md5='c' * 32)

        self.drive.reads.clear()
        plan = self.engine.scan(
            'https://drive.google.com/open?id=sd_movendo&usp=drive_fs',
            'destination',
            create_shortcuts=True,
        )
        self.assertEqual('other_drive', plan['source_drive'])
        self.assertEqual([], self.drive.writes)
        by_id = {r['source']['id']: r for r in plan['items']}
        self.assertEqual('duplicate', by_id['sd_dup']['action'])
        self.assertEqual('import', by_id['sd_new']['action'])
        self.assertEqual('', by_id['sd_dup']['error'])
        self.assertEqual('', by_id['sd_new']['error'])

        # Todas as listagens de pastas na origem devem usar driveId='other_drive'
        origin_lists = [
            r for r in self.drive.reads
            if r[0] == 'list' and ("'sd_movendo' in parents" in r[1] or "'sd_sub' in parents" in r[1])
        ]
        self.assertTrue(origin_lists)
        self.assertTrue(all(r[2] == 'other_drive' for r in origin_lists))

        res = self.execute(plan)
        self.assertEqual([], res['errors'])
        self.assertEqual(2, res['completed'])
        self.assertEqual(1, res['imported'])
        self.assertEqual(1, res['duplicates'])
        self.assertEqual('bank', self.drive.items['sd_new']['driveId'])
        self.assertEqual('archive', self.drive.items['sd_dup']['driveId'])
        self.assertFalse(self.drive.items['other_drive']['trashed'])

        sc_by_target = {
            s['shortcutDetails']['targetId']: s
            for s in self.shortcuts()
            if s.get('driveId') == 'other_drive'
        }
        self.assertEqual({'sd_new', 'bank_copy'}, set(sc_by_target))
        self.assertEqual(['sd_sub'], sc_by_target['sd_new']['parents'])
        self.assertEqual(['sd_movendo'], sc_by_target['bank_copy']['parents'])

    def test_other_shared_drive_origin_without_shortcuts(self):
        self.drive.folder('other_drive', 'BancoImagens_Apoio', None, 'other_drive')
        self.drive.folder('sd_movendo', 'Movendo', 'other_drive', 'other_drive')
        self.drive.photo('sd_only', 'sozinha.jpg', 'sd_movendo', md5='e' * 32)

        plan = self.engine.scan('sd_movendo', 'destination', create_shortcuts=False)
        self.assertEqual('other_drive', plan['source_drive'])
        res = self.execute(plan)
        self.assertEqual([], res['errors'])
        self.assertEqual(1, res['imported'])
        self.assertEqual('bank', self.drive.items['sd_only']['driveId'])
        self.assertEqual([], self.shortcuts())

    def test_other_shared_drive_guards_block_roots_protected_drives_and_missing_move_caps(self):
        self.drive.folder('other_drive', 'BancoImagens_Apoio', None, 'other_drive')
        self.drive.folder('sd_movendo', 'Movendo', 'other_drive', 'other_drive')
        self.drive.folder('archive_sub', 'SubArquivo', 'archive', 'archive')
        self.drive.photo('sd_locked', 'sem_perm.jpg', 'sd_movendo', md5='f' * 32)

        # Raiz do outro Drive compartilhado nunca é aceita
        with self.assertRaisesRegex(ValueError, 'raiz'):
            self.engine.scan('other_drive', 'destination')

        # Banco de Imagens e _TestesBanco nunca podem ser origem
        with self.assertRaisesRegex(ValueError, 'Banco de Imagens'):
            self.engine.scan('destination', 'destination')
        with self.assertRaisesRegex(ValueError, 'Banco de Imagens'):
            self.engine.scan('archive_sub', 'destination')

        # Sem canMoveItemOutOfDrive na análise -> bloqueado sem gravar
        self.drive.items['sd_locked']['capabilities']['canMoveItemOutOfDrive'] = False
        p_blocked = self.engine.scan('sd_movendo', 'destination')
        self.assertIn('Administrador', p_blocked['items'][0]['error'])
        self.assertEqual('blocked', self.load(p_blocked)['items'][0]['state'])

        # Permissão revogada depois da análise -> bloqueia na execução sem mover
        self.drive.items['sd_locked']['capabilities']['canMoveItemOutOfDrive'] = True
        p_ok = self.engine.scan('sd_movendo', 'destination', create_shortcuts=False)
        self.assertEqual('', p_ok['items'][0]['error'])
        self.drive.items['sd_locked']['capabilities']['canMoveItemOutOfTeamDrive'] = False
        res = self.execute(p_ok)
        self.assertTrue(res['errors'])
        self.assertIn('Permissão de movimentação', res['errors'][0])
        self.assertEqual('other_drive', self.drive.items['sd_locked']['driveId'])
        self.assertEqual([], [w for w in self.drive.writes if w[0] == 'move'])

    def test_shared_drive_file_with_only_can_move_item_out_of_drive_is_allowed(self):
        self.drive.folder('other_drive', 'BancoImagens_Apoio', None, 'other_drive')
        self.drive.folder('sd_movendo', 'Movendo', 'other_drive', 'other_drive')
        self.drive.photo('sd_v3', 'somente_v3.jpg', 'sd_movendo', md5='1' * 32)
        # Sem campo legado canMoveItemIntoTeamDrive e sem canMoveItemOutOfTeamDrive
        self.drive.items['sd_v3']['capabilities'] = {'canMoveItemOutOfDrive': True, 'canEdit': True}

        plan = self.engine.scan('sd_movendo', 'destination', create_shortcuts=False)
        self.assertEqual('', plan['items'][0]['error'])
        res = self.execute(plan)
        self.assertEqual([], res['errors'])
        self.assertEqual(1, res['imported'])
        self.assertEqual('bank', self.drive.items['sd_v3']['driveId'])

    def test_subfolder_moved_outside_approved_origin_mid_execution_blocks_shortcut_and_move(self):
        self.drive.folder('other_drive', 'BancoImagens_Apoio', None, 'other_drive')
        self.drive.folder('sd_movendo', 'Selecionada', 'other_drive', 'other_drive')
        self.drive.folder('sd_outside', 'ForaDaSelecao', 'other_drive', 'other_drive')
        self.drive.folder('sd_eventos', 'Eventos', 'sd_movendo', 'other_drive')
        self.drive.photo('sd_first', 'primeira.jpg', 'sd_movendo', md5='2' * 32)
        self.drive.photo('sd_second', 'segunda.jpg', 'sd_eventos', md5='3' * 32)

        # Caso A: apos processar sd_first, outro usuario move Eventos para fora de Selecionada
        # antes de criar o atalho de sd_second -> bloqueia antes de criar atalho e antes de mover.
        plan = self.engine.scan('sd_movendo', 'destination', create_shortcuts=True)
        real_update = self.drive.update
        moved_sub = {'done': False}

        def move_sub_after_first(fileId, **kwargs):
            req = real_update(fileId, **kwargs)
            if fileId == 'sd_first' and not moved_sub['done']:
                def perform(r):
                    req.headers.update(r.headers)
                    res = req.execute()
                    moved_sub['done'] = True
                    self.drive.items['sd_eventos']['parents'] = ['sd_outside']
                    return res
                return Request(perform)
            return req

        with patch.object(self.drive, 'update', side_effect=move_sub_after_first):
            res_a = self.execute(plan, ['sd_first', 'sd_second'])
        self.assertTrue(moved_sub['done'])
        self.assertEqual(1, res_a['completed'])
        self.assertTrue(res_a['errors'])
        self.assertIn('pasta da origem mudou', res_a['errors'][0])
        self.assertEqual('other_drive', self.drive.items['sd_second']['driveId'])
        self.assertEqual(['sd_eventos'], self.drive.items['sd_second']['parents'])
        self.assertFalse(
            any(s['shortcutDetails']['targetId'] == 'sd_second' for s in self.shortcuts())
        )

        # Caso B: subpasta volta para Selecionada, mas e movida para fora DEPOIS do atalho criado
        # e ANTES de enviar a movimentacao -> bloqueia o movimento (sem move_attempted).
        self.drive.items['sd_eventos']['parents'] = ['sd_movendo']
        plan_b = self.engine.scan('sd_movendo', 'destination', create_shortcuts=True)
        real_create = self.drive.create
        moved_after_sc = {'done': False}

        def move_sub_after_shortcut(body, **kwargs):
            req = real_create(body, **kwargs)
            if body.get('mimeType') == SHORTCUT and not moved_after_sc['done']:
                def perform(r):
                    res = req.execute()
                    moved_after_sc['done'] = True
                    self.drive.items['sd_eventos']['parents'] = ['sd_outside']
                    return res
                return Request(perform)
            return req

        with patch.object(self.drive, 'create', side_effect=move_sub_after_shortcut):
            res_b = self.execute(plan_b, ['sd_second'])
        self.assertTrue(moved_after_sc['done'])
        self.assertEqual(0, res_b['completed'])
        self.assertTrue(res_b['errors'])
        self.assertIn('pasta da origem mudou', res_b['errors'][0])
        self.assertEqual('other_drive', self.drive.items['sd_second']['driveId'])
        reloaded_b = next(r for r in self.load(plan_b)['items'] if r['source']['id'] == 'sd_second')
        self.assertFalse(reloaded_b.get('move_attempted'))

        # Caso C (modo sem atalhos): subpasta movida durante prepare_update_request -> bloqueia envio
        self.drive.items['sd_eventos']['parents'] = ['sd_movendo']
        plan_c = self.engine.scan('sd_movendo', 'destination', create_shortcuts=False)
        real_prepare = self.engine.api.prepare_update_request

        def move_sub_during_prepare(item, **kwargs):
            req = real_prepare(item, **kwargs)
            if item['id'] == 'sd_second':
                self.drive.items['sd_eventos']['parents'] = ['sd_outside']
            return req

        with patch.object(self.engine.api, 'prepare_update_request', side_effect=move_sub_during_prepare):
            res_c = self.execute(plan_c, ['sd_second'])
        self.assertEqual(0, res_c['completed'])
        self.assertTrue(res_c['errors'])
        self.assertIn('pasta da origem mudou', res_c['errors'][0])
        self.assertEqual('other_drive', self.drive.items['sd_second']['driveId'])
        reloaded_c = next(r for r in self.load(plan_c)['items'] if r['source']['id'] == 'sd_second')
        self.assertFalse(reloaded_c.get('move_attempted'))

    def test_unreadable_folder_can_list_children_false_blocks_root_and_flags_incomplete_branch(self):
        self.drive.folder('other_drive', 'BancoImagens_Apoio', None, 'other_drive')
        self.drive.folder('sd_blocked_root', 'RaizSemLista', 'other_drive', 'other_drive', can_list=False)
        with self.assertRaisesRegex(ValueError, 'canListChildren'):
            self.engine.scan('sd_blocked_root', 'destination')

        self.drive.folder('sd_movendo', 'Movendo', 'other_drive', 'other_drive', can_list=True)
        self.drive.folder('sd_restricted', 'AcessoLimitado', 'sd_movendo', 'other_drive', can_list=False)
        self.drive.photo('sd_visible', 'visivel.jpg', 'sd_movendo', md5='4' * 32)
        self.drive.photo('sd_hidden', 'oculta.jpg', 'sd_restricted', md5='5' * 32)

        self.drive.reads.clear()
        plan = self.engine.scan('sd_movendo', 'destination', create_shortcuts=False)
        self.assertEqual(['sd_visible'], [r['source']['id'] for r in plan['items']])
        self.assertEqual(1, len(plan['incomplete_folders']))
        self.assertEqual('sd_restricted', plan['incomplete_folders'][0]['id'])
        self.assertIn('canListChildren', plan['incomplete_folders'][0]['reason'])
        # Nao deve listar a subpasta sem canListChildren
        self.assertFalse(any(r[0] == 'list' and "'sd_restricted' in parents" in r[1] for r in self.drive.reads))

    def test_subfolder_moved_during_create_verified_lookup_blocks_shortcut_creation(self):
        self.drive.folder('other_drive', 'BancoImagens_Apoio', None, 'other_drive')
        self.drive.folder('sd_movendo', 'Selecionada', 'other_drive', 'other_drive')
        self.drive.folder('sd_outside', 'ForaDaSelecao', 'other_drive', 'other_drive')
        self.drive.folder('sd_eventos', 'Eventos', 'sd_movendo', 'other_drive')
        self.drive.photo('sd_p1', 'foto_evento.jpg', 'sd_eventos', md5='7' * 32)

        plan = self.engine.scan('sd_movendo', 'destination', create_shortcuts=True)
        real_list = self.drive.list
        triggered = {'done': False}

        def move_sub_during_shortcut_lookup(q, **kwargs):
            req = real_list(q, **kwargs)
            if "'sd_eventos' in parents" in q and MARKER in q and not triggered['done']:
                def perform(r):
                    res = req.execute()
                    triggered['done'] = True
                    self.drive.items['sd_eventos']['parents'] = ['sd_outside']
                    return res
                return Request(perform)
            return req

        with patch.object(self.drive, 'list', side_effect=move_sub_during_shortcut_lookup):
            res = self.execute(plan, ['sd_p1'])

        self.assertTrue(triggered['done'])
        self.assertEqual(0, res['completed'])
        self.assertTrue(res['errors'])
        self.assertIn('pasta da origem mudou', res['errors'][0])
        self.assertEqual([], self.shortcuts())
        self.assertEqual('other_drive', self.drive.items['sd_p1']['driveId'])
        self.assertEqual(['sd_eventos'], self.drive.items['sd_p1']['parents'])
        # Nao deve deixar objeto 'creating' pendente no diario
        journal = MigrationJournal(self.db)
        try:
            key = self.engine.key('shortcut', 'sd_p1', 'sd_eventos', 'sd_p1')
            self.assertIsNone(journal.object(key))
        finally:
            journal.close()


class MigrationDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from types import SimpleNamespace
        from src.ui.shortcut_migration_dialog import ShortcutMigrationDialog
        self.fx = MigrationTests()
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)
        self.patch = patch('src.ui.shortcut_migration_dialog.ConfigManager', return_value=self.fx.cfg)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.dialog = ShortcutMigrationDialog(indexer=SimpleNamespace(db_name=self.fx.db), drive_service=self.fx.drive)
        self.addCleanup(self.close)

    def close(self):
        self.dialog.close()
        self.dialog.deleteLater()
        self.app.processEvents()

    def test_review_requires_access_confirmation_and_same_scope(self):
        self.dialog._set_plan(self.fx.scan())
        self.assertFalse(self.dialog.execute.isEnabled())
        self.dialog.access.setChecked(True)
        self.assertTrue(self.dialog.execute.isEnabled())
        self.dialog.source.setText('different-source')
        self.assertFalse(self.dialog.execute.isEnabled())

    def test_blocked_files_not_selected(self):
        from PyQt6.QtCore import Qt
        self.fx.drive.items['photo'].pop('md5Checksum')
        self.dialog._set_plan(self.fx.scan())
        self.assertNotIn('photo', self.dialog.selected)
        self.assertFalse(self.dialog.table.item(0, 0).flags() & Qt.ItemFlag.ItemIsUserCheckable)

    def test_large_review_is_paginated(self):
        plan = self.fx.scan()
        plan['items'] = [dict(copy.deepcopy(plan['items'][0]), source=dict(plan['items'][0]['source'], id=str(i))) for i in range(3001)]
        self.dialog._set_plan(plan)
        self.assertEqual(100, self.dialog.table.rowCount())
        self.dialog._change_page(1)
        self.assertEqual(100, self.dialog.table.rowCount())
        self.assertEqual(3001, len(self.dialog.selected))

    def test_saved_plan_can_be_reopened(self):
        p = self.fx.scan()
        self.fx.execute(p)
        self.dialog._histories()
        self.dialog._resume()
        self.assertEqual(p['id'], self.dialog.plan['id'])
        self.assertEqual(set(), self.dialog.selected)
        self.assertEqual('completed', self.dialog.plan['items'][0]['state'])

    def test_shared_top_level_folder_without_parents_allowed_but_own_root_blocked(self):
        self.fx.drive.items['source']['parents'] = []
        plan = self.fx.scan()
        self.assertEqual(2, len(plan['items']))
        res = self.fx.execute(plan, ['photo'])
        self.assertEqual([], res['errors'])
        self.assertEqual(1, res['imported'])

        # Raiz real do Meu Drive da própria conta autenticada continua bloqueada.
        with self.assertRaises(ValueError):
            self.fx.engine.scan('myroot', 'destination')

    def test_pre_create_permission_error_and_uncertain_create_unlock(self):
        from PyQt6.QtWidgets import QMessageBox
        p = self.fx.scan()
        orig_create = self.fx.drive.create

        def fail_perm(body, **kw):
            if body['mimeType'] == SHORTCUT:
                raise PermissionError('403')
            return orig_create(body, **kw)

        with patch.object(self.fx.drive, 'create', side_effect=fail_perm):
            r = self.fx.execute(p, ['photo'])
        self.assertTrue(r['errors'])
        # Após corrigir permissão, a criação não fica travada no diário.
        r2 = self.fx.execute(p, ['photo'])
        self.assertEqual([], r2['errors'])
        self.assertEqual(1, r2['imported'])

        # Erro de transporte durante execute(): não se pode provar se criou no Drive.
        # Bloqueia repetição cega
        # e oferece desbloqueio explícito na UI após confirmar ausência no Drive.
        def fail_net(body, **kw):
            if body['mimeType'] == SHORTCUT:
                def perform(_):
                    raise ConnectionError('conexão interrompida sem resposta')
                return Request(perform)
            return orig_create(body, **kw)

        with patch.object(self.fx.drive, 'create', side_effect=fail_net):
            r3 = self.fx.execute(p, ['child'])
        self.assertTrue(r3['errors'])
        r4 = self.fx.execute(p, ['child'])
        self.assertTrue(r4['uncertain_creates'])
        self.dialog._set_plan(p)
        with patch('src.ui.shortcut_migration_dialog.QMessageBox.question', return_value=QMessageBox.StandardButton.Yes):
            self.dialog._finished(r4)
        r5 = self.fx.execute(p, ['child'])
        self.assertEqual([], r5['errors'])
        self.assertEqual(1, r5['imported'])

    def test_empty_readonly_subfolder_does_not_block_or_create_empty_mirror(self):
        self.fx.drive.folder('ro_sub', 'SomenteLeitura', 'source', None)
        self.fx.drive.items['ro_sub']['capabilities']['canAddChildren'] = False
        plan = self.fx.scan()
        res = self.fx.execute(plan, ['photo'])
        self.assertEqual([], res['errors'])
        self.assertEqual(1, res['imported'])
        self.assertFalse(any(v['name'] == 'SomenteLeitura' and v.get('driveId') == 'bank'
                             for v in self.fx.drive.items.values()))

    def test_scan_cancel_and_error_resume_guidance_in_ui(self):
        from PyQt6.QtWidgets import QMessageBox
        self.dialog._finished(dict(cancelled=True))
        self.assertEqual('Análise cancelada.', self.dialog.status.text())

        self.fx.drive.fail_move_after = True
        p = self.fx.scan()
        res = self.fx.execute(p, ['photo'])
        self.dialog._set_plan(p)
        with patch('src.ui.shortcut_migration_dialog.QMessageBox.warning'):
            self.dialog._finished(res)
        self.assertNotIn('photo', self.dialog.selected)
        self.assertIn('Marcar elegíveis', self.dialog.status.text())
        self.dialog._select(True)
        self.assertIn('photo', self.dialog.selected)
        res_ok = self.fx.execute(p, list(self.dialog.selected))
        self.assertEqual([], res_ok['errors'])
        self.assertEqual(2, res_ok['completed'])

    def test_windows_incompatible_folder_and_file_names_are_sanitized_in_preview_and_execute(self):
        from src.services.name_safety import safe_windows_name, sanitize_windows_name
        # Casos de borda diretos
        self.assertEqual(
            'ok     Sacramentos Guadalupe - 31-10-2021',
            sanitize_windows_name('ok     Sacramentos Guadalupe - 31/10/2021', is_file=False),
        )
        self.assertEqual('CON_', sanitize_windows_name('  CON.  ', is_file=False))
        self.assertEqual('NUL_.jpg', sanitize_windows_name('NUL.jpg', is_file=True))
        # Regressões: nome reservado com múltiplos pontos e nome longo com espaços/pontos após extensão
        self.assertEqual('NUL_.foto.jpg', sanitize_windows_name('NUL.foto.jpg', is_file=True))
        self.assertEqual('CON_.sub.jpeg', sanitize_windows_name('CON.sub.jpeg  ', is_file=True))
        long_trailing = sanitize_windows_name('a' * 260 + '.jpg  ', is_file=True)
        self.assertTrue(safe_windows_name(long_trailing))
        self.assertTrue(long_trailing.endswith('.jpg'))
        self.assertEqual(240, len(long_trailing))
        long_dot = sanitize_windows_name('b' * 260 + '.jpg.', is_file=True)
        self.assertTrue(safe_windows_name(long_dot))
        self.assertTrue(long_dot.endswith('.jpg'))
        self.assertTrue(safe_windows_name(sanitize_windows_name('a' * 260 + '.jpeg', is_file=True)))
        self.assertTrue(sanitize_windows_name('a' * 260 + '.jpeg', is_file=True).endswith('.jpeg'))

        # Subpasta com '/' + colisão após sanitização + arquivos problemáticos (':', '?', NUL.foto.jpg, longo com espaço)
        self.fx.drive.folder('slash_dir', 'ok     Sacramentos Guadalupe - 31/10/2021', 'source', None)
        self.fx.drive.folder('dash_dir', 'ok     Sacramentos Guadalupe - 31-10-2021', 'source', None)
        self.fx.drive.photo('slash_photo', 'foto 10:30?.jpg', 'slash_dir', md5='11' * 16)
        self.fx.drive.photo('nul_multi', 'NUL.foto.jpg', 'slash_dir', md5='33' * 16)
        self.fx.drive.photo('long_space', 'x' * 255 + '.jpg  ', 'slash_dir', md5='44' * 16)
        self.fx.drive.photo('dash_photo', 'normal.jpg', 'dash_dir', md5='22' * 16)

        plan = self.fx.scan()
        self.assertEqual(1, plan['sanitized_folders'])
        self.assertEqual(3, plan['sanitized_files'])

        by_fid = {f['meta']['id']: f for f in plan['folders']}
        slash_planned = by_fid['slash_dir']['planned_name']
        dash_planned = by_fid['dash_dir']['planned_name']
        self.assertTrue(safe_windows_name(slash_planned))
        self.assertTrue(safe_windows_name(dash_planned))
        self.assertNotEqual(slash_planned.casefold(), dash_planned.casefold())

        by_item = {r['source']['id']: r for r in plan['items']}
        self.assertEqual('foto 10-30-.jpg', by_item['slash_photo']['destination_name'])
        self.assertEqual('NUL_.foto.jpg', by_item['nul_multi']['destination_name'])
        self.assertTrue(by_item['long_space']['destination_name'].endswith('.jpg'))
        self.assertTrue(safe_windows_name(by_item['long_space']['destination_name']))
        self.assertEqual('', by_item['slash_photo']['error'])
        self.assertEqual('', by_item['nul_multi']['error'])
        self.assertEqual('', by_item['long_space']['error'])

        # UI exibe o aviso de nomes ajustados no status
        self.dialog._set_plan(plan)
        self.assertIn('Nome ajustado para Windows no destino', self.dialog.status.text())

        # Execução move com nome sanitizado no Banco e preserva o nome original no Meu Drive + atalho
        res = self.fx.execute(plan, ['slash_photo', 'nul_multi', 'long_space', 'dash_photo'])
        self.assertEqual([], res['errors'])
        self.assertEqual(4, res['imported'])
        self.assertEqual('ok     Sacramentos Guadalupe - 31/10/2021', self.fx.drive.items['slash_dir']['name'])
        self.assertEqual('foto 10-30-.jpg', self.fx.drive.items['slash_photo']['name'])
        self.assertEqual('NUL_.foto.jpg', self.fx.drive.items['nul_multi']['name'])
        self.assertTrue(self.fx.drive.items['long_space']['name'].endswith('.jpg'))
        self.assertEqual('bank', self.fx.drive.items['slash_photo']['driveId'])
        shortcuts = {
            v['shortcutDetails']['targetId']: v['name']
            for v in self.fx.drive.items.values()
            if v.get('mimeType') == 'application/vnd.google-apps.shortcut'
            and v.get('parents') == ['slash_dir']
        }
        self.assertEqual(3, len(shortcuts))
        self.assertEqual('foto 10:30?.jpg', shortcuts['slash_photo'])
        self.assertEqual('NUL.foto.jpg', shortcuts['nul_multi'])
        self.assertEqual('x' * 255 + '.jpg  ', shortcuts['long_space'])

    def test_dialog_create_shortcuts_checkbox_defaults_true_and_requires_reanalysis(self):
        self.assertTrue(self.dialog.create_shortcuts.isChecked())
        p_with = self.fx.scan(create_shortcuts=True)
        self.dialog._set_plan(p_with)
        self.dialog.access.setChecked(True)
        self.assertTrue(self.dialog.execute.isEnabled())
        self.assertIn('com atalhos na origem', self.dialog.status.text())

        # Desmarcar exige nova análise antes de executar
        self.dialog.create_shortcuts.setChecked(False)
        self.assertFalse(self.dialog.execute.isEnabled())
        self.dialog.create_shortcuts.setChecked(True)
        self.assertTrue(self.dialog.execute.isEnabled())

        # Abrir plano salvo no modo sem atalhos restaura a caixinha desmarcada e libera execução
        p_without = self.fx.scan(create_shortcuts=False)
        self.dialog._histories(select_job=p_without['id'])
        self.dialog._resume()
        self.assertEqual(p_without['id'], self.dialog.plan['id'])
        self.assertFalse(self.dialog.create_shortcuts.isChecked())
        self.assertIn('SEM atalhos na origem', self.dialog.status.text())
        self.assertTrue(self.dialog.execute.isEnabled())

    def test_dialog_displays_incomplete_branch_warning_for_unreadable_subfolder(self):
        self.fx.drive.folder('other_drive', 'BancoImagens_Apoio', None, 'other_drive')
        self.fx.drive.folder('sd_movendo', 'Movendo', 'other_drive', 'other_drive', can_list=True)
        self.fx.drive.folder('sd_restrita', 'Restrita', 'sd_movendo', 'other_drive', can_list=False)
        self.fx.drive.photo('sd_vis', 'visivel.jpg', 'sd_movendo', md5='6' * 32)
        plan = self.fx.engine.scan('sd_movendo', 'destination', create_shortcuts=False)
        self.dialog._set_plan(plan)
        self.assertIn('ramo incompleto', self.dialog.status.text())
        self.assertIn('Restrita', self.dialog.details.toPlainText())


if __name__ == '__main__':
    unittest.main()
