"""Testes unitários da revisão e limpeza (via Lixeira) de pastas de origem só com atalhos."""
import copy
import os
import re
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from googleapiclient.errors import HttpError
from httplib2 import Response

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from scripts.test_hash_dedup import Request
from src.services.shortcut_migration import (
    FOLDER_MIME,
    MARKER,
    SHORTCUT,
    MigrationJournal,
    ShortcutMigration,
)
from src.services.source_folder_cleanup import SourceFolderCleanup


class CleanupConfig:
    readonly = False
    sandbox = False

    def get(self, key, default=None):
        return {'production_drive_id': 'bank', 'sandbox_drive_id': 'archive'}.get(key, default)

    def is_read_only(self):
        return self.readonly

    def is_sandbox(self):
        return self.sandbox


class CleanupDrive:
    """Simulador do Google Drive com suporte a migração, atalhos, canTrash, ETag e Lixeira."""

    def __init__(self):
        self.items = {}
        self.writes = []
        self.reads = []
        self.fail_move_after = False
        self.fail_trash_after_ids = set()
        self.fail_trash_before_ids = set()
        self.list_error_folders = {}
        self.before_trash_hook = None
        self.folder('bank', 'Banco de Imagens', None, 'bank')
        self.folder('archive', '_TestesBanco', None, 'archive')
        self.folder('destination', 'Recebidos', 'bank', 'bank')
        self.folder('myroot', 'Meu Drive', None, None)
        self.items['root'] = self.items['myroot']
        self.folder('source', 'Fotos Maria', 'myroot', None)
        self.folder('nested', 'Viagens', 'source', None)
        self.photo('photo', 'foto.jpg', 'source', md5='a' * 32)
        self.photo('child', 'outra.jpg', 'nested', md5='b' * 32)

    def folder(self, fid, name, parent, drive, *, can_trash=True, can_add=True, can_list=True):
        self.items[fid] = {
            'id': fid,
            'name': name,
            'mimeType': FOLDER_MIME,
            'parents': [parent] if parent else [],
            'driveId': drive,
            'trashed': False,
            'version': '1',
            'capabilities': {
                'canAddChildren': can_add,
                'canTrash': can_trash,
                'canListChildren': can_list,
            },
        }

    def photo(self, fid, name, parent, md5='a' * 32, *, mime='image/jpeg', can_trash=True):
        drive_id = self.items[parent].get('driveId')
        if drive_id is None:
            caps = {
                'canMoveItemIntoTeamDrive': True,
                'canEdit': True,
                'canTrash': can_trash,
            }
        else:
            caps = {
                'canMoveItemOutOfDrive': True,
                'canEdit': True,
                'canTrash': can_trash,
            }
        self.items[fid] = {
            'id': fid,
            'name': name,
            'mimeType': mime,
            'parents': [parent],
            'driveId': drive_id,
            'trashed': False,
            'version': '1',
            'size': '100',
            'md5Checksum': md5,
            'sha256Checksum': md5 * 2,
            'description': 'tags origem',
            'createdTime': '2020-01-01T00:00:00Z',
            'capabilities': caps,
        }

    def shortcut(self, fid, name, parent, target_id, *, marker=None, can_trash=True):
        item = {
            'id': fid,
            'name': name,
            'mimeType': SHORTCUT,
            'parents': [parent],
            'driveId': self.items[parent].get('driveId'),
            'trashed': False,
            'version': '1',
            'shortcutDetails': {'targetId': target_id},
            'capabilities': {'canTrash': can_trash},
        }
        if marker:
            item['appProperties'] = {MARKER: marker}
        self.items[fid] = item

    def files(self):
        return self

    def get(self, fileId, **kwargs):
        self.reads.append(('get', fileId))
        if fileId not in self.items:
            def not_found(_):
                raise HttpError(Response({'status': 404}), b'{"error":{"message":"Not Found"}}')
            return Request(not_found)
        return Request(
            lambda _: copy.deepcopy(self.items[fileId]),
            '"' + self.items[fileId]['version'] + '"',
        )

    def list(self, q, corpora=None, driveId=None, pageToken=None, **kwargs):
        self.reads.append(('list', q, driveId))
        parent = re.search(r"'([^']+)' in parents", q)
        if parent and parent.group(1) in self.list_error_folders:
            status = self.list_error_folders[parent.group(1)]

            def fail_list(_):
                raise HttpError(Response({'status': status}), b'{"error":{"message":"Forbidden"}}')

            return Request(fail_list)
        marker = re.search(r"value='([^']+)'", q)
        rows = [
            v for k, v in self.items.items()
            if k != 'root'
            and not v.get('trashed')
            and (not driveId or v.get('driveId') == driveId)
            and (not parent or parent.group(1) in v.get('parents', []))
            and (not marker or v.get('appProperties', {}).get(MARKER) == marker.group(1))
        ]
        start = int(pageToken or 0)
        result = {'files': copy.deepcopy(rows[start:start + 5]), 'incompleteSearch': False}
        if start + 5 < len(rows):
            result['nextPageToken'] = str(start + 5)
        return Request(lambda _: result)

    def create(self, body, **kwargs):
        def perform(request):
            fid = 'created-' + str(len(self.items))
            self.items[fid] = dict(
                copy.deepcopy(body),
                id=fid,
                version='1',
                trashed=False,
                driveId=self.items[body['parents'][0]].get('driveId'),
                capabilities={'canAddChildren': True, 'canTrash': True},
            )
            self.writes.append(('create', fid, copy.deepcopy(body)))
            return {'id': fid}

        return Request(perform)

    def update(self, fileId, body=None, addParents=None, removeParents=None, **kwargs):
        def perform(request):
            item = self.items[fileId]
            if request.headers.get('If-Match') != '"' + item['version'] + '"':
                raise RuntimeError('412: editado por outra pessoa')
            payload = dict(body or {})
            if payload.get('trashed') is True:
                if self.before_trash_hook:
                    self.before_trash_hook(fileId, item)
                if fileId in self.fail_trash_before_ids:
                    raise PermissionError('403: falha antes de mover à Lixeira')
                item['trashed'] = True
                item['version'] = str(int(item['version']) + 1)
                self.writes.append(('trash', fileId, item['mimeType'], item['name']))
                if fileId in self.fail_trash_after_ids:
                    self.fail_trash_after_ids.discard(fileId)
                    raise TimeoutError('enviado à Lixeira, resposta perdida')
                return copy.deepcopy(item)
            if item['parents'] != [removeParents]:
                raise RuntimeError('pai mudou')
            item.update(payload)
            item['parents'] = [addParents]
            item['driveId'] = self.items[addParents].get('driveId')
            item['version'] = str(int(item['version']) + 1)
            self.writes.append(('move', fileId, addParents))
            if self.fail_move_after:
                self.fail_move_after = False
                raise TimeoutError('movido, resposta perdida')
            return copy.deepcopy(item)

        return Request(perform)

    def delete(self, **kwargs):
        raise AssertionError('Exclusão definitiva nunca deve ser chamada pela limpeza segura!')


class SourceFolderCleanupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = str(Path(self.tmp.name) / 'data' / 'file_index.db')
        self.drive = CleanupDrive()
        self.cfg = CleanupConfig()
        self.cancelled = False
        self.migration = ShortcutMigration(self.drive, self.db, self.cfg)
        self.cleanup = SourceFolderCleanup(self.drive, self.db, self.cfg, lambda: self.cancelled)
        self.q_mig = patch('src.services.shortcut_migration.assert_queue_empty')
        self.q_cln = patch('src.services.source_folder_cleanup.assert_queue_empty')
        self.q_mig.start()
        self.q_cln.start()
        self.addCleanup(self.q_mig.stop)
        self.addCleanup(self.q_cln.stop)

    def migrate_all(self):
        plan = self.migration.scan('source', 'destination')
        res = self.migration.execute(plan['id'], [r['source']['id'] for r in plan['items']])
        self.assertEqual([], res['errors'])
        self.drive.writes.clear()
        return plan

    def test_scan_read_only_and_classifies_shortcut_only_tree_after_migration(self):
        mig = self.migrate_all()
        plan = self.cleanup.scan('source', migration_job_id=mig['id'])
        self.assertEqual([], self.drive.writes)
        self.assertEqual(2, plan['summary']['total_folders'])
        self.assertEqual(2, plan['summary']['eligible_folders'])
        self.assertEqual(0, plan['summary']['blocked_folders'])
        self.assertEqual(2, plan['summary']['eligible_shortcuts'])
        self.assertEqual(0, plan['summary']['real_files'])
        self.assertTrue(all(f['eligible'] for f in plan['folders']))
        self.assertTrue(all(s['origin_kind'] == 'migration' and s['eligible'] for s in plan['shortcuts']))

    def test_real_file_blocks_folder_and_parent_while_eligible_sibling_can_be_cleaned(self):
        self.drive.folder('extra_sub', 'Documentos', 'source', None)
        self.drive.items['doc'] = {
            'id': 'doc',
            'name': 'roteiro.gdoc',
            'mimeType': 'application/vnd.google-apps.document',
            'parents': ['extra_sub'],
            'driveId': None,
            'trashed': False,
            'version': '1',
            'capabilities': {'canTrash': True},
        }
        mig = self.migration.scan('source', 'destination')
        # Migra apenas photo e child (doc é bloqueado por não ter MD5 e continua na pasta)
        res = self.migration.execute(mig['id'], ['photo', 'child'])
        self.assertEqual([], res['errors'])
        self.drive.writes.clear()

        plan = self.cleanup.scan('source')
        by_id = {f['id']: f for f in plan['folders']}
        self.assertTrue(by_id['nested']['eligible'])
        self.assertFalse(by_id['extra_sub']['eligible'])
        self.assertIn('arquivo(s) real(is)', by_id['extra_sub']['error'])
        self.assertFalse(by_id['source']['eligible'])
        self.assertIn('Subpasta(s) bloqueada(s)', by_id['source']['error'])

        # Pode limpar somente a subpasta elegível sem tocar na raiz nem no arquivo real
        exec_res = self.cleanup.execute(plan['id'], ['nested'])
        self.assertEqual([], exec_res['errors'])
        self.assertEqual(1, exec_res['shortcuts_trashed'])
        self.assertEqual(1, exec_res['folders_trashed'])
        self.assertTrue(self.drive.items['nested']['trashed'])
        self.assertFalse(self.drive.items['source']['trashed'])
        self.assertFalse(self.drive.items['extra_sub']['trashed'])
        self.assertFalse(self.drive.items['doc']['trashed'])
        self.assertFalse(self.drive.items['child']['trashed'])

    def test_external_shortcut_blocked_by_default_and_target_outside_bank_always_blocked(self):
        mig = self.migrate_all()
        self.drive.photo('bank_extra', 'no_banco.jpg', 'destination', md5='c' * 32)
        self.drive.shortcut('ext_sc', 'atalho_antigo.jpg', 'nested', 'bank_extra', marker=None)

        plan_default = self.cleanup.scan('source', migration_job_id=mig['id'], include_external_shortcuts=False)
        by_id = {f['id']: f for f in plan_default['folders']}
        self.assertFalse(by_id['nested']['eligible'])
        self.assertIn('preexistente', by_id['nested']['error'])
        self.assertFalse(by_id['source']['eligible'])

        plan_opt_in = self.cleanup.scan('source', migration_job_id=mig['id'], include_external_shortcuts=True)
        by_id_opt = {f['id']: f for f in plan_opt_in['folders']}
        self.assertTrue(by_id_opt['nested']['eligible'])
        self.assertTrue(by_id_opt['source']['eligible'])

        # Atalho apontando para fora do Banco (Meu Drive) continua SEMPRE bloqueado mesmo com opt-in
        self.drive.folder('outside', 'ForaDoBanco', 'myroot', None)
        self.drive.photo('outside_file', 'privada.jpg', 'outside', md5='d' * 32)
        self.drive.items['ext_sc']['shortcutDetails']['targetId'] = 'outside_file'
        plan_outside = self.cleanup.scan('source', include_external_shortcuts=True)
        by_id_out = {f['id']: f for f in plan_outside['folders']}
        self.assertFalse(by_id_out['nested']['eligible'])
        self.assertIn('fora do Banco de Imagens', by_id_out['nested']['error'])

    def test_folder_shortcut_never_followed_and_blocks_folder(self):
        self.migrate_all()
        self.drive.folder('other_tree', 'OutraArvore', 'myroot', None)
        self.drive.photo('secret', 'nao_tocar.jpg', 'other_tree', md5='e' * 32)
        self.drive.shortcut('folder_sc', 'AtalhoPasta', 'nested', 'other_tree', marker=None)

        plan = self.cleanup.scan('source', include_external_shortcuts=True)
        folder_ids = {f['id'] for f in plan['folders']}
        self.assertNotIn('other_tree', folder_ids)
        by_id = {f['id']: f for f in plan['folders']}
        self.assertFalse(by_id['nested']['eligible'])
        self.assertFalse(by_id['source']['eligible'])

    def test_missing_can_trash_permission_blocks_folder_and_shortcut(self):
        self.migrate_all()
        self.drive.items['nested']['capabilities']['canTrash'] = False
        plan = self.cleanup.scan('source')
        by_id = {f['id']: f for f in plan['folders']}
        self.assertFalse(by_id['nested']['eligible'])
        self.assertIn('Lixeira', by_id['nested']['error'])
        self.assertFalse(by_id['source']['eligible'])

        # Restaura permissão na pasta, mas retira canTrash de um atalho
        self.drive.items['nested']['capabilities']['canTrash'] = True
        sc = next(v for v in self.drive.items.values() if v.get('mimeType') == SHORTCUT and v['parents'] == ['nested'])
        sc['capabilities']['canTrash'] = False
        plan2 = self.cleanup.scan('source')
        by_id2 = {f['id']: f for f in plan2['folders']}
        self.assertFalse(by_id2['nested']['eligible'])
        self.assertIn('canTrash', by_id2['nested']['error'])
        self.assertFalse(by_id2['source']['eligible'])

    def test_unfinished_or_uncertain_migration_in_journal_blocks_cleanup(self):
        mig = self.migration.scan('source', 'destination')
        self.drive.fail_move_after = True
        r = self.migration.execute(mig['id'], ['photo'])
        self.assertTrue(r['errors'])
        # photo já está no Banco e o atalho já está em source, mas o diário ainda tem state='error'
        plan = self.cleanup.scan('source')
        by_id = {f['id']: f for f in plan['folders']}
        self.assertFalse(by_id['source']['eligible'])
        self.assertIn('incorporação', by_id['source']['error'])

        # Conclui a migração completa; agora nova prévia libera
        r2 = self.migration.execute(mig['id'], ['photo', 'child'])
        self.assertEqual([], r2['errors'])
        plan_ok = self.cleanup.scan('source', migration_job_id=mig['id'])
        self.assertTrue(all(f['eligible'] for f in plan_ok['folders']))

    def test_read_error_on_subfolder_blocks_without_assuming_empty(self):
        self.migrate_all()
        self.drive.list_error_folders['nested'] = 403
        plan = self.cleanup.scan('source')
        by_id = {f['id']: f for f in plan['folders']}
        self.assertFalse(by_id['nested']['eligible'])
        self.assertIn('Falha de leitura', by_id['nested']['error'])
        self.assertFalse(by_id['source']['eligible'])

    def test_bottom_up_execution_order_and_bank_targets_intact(self):
        mig = self.migrate_all()
        plan = self.cleanup.scan('source', migration_job_id=mig['id'])
        res = self.cleanup.execute(plan['id'], ['source', 'nested'])
        self.assertEqual([], res['errors'])
        self.assertEqual(2, res['shortcuts_trashed'])
        self.assertEqual(2, res['folders_trashed'])

        # Ordem estrita: atalho de nested -> pasta nested -> atalho de source -> pasta source
        self.assertEqual(4, len(self.drive.writes))
        self.assertEqual(SHORTCUT, self.drive.writes[0][2])
        self.assertEqual('outra.jpg', self.drive.writes[0][3])
        self.assertEqual(('trash', 'nested', FOLDER_MIME, 'Viagens'), self.drive.writes[1])
        self.assertEqual(SHORTCUT, self.drive.writes[2][2])
        self.assertEqual('foto.jpg', self.drive.writes[2][3])
        self.assertEqual(('trash', 'source', FOLDER_MIME, 'Fotos Maria'), self.drive.writes[3])

        # Alvos reais no Banco permanecem intactos e ativos
        self.assertFalse(self.drive.items['photo']['trashed'])
        self.assertFalse(self.drive.items['child']['trashed'])
        self.assertEqual('bank', self.drive.items['photo']['driveId'])
        self.assertEqual('bank', self.drive.items['child']['driveId'])

    def test_selection_closure_prevents_parent_without_child(self):
        self.migrate_all()
        plan = self.cleanup.scan('source')
        with self.assertRaisesRegex(ValueError, 'subpastas'):
            self.cleanup.execute(plan['id'], ['source'])
        self.assertEqual([], self.drive.writes)

    def test_multi_parent_folder_blocked_and_restored_child_blocks_parent_resume(self):
        self.migrate_all()
        # Subpasta com múltiplos pais é tratada como item inconsistente e bloqueia a pasta pai
        self.drive.items['nested']['parents'] = ['source', 'myroot']
        plan_multi_child = self.cleanup.scan('source')
        by_id_child = {f['id']: f for f in plan_multi_child['folders']}
        self.assertFalse(by_id_child['source']['eligible'])
        self.assertIn('inconsistente', by_id_child['source']['error'])

        # Pasta raiz da análise com múltiplos pais também é bloqueada diretamente
        self.drive.items['nested']['parents'] = ['source']
        self.drive.items['source']['parents'] = ['myroot', 'other_parent']
        plan_multi_root = self.cleanup.scan('source')
        by_id_root = {f['id']: f for f in plan_multi_root['folders']}
        self.assertFalse(by_id_root['source']['eligible'])
        self.assertIn('múltiplos pais', by_id_root['source']['error'])

        # Restaura 1 pai, limpa nested primeiro, depois simula nested restaurada da Lixeira antes de limpar source
        self.drive.items['source']['parents'] = ['myroot']
        plan = self.cleanup.scan('source')
        r1 = self.cleanup.execute(plan['id'], ['nested'])
        self.assertEqual([], r1['errors'])
        self.assertTrue(self.drive.items['nested']['trashed'])

        # Se alguém restaurar nested da Lixeira, source não pode ser limpa sem nova análise
        self.drive.items['nested']['trashed'] = False
        r2 = self.cleanup.execute(plan['id'], ['source'])
        self.assertTrue(r2['errors'])
        self.assertIn('Viagens', r2['errors'][0])
        self.assertFalse(self.drive.items['source']['trashed'])

        # Com nested de fato na Lixeira, retomar a limpeza de source conclui normalmente
        self.drive.items['nested']['trashed'] = True
        r3 = self.cleanup.execute(plan['id'], ['source'])
        self.assertEqual([], r3['errors'])
        self.assertTrue(self.drive.items['source']['trashed'])

    def test_concurrent_real_file_dropped_after_scan_blocks_before_trashing(self):
        self.migrate_all()
        plan = self.cleanup.scan('source')
        # Alguém coloca uma foto real em nested depois da prévia e antes da execução
        self.drive.photo('new_real', 'recem_chegada.jpg', 'nested', md5='f' * 32)
        res = self.cleanup.execute(plan['id'], ['source', 'nested'])
        self.assertTrue(res['errors'])
        self.assertIn('recem_chegada.jpg', res['errors'][0])
        self.assertEqual([], self.drive.writes)
        self.assertFalse(self.drive.items['nested']['trashed'])
        self.assertFalse(self.drive.items['source']['trashed'])
        self.assertFalse(self.drive.items['new_real']['trashed'])

    def test_concurrent_real_file_dropped_after_shortcut_trash_blocks_folder_trash(self):
        self.migrate_all()
        plan = self.cleanup.scan('source')
        nested_sc = next(s['id'] for s in plan['shortcuts'] if s['folder_id'] == 'nested')

        def drop_file_when_shortcut_trashed(fid, item):
            if fid == nested_sc:
                self.drive.photo('late_real', 'tardia.jpg', 'nested', md5='9' * 32)

        self.drive.before_trash_hook = drop_file_when_shortcut_trashed
        res = self.cleanup.execute(plan['id'], ['source', 'nested'])
        self.assertTrue(res['errors'])
        self.assertIn('não está vazia', res['errors'][0])
        self.assertIn('tardia.jpg', res['errors'][0])
        # Nenhuma pasta foi movida para a Lixeira e o arquivo real ficou intacto
        self.assertFalse(self.drive.items['nested']['trashed'])
        self.assertFalse(self.drive.items['source']['trashed'])
        self.assertFalse(self.drive.items['late_real']['trashed'])

    def test_live_bank_target_trashed_after_scan_blocks_shortcut_trash(self):
        self.migrate_all()
        plan = self.cleanup.scan('source')
        self.drive.items['child']['trashed'] = True
        res = self.cleanup.execute(plan['id'], ['source', 'nested'])
        self.assertTrue(res['errors'])
        self.assertIn('Banco de Imagens', res['errors'][0])
        self.assertEqual([], self.drive.writes)

    def test_trash_timeout_reconciles_shortcut_and_folder_cleanly_on_resume(self):
        self.migrate_all()
        plan = self.cleanup.scan('source')
        nested_sc = next(s['id'] for s in plan['shortcuts'] if s['folder_id'] == 'nested')

        # 1. Timeout após o atalho já ter sido enviado à Lixeira no servidor
        self.drive.fail_trash_after_ids.add(nested_sc)
        r1 = self.cleanup.execute(plan['id'], ['source', 'nested'])
        self.assertTrue(r1['errors'])
        self.assertIn(nested_sc, r1['uncertain'])
        self.assertTrue(self.drive.items[nested_sc]['trashed'])

        # 2. Na retomada, também simula timeout após a pasta nested ir à Lixeira
        self.drive.fail_trash_after_ids.add('nested')
        r2 = self.cleanup.execute(plan['id'], ['source', 'nested'])
        self.assertTrue(r2['errors'])
        self.assertIn('nested', r2['uncertain'])
        self.assertEqual(1, r2['reconciled'])  # nested_sc reconciliado sem nova gravação
        self.assertTrue(self.drive.items['nested']['trashed'])

        # 3. Retomada final reconcilia nested e conclui source sem erros nem duplicar gravações
        r3 = self.cleanup.execute(plan['id'], ['source', 'nested'])
        self.assertEqual([], r3['errors'])
        self.assertEqual(1, r3['reconciled'])  # nested reconciliada
        self.assertEqual(1, r3['shortcuts_trashed'])  # atalho de source
        self.assertEqual(1, r3['folders_trashed'])  # pasta source
        self.assertTrue(self.drive.items['source']['trashed'])
        # Total de gravações trash = exatamente 4 (2 atalhos + 2 pastas, sem repetição!)
        self.assertEqual(4, len([w for w in self.drive.writes if w[0] == 'trash']))

    def test_shared_lock_blocks_concurrent_migration_and_cleanup(self):
        mig = self.migrate_all()
        plan = self.cleanup.scan('source', migration_job_id=mig['id'])
        entered = threading.Event()
        release = threading.Event()

        def hold_during_trash(fid, item):
            entered.set()
            release.wait(timeout=5)

        self.drive.before_trash_hook = hold_during_trash
        cleanup_res = []
        mig_error = []

        t = threading.Thread(target=lambda: cleanup_res.append(self.cleanup.execute(plan['id'], ['nested'])))
        t.start()
        self.assertTrue(entered.wait(timeout=5))
        try:
            self.migration.execute(mig['id'], ['photo'])
        except ValueError as exc:
            mig_error.append(str(exc))
        finally:
            release.set()
            t.join(timeout=5)

        self.assertTrue(mig_error)
        self.assertIn('andamento', mig_error[0])
        self.assertEqual([], cleanup_res[0]['errors'])

    def test_guards_my_drive_root_shared_drive_readonly_and_sandbox(self):
        self.drive.folder('other_drive', 'BancoImagens_Apoio', None, 'other_drive')
        self.drive.folder('archive_sub', 'SubArquivo', 'archive', 'archive')

        with self.assertRaisesRegex(ValueError, 'raiz'):
            self.cleanup.scan('myroot')
        with self.assertRaisesRegex(ValueError, 'raiz'):
            self.cleanup.scan('root')
        with self.assertRaisesRegex(ValueError, 'raiz'):
            self.cleanup.scan('other_drive')
        with self.assertRaisesRegex(ValueError, 'Banco de Imagens'):
            self.cleanup.scan('destination')
        with self.assertRaisesRegex(ValueError, 'Banco de Imagens'):
            self.cleanup.scan('archive_sub')

        self.migrate_all()
        plan = self.cleanup.scan('source')
        self.cfg.readonly = True
        with self.assertRaisesRegex(ValueError, 'Produção'):
            self.cleanup.execute(plan['id'], ['nested'])
        self.cfg.readonly = False
        self.cfg.sandbox = True
        with self.assertRaisesRegex(ValueError, 'Produção'):
            self.cleanup.execute(plan['id'], ['nested'])
        self.assertEqual([], self.drive.writes)

    def test_race_new_file_and_folder_version_bump_between_empty_check_and_trash_blocks(self):
        """Reproduz achado 1: arquivo chega + version da pasta muda após children_of vazio."""
        self.migrate_all()
        plan = self.cleanup.scan('source')
        real_list = self.drive.list
        injected = {'done': False}

        def list_then_arrive_file(q, **kwargs):
            req = real_list(q, **kwargs)
            if "'nested' in parents" in q and not injected['done']:
                def perform(r):
                    res = req.execute()
                    # Somente na 2ª listagem (quando nested acabou de ficar vazia)
                    if not res['files']:
                        injected['done'] = True
                        self.drive.photo('arrived_late', 'recem_chegado.jpg', 'nested', md5='7' * 32)
                        self.drive.items['nested']['version'] = str(int(self.drive.items['nested']['version']) + 1)
                    return res
                return Request(perform)
            return req

        with patch.object(self.drive, 'list', side_effect=list_then_arrive_file):
            res = self.cleanup.execute(plan['id'], ['source', 'nested'])

        self.assertTrue(injected['done'])
        self.assertTrue(res['errors'])
        self.assertIn('mudou durante a conferência de conteúdo', res['errors'][0])
        self.assertFalse(self.drive.items['nested']['trashed'])
        self.assertFalse(self.drive.items['source']['trashed'])
        self.assertFalse(self.drive.items['arrived_late']['trashed'])
        self.assertFalse(any(w[0] == 'trash' and w[1] == 'nested' for w in self.drive.writes))

    def test_race_folder_version_bump_right_before_trash_update_rejected_by_if_match(self):
        """Mesmo após verify_folder, mudança concorrente antes do update falha com 412 pelo ETag do snapshot."""
        self.migrate_all()
        plan = self.cleanup.scan('source')
        real_update = self.drive.update

        def bump_version_before_folder_trash(fileId, body=None, **kwargs):
            req = real_update(fileId, body=body, **kwargs)
            if fileId == 'nested' and (body or {}).get('trashed') is True:
                def perform(r):
                    self.drive.photo('last_ms_file', 'ultimo_ms.jpg', 'nested', md5='6' * 32)
                    self.drive.items['nested']['version'] = str(int(self.drive.items['nested']['version']) + 1)
                    return req.execute()
                return Request(perform)
            return req

        with patch.object(self.drive, 'update', side_effect=bump_version_before_folder_trash):
            res = self.cleanup.execute(plan['id'], ['source', 'nested'])

        self.assertTrue(res['errors'])
        self.assertIn('412', res['errors'][0])
        self.assertFalse(self.drive.items['nested']['trashed'])
        self.assertFalse(self.drive.items['source']['trashed'])
        self.assertFalse(self.drive.items['last_ms_file']['trashed'])

    def test_ancestor_renamed_or_moved_after_scan_blocks_subfolder_cleanup(self):
        """Reproduz achado 2: renomear/mover ancestral após análise bloqueia limpeza de subpasta."""
        self.drive.folder('deep', 'Europa', 'nested', None)
        self.drive.photo('deep_photo', 'roma.jpg', 'deep', md5='c' * 32)
        self.migrate_all()
        plan = self.cleanup.scan('source')

        # Caso A: origem renomeada e movida após análise -> limpeza de subpasta bloqueada sem gravações
        self.drive.folder('other_parent', 'OutroLocal', 'myroot', None)
        self.drive.items['source']['name'] = 'Fotos Maria Renomeada'
        self.drive.items['source']['parents'] = ['other_parent']
        with self.assertRaisesRegex(ValueError, 'renomeada|mudou de local'):
            self.cleanup.execute(plan['id'], ['deep'])
        self.assertEqual([], self.drive.writes)
        self.assertFalse(self.drive.items['deep']['trashed'])

        # Restaura origem, mas move/renomeia ancestral intermediário (nested)
        self.drive.items['source']['name'] = 'Fotos Maria'
        self.drive.items['source']['parents'] = ['myroot']
        self.drive.items['nested']['name'] = 'Viagens Alterada'
        with self.assertRaisesRegex(ValueError, 'renomeada'):
            self.cleanup.execute(plan['id'], ['deep'])
        self.assertEqual([], self.drive.writes)

        # Caso B: ancestral alterado no meio da execução (entre duas subpastas irmãs)
        self.drive.items['nested']['name'] = 'Viagens'
        self.drive.folder('sib', 'Praia', 'source', None)
        self.drive.photo('sib_photo', 'mar.jpg', 'sib', md5='d' * 32)
        mig2 = self.migration.scan('source', 'destination')
        self.assertEqual([], self.migration.execute(mig2['id'], ['sib_photo'])['errors'])
        self.drive.writes.clear()
        plan2 = self.cleanup.scan('source')

        def rename_root_after_first_folder(fid, item):
            if fid == 'deep':
                self.drive.items['source']['name'] = 'Alterada No Meio'

        self.drive.before_trash_hook = rename_root_after_first_folder
        res = self.cleanup.execute(plan2['id'], ['deep', 'sib'])
        self.assertTrue(res['errors'])
        self.assertIn('renomeada', res['errors'][0])
        self.assertTrue(self.drive.items['deep']['trashed'])
        self.assertFalse(self.drive.items['sib']['trashed'])

    def test_shortcut_with_description_blocked_in_scan_and_live_before_trash(self):
        """Reproduz achado 3: atalho com descrição/tags preenchidas é bloqueado na prévia e ao vivo."""
        self.migrate_all()
        nested_sc = next(
            v for v in self.drive.items.values()
            if v.get('mimeType') == SHORTCUT and v['parents'] == ['nested']
        )

        # Caso A: atalho já tem descrição na análise -> bloqueia atalho, pasta e ancestrais, registrando descrição
        nested_sc['description'] = 'tag exclusiva do atalho'
        plan_blocked = self.cleanup.scan('source')
        by_id = {f['id']: f for f in plan_blocked['folders']}
        sc_row = next(s for s in plan_blocked['shortcuts'] if s['id'] == nested_sc['id'])
        self.assertEqual('tag exclusiva do atalho', sc_row['description'])
        self.assertFalse(sc_row['eligible'])
        self.assertIn('descrição/tags', sc_row['error'])
        self.assertFalse(by_id['nested']['eligible'])
        self.assertIn('descrição/tags', by_id['nested']['error'])
        self.assertFalse(by_id['source']['eligible'])

        # Caso B: descrição adicionada DEPOIS da análise e ANTES da execução -> bloqueado ao vivo sem gravações
        nested_sc['description'] = ''
        plan_ok = self.cleanup.scan('source')
        self.assertTrue(all(f['eligible'] for f in plan_ok['folders']))
        nested_sc['description'] = 'tag adicionada depois da previa'
        res = self.cleanup.execute(plan_ok['id'], ['source', 'nested'])
        self.assertTrue(res['errors'])
        self.assertIn('descrição/tags', res['errors'][0])
        self.assertEqual([], self.drive.writes)
        self.assertFalse(nested_sc['trashed'])
        self.assertFalse(self.drive.items['nested']['trashed'])
        self.assertFalse(self.drive.items['source']['trashed'])

    def test_other_shared_drive_origin_scan_and_bottom_up_cleanup(self):
        self.drive.folder('other_drive', 'BancoImagens_Apoio', None, 'other_drive')
        self.drive.folder('sd_movendo', 'Movendo', 'other_drive', 'other_drive')
        self.drive.folder('sd_sub', 'Evento', 'sd_movendo', 'other_drive')
        self.drive.photo('sd_p1', 'um.jpg', 'sd_movendo', md5='c' * 32)
        self.drive.photo('sd_p2', 'dois.jpg', 'sd_sub', md5='d' * 32)

        mig = self.migration.scan('sd_movendo', 'destination', create_shortcuts=True)
        mres = self.migration.execute(mig['id'], ['sd_p1', 'sd_p2'])
        self.assertEqual([], mres['errors'])
        self.drive.writes.clear()
        self.drive.reads.clear()

        plan = self.cleanup.scan('sd_movendo', migration_job_id=mig['id'])
        self.assertEqual('other_drive', plan['source_drive'])
        self.assertEqual(2, plan['summary']['eligible_folders'])
        self.assertEqual(0, plan['summary']['blocked_folders'])
        self.assertEqual(2, plan['summary']['eligible_shortcuts'])

        # Verifica que todas as listagens na origem usaram driveId='other_drive'
        scan_lists = [
            r for r in self.drive.reads
            if r[0] == 'list' and ("'sd_movendo' in parents" in r[1] or "'sd_sub' in parents" in r[1])
        ]
        self.assertTrue(scan_lists)
        self.assertTrue(all(r[2] == 'other_drive' for r in scan_lists))

        self.drive.reads.clear()
        res = self.cleanup.execute(plan['id'], ['sd_movendo', 'sd_sub'])
        self.assertEqual([], res['errors'])
        self.assertEqual(2, res['shortcuts_trashed'])
        self.assertEqual(2, res['folders_trashed'])
        self.assertTrue(self.drive.items['sd_sub']['trashed'])
        self.assertTrue(self.drive.items['sd_movendo']['trashed'])
        self.assertFalse(self.drive.items['other_drive']['trashed'])
        self.assertFalse(self.drive.items['sd_p1']['trashed'])
        self.assertFalse(self.drive.items['sd_p2']['trashed'])

        exec_lists = [
            r for r in self.drive.reads
            if r[0] == 'list' and ("'sd_movendo' in parents" in r[1] or "'sd_sub' in parents" in r[1])
        ]
        self.assertTrue(exec_lists)
        self.assertTrue(all(r[2] == 'other_drive' for r in exec_lists))

        # Ordem de baixo para cima: sd_sub antes de sd_movendo
        trashed_folders = [w[1] for w in self.drive.writes if w[0] == 'trash' and w[2] == FOLDER_MIME]
        self.assertEqual(['sd_sub', 'sd_movendo'], trashed_folders)

    def test_other_shared_drive_cleanup_blocks_no_can_trash_and_live_drive_change(self):
        self.drive.folder('other_drive', 'BancoImagens_Apoio', None, 'other_drive')
        self.drive.folder('sd_movendo', 'Movendo', 'other_drive', 'other_drive')
        self.drive.folder('sd_sub', 'Evento', 'sd_movendo', 'other_drive', can_trash=False)
        self.drive.photo('sd_p1', 'um.jpg', 'sd_sub', md5='e' * 32)

        mig = self.migration.scan('sd_movendo', 'destination', create_shortcuts=True)
        self.migration.execute(mig['id'], ['sd_p1'])

        plan_blocked = self.cleanup.scan('sd_movendo')
        by_id = {f['id']: f for f in plan_blocked['folders']}
        self.assertFalse(by_id['sd_sub']['eligible'])
        self.assertIn('Administrador ou Gerenciador de conteúdo', by_id['sd_sub']['error'])
        self.assertFalse(by_id['sd_movendo']['eligible'])

        # Libera canTrash, faz nova prévia e depois simula mudança de driveId antes de executar
        self.drive.items['sd_sub']['capabilities']['canTrash'] = True
        plan_ok = self.cleanup.scan('sd_movendo')
        self.assertTrue(all(f['eligible'] for f in plan_ok['folders']))
        self.drive.writes.clear()
        self.drive.items['sd_sub']['driveId'] = 'another_drive'
        res = self.cleanup.execute(plan_ok['id'], ['sd_movendo', 'sd_sub'])
        self.assertTrue(res['errors'])
        self.assertIn('mudou de Drive', res['errors'][0])
        self.assertEqual([], self.drive.writes)
        self.assertFalse(self.drive.items['sd_sub']['trashed'])

    def test_folder_with_can_list_children_false_blocked_in_scan_and_live_before_trash(self):
        self.drive.folder('other_drive', 'BancoImagens_Apoio', None, 'other_drive')
        self.drive.folder('sd_movendo', 'Movendo', 'other_drive', 'other_drive', can_list=True, can_trash=True)
        self.drive.folder('sd_hidden', 'AcessoLimitado', 'sd_movendo', 'other_drive', can_list=False, can_trash=True)
        self.drive.photo('sd_secret', 'nao_visivel.jpg', 'sd_hidden', md5='9' * 32)

        # Mesmo que files.list devolva vazio para a pasta sem visibilidade, scan deve bloquear a pasta e seu pai
        real_list = self.drive.list

        def empty_for_hidden(q, **kwargs):
            if "'sd_hidden' in parents" in q:
                return Request(lambda _: {'files': [], 'incompleteSearch': False})
            return real_list(q, **kwargs)

        with patch.object(self.drive, 'list', side_effect=empty_for_hidden):
            plan_blocked = self.cleanup.scan('sd_movendo')
        by_id = {f['id']: f for f in plan_blocked['folders']}
        self.assertFalse(by_id['sd_hidden']['eligible'])
        self.assertIn('canListChildren', by_id['sd_hidden']['error'])
        self.assertFalse(by_id['sd_movendo']['eligible'])

        # Caso B: pasta elegivel na previa perde canListChildren antes da execucao -> bloqueada ao vivo sem ir a Lixeira
        self.drive.folder('sd_empty', 'VaziaAntes', 'sd_movendo', 'other_drive', can_list=True, can_trash=True)
        plan_ok = self.cleanup.scan('sd_empty')
        self.assertTrue(plan_ok['folders'][0]['eligible'])
        self.drive.items['sd_empty']['capabilities']['canListChildren'] = False
        self.drive.writes.clear()
        res = self.cleanup.execute(plan_ok['id'], ['sd_empty'])
        self.assertTrue(res['errors'])
        self.assertIn('canListChildren', res['errors'][0])
        self.assertEqual([], self.drive.writes)
        self.assertFalse(self.drive.items['sd_empty']['trashed'])

    def test_missing_or_changed_archive_drive_config_blocks_cleanup_scan_and_resume(self):
        class PartialCfg(CleanupConfig):
            def __init__(self, bank='bank', archive=None):
                self._bank = bank
                self._archive = archive

            def get(self, key, default=None):
                return {'production_drive_id': self._bank, 'sandbox_drive_id': self._archive}.get(key, default)

        # Sem sandbox_drive_id configurado, SourceFolderCleanup nao pode iniciar (protege _TestesBanco)
        with self.assertRaisesRegex(ValueError, '_TestesBanco'):
            SourceFolderCleanup(self.drive, self.db, PartialCfg(bank='bank', archive=None))

        # Com sandbox_drive_id igual ao production_drive_id tambem bloqueia
        with self.assertRaisesRegex(ValueError, '_TestesBanco'):
            SourceFolderCleanup(self.drive, self.db, PartialCfg(bank='bank', archive='bank'))

        # Retomar revisao salva apos alteracao de sandbox_drive_id tambem bloqueia
        self.drive.folder('other_drive', 'BancoImagens_Apoio', None, 'other_drive')
        self.drive.folder('sd_empty', 'Vazia', 'other_drive', 'other_drive')
        plan = self.cleanup.scan('sd_empty')
        changed_cleanup = SourceFolderCleanup(self.drive, self.db, PartialCfg(bank='bank', archive='archive_changed'))
        with self.assertRaisesRegex(ValueError, '_TestesBanco'):
            changed_cleanup.execute(plan['id'], ['sd_empty'])
        self.assertEqual([], self.drive.writes)
        self.assertFalse(self.drive.items['sd_empty']['trashed'])

    def test_subfolder_moved_outside_approved_origin_between_shortcuts_blocks_second_trash(self):
        self.drive.folder('other_drive', 'BancoImagens_Apoio', None, 'other_drive')
        self.drive.folder('sd_movendo', 'Selecionada', 'other_drive', 'other_drive')
        self.drive.folder('sd_outside', 'ForaDaSelecao', 'other_drive', 'other_drive')
        self.drive.folder('sd_eventos', 'Eventos', 'sd_movendo', 'other_drive')
        self.drive.photo('sd_p1', 'a_primeira.jpg', 'sd_eventos', md5='1' * 32)
        self.drive.photo('sd_p2', 'b_segunda.jpg', 'sd_eventos', md5='2' * 32)

        mig = self.migration.scan('sd_movendo', 'destination', create_shortcuts=True)
        mres = self.migration.execute(mig['id'], ['sd_p1', 'sd_p2'])
        self.assertEqual([], mres['errors'])
        self.drive.writes.clear()

        plan = self.cleanup.scan('sd_movendo', migration_job_id=mig['id'])
        self.assertEqual(2, plan['summary']['eligible_shortcuts'])

        # Durante o envio do primeiro atalho a Lixeira, outro usuario move Eventos para fora de Selecionada
        moved = {'done': False}

        def move_eventos_on_first_trash(fileId, item):
            if item.get('mimeType') == SHORTCUT and not moved['done']:
                moved['done'] = True
                self.drive.items['sd_eventos']['parents'] = ['sd_outside']

        self.drive.before_trash_hook = move_eventos_on_first_trash
        try:
            res = self.cleanup.execute(plan['id'], ['sd_movendo', 'sd_eventos'])
        finally:
            self.drive.before_trash_hook = None

        self.assertTrue(moved['done'])
        self.assertEqual(1, res['shortcuts_trashed'])
        self.assertEqual(0, res['folders_trashed'])
        self.assertTrue(res['errors'])
        self.assertIn('mudou de local', res['errors'][0])

        # Segundo atalho, subpasta, pasta raiz e originais no Banco permanecem ativos
        scs = [v for v in self.drive.items.values() if v.get('mimeType') == SHORTCUT]
        self.assertEqual(1, sum(bool(s['trashed']) for s in scs))
        self.assertEqual(1, sum(not s['trashed'] for s in scs))
        self.assertFalse(self.drive.items['sd_eventos']['trashed'])
        self.assertFalse(self.drive.items['sd_movendo']['trashed'])
        self.assertFalse(self.drive.items['sd_p1']['trashed'])
        self.assertFalse(self.drive.items['sd_p2']['trashed'])

    def test_legacy_shared_drive_plan_without_archive_drive_requires_reanalysis(self):
        import json

        self.drive.folder('other_drive', 'BancoImagens_Apoio', None, 'other_drive')
        self.drive.folder('sd_empty', 'Vazia', 'other_drive', 'other_drive')
        plan = self.cleanup.scan('sd_empty')

        # Simula revisao antiga salva no diario sem o campo archive_drive
        journal = MigrationJournal(self.db)
        try:
            row = journal.conn.execute('SELECT plan FROM cleanup_jobs WHERE id=?', (plan['id'],)).fetchone()
            header = json.loads(row[0])
            header.pop('archive_drive', None)
            with journal.conn:
                journal.conn.execute('UPDATE cleanup_jobs SET plan=? WHERE id=?', (json.dumps(header), plan['id']))
        finally:
            journal.close()

        self.drive.writes.clear()
        with self.assertRaisesRegex(ValueError, '_TestesBanco.*nova análise'):
            self.cleanup.execute(plan['id'], ['sd_empty'])
        self.assertEqual([], self.drive.writes)
        self.assertFalse(self.drive.items['sd_empty']['trashed'])


class SourceFolderCleanupDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from src.ui.source_folder_cleanup_dialog import SourceFolderCleanupDialog
        self.fx = SourceFolderCleanupTests()
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)
        self.patch_cfg = patch('src.ui.source_folder_cleanup_dialog.ConfigManager', return_value=self.fx.cfg)
        self.patch_cfg.start()
        self.addCleanup(self.patch_cfg.stop)
        self.dialog = SourceFolderCleanupDialog(
            indexer=SimpleNamespace(db_name=self.fx.db),
            drive_service=self.fx.drive,
        )
        self.addCleanup(self.close)

    def close(self):
        self.dialog.close()
        self.dialog.deleteLater()
        self.app.processEvents()

    def test_preview_tree_selection_and_confirmation_guards(self):
        from PyQt6.QtCore import Qt

        mig = self.fx.migrate_all()
        plan = self.fx.cleanup.scan('source', migration_job_id=mig['id'])
        self.dialog._load_migration_jobs()
        self.dialog._set_plan(plan)

        # Exige confirmação explícita antes de habilitar execução
        self.assertEqual({'source', 'nested'}, self.dialog.selected)
        self.assertFalse(self.dialog.execute.isEnabled())
        self.dialog.confirm_abandon.setChecked(True)
        self.assertTrue(self.dialog.execute.isEnabled())

        # Desmarcar subpasta desmarca automaticamente a pasta pai
        nested_item = self.dialog.table.item(1, 0)
        nested_item.setCheckState(Qt.CheckState.Unchecked)
        self.assertEqual(set(), self.dialog.selected)
        self.assertFalse(self.dialog.execute.isEnabled())

        # Marcar pasta pai marca automaticamente a subpasta
        source_item = self.dialog.table.item(0, 0)
        source_item.setCheckState(Qt.CheckState.Checked)
        self.assertEqual({'source', 'nested'}, self.dialog.selected)
        self.assertTrue(self.dialog.execute.isEnabled())

        # Alterar escopo ou opção de atalhos externos exige nova análise
        self.dialog.include_external.setChecked(True)
        self.assertFalse(self.dialog.execute.isEnabled())
        self.dialog.include_external.setChecked(False)
        self.assertTrue(self.dialog.execute.isEnabled())
        self.dialog.source.setText('outra-pasta')
        self.assertFalse(self.dialog.execute.isEnabled())

    def test_blocked_folder_not_checkable_and_history_resume_works(self):
        from PyQt6.QtCore import Qt

        self.fx.drive.folder('blocked_sub', 'ComReal', 'source', None)
        self.fx.drive.photo('real_stay', 'fica.jpg', 'blocked_sub', md5='8' * 32)
        mig = self.fx.migration.scan('source', 'destination')
        self.fx.migration.execute(mig['id'], ['photo', 'child'])
        plan = self.fx.cleanup.scan('source')

        self.dialog._set_plan(plan)
        self.assertEqual({'nested'}, self.dialog.selected)

        flags_by_id = {}
        for row in range(self.dialog.table.rowCount()):
            it = self.dialog.table.item(row, 0)
            flags_by_id[it.data(Qt.ItemDataRole.UserRole)] = it.flags()
        self.assertFalse(flags_by_id['source'] & Qt.ItemFlag.ItemIsUserCheckable)
        self.assertFalse(flags_by_id['blocked_sub'] & Qt.ItemFlag.ItemIsUserCheckable)
        self.assertTrue(flags_by_id['nested'] & Qt.ItemFlag.ItemIsUserCheckable)

        # Executa limpeza da subpasta elegível e testa reabertura via histórico
        self.fx.cleanup.execute(plan['id'], ['nested'])
        self.dialog._histories()
        self.dialog._resume()
        self.assertEqual(plan['id'], self.dialog.plan['id'])
        self.assertEqual(set(), self.dialog.selected)
        by_id = {f['id']: f for f in self.dialog.plan['folders']}
        self.assertEqual('completed', by_id['nested']['state'])

    def test_migration_dialog_exposes_separate_cleanup_button(self):
        from src.ui.shortcut_migration_dialog import ShortcutMigrationDialog
        with patch('src.ui.shortcut_migration_dialog.ConfigManager', return_value=self.fx.cfg):
            mig_dlg = ShortcutMigrationDialog(
                indexer=SimpleNamespace(db_name=self.fx.db),
                drive_service=self.fx.drive,
            )
            try:
                self.assertTrue(mig_dlg.cleanup_button.isEnabled())
                mig_dlg.busy = True
                mig_dlg._buttons()
                self.assertFalse(mig_dlg.cleanup_button.isEnabled())
            finally:
                mig_dlg.busy = False
                mig_dlg.close()
                mig_dlg.deleteLater()
                self.app.processEvents()


if __name__ == '__main__':
    unittest.main()
