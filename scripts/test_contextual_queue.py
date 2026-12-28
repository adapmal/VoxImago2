"""Fila contextual: somente arquivos descartáveis e nuvem simulada."""
import copy
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, Mock

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from src.utils.staging_schema import StagingItem
from src.services.contextual_queue import ContextStore, QueueCatalog, ContextEngine, QueueCloud, norm, queue_conflict


class Config:
    def __init__(self, root):
        self.root = str(root)
    def is_read_only(self):
        return False
    def is_sandbox(self):
        return False
    def get(self, key, default=None):
        return [self.root] if key == 'scan_paths' else default


class Cloud:
    def __init__(self):
        self.files = {}
        self.writes = []
        self.offline = False
        self.fail_after_write = False
    def bind(self, item, catalog, saved_id=''):
        if self.offline:
            raise ValueError('offline')
        found = [r for r in self.files.values() if (r['id'] == saved_id if saved_id else norm(r['path']) == norm(item.path))]
        if len(found) != 1 or norm(found[0]['path']) != norm(item.path):
            raise ValueError('identidade não confirmada')
        return copy.deepcopy(found[0])
    def folder(self, path):
        if self.offline:
            raise ValueError('offline')
        return norm(path)
    def children(self, parent, name=None):
        return [r for r in self.files.values() if norm(os.path.dirname(r['path'])) == parent
                and (name is None or os.path.basename(r['path']).casefold() == name.casefold()) and not r.get('trashed')]
    def set_description(self, remote, text):
        self.writes.append((remote['id'], text))
        self.files[remote['id']]['description'] = text
        if self.fail_after_write:
            raise TimeoutError('resposta perdida')
    def confirm(self, payload):
        if self.offline:
            raise ValueError('offline')
        if payload['action'] == 'create_folder':
            found = [r for r in self.files.values() if norm(r['path']) == norm(payload['new_path'])]
            return bool(found), found[0]['id'] if found else ''
        remote = self.files[payload['drive_id']]
        if payload['action'] in ('set_description', 'add_tags', 'remove_tags'):
            return remote.get('description') == payload['description'], remote['id']
        if payload['action'] == 'delete':
            return bool(remote.get('trashed')), remote['id']
        return norm(remote['path']) == norm(payload['new_path']), remote['id']


class ContextTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / 'Banco'
        self.root.mkdir()
        self.destination = self.root / 'Destino'
        self.destination.mkdir()
        self.cfg, self.cloud = Config(self.root), Cloud()
        self.db = self.base / 'catalog.db'
        with sqlite3.connect(self.db) as conn:
            conn.execute('CREATE TABLE files(file_id TEXT PRIMARY KEY,name TEXT,path TEXT,source TEXT,description TEXT,parentId TEXT,mimeType TEXT,webContentLink TEXT,size INTEGER,thumbnailRotation INTEGER,thumbnailPath TEXT)')
            conn.execute('CREATE TABLE search_index(name TEXT,description TEXT,normalized_name TEXT,normalized_description TEXT,file_id TEXT,source TEXT)')
        conn.close()
        self.store = ContextStore(self.base / 'queue.db', self.base / 'absent.json')
        self.store.initialize()
        self.catalog = QueueCatalog(self.db)
        self.addCleanup(self.catalog.close)
        self.photo = self.add_file('foto.jpg', 'drive-photo')

    def add_file(self, relative, fid):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'test-media')
        with self.catalog.conn:
            self.catalog.conn.execute('INSERT INTO files VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                (norm(str(path)), path.name, norm(str(path)), 'local', 'Brasil', norm(str(path.parent)), 'image/jpeg', '', 10, 90, 'cache.jpg'))
        self.cloud.files[fid] = dict(id=fid, path=str(path), name=path.name, description='Brasil', size='10')
        return str(path)

    def item(self, action, new='', path=None):
        path = path or self.photo
        old = 'Brasil' if action in ('set_description', 'add_tags', 'remove_tags') else path if action == 'move' else os.path.basename(path)
        return StagingItem(norm(path), os.path.basename(path), path, action, old, new)

    def save(self, *items):
        self.store.save([i.to_dict() for i in items])

    def run_items(self, *items, check=False):
        engine = ContextEngine(self.store, self.catalog, self.cloud, self.cfg)
        return engine.run([i.operation_id for i in items], check_only=check)

    def rows(self):
        return {r['operation_id']: r for r in self.store.load()}

    def test_rename_rebases_move_and_tags_but_waits_for_cloud(self):
        rename = self.item('rename', 'nova.jpg')
        move = self.item('move', str(self.destination / 'foto.jpg'))
        tags = self.item('add_tags', 'Nova')
        self.save(move, tags, rename)
        result = self.run_items(rename)
        new = str(self.root / 'nova.jpg')
        self.assertTrue(os.path.exists(new))
        self.assertFalse(os.path.exists(self.photo))
        self.assertEqual(1, result['waiting'])
        rows = self.rows()
        self.assertEqual(new, rows[tags.operation_id]['path'])
        self.assertEqual(str(self.destination / 'nova.jpg'), rows[move.operation_id]['new_value'])
        self.assertEqual(rows[rename.operation_id]['asset_id'], rows[tags.operation_id]['asset_id'])
        self.run_items(tags, move)
        self.assertEqual([], self.cloud.writes)
        self.assertFalse((self.destination / 'nova.jpg').exists())
        self.cloud.files['drive-photo']['path'] = new
        self.run_items(check=True)
        self.assertNotIn(rename.operation_id, self.rows())
        self.run_items(tags)
        self.assertEqual([('drive-photo', 'Brasil, Nova')], self.cloud.writes)
        self.run_items(move)
        self.assertTrue((self.destination / 'nova.jpg').exists())
        row = self.catalog.find(str(self.destination / 'nova.jpg'))
        self.assertEqual(90, row['thumbnailRotation'])
        self.assertEqual('cache.jpg', row['thumbnailPath'])

    def test_move_blocks_same_hash_different_name_in_destination(self):
        self.add_file('Destino/outra.jpg', 'other')
        self.cloud.files['drive-photo']['md5Checksum'] = 'a' * 32
        self.cloud.files['other']['md5Checksum'] = 'a' * 32
        move = self.item('move', str(self.destination / 'foto.jpg'))
        self.save(move)
        result = self.run_items(move)
        self.assertTrue(os.path.exists(self.photo))
        self.assertFalse((self.destination / 'foto.jpg').exists())
        self.assertEqual('blocked', self.rows()[move.operation_id]['execution_state'])

    def test_move_rechecks_destination_after_prepare(self):
        move = self.item('move', str(self.destination / 'foto.jpg'))
        engine = ContextEngine(self.store, self.catalog, self.cloud, self.cfg)
        payload = engine.prepare(move)
        self.cloud.files['new'] = dict(id='new', path=str(self.destination / 'foto.jpg'), name='foto.jpg')
        with self.assertRaises(ValueError):
            engine.apply_local(move, payload)
        self.assertTrue(os.path.exists(self.photo))

    def test_move_then_rename_tracks_current_directory(self):
        move = self.item('move', str(self.destination / 'foto.jpg'))
        rename = self.item('rename', 'final.jpg')
        self.save(move, rename)
        self.run_items(move)
        self.cloud.files['drive-photo']['path'] = str(self.destination / 'foto.jpg')
        self.run_items(check=True)
        self.run_items(rename)
        self.assertTrue((self.destination / 'final.jpg').exists())

    def test_waiting_rename_is_not_repeated_after_restart(self):
        rename = self.item('rename', 'nova.jpg')
        self.save(rename)
        self.run_items(rename)
        with patch('os.rename', side_effect=AssertionError('must not replay')):
            self.run_items(rename)
            self.cloud.files['drive-photo']['path'] = str(self.root / 'nova.jpg')
            self.run_items(check=True)
        self.assertEqual([], self.store.load())

    def test_unknown_move_response_reconciles_by_file_identity(self):
        rename = self.item('rename', 'nova.jpg')
        self.save(rename)
        original = os.rename
        def lost_response(src, dst):
            original(src, dst)
            raise TimeoutError('local result lost')
        with patch('os.rename', side_effect=lost_response):
            self.run_items(rename)
        self.assertEqual('applying', self.store.operation(rename.operation_id)['state'])
        self.cloud.files['drive-photo']['path'] = str(self.root / 'nova.jpg')
        with patch('os.rename', side_effect=AssertionError('must not replay')):
            self.run_items(check=True)
        self.assertEqual([], self.store.load())

    def test_unproven_local_failure_blocks_replay(self):
        rename = self.item('rename', 'nova.jpg')
        self.save(rename)
        with patch('os.rename', side_effect=PermissionError('locked')):
            self.run_items(rename)
        with patch('os.rename', side_effect=AssertionError('must not replay')):
            self.run_items(rename)
        self.assertTrue(os.path.exists(self.photo))
        self.assertEqual('applying', self.store.operation(rename.operation_id)['state'])

    def test_tags_read_cloud_live_and_preserve_other_users_tags(self):
        add = self.item('add_tags', 'Nova')
        self.save(add)
        self.cloud.files['drive-photo']['description'] = 'Brasil, Outra pessoa'
        self.run_items(add)
        self.assertEqual('Brasil, Outra pessoa, Nova', self.cloud.files['drive-photo']['description'])

    def test_replace_description_conflict_does_not_overwrite(self):
        replace = self.item('set_description', 'Substituir')
        self.save(replace)
        self.cloud.files['drive-photo']['description'] = 'Alterada externamente'
        self.run_items(replace)
        self.assertEqual([], self.cloud.writes)
        self.assertEqual('blocked', self.store.operation(replace.operation_id)['state'])

    def test_replace_description_tolerates_trailing_spaces_only(self):
        # Espaços finais no Drive ('Brasil ' ou 'Brasil  ') equivalem a old_value='Brasil'
        for live_desc, old_desc, new_desc in (
            ('Brasil ', 'Brasil', 'Brasil, Pará'),
            ('Brasil  ', 'Brasil', 'Brasil, Pará'),
            ('Brasil', 'Brasil ', 'Brasil, Pará'),
            ('Brasil ', 'Brasil', 'Brasil'),
        ):
            with self.subTest(live=live_desc, old=old_desc, new=new_desc):
                self.cloud.writes.clear()
                self.cloud.files['drive-photo']['description'] = live_desc
                replace = StagingItem(
                    norm(self.photo), os.path.basename(self.photo), self.photo,
                    'set_description', old_desc, new_desc,
                )
                self.save(replace)
                res = self.run_items(replace)
                self.assertEqual(1, res['completed'])
                self.assertEqual([('drive-photo', new_desc)], self.cloud.writes)
                self.assertEqual(new_desc, self.cloud.files['drive-photo']['description'])

        # Espaço inicial, tabulação e quebra de linha CONTINUAM bloqueados!
        for live_blocked in (' Brasil', 'Brasil\t', 'Brasil\n'):
            with self.subTest(blocked_live=live_blocked):
                self.cloud.writes.clear()
                self.cloud.files['drive-photo']['description'] = live_blocked
                replace = self.item('set_description', 'Brasil, Pará')
                self.save(replace)
                self.run_items(replace)
                self.assertEqual([], self.cloud.writes)
                self.assertEqual('blocked', self.store.operation(replace.operation_id)['state'])

    def test_tag_timeout_readback_never_resends(self):
        add = self.item('add_tags', 'Nova')
        self.save(add)
        self.cloud.fail_after_write = True
        self.run_items(add)
        self.run_items(check=True)
        self.assertEqual(1, len(self.cloud.writes))
        self.assertEqual([], self.store.load())

    def test_unselected_folder_dependency_blocks_move(self):
        target = str(self.root / 'Pendente')
        mkdir = self.item('create_folder', target, target)
        move = self.item('move', os.path.join(target, 'foto.jpg'))
        self.save(mkdir, move)
        self.run_items(move)
        self.assertFalse(os.path.exists(target))
        self.assertTrue(os.path.exists(self.photo))
        self.run_items(mkdir)
        self.assertTrue(os.path.isdir(target))
        self.assertEqual('waiting_cloud', self.store.operation(mkdir.operation_id)['state'])
        self.run_items(move)
        self.assertTrue(os.path.exists(self.photo))
        self.assertEqual('blocked', self.store.operation(move.operation_id)['state'])

    def test_joint_approval_waits_for_confirmed_folder_across_restart(self):
        target = str(self.root / 'Pendente')
        mkdir = self.item('create_folder', target, target)
        dest = os.path.join(target, 'foto.jpg')
        move = self.item('move', dest)
        unrelated = self.item('add_tags', 'Nunca aprovada')
        self.save(move, unrelated, mkdir)
        self.run_items(move, mkdir)
        self.assertEqual('waiting_folder', self.rows()[move.operation_id]['execution_state'])
        self.run_items(check=True)
        self.assertTrue(os.path.exists(self.photo))
        self.cloud.files['folder'] = dict(id=norm(target), path=target, name='Pendente')
        self.run_items(check=True)
        self.assertTrue(os.path.isfile(dest))
        self.assertEqual('waiting_cloud', self.rows()[move.operation_id]['execution_state'])
        self.cloud.files['drive-photo']['path'] = dest
        with patch('os.rename', side_effect=AssertionError('Não repetir movimento aplicado')):
            self.run_items(check=True)
        self.assertEqual([unrelated.operation_id], list(self.rows()))
        self.assertEqual([], self.cloud.writes)

    def test_approved_move_rechecks_conflicts_after_folder_confirmation(self):
        target = str(self.root / 'Pendente')
        mkdir = self.item('create_folder', target, target)
        move = self.item('move', os.path.join(target, 'foto.jpg'))
        self.save(mkdir, move)
        self.run_items(mkdir, move)
        self.cloud.files['folder'] = dict(id=norm(target), path=target, name='Pendente')
        self.cloud.files['conflict'] = dict(id='other', path=move.new_value, name='foto.jpg')
        self.run_items(check=True)
        self.assertTrue(os.path.isfile(self.photo))
        self.assertEqual('blocked', self.rows()[move.operation_id]['execution_state'])
        self.assertIn('ocupado', self.rows()[move.operation_id]['execution_message'])

    def test_joint_approval_still_blocks_active_op_on_file_or_child_and_allows_nested_folders(self):
        # A) Operação ativa (applying) no próprio arquivo continua bloqueando aprovação conjunta
        tags = self.item('add_tags', 'TagAtiva')
        target = str(self.root / 'NovaPasta')
        mkdir = self.item('create_folder', target, target)
        move = self.item('move', os.path.join(target, 'foto.jpg'))
        self.save(tags, mkdir, move)
        self.cloud.fail_after_write = True
        self.run_items(tags)
        self.cloud.fail_after_write = False
        self.assertEqual('applying', self.store.operation(tags.operation_id)['state'])
        self.run_items(mkdir, move)
        self.assertEqual('blocked', self.store.operation(move.operation_id)['state'])
        self.assertIn('outra ação', self.store.operation(move.operation_id)['message'])

        # B) Filho ativo (waiting_cloud) dentro de pasta movida também bloqueia aprovação conjunta
        orig_dir = self.root / 'PastaOrig'
        orig_dir.mkdir()
        sub = orig_dir / 'sub.jpg'
        sub.write_bytes(b'sub-bytes')
        self.cloud.files['d_orig'] = dict(id='d_orig', path=str(orig_dir), name='PastaOrig',
                                          mimeType='application/vnd.google-apps.folder')
        self.cloud.files['d_sub'] = dict(id='d_sub', path=str(sub), name='sub.jpg',
                                         size=str(sub.stat().st_size), md5Checksum='submd5', description='')
        ren_child = self.item('rename', 'sub_ren.jpg', str(sub))
        target2 = str(self.root / 'PastaDest')
        mkdir2 = self.item('create_folder', target2, target2)
        mv_dir = self.item('move', os.path.join(target2, 'PastaOrig'), str(orig_dir))
        self.store.save(list(self.rows().values()) + [ren_child.to_dict(), mkdir2.to_dict(), mv_dir.to_dict()])
        self.run_items(ren_child)
        self.assertEqual('waiting_cloud', self.store.operation(ren_child.operation_id)['state'])
        self.run_items(mkdir2, mv_dir)
        self.assertEqual('blocked', self.store.operation(mv_dir.operation_id)['state'])
        self.assertIn('outra ação', self.store.operation(mv_dir.operation_id)['message'])

        # C) Cadeia de pastas pendentes aninhadas (Pai -> Filha -> foto2.jpg) continua funcionando
        photo2 = self.root / 'foto2.jpg'
        photo2.write_bytes(b'photo2-bytes')
        self.cloud.files['drive-photo2'] = dict(id='drive-photo2', path=str(photo2), name='foto2.jpg',
                                                size=str(photo2.stat().st_size), md5Checksum='p2md5', description='Brasil')
        pai = str(self.root / 'Pai')
        filha = str(self.root / 'Pai' / 'Filha')
        dst2 = os.path.join(filha, 'foto2.jpg')
        m1 = self.item('create_folder', pai, pai)
        m2 = self.item('create_folder', filha, filha)
        mv2 = self.item('move', dst2, str(photo2))
        self.store.save(list(self.rows().values()) + [mv2.to_dict(), m2.to_dict(), m1.to_dict()])
        self.run_items(m1, m2, mv2)
        self.assertEqual('waiting_cloud', self.store.operation(m1.operation_id)['state'])
        self.assertEqual('waiting_folder', self.store.operation(m2.operation_id)['state'])
        self.assertEqual('waiting_folder', self.store.operation(mv2.operation_id)['state'])
        self.cloud.files['f_pai'] = dict(id=norm(pai), path=pai, name='Pai')
        self.run_items(check=True)
        self.assertEqual('completed', self.store.operation(m1.operation_id)['state'])
        self.assertEqual('waiting_cloud', self.store.operation(m2.operation_id)['state'])
        self.assertEqual('waiting_folder', self.store.operation(mv2.operation_id)['state'])
        self.cloud.files['f_filha'] = dict(id=norm(filha), path=filha, name='Filha')
        self.run_items(check=True)
        self.assertEqual('completed', self.store.operation(m2.operation_id)['state'])
        self.assertEqual('waiting_cloud', self.store.operation(mv2.operation_id)['state'])
        self.assertTrue(os.path.isfile(dst2))

    def test_waiting_folder_can_be_removed_released_and_survives_transient_timeout(self):
        # A) Remover da fila item em waiting_folder é permitido e marca cancelled no diário
        target_a = str(self.root / 'PastaA')
        m_a = self.item('create_folder', target_a, target_a)
        mv_a = self.item('move', os.path.join(target_a, 'foto.jpg'))
        self.save(m_a, mv_a)
        self.run_items(m_a, mv_a)
        self.assertEqual('waiting_folder', self.store.operation(mv_a.operation_id)['state'])
        # Edição/sobrescrita in-place de item em waiting_folder é bloqueada
        tampered = dict(self.rows()[mv_a.operation_id])
        tampered['execution_state'] = 'pending'
        tampered['execution_message'] = ''
        with self.assertRaisesRegex(ValueError, 'aguardando pasta'):
            self.store.save([self.rows()[m_a.operation_id], tampered])
        self.assertEqual('waiting_folder', self.store.operation(mv_a.operation_id)['state'])
        # Remoção explícita da fila continua permitida e marca cancelled
        self.store.save([self.rows()[m_a.operation_id]])
        self.assertEqual('cancelled', self.store.operation(mv_a.operation_id)['state'])
        self.assertNotIn(mv_a.operation_id, self.store.operations(active_only=True))

        # B) release_unapplied cancela espera sem efeito e devolve item para pending
        target_b = str(self.root / 'PastaB')
        m_b = self.item('create_folder', target_b, target_b)
        mv_b = self.item('move', os.path.join(target_b, 'foto.jpg'))
        self.store.save([self.rows()[m_a.operation_id], m_b.to_dict(), mv_b.to_dict()])
        self.run_items(m_b, mv_b)
        self.assertEqual('waiting_folder', self.store.operation(mv_b.operation_id)['state'])
        rel = ContextEngine(self.store, self.catalog, self.cloud, self.cfg).release_unapplied([mv_b.operation_id])
        self.assertEqual(1, rel['released'])
        self.assertEqual('pending', self.store.operation(mv_b.operation_id)['state'])

        # C) Erro transitório de rede ao retomar após pasta confirmar mantém waiting_folder
        target_c = str(self.root / 'PastaC')
        dst_c = os.path.join(target_c, 'foto.jpg')
        m_c = self.item('create_folder', target_c, target_c)
        mv_c = self.item('move', dst_c)
        self.store.save([self.rows()[m_a.operation_id], self.rows()[m_b.operation_id], m_c.to_dict(), mv_c.to_dict()])
        self.run_items(m_c, mv_c)
        self.cloud.files['f_c'] = dict(id=norm(target_c), path=target_c, name='PastaC')
        with patch.object(self.cloud, 'bind', side_effect=TimeoutError('Rede instável')):
            self.run_items(check=True)
        self.assertEqual('completed', self.store.operation(m_c.operation_id)['state'])
        self.assertEqual('waiting_folder', self.store.operation(mv_c.operation_id)['state'])
        self.assertTrue(os.path.isfile(self.photo))
        # Na tentativa seguinte com rede estável, o movimento conclui automaticamente
        self.run_items(check=True)
        self.assertEqual('waiting_cloud', self.store.operation(mv_c.operation_id)['state'])
        self.assertTrue(os.path.isfile(dst_c))

        # D) create_folder legado sem new_value usa item.path no fallback de aprovação conjunta
        pai_d = str(self.root / 'PaiD')
        filha_d = os.path.join(pai_d, 'FilhaD')
        m_d1 = self.item('create_folder', pai_d, pai_d)
        m_d2 = StagingItem(norm(filha_d), 'FilhaD', filha_d, 'create_folder', '', '')
        self.store.save(list(self.rows().values()) + [m_d1.to_dict(), m_d2.to_dict()])
        self.run_items(m_d1, m_d2)
        self.assertEqual('waiting_cloud', self.store.operation(m_d1.operation_id)['state'])
        self.assertEqual('waiting_folder', self.store.operation(m_d2.operation_id)['state'])
        self.cloud.files['f_paid'] = dict(id=norm(pai_d), path=pai_d, name='PaiD')
        self.run_items(check=True)
        self.assertEqual('completed', self.store.operation(m_d1.operation_id)['state'])
        self.assertEqual('waiting_cloud', self.store.operation(m_d2.operation_id)['state'])
        self.assertTrue(os.path.isdir(filha_d))

    def test_conflicting_delete_keeps_other_intentions(self):
        tags, delete = self.item('add_tags', 'Nova'), self.item('delete')
        self.save(tags, delete)
        self.run_items(delete, tags)
        self.assertTrue(os.path.exists(self.photo))
        self.assertEqual(2, len(self.store.load()))
        self.assertEqual([], self.cloud.writes)

    def test_collision_does_not_apply_unapproved_suffix(self):
        rename = self.item('rename', 'occupied.jpg')
        (self.root / 'occupied.jpg').write_bytes(b'other')
        self.save(rename)
        self.run_items(rename)
        self.assertTrue(os.path.exists(self.photo))
        self.assertFalse((self.root / 'occupied_1.jpg').exists())

    def test_cloud_offline_does_not_change_files(self):
        rename = self.item('rename', 'nova.jpg')
        self.save(rename)
        self.cloud.offline = True
        self.run_items(rename)
        self.assertTrue(os.path.exists(self.photo))
        self.assertEqual('blocked', self.store.operation(rename.operation_id)['state'])

    def test_cannot_discard_or_restore_over_applied_operation(self):
        rename = self.item('rename', 'nova.jpg')
        self.save(rename)
        self.store.autosave()
        self.run_items(rename)
        with self.assertRaises(ValueError):
            self.store.save([])
        with self.assertRaises(ValueError):
            self.store.restore(next(self.store.backup_dir.glob('*.json')))

    def test_unchanged_poll_does_not_grow_journal(self):
        rename = self.item('rename', 'nova.jpg')
        self.save(rename)
        self.run_items(rename)
        with self.store.connect() as conn:
            before = conn.execute('SELECT COUNT(*) FROM context_events').fetchone()[0]
        self.run_items(check=True)
        with self.store.connect() as conn:
            after = conn.execute('SELECT COUNT(*) FROM context_events').fetchone()[0]
        self.assertEqual(before, after)

    def test_check_only_never_executes_pending_operations(self):
        rename = self.item('rename', 'nova.jpg')
        self.save(rename)
        self.run_items(check=True)
        self.assertTrue(os.path.exists(self.photo))
        self.assertIsNone(self.store.operation(rename.operation_id))

    def test_no_media_open_when_moving(self):
        rename = self.item('rename', 'nova.jpg')
        self.save(rename)
        with patch('builtins.open', side_effect=AssertionError('No hydration')):
            self.run_items(rename)
        self.assertTrue((self.root / 'nova.jpg').exists())

    def test_parent_move_rebases_child_operations_and_catalog(self):
        child = self.add_file('Album/child.jpg', 'drive-child')
        album = str(self.root / 'Album')
        self.cloud.files['drive-album'] = dict(id='drive-album', path=album, name='Album')
        move = self.item('move', str(self.destination / 'Album'), album)
        tags = self.item('add_tags', 'Nova', child)
        self.save(move, tags)
        self.run_items(move)
        new_child = str(self.destination / 'Album' / 'child.jpg')
        self.assertEqual(new_child, self.rows()[tags.operation_id]['path'])
        self.assertIsNotNone(self.catalog.find(new_child))
        self.run_items(tags)
        self.assertEqual([], self.cloud.writes)

    def test_parent_move_waits_for_active_child_rename(self):
        child = self.add_file('Album/child.jpg', 'drive-child')
        album = str(self.root / 'Album')
        self.cloud.files['drive-album'] = dict(id='drive-album', path=album, name='Album')
        rename = self.item('rename', 'new.jpg', child)
        move = self.item('move', str(self.destination / 'Album'), album)
        self.save(rename, move)
        self.run_items(rename)
        self.run_items(move)
        self.assertTrue(os.path.isdir(album))
        self.assertFalse((self.destination / 'Album').exists())
        self.assertEqual('blocked', self.store.operation(move.operation_id)['state'])

    def test_legacy_unknown_execution_is_never_replayed(self):
        rename = self.item('rename', 'nova.jpg')
        self.save(rename)
        self.store.begin_execution(rename.operation_id)
        self.run_items(rename)
        self.assertTrue(os.path.exists(self.photo))

    def test_imported_active_operation_without_journal_cannot_be_replayed(self):
        rename = self.item('rename', 'nova.jpg')
        rename.execution_state = 'waiting_cloud'
        self.save(rename)
        self.run_items(rename)
        self.run_items(rename)
        self.run_items(check=True)
        self.assertTrue(os.path.exists(self.photo))
        self.assertEqual('uncertain', self.store.operation(rename.operation_id)['state'])

    def test_batch_tags_from_virtual_destination_preserve_physical_source(self):
        from src.services.batch_tags import prepare_batch
        move = self.item('move', str(self.destination / 'foto.jpg'))
        selected = dict(file_id=norm(self.photo), name='foto.jpg', path=move.new_value,
                        physical_path=self.photo)
        rows = prepare_batch(self.db, [selected], [move.to_dict()], ['Nova'], set(), lambda: False, lambda *a: None)
        tags = next(StagingItem.from_dict(row) for row in rows if row['action_type'] == 'set_description')
        self.assertEqual(self.photo, tags.path)
        self.save(move, tags)
        self.run_items(tags)
        self.assertEqual([('drive-photo', 'Brasil, Nova')], self.cloud.writes)

    def real_cloud_with_fake_api(self, rows, remote):
        cloud = QueueCloud.__new__(QueueCloud)
        cloud.drive_id = 'bank'
        cloud.roots = [str(self.root)]
        cloud.service = Mock()
        cloud.service.files.return_value.list.return_value.execute.return_value = dict(files=rows)
        cloud.service.drives.return_value.get.return_value.execute.return_value = dict(id='bank', name='Banco')
        cloud.api = Mock()
        cloud.api.get.side_effect = lambda fid: dict(id='bank', name='Drive') if fid == 'bank' else dict(remote)
        return cloud

    def test_drive_folder_uses_shared_drive_name_not_generic_file_root_name(self):
        from src.services.hash_deduplicator import FOLDER_MIME
        dest_folder = dict(id='dest-folder', name='Destino', mimeType=FOLDER_MIME)
        cloud = self.real_cloud_with_fake_api([dest_folder], {})
        self.assertEqual('dest-folder', cloud.folder(str(self.destination)))
        cloud.service.drives.return_value.get.assert_called_with(driveId='bank')
        cloud.api.get.assert_not_called()

        cloud.service.drives.return_value.get.return_value.execute.return_value = dict(id='bank', name='OutroBanco')
        with self.assertRaises(ValueError):
            cloud.folder(str(self.root))

    def test_drive_binding_accepts_normalized_windows_case_without_lossy_matching(self):
        remote = dict(id='drive-photo', name='FOTO.JPG', parents=['bank'], size='10', driveId='bank')
        cloud = self.real_cloud_with_fake_api([remote], remote)
        item = self.item('add_tags', 'Nova', norm(self.photo))
        self.assertEqual('drive-photo', cloud.bind(item, self.catalog)['id'])
        cloud.service.files.return_value.list.return_value.execute.return_value = dict(files=[dict(remote, name='FÓTO.JPG')])
        with self.assertRaises(ValueError):
            cloud.bind(item, self.catalog)

    def test_drive_duplicate_case_variants_block_even_with_saved_id(self):
        remote = dict(id='drive-photo', name='foto.jpg', parents=['bank'], size='10', driveId='bank')
        cloud = self.real_cloud_with_fake_api([remote, dict(remote, id='another', name='FOTO.JPG')], remote)
        with self.assertRaises(ValueError):
            cloud.bind(self.item('add_tags', 'Nova'), self.catalog, 'drive-photo')

    def test_drive_children_paginate_and_reject_incomplete_search(self):
        cloud = self.real_cloud_with_fake_api([], {})
        execute = cloud.service.files.return_value.list.return_value.execute
        execute.side_effect = [dict(files=[dict(id='one', name='FOTO.JPG')], nextPageToken='next'),
                               dict(files=[dict(id='two', name='foto.jpg')])]
        self.assertEqual(2, len(cloud.children('bank', 'foto.jpg')))
        execute.side_effect = [dict(files=[], incompleteSearch=True)]
        with self.assertRaises(ValueError):
            cloud.children('bank', 'foto.jpg')

    def test_explicit_release_verifies_original_and_allows_new_approval(self):
        rename = self.item('rename', 'nova.jpg')
        self.save(rename)
        with patch('os.rename', side_effect=PermissionError('locked')):
            self.run_items(rename)
        engine = ContextEngine(self.store, self.catalog, self.cloud, self.cfg)
        result = engine.release_unapplied([rename.operation_id])
        self.assertEqual(1, result['released'])
        self.assertTrue(os.path.exists(self.photo))
        self.run_items(rename)
        self.assertTrue((self.root / 'nova.jpg').exists())

    def test_explicit_release_cannot_reset_applied_or_changed_file(self):
        rename = self.item('rename', 'nova.jpg')
        self.save(rename)
        self.run_items(rename)
        engine = ContextEngine(self.store, self.catalog, self.cloud, self.cfg)
        self.assertEqual(0, engine.release_unapplied([rename.operation_id])['released'])
        self.assertEqual('waiting_cloud', self.store.operation(rename.operation_id)['state'])

    def test_folder_creation_failure_never_recreates_without_explicit_review(self):
        target = str(self.root / 'Pendente')
        mkdir = self.item('create_folder', target, target)
        self.save(mkdir)
        original = os.mkdir
        def lost(path, *args, **kwargs):
            original(path, *args, **kwargs)
            raise TimeoutError('created but no return')
        with patch('os.mkdir', side_effect=lost):
            self.run_items(mkdir)
        with patch('os.mkdir', side_effect=AssertionError('must not repeat')):
            self.run_items(check=True)
        engine = ContextEngine(self.store, self.catalog, self.cloud, self.cfg)
        self.assertEqual(0, engine.release_unapplied([mkdir.operation_id])['released'])

    def test_delete_waits_for_trash_confirmation_not_404(self):
        delete = self.item('delete')
        self.save(delete)
        def fake_recycle(path):
            os.rename(path, str(self.base / 'temporary-trash'))
            return True
        with patch('src.utils.utils.send_to_recycle_bin', side_effect=fake_recycle):
            self.run_items(delete)
        self.assertEqual('waiting_cloud', self.store.operation(delete.operation_id)['state'])
        self.assertIsNone(self.catalog.find(self.photo))
        self.cloud.files['drive-photo']['trashed'] = True
        self.run_items(check=True)
        self.assertEqual([], self.store.load())

    def test_explicit_review_recognizes_interrupted_creation_once_confirmed(self):
        target = str(self.root / 'Pendente')
        mkdir = self.item('create_folder', target, target)
        self.save(mkdir)
        original = os.mkdir
        def lost(path):
            original(path)
            raise TimeoutError('created but no response')
        with patch('os.mkdir', side_effect=lost):
            self.run_items(mkdir)
        self.cloud.files['created-folder'] = dict(id='created-folder', path=target)
        with patch('os.mkdir', side_effect=AssertionError('must not repeat')):
            result = ContextEngine(self.store, self.catalog, self.cloud, self.cfg).release_unapplied([mkdir.operation_id])
        self.assertEqual(1, result['completed'])
        self.assertEqual([], self.store.load())

    def test_explicit_review_recognizes_interrupted_delete_once_trashed(self):
        delete = self.item('delete')
        self.save(delete)
        def lost(path):
            os.rename(path, str(self.base / 'temporary-trash'))
            raise TimeoutError('recycled but no response')
        with patch('src.utils.utils.send_to_recycle_bin', side_effect=lost):
            self.run_items(delete)
        self.cloud.files['drive-photo']['trashed'] = True
        result = ContextEngine(self.store, self.catalog, self.cloud, self.cfg).release_unapplied([delete.operation_id])
        self.assertEqual(1, result['completed'])
        self.assertEqual([], self.store.load())

    def test_worker_uses_private_catalog_and_keeps_ui_responsive(self):
        import time
        from PyQt6.QtWidgets import QApplication
        from PyQt6.QtCore import QTimer, QEventLoop
        from src.services.contextual_queue import ContextQueueWorker
        app = QApplication.instance() or QApplication([])
        rename = self.item('rename', 'nova.jpg')
        self.save(rename)
        results, errors, ticks = [], [], []
        bind = self.cloud.bind
        def slow_bind(*args):
            time.sleep(0.15)
            return bind(*args)
        self.cloud.bind = slow_bind
        worker = ContextQueueWorker(self.store.path, self.store.legacy_path, self.db, None, [rename.operation_id])
        worker.result.connect(results.append)
        worker.failed.connect(errors.append)
        loop = QEventLoop()
        timer = QTimer()
        timer.setInterval(5)
        timer.timeout.connect(lambda: ticks.append(True))
        worker.finished.connect(loop.quit)
        deadline = QTimer()
        deadline.setSingleShot(True)
        deadline.timeout.connect(loop.quit)
        with patch('src.utils.config_manager.ConfigManager', return_value=self.cfg), \
                patch('src.services.contextual_queue.QueueCloud', return_value=self.cloud):
            deadline.start(10000)
            timer.start()
            worker.start()
            loop.exec()
            worker.wait(10000)
        timer.stop()
        deadline.stop()
        self.assertFalse(errors)
        self.assertTrue(results)
        self.assertGreater(len(ticks), 2)
        self.assertTrue((self.root / 'nova.jpg').exists())

    def test_dialog_runs_worker_and_keeps_waiting_item_and_report(self):
        import time
        from types import SimpleNamespace
        from PyQt6.QtCore import QObject, pyqtSignal
        from PyQt6.QtTest import QTest
        from PyQt6.QtWidgets import QApplication
        from src.ui.staging_queue import StagingQueueDialog
        class Signals(QObject):
            changed = pyqtSignal(int)
        app = QApplication.instance() or QApplication([])
        signals = Signals()
        rename = self.item('rename', 'nova.jpg')
        self.save(rename)
        queue = SimpleNamespace(items=[rename], store=self.store, busy=False, _autosave_worker=None,
                                queueChanged=signals.changed, can_edit=lambda: True)
        queue.count = lambda: len(queue.items)
        queue.release = lambda: setattr(queue, 'busy', False)
        config = Mock()
        config.is_read_only.return_value = False
        config.is_sandbox.return_value = False
        with patch('src.ui.staging_queue.StagingQueue', return_value=queue), \
             patch('src.ui.staging_queue.ConfigManager', return_value=config), \
             patch('src.utils.config_manager.ConfigManager', return_value=self.cfg), \
             patch('src.services.contextual_queue.QueueCloud', return_value=self.cloud):
            dialog = StagingQueueDialog(db_indexer=SimpleNamespace(db_name=self.db))
            try:
                dialog.show()
                deadline = time.monotonic() + 10
                while dialog._list_loading and time.monotonic() < deadline:
                    QTest.qWait(10)
                dialog._start_context_execution([rename.operation_id])
                self.assertTrue(queue.busy)
                self.assertFalse(dialog.btn_execute.isEnabled())
                while (dialog._execution_active or dialog._list_loading) and time.monotonic() < deadline:
                    QTest.qWait(10)
                self.assertFalse(dialog._execution_active)
                self.assertFalse(queue.busy)
                self.assertEqual('waiting_cloud', queue.items[0].execution_state)
                self.assertIn('aguardando/conferência: 1', dialog.details_label.text())
            finally:
                if dialog._context_worker:
                    dialog._context_worker.requestInterruption()
                    dialog._context_worker.wait(10000)
                    app.processEvents()
                dialog.close()
                dialog.deleteLater()
                app.processEvents()

    def test_drag_exports_local_file_urls_with_copy_action_only_and_queue_payload(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtGui import QStandardItemModel, QStandardItem
        from PyQt6.QtWidgets import QApplication
        from src.ui.list_view import FileListView
        from types import SimpleNamespace
        app = QApplication.instance() or QApplication([])
        view = FileListView()
        model = QStandardItemModel(view)
        local_item = QStandardItem('foto.jpg')
        local_item.setData(dict(id=norm(self.photo), path=self.photo, source='local'), Qt.ItemDataRole.UserRole)
        model.appendRow(local_item)
        staged_preview = QStandardItem('movida.jpg')
        staged_preview.setData(
            dict(
                id=norm(self.photo),
                path=os.path.join(str(self.destination), 'foto.jpg'),
                physical_path=self.photo,
                source='local',
            ),
            Qt.ItemDataRole.UserRole,
        )
        model.appendRow(staged_preview)
        drive_only = QStandardItem('nuvem.jpg')
        drive_only.setData(
            dict(id='drive-id-1', name='nuvem.jpg', webViewLink='https://drive.google.com/file/d/drive-id-1/view', source='drive'),
            Qt.ItemDataRole.UserRole,
        )
        model.appendRow(drive_only)
        view.setModel(model)

        # 1) Item local: URLs presentes, payload interno presente, estritamente CopyAction, sem abrir/ler a mídia
        view.setCurrentIndex(model.index(0, 0))
        with patch('src.ui.staging_queue.StagingQueue', return_value=SimpleNamespace(items=[])), \
             patch('builtins.open', side_effect=AssertionError('startDrag não deve ler/abrir a mídia')), \
             patch('src.ui.list_view.QDrag') as drag:
            view.startDrag(Qt.DropAction.MoveAction)
            mime = drag.return_value.setMimeData.call_args.args[0]
            self.assertTrue(mime.hasUrls())
            self.assertEqual([norm(u.toLocalFile()) for u in mime.urls()], [norm(self.photo)])
            self.assertTrue(mime.hasFormat('application/x-voximago-file-items'))
            drag.return_value.exec.assert_called_once_with(Qt.DropAction.CopyAction, Qt.DropAction.CopyAction)

        # 2) Prévia virtual de movimento: exporta physical_path (caminho físico atual), sem duplicar URLs nem ler disco
        view.setCurrentIndex(model.index(1, 0))
        with patch('src.ui.staging_queue.StagingQueue', return_value=SimpleNamespace(items=[])), \
             patch('builtins.open', side_effect=AssertionError('startDrag não deve ler/abrir a mídia')), \
             patch('src.ui.list_view.QDrag') as drag:
            view.startDrag(Qt.DropAction.MoveAction | Qt.DropAction.CopyAction)
            mime = drag.return_value.setMimeData.call_args.args[0]
            self.assertTrue(mime.hasUrls())
            self.assertEqual([norm(u.toLocalFile()) for u in mime.urls()], [norm(self.photo)])
            drag.return_value.exec.assert_called_once_with(Qt.DropAction.CopyAction, Qt.DropAction.CopyAction)

        # 3) Item somente Drive: mantém payload interno, não inventa URL local, mantém CopyAction
        view.setCurrentIndex(model.index(2, 0))
        with patch('src.ui.staging_queue.StagingQueue', return_value=SimpleNamespace(items=[])), \
             patch('src.ui.list_view.QDrag') as drag:
            view.startDrag(Qt.DropAction.CopyAction)
            mime = drag.return_value.setMimeData.call_args.args[0]
            self.assertFalse(mime.hasUrls())
            self.assertTrue(mime.hasFormat('application/x-voximago-file-items'))
            drag.return_value.exec.assert_called_once_with(Qt.DropAction.CopyAction, Qt.DropAction.CopyAction)

        view.deleteLater()
        app.processEvents()

    def test_queue_cloud_rate_limit_cancels_promptly_without_blocking_pending_item(self):
        from googleapiclient.errors import HttpError
        from httplib2 import Response
        from scripts.test_hash_dedup import Request

        wait_messages = []
        cancelled = {'flag': False}
        attempts = {'count': 0}

        class FakeDrives:
            def get(self, driveId):
                def perform(_):
                    attempts['count'] += 1
                    raise HttpError(
                        Response({'status': 403}),
                        b'{"error":{"errors":[{"reason":"userRateLimitExceeded","message":"User rate limit exceeded."}]}}',
                    )
                return Request(perform)

        class FakeService:
            def drives(self):
                return FakeDrives()

        cfg = Config(self.root)
        cfg.get_current_drive_id = lambda: 'drive-id'
        rename = self.item('rename', 'nova.jpg')
        self.save(rename)
        cloud = QueueCloud(
            FakeService(), cfg,
            cancelled=lambda: cancelled['flag'],
            on_wait=wait_messages.append,
        )
        engine = ContextEngine(self.store, self.catalog, cloud, cfg, lambda: cancelled['flag'])

        def fake_sleep(_):
            cancelled['flag'] = True

        with patch('src.services.drive_retry.time.sleep', side_effect=fake_sleep):
            result = engine.run([rename.operation_id])

        self.assertEqual(1, attempts['count'])
        self.assertTrue(result['cancelled'])
        self.assertEqual([], result['errors'])
        self.assertTrue(any('Google limitou as consultas; nova tentativa em ' in m for m in wait_messages))
        self.assertEqual('pending', self.rows()[rename.operation_id]['execution_state'])

    def test_bind_reports_specific_reasons_for_missing_ambiguous_and_validation_blocks(self):
        remote = dict(id='drive-photo', name='foto.jpg', parents=['bank'], size='10', driveId='bank')
        # 1) 0 matches no Drive (ex.: sufixo (2) local que não existe no Drive)
        cloud_missing = self.real_cloud_with_fake_api([], remote)
        with self.assertRaises(ValueError) as ctx_miss:
            cloud_missing.bind(self.item('add_tags', 'Nova'), self.catalog)
        self.assertIn('não encontrado com este nome na pasta do Drive', str(ctx_miss.exception))

        # 2) 2+ homônimos na pasta do Drive
        cloud_dup = self.real_cloud_with_fake_api(
            [remote, dict(remote, id='other', name='FOTO.JPG')], remote
        )
        with self.assertRaises(ValueError) as ctx_dup:
            cloud_dup.bind(self.item('add_tags', 'Nova'), self.catalog)
        self.assertIn('2 arquivos com o mesmo nome', str(ctx_dup.exception))

        # 3) ID salvo diverge do arquivo encontrado na pasta
        cloud_div = self.real_cloud_with_fake_api([remote], remote)
        with self.assertRaises(ValueError) as ctx_div:
            cloud_div.bind(self.item('add_tags', 'Nova'), self.catalog, 'outro-id')
        self.assertIn('vínculo divergente', str(ctx_div.exception))

        # 4) Bloqueio vindo de drive_link_validation (remote_missing)
        with self.catalog.conn:
            self.catalog.conn.execute(
                'CREATE TABLE drive_link_validation('
                'local_file_id TEXT PRIMARY KEY, drive_id TEXT, status TEXT, details TEXT)'
            )
            self.catalog.conn.execute(
                'INSERT INTO drive_link_validation VALUES (?,?,?,?)',
                (norm(self.photo), 'old-id', 'remote_missing', 'ID ausente')
            )
        self.catalog.tables.add('drive_link_validation')
        with self.assertRaises(ValueError) as ctx_val:
            cloud_div.bind(self.item('add_tags', 'Nova'), self.catalog)
        self.assertIn('não existe mais no Drive', str(ctx_val.exception))

    def test_dialog_displays_block_reason_in_details_panel(self):
        import time
        from types import SimpleNamespace
        from PyQt6.QtCore import QObject, pyqtSignal
        from PyQt6.QtTest import QTest
        from PyQt6.QtWidgets import QApplication
        from src.ui.staging_queue import StagingQueueDialog
        class Signals(QObject):
            changed = pyqtSignal(int)
        app = QApplication.instance() or QApplication([])
        self.__class__._qt_app = app
        signals = Signals()
        blocked = self.item('add_tags', '&boa')
        blocked.execution_state = 'blocked'
        blocked.execution_message = 'Arquivo "foto (2).jpg" não encontrado com este nome na pasta do Drive.'
        self.save(blocked)
        queue = SimpleNamespace(items=[blocked], store=self.store, busy=False, _autosave_worker=None,
                                queueChanged=signals.changed, can_edit=lambda: True)
        queue.count = lambda: len(queue.items)
        queue.release = lambda: setattr(queue, 'busy', False)
        config = Mock()
        config.is_read_only.return_value = False
        config.is_sandbox.return_value = False
        with patch('src.ui.staging_queue.StagingQueue', return_value=queue), \
             patch('src.ui.staging_queue.ConfigManager', return_value=config):
            dialog = StagingQueueDialog(db_indexer=SimpleNamespace(db_name=self.db))
            try:
                dialog.show()
                deadline = time.monotonic() + 10
                while dialog._list_loading and time.monotonic() < deadline:
                    QTest.qWait(10)
                dialog.list_widget.setCurrentRow(0)
                app.processEvents()
                details = dialog.details_label.text()
                self.assertIn('BLOQUEADO', details)
                self.assertIn('não encontrado com este nome na pasta do Drive', details)
                self.assertIn('&amp;boa', details)
            finally:
                dialog.close()
                dialog.deleteLater()
                app.processEvents()

    def test_add_tags_preserves_commaless_old_filename_description(self):
        from src.services.batch_tags import effective_description
        old_fn = 'mb     sacramentos       sítio  sma       2020   09 13th     fb  6       batismo     gilson (1) (1).jpg'
        add = self.item('add_tags', '2020, Brasil, Missa')
        result = effective_description(old_fn, [add])
        self.assertEqual(f'{old_fn}, 2020, Brasil, Missa', result)

    def test_drive_only_add_tags_uses_drive_id_without_local_path(self):
        remote = dict(id='drive-only-1', name='sem_sufixo.jpg', description='2021, Brasil', driveId='bank')
        cloud = self.real_cloud_with_fake_api([remote], remote)
        written = {}
        def fake_set(rem, text):
            written[rem['id']] = text
            remote['description'] = text
        cloud.set_description = fake_set
        item = StagingItem('drive-only-1', 'sem_sufixo.jpg', '', 'add_tags', '', 'Páscoa, vela')
        self.save(item)
        engine = ContextEngine(self.store, self.catalog, cloud, self.cfg)
        result = engine.run([item.operation_id])
        self.assertEqual(1, result['completed'])
        self.assertEqual('2021, Brasil, Páscoa, vela', written['drive-only-1'])
        self.assertEqual([], self.store.load())

    def _create_long_dir(self, top_name, depth=5):
        import shutil
        from src.utils.exif_utils import win_long_path
        top_path = os.path.join(str(self.root), top_name)
        parts = [top_path] + [f'subpasta_muito_longa_para_testar_max_path_windows_{i:02d}_abcdef' for i in range(depth)]
        full_dir = os.path.join(*parts)
        os.makedirs(win_long_path(full_dir), exist_ok=True)
        # Limpa árvore profunda via prefixo longo ANTES do TemporaryDirectory.cleanup()
        self.addCleanup(shutil.rmtree, win_long_path(top_path), True)
        return full_dir

    def _assert_no_long_prefix_persisted(self):
        with self.catalog.conn:
            for row in self.catalog.conn.execute('SELECT file_id, path, parentId FROM files').fetchall():
                for val in (row['file_id'], row['path'], row['parentId']):
                    self.assertNotIn('\\\\?\\', str(val or ''))
            for row in self.catalog.conn.execute('SELECT file_id FROM search_index').fetchall():
                self.assertNotIn('\\\\?\\', str(row['file_id'] or ''))
        with self.store.connect() as conn:
            for table, cols in (
                ('items', ('id', 'payload')),
                ('context_operations', ('id', 'payload')),
                ('context_events', ('payload',)),
                ('context_assets', ('id', 'path')),
            ):
                for row in conn.execute(f'SELECT {", ".join(cols)} FROM {table}').fetchall():
                    for val in row:
                        self.assertNotIn('\\\\?\\', str(val or ''))

    def test_long_path_set_description_without_opening_media(self):
        from src.services.hash_deduplicator import FOLDER_MIME
        from src.utils.exif_utils import win_long_path

        long_dir = self._create_long_dir('LongTagsRoot', depth=5)
        long_file = os.path.join(long_dir, 'imagem_caminho_muito_longo_para_tags_max_path.jpg')
        self.assertGreaterEqual(len(long_file), 260)
        with open(win_long_path(long_file), 'wb') as fh:
            fh.write(b'test-media')

        self.assertEqual(norm(long_file), norm('\\\\?\\' + long_file))

        with self.catalog.conn:
            self.catalog.conn.execute(
                'INSERT INTO files VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                (norm(long_file), os.path.basename(long_file), norm(long_file), 'local',
                 'Brasil', norm(long_dir), 'image/jpeg', '', 10, 90, 'cache.jpg'),
            )

        # Constrói árvore simulada no Drive para exercitar QueueCloud.folder() e QueueCloud.bind() reais
        rel_parts = os.path.relpath(long_dir, str(self.root)).split(os.sep)
        children_by_parent = {}
        parent_id = 'bank'
        for idx, part in enumerate(rel_parts):
            fid = f'folder-{idx}'
            children_by_parent[parent_id] = [dict(id=fid, name=part, mimeType=FOLDER_MIME)]
            parent_id = fid
        remote = dict(
            id='drive-long-tags',
            name=os.path.basename(long_file),
            parents=[parent_id],
            size='10',
            description='Brasil',
            driveId='bank',
        )
        children_by_parent[parent_id] = [remote]

        cloud = QueueCloud.__new__(QueueCloud)
        cloud.drive_id = 'bank'
        cloud.roots = [str(self.root)]
        cloud.service = Mock()
        cloud.service.drives.return_value.get.return_value.execute.return_value = dict(id='bank', name='Banco')
        def fake_list(**kwargs):
            q = kwargs.get('q', '')
            found = []
            for pid, items in children_by_parent.items():
                if f"'{pid}' in parents" in q:
                    found = items
                    break
            m = Mock()
            m.execute.return_value = dict(files=found)
            return m
        cloud.service.files.return_value.list.side_effect = fake_list
        cloud.api = Mock()
        cloud.api.get.side_effect = lambda fid: dict(remote)
        written = []
        def fake_set_desc(rem, text):
            written.append((rem['id'], text))
            remote['description'] = text
        cloud.set_description = fake_set_desc

        item = self.item('set_description', 'Brasil, CaminhoLongo', long_file)
        self.save(item)

        with patch('builtins.open', side_effect=AssertionError('Não deve abrir conteúdo de mídia')):
            engine = ContextEngine(self.store, self.catalog, cloud, self.cfg)
            result = engine.run([item.operation_id])

        self.assertEqual(1, result['completed'])
        self.assertEqual([], result['errors'])
        self.assertEqual([('drive-long-tags', 'Brasil, CaminhoLongo')], written)
        self.assertEqual([], self.store.load())
        cat_row = self.catalog.find(long_file)
        self.assertIsNotNone(cat_row)
        self.assertEqual('Brasil, CaminhoLongo', cat_row['description'])
        self._assert_no_long_prefix_persisted()

    def test_long_path_move_and_release_unapplied_keep_clean_paths(self):
        from src.utils.exif_utils import win_long_path

        src_dir = self._create_long_dir('LongMoveOrigem', depth=5)
        dst_dir = self._create_long_dir('LongMoveDestino', depth=5)
        long_src = os.path.join(src_dir, 'foto_origem_muito_longa_max_path_teste.jpg')
        long_dst = os.path.join(dst_dir, 'foto_origem_muito_longa_max_path_teste.jpg')
        self.assertGreaterEqual(len(long_src), 260)
        self.assertGreaterEqual(len(long_dst), 260)

        with open(win_long_path(long_src), 'wb') as fh:
            fh.write(b'test-media')

        with self.catalog.conn:
            self.catalog.conn.execute(
                'INSERT INTO files VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                (norm(long_src), os.path.basename(long_src), norm(long_src), 'local',
                 'Brasil', norm(src_dir), 'image/jpeg', '', 10, 90, 'cache.jpg'),
            )
        self.cloud.files['drive-long-move'] = dict(
            id='drive-long-move',
            path=long_src,
            name=os.path.basename(long_src),
            description='Brasil',
            size='10',
        )

        move = self.item('move', long_dst, long_src)
        self.save(move)

        # 1) Falha local durante os.rename mantém operação em 'applying' sem mover o arquivo
        with patch('os.rename', side_effect=PermissionError('locked')), \
             patch('builtins.open', side_effect=AssertionError('Não deve abrir mídia')):
            res_fail = self.run_items(move)
        self.assertEqual(0, res_fail['completed'])
        self.assertEqual('applying', self.store.operation(move.operation_id)['state'])
        self.assertTrue(os.path.exists(win_long_path(long_src)))
        self.assertFalse(os.path.exists(win_long_path(long_dst)))

        # 2) Retomada explícita via release_unapplied valida file_stamp e destino em caminhos >= 260 chars
        with patch('builtins.open', side_effect=AssertionError('Não deve abrir mídia')):
            engine = ContextEngine(self.store, self.catalog, self.cloud, self.cfg)
            rel = engine.release_unapplied([move.operation_id])
        self.assertEqual(1, rel['released'])
        self.assertEqual([], rel['errors'])
        self.assertTrue(os.path.exists(win_long_path(long_src)))
        self._assert_no_long_prefix_persisted()

        # 3) Nova execução move o arquivo no disco via win_long_path sem prefixar banco/fila
        rename_calls = []
        real_rename = os.rename
        def spy_rename(src, dst):
            rename_calls.append((src, dst))
            return real_rename(src, dst)
        with patch('os.rename', side_effect=spy_rename), \
             patch('builtins.open', side_effect=AssertionError('Não deve abrir mídia')):
            res_move = self.run_items(move)
        self.assertEqual(1, res_move['applied'])
        self.assertEqual(1, res_move['waiting'])
        self.assertEqual([(win_long_path(long_src), win_long_path(long_dst))], rename_calls)
        if os.name == 'nt':
            self.assertTrue(rename_calls[0][0].startswith('\\\\?\\'))
            self.assertTrue(rename_calls[0][1].startswith('\\\\?\\'))
        self.assertFalse(os.path.exists(win_long_path(long_src)))
        self.assertTrue(os.path.exists(win_long_path(long_dst)))
        queued = self.rows()[move.operation_id]
        self.assertEqual(long_dst, queued['path'])
        self.assertNotIn('\\\\?\\', queued['path'])
        self.assertNotIn('\\\\?\\', queued['file_id'])
        self._assert_no_long_prefix_persisted()

        # 4) Confirmação remota conclui a operação e preserva catálogo limpo e metadados de miniatura
        self.cloud.files['drive-long-move']['path'] = long_dst
        res_done = self.run_items(check=True)
        self.assertEqual(1, res_done['completed'])
        self.assertEqual([], res_done['errors'])
        self.assertEqual([], self.store.load())

        cat_row = self.catalog.find(long_dst)
        self.assertIsNotNone(cat_row)
        self.assertEqual(norm(long_dst), cat_row['path'])
        self.assertEqual(90, cat_row['thumbnailRotation'])
        self.assertEqual('cache.jpg', cat_row['thumbnailPath'])
        self.assertIsNone(self.catalog.find(long_src))
        self._assert_no_long_prefix_persisted()

    def _cleanup_test_recycled_item(self, recycled_path):
        import shutil
        from src.utils.exif_utils import win_long_path
        if not recycled_path or '$recycle.bin' not in recycled_path.lower():
            return
        base = os.path.basename(recycled_path)
        if not base.upper().startswith('$R'):
            return
        lp = win_long_path(recycled_path)
        if os.path.isdir(lp):
            shutil.rmtree(lp, ignore_errors=True)
        elif os.path.exists(lp):
            try:
                os.remove(lp)
            except OSError:
                pass
        meta_path = os.path.join(os.path.dirname(recycled_path), '$I' + base[2:])
        if os.path.exists(meta_path):
            try:
                os.remove(meta_path)
            except OSError:
                pass

    @unittest.skipUnless(os.name == 'nt', 'Teste de integração da Lixeira nativa do Windows')
    def test_win_recycle_bin_recycles_recoverably_with_post_delete_confirmation(self):
        import ctypes
        import threading
        from src.utils.utils import send_to_recycle_bin_detailed
        from src.utils.win_recycle import TSF_DELETE_RECYCLE_IF_POSSIBLE

        # 1) Arquivo comum: chega em $Recycle.Bin com bytes intactos e metadado $I restaurável
        short_file = os.path.join(self.temp.name, 'recuperavel_curto.jpg')
        payload = b'voximago-recoverable-short-bytes-12345'
        with open(short_file, 'wb') as fh:
            fh.write(payload)

        res = send_to_recycle_bin_detailed(short_file)
        if res.get('recycled_path'):
            self.addCleanup(self._cleanup_test_recycled_item, res['recycled_path'])
        self.assertTrue(res['ok'], res)
        self.assertFalse(res['blocked_permanent'])
        self.assertFalse(res['aborted'])
        self.assertTrue(any(f & TSF_DELETE_RECYCLE_IF_POSSIBLE for f in res['pre_delete_flags']))
        self.assertFalse(os.path.exists(short_file))
        rpath = res['recycled_path']
        self.assertTrue(rpath and '$recycle.bin' in rpath.lower())
        self.assertTrue(os.path.exists(rpath))
        with open(rpath, 'rb') as fh:
            self.assertEqual(payload, fh.read())
        meta_i = os.path.join(os.path.dirname(rpath), '$I' + os.path.basename(rpath)[2:])
        self.assertTrue(os.path.exists(meta_i))

        # 2) Pasta com arquivo filho: reciclada inteira e recuperável
        folder = os.path.join(self.temp.name, 'pasta_recuperavel')
        os.makedirs(folder, exist_ok=True)
        child_payload = b'child-inside-recycled-folder'
        with open(os.path.join(folder, 'filho.jpg'), 'wb') as fh:
            fh.write(child_payload)
        res_dir = send_to_recycle_bin_detailed(folder)
        if res_dir.get('recycled_path'):
            self.addCleanup(self._cleanup_test_recycled_item, res_dir['recycled_path'])
        self.assertTrue(res_dir['ok'], res_dir)
        self.assertFalse(os.path.exists(folder))
        self.assertTrue(os.path.isdir(res_dir['recycled_path']))
        with open(os.path.join(res_dir['recycled_path'], 'filho.jpg'), 'rb') as fh:
            self.assertEqual(child_payload, fh.read())

        # 3) Thread MTA (RPC_E_CHANGED_MODE): delega para thread STA e confirma reciclagem
        mta_file = os.path.join(self.temp.name, 'recuperavel_mta.jpg')
        mta_payload = b'mta-thread-recycle-ok'
        with open(mta_file, 'wb') as fh:
            fh.write(mta_payload)
        box = []

        def run_from_mta():
            ole32 = ctypes.WinDLL('ole32', use_last_error=True)
            ole32.CoInitializeEx(None, 0x0)  # COINIT_MULTITHREADED
            try:
                box.append(send_to_recycle_bin_detailed(mta_file))
            finally:
                ole32.CoUninitialize()

        t = threading.Thread(target=run_from_mta)
        t.start()
        t.join(timeout=15)
        self.assertEqual(1, len(box))
        res_mta = box[0]
        if res_mta.get('recycled_path'):
            self.addCleanup(self._cleanup_test_recycled_item, res_mta['recycled_path'])
        self.assertTrue(res_mta['ok'], res_mta)
        self.assertFalse(os.path.exists(mta_file))
        with open(res_mta['recycled_path'], 'rb') as fh:
            self.assertEqual(mta_payload, fh.read())

    @unittest.skipUnless(os.name == 'nt', 'Teste de integração da Lixeira nativa do Windows')
    def test_win_recycle_bin_blocks_permanent_delete_before_touching_files(self):
        from src.utils.exif_utils import win_long_path
        from src.utils.utils import send_to_recycle_bin_detailed
        from src.utils.win_recycle import (
            FOF_NO_UI, FOFX_EARLYFAILURE, recycle_via_ifileoperation,
        )

        # 1) Caminho >= 260 chars: Lixeira do Windows recusa e PreDeleteItem bloqueia antes de apagar
        long_dir = self._create_long_dir('LongRecycleGuard', depth=5)
        long_file = os.path.join(long_dir, 'foto_longa_nao_pode_ser_excluida_definitivamente.jpg')
        self.assertGreaterEqual(len(long_file), 260)
        long_bytes = b'preserve-long-file-never-nuke'
        with open(win_long_path(long_file), 'wb') as fh:
            fh.write(long_bytes)

        # Também comprova que a verificação de existência usa win_long_path (mesmo sem LongPathsEnabled)
        real_exists = os.path.exists
        seen_exists = []

        def strict_exists(p):
            seen_exists.append(p)
            if isinstance(p, str) and not p.startswith('\\\\?\\') and len(p) >= 260:
                return False
            return real_exists(p)

        with patch('os.path.exists', side_effect=strict_exists):
            res_long = send_to_recycle_bin_detailed(long_file)
        self.assertFalse(res_long['ok'])
        self.assertTrue(res_long['blocked_permanent'])
        self.assertTrue(res_long['aborted'])
        self.assertIsNone(res_long['recycled_path'])
        self.assertTrue(any(str(p).startswith('\\\\?\\') for p in seen_exists))
        self.assertTrue(real_exists(win_long_path(long_file)))
        with open(win_long_path(long_file), 'rb') as fh:
            self.assertEqual(long_bytes, fh.read())

        # 2) Pasta curta contendo filho >= 260 chars: PreDeleteItem bloqueia subitem sem apagar nada
        deep_dir = self._create_long_dir('ShortRootDeepChild', depth=5)
        short_root = os.path.join(str(self.root), 'ShortRootDeepChild')
        self.assertLess(len(short_root), 260)
        deep_child = os.path.join(deep_dir, 'filho_profundo_preservado.jpg')
        self.assertGreaterEqual(len(deep_child), 260)
        with open(win_long_path(deep_child), 'wb') as fh:
            fh.write(b'keep-deep-child')
        res_deep = send_to_recycle_bin_detailed(short_root)
        self.assertFalse(res_deep['ok'])
        self.assertTrue(res_deep['blocked_permanent'])
        self.assertTrue(real_exists(win_long_path(short_root)))
        self.assertTrue(real_exists(win_long_path(deep_child)))

        # 3) Mesmo com flags de exclusão permanente forçadas, PreDeleteItem cancela ANTES de excluir
        guarded_file = os.path.join(self.temp.name, 'protegido_contra_nuke.jpg')
        with open(guarded_file, 'wb') as fh:
            fh.write(b'never-permanent-delete')
        res_perm = recycle_via_ifileoperation(guarded_file, operation_flags=FOF_NO_UI | FOFX_EARLYFAILURE)
        self.assertFalse(res_perm['ok'])
        self.assertTrue(res_perm['blocked_permanent'])
        self.assertTrue(res_perm['aborted'])
        self.assertIsNone(res_perm['recycled_path'])
        self.assertTrue(os.path.exists(guarded_file))
        with open(guarded_file, 'rb') as fh:
            self.assertEqual(b'never-permanent-delete', fh.read())

        # 4) Arquivo travado por outro handle falha sem excluir
        locked_file = os.path.join(self.temp.name, 'travado_em_uso.jpg')
        with open(locked_file, 'wb') as fh:
            fh.write(b'in-use')
            fh.flush()
            res_locked = send_to_recycle_bin_detailed(locked_file)
        self.assertFalse(res_locked['ok'])
        self.assertIsNone(res_locked['recycled_path'])
        self.assertTrue(os.path.exists(locked_file))

        # 5) Caminho UNC é bloqueado previamente sem chamar COM
        with patch('os.path.exists', return_value=True), \
             patch('src.utils.win_recycle._get_com_dlls', side_effect=AssertionError('Não chamar COM em UNC')):
            res_unc = send_to_recycle_bin_detailed(r'\\servidor\compartilhamento\foto.jpg')
        self.assertFalse(res_unc['ok'])
        self.assertTrue(res_unc['blocked_permanent'])

        # 6) Falha em GetAnyOperationsAborted não declara sucesso e preserva diagnóstico para conferência
        from src.utils.win_recycle import E_FAIL
        aborted_fail_file = os.path.join(self.temp.name, 'falha_get_aborted.jpg')
        with open(aborted_fail_file, 'wb') as fh:
            fh.write(b'diagnostic-preserved')
        with patch('src.utils.win_recycle._query_any_operations_aborted', return_value=(E_FAIL, None)):
            res_aborted_err = send_to_recycle_bin_detailed(aborted_fail_file)
        if res_aborted_err.get('recycled_path'):
            self.addCleanup(self._cleanup_test_recycled_item, res_aborted_err['recycled_path'])
        self.assertFalse(res_aborted_err['ok'])
        self.assertIsNone(res_aborted_err['aborted'])
        self.assertEqual(E_FAIL, res_aborted_err['aborted_hresult'])
        self.assertIn('GetAnyOperationsAborted', res_aborted_err['error'])
        self.assertTrue(res_aborted_err['recycled_path'])
        self.assertTrue(res_aborted_err['post_delete_events'])

    def test_long_path_delete_action_blocks_without_permanent_delete_and_short_delete_recycles(self):
        from src.utils.exif_utils import win_long_path
        from src.utils.utils import send_to_recycle_bin_detailed

        # 1) Na fila contextual, exclusão de caminho >= 260 chars bloqueia com segurança
        #    (usando a implementação REAL no Windows, sem mocks!) e preserva o arquivo intacto
        long_dir = self._create_long_dir('LongDeleteRoot', depth=5)
        long_file = os.path.join(long_dir, 'foto_exclusao_fila_caminho_muito_longo_max_path.jpg')
        self.assertGreaterEqual(len(long_file), 260)
        with open(win_long_path(long_file), 'wb') as fh:
            fh.write(b'test-media')

        with self.catalog.conn:
            self.catalog.conn.execute(
                'INSERT INTO files VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                (norm(long_file), os.path.basename(long_file), norm(long_file), 'local',
                 'Brasil', norm(long_dir), 'image/jpeg', '', 10, 0, ''),
            )
        self.cloud.files['drive-long-del'] = dict(
            id='drive-long-del',
            path=long_file,
            name=os.path.basename(long_file),
            description='Brasil',
            size='10',
        )

        delete_long = self.item('delete', '', long_file)
        self.save(delete_long)

        if os.name == 'nt':
            with patch('builtins.open', side_effect=AssertionError('Não deve abrir mídia')):
                res_fail = self.run_items(delete_long)
        else:
            with patch('src.utils.utils.send_to_recycle_bin', return_value=False), \
                 patch('builtins.open', side_effect=AssertionError('Não deve abrir mídia')):
                res_fail = self.run_items(delete_long)

        self.assertEqual(0, res_fail['completed'])
        self.assertTrue(res_fail['errors'])
        self.assertIn('lixeira', res_fail['errors'][0].lower())
        self.assertTrue(os.path.exists(win_long_path(long_file)))
        self.assertEqual('applying', self.store.operation(delete_long.operation_id)['state'])

        # release_unapplied reconhece via win_long_path que o arquivo continua no disco e libera
        engine = ContextEngine(self.store, self.catalog, self.cloud, self.cfg)
        rel = engine.release_unapplied([delete_long.operation_id])
        self.assertEqual(1, rel['released'])
        self.assertEqual([], rel['errors'])
        self._assert_no_long_prefix_persisted()

        # 2) Exclusão real (< 260 chars) na fila contextual envia para a Lixeira real e confirma recuperabilidade
        if os.name == 'nt':
            short_file = os.path.join(str(self.root), '2024', 'foto_excluir_real_lixeira.jpg')
            os.makedirs(os.path.dirname(short_file), exist_ok=True)
            short_bytes = b'real-queue-recycle-bytes'
            with open(short_file, 'wb') as fh:
                fh.write(short_bytes)
            with self.catalog.conn:
                self.catalog.conn.execute(
                    'INSERT INTO files VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                    (norm(short_file), os.path.basename(short_file), norm(short_file), 'local',
                     'Brasil', norm(os.path.dirname(short_file)), 'image/jpeg', '', len(short_bytes), 0, ''),
                )
            self.cloud.files['drive-short-del'] = dict(
                id='drive-short-del',
                path=short_file,
                name=os.path.basename(short_file),
                description='Brasil',
                size=str(len(short_bytes)),
            )
            delete_short = self.item('delete', '', short_file)
            self.save(delete_short)

            captured_details = []
            real_detailed = send_to_recycle_bin_detailed

            def spy_detailed(p):
                out = real_detailed(p)
                captured_details.append(out)
                if out.get('recycled_path'):
                    self.addCleanup(self._cleanup_test_recycled_item, out['recycled_path'])
                return out

            with patch('src.utils.utils.send_to_recycle_bin_detailed', side_effect=spy_detailed), \
                 patch('builtins.open', side_effect=AssertionError('Não deve abrir mídia')):
                res_apply = self.run_items(delete_short)

            self.assertEqual(1, res_apply['applied'])
            self.assertEqual(1, len(captured_details))
            self.assertTrue(captured_details[0]['ok'])
            rpath = captured_details[0]['recycled_path']
            self.assertTrue(rpath and os.path.exists(rpath))
            with open(rpath, 'rb') as fh:
                self.assertEqual(short_bytes, fh.read())
            self.assertFalse(os.path.exists(short_file))
            self.assertIsNone(self.catalog.find(short_file))

            self.cloud.files['drive-short-del']['trashed'] = True
            res_done = self.run_items(check=True)
            self.assertEqual(1, res_done['completed'])
            self.assertEqual([], res_done['errors'])
            self._assert_no_long_prefix_persisted()


if __name__ == '__main__':
    unittest.main()
