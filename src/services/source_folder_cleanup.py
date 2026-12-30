"""Revisão e limpeza segura (via Lixeira) de pastas de origem que só contêm atalhos.

Esta operação é sempre separada da incorporação: ela abandona deliberadamente a
organização antiga na origem (Meu Drive ou outro Drive compartilhado, exceto
Banco de Imagens e _TestesBanco) que os atalhos preservavam. Por isso:
- exige análise somente leitura prévia, sem seguir atalhos;
- nunca atua na raiz de Meu Drive nem na raiz de um Drive compartilhado;
- classifica cada pasta como elegível ou bloqueada;
- aceita por padrão apenas atalhos criados pela incorporação com alvo confirmado
  no Banco de Imagens;
- executa item a item, de baixo para cima (atalhos primeiro, pastas depois),
  sempre enviando à Lixeira (nunca exclusão definitiva), com ETag/If-Match,
  releitura ao vivo para confirmar pasta vazia e diário durável para retomada.
"""
from __future__ import annotations

import time
import uuid
from collections import defaultdict

from PyQt6.QtCore import QObject, pyqtSignal
from googleapiclient.errors import HttpError

from src.services.drive_retry import execute_drive_read
from src.services.hash_deduplicator import (
    DedupCancelled,
    FOLDER_MIME,
    private_service,
)
from src.services.shortcut_migration import (
    MARKER,
    SHORTCUT,
    MigrationAPI,
    MigrationJournal,
    fingerprint,
    folder_id,
    journal_execution_lock,
)
from src.services.snapshot_management import assert_queue_empty
from src.utils.config_manager import ConfigManager


def _http_status(exc: Exception) -> int | None:
    resp = getattr(exc, 'resp', None)
    status = getattr(resp, 'status', None)
    try:
        return int(status) if status is not None else None
    except (TypeError, ValueError):
        return None


def _unique_reasons(reasons: list[str]) -> list[str]:
    seen = set()
    ordered = []
    for reason in reasons:
        clean = (reason or '').strip()
        if clean and clean not in seen:
            seen.add(clean)
            ordered.append(clean)
    return ordered


class SourceFolderCleanup:
    """Análise somente leitura e limpeza item a item (via Lixeira) de pastas de origem."""

    def __init__(self, service, db_name, cfg, cancelled=lambda: False, progress=lambda n, t: None):
        self.cfg = cfg
        self.db_name = db_name
        self.cancelled = cancelled
        self.progress = progress
        self.bank = cfg.get('production_drive_id')
        self.archive_drive = cfg.get('sandbox_drive_id')
        if not self.bank or not self.archive_drive or self.bank == self.archive_drive:
            raise ValueError('Configure os Drives distintos Banco de Imagens e _TestesBanco antes de revisar pastas de origem.')
        self.api = MigrationAPI(
            private_service(service),
            self.bank,
            cancelled,
            on_wait=lambda msg: self.progress(-1, msg),
        )

    def check_cancelled(self):
        if self.cancelled():
            raise DedupCancelled('Cancelado. As etapas confirmadas permanecem registradas.')

    def _is_own_my_drive_root(self, folder: dict) -> bool:
        if folder.get('parents'):
            return False
        own_root = execute_drive_read(
            lambda: self.api.service.files().get(fileId='root', fields='id'),
            cancelled=self.cancelled,
            cancel_error=DedupCancelled,
            on_wait=self.api.on_wait,
        )
        return bool(own_root.get('id') and own_root['id'] == folder['id'])

    def _is_protected_drive(self, drive_id: str | None) -> bool:
        if not drive_id:
            return False
        return drive_id == self.bank or (bool(self.archive_drive) and drive_id == self.archive_drive)

    @staticmethod
    def _source_drive_for(plan: dict) -> str | None:
        if 'source_drive' in plan:
            return plan['source_drive']
        return (plan.get('source') or {}).get('driveId')

    def _resolve_source_folder(self, raw_source: str) -> dict:
        fid = folder_id(raw_source, 'Pasta de origem')
        item = self.api.get(fid)
        if item.get('trashed') or item.get('mimeType') != FOLDER_MIME:
            raise ValueError('A origem informada não é uma pasta ativa: ' + fid)
        source_drive = item.get('driveId')
        if self._is_protected_drive(source_drive):
            raise ValueError(
                'A limpeza não pode atuar no Banco de Imagens nem em _TestesBanco: '
                + item.get('name', fid)
            )
        if source_drive is None:
            if self._is_own_my_drive_root(item):
                raise ValueError('Escolha uma pasta específica dentro de Meu Drive, nunca a raiz inteira.')
        elif item['id'] == source_drive or not item.get('parents'):
            raise ValueError(
                'Escolha uma pasta específica dentro do Drive compartilhado de origem, nunca a raiz do Drive inteiro.'
            )
        return item

    def scan(
        self,
        source: str,
        *,
        migration_job_id: str | None = None,
        include_external_shortcuts: bool = False,
    ) -> dict:
        """Percorre a árvore da origem sem seguir atalhos e gera uma prévia durável."""
        self.check_cancelled()
        source_meta = self._resolve_source_folder(source)
        source_drive = source_meta.get('driveId')
        linked_job_id = (migration_job_id or '').strip()

        if linked_job_id:
            journal = MigrationJournal(self.db_name)
            try:
                linked_plan = journal.load(linked_job_id)
            finally:
                journal.close()
            linked_folder_ids = {f['meta']['id'] for f in linked_plan.get('folders', [])}
            if source_meta['id'] not in linked_folder_ids:
                raise ValueError('A pasta informada não pertence à incorporação selecionada no diário.')
            linked_drive = linked_plan.get('source_drive', (linked_plan.get('source') or {}).get('driveId'))
            if linked_drive != source_drive:
                raise ValueError('A pasta informada mudou de Drive desde a incorporação selecionada.')

        self.progress(-1, 'Inspecionando pastas de origem (somente leitura, sem seguir atalhos)...')
        stack = [(source_meta, [source_meta['name']], 0, None)]
        visited: set[str] = set()
        order: list[str] = []
        nodes: dict[str, dict] = {}

        while stack:
            self.check_cancelled()
            directory, parts, depth, tree_parent_id = stack.pop()
            fid = directory['id']
            if fid in visited:
                raise ValueError('Ciclo ou pasta repetida detectado na origem; análise interrompida.')
            visited.add(fid)
            order.append(fid)

            direct_reasons: list[str] = []
            can_list_children = bool((directory.get('capabilities') or {}).get('canListChildren'))
            if directory.get('driveId') != source_drive or directory.get('trashed'):
                direct_reasons.append('Pasta mudou de Drive ou está na Lixeira durante a leitura.')
            if source_drive is not None and (fid == source_drive or not directory.get('parents')):
                direct_reasons.append('A raiz de um Drive compartilhado nunca pode ser limpa.')
            if len(directory.get('parents') or []) > 1:
                direct_reasons.append('Pasta possui múltiplos pais no Drive; limpeza bloqueada.')
            if not can_list_children:
                direct_reasons.append(
                    'Sem confirmação de permissão para listar o conteúdo desta pasta '
                    '(canListChildren != True); limpeza bloqueada para não tratá-la como vazia.'
                )

            node = {
                'id': fid,
                'name': directory.get('name', fid),
                'parts': list(parts),
                'path_str': ' / '.join(parts),
                'depth': depth,
                'parents': list(directory.get('parents') or []),
                'tree_parent_id': tree_parent_id,
                'can_trash': bool((directory.get('capabilities') or {}).get('canTrash')),
                'can_list_children': can_list_children,
                'child_folder_ids': [],
                'raw_shortcuts': [],
                'real_files': [],
                'unidentified_items': [],
                'direct_reasons': direct_reasons,
            }
            nodes[fid] = node

            if direct_reasons:
                continue

            try:
                children = self.api.children_of(fid, source_drive)
            except DedupCancelled:
                raise
            except HttpError as exc:
                status = _http_status(exc)
                suffix = f' (HTTP {status})' if status is not None else ''
                node['direct_reasons'].append(
                    f'Falha de leitura ao listar esta pasta{suffix}; limpeza bloqueada.'
                )
                continue

            subfolders = []
            for child in sorted(children, key=lambda v: ((v.get('name') or '').casefold(), v.get('id', ''))):
                cid = child.get('id')
                cname = child.get('name') or cid or '(sem nome)'
                cmime = child.get('mimeType')
                if not cid or child.get('parents') != [fid] or child.get('driveId') != source_drive:
                    node['unidentified_items'].append({
                        'id': cid or '',
                        'name': cname,
                        'reason': 'Item com hierarquia ou Drive inconsistente durante a leitura.',
                    })
                    continue
                if cmime == FOLDER_MIME:
                    node['child_folder_ids'].append(cid)
                    subfolders.append((child, parts + [cname], depth + 1, fid))
                elif cmime == SHORTCUT:
                    node['raw_shortcuts'].append(child)
                elif not cmime:
                    node['unidentified_items'].append({
                        'id': cid,
                        'name': cname,
                        'reason': 'Item sem tipo MIME identificável.',
                    })
                else:
                    node['real_files'].append({
                        'id': cid,
                        'name': cname,
                        'mimeType': cmime,
                    })

            stack.extend(reversed(subfolders))
            self.progress(
                -1,
                f'Origem: {len(visited):,} pasta(s) inspecionada(s)...',
            )

        # Consulta o diário local de incorporação (pendências/incertas + histórico de atalhos)
        journal = MigrationJournal(self.db_name)
        try:
            ctx = journal.migration_context_for_folders(visited, linked_job_id=linked_job_id or None)
        finally:
            journal.close()

        for fid, reasons in ctx['blocked_folders'].items():
            if fid in nodes:
                nodes[fid]['direct_reasons'].extend(reasons)

        # Verifica cada atalho e confirma o destino real no Banco de Imagens
        self.progress(-1, 'Confirmando destinos dos atalhos no Banco de Imagens...')
        target_cache: dict[str, tuple[dict | None, str]] = {}

        def fetch_target(target_id: str) -> tuple[dict | None, str]:
            if target_id not in target_cache:
                try:
                    target_cache[target_id] = (self.api.get(target_id), '')
                except DedupCancelled:
                    raise
                except Exception as exc:
                    target_cache[target_id] = (None, str(exc))
            return target_cache[target_id]

        all_shortcuts: list[dict] = []
        shortcuts_by_folder: dict[str, list[dict]] = defaultdict(list)

        for fid in order:
            node = nodes[fid]
            for sc in node['raw_shortcuts']:
                self.check_cancelled()
                sc_id = sc['id']
                sc_name = sc.get('name') or sc_id
                sc_description = sc.get('description') or ''
                marker = (sc.get('appProperties') or {}).get(MARKER) or ''
                target_id = (sc.get('shortcutDetails') or {}).get('targetId') or ''
                can_trash = bool((sc.get('capabilities') or {}).get('canTrash'))

                journal_rec = ctx['shortcut_records'].get(sc_id) or (
                    ctx['marker_records'].get(marker) if marker else None
                )
                origin_kind = 'migration' if (marker or journal_rec is not None) else 'external'

                sc_reasons: list[str] = []
                if origin_kind == 'external' and not include_external_shortcuts:
                    sc_reasons.append(
                        'Atalho preexistente / não criado pela incorporação (exige revisão separada).'
                    )
                if sc_description.strip():
                    sc_reasons.append(
                        'Atalho possui descrição/tags próprias preenchidas; limpeza bloqueada para não descartar '
                        'essas informações (transfira ou revise as tags antes de remover).'
                    )
                if journal_rec and journal_rec.get('target_id') and target_id != journal_rec['target_id']:
                    sc_reasons.append(
                        'Destino atual do atalho diverge do destino registrado no diário da incorporação.'
                    )
                if not can_trash:
                    sc_reasons.append('Sem permissão para enviar este atalho à Lixeira (canTrash = False).')

                target_meta = None
                if not target_id:
                    sc_reasons.append('Atalho sem destino identificável.')
                else:
                    target_meta, target_err = fetch_target(target_id)
                    if target_meta is None:
                        sc_reasons.append(f'Destino do atalho inacessível ou não encontrado ({target_err}).')
                    else:
                        if target_meta.get('trashed'):
                            sc_reasons.append('Destino do atalho está na Lixeira.')
                        if target_meta.get('driveId') != self.bank:
                            sc_reasons.append('Destino do atalho está fora do Banco de Imagens.')
                        if target_meta.get('mimeType') in (FOLDER_MIME, SHORTCUT):
                            sc_reasons.append(
                                'Destino do atalho é uma pasta ou outro atalho (não é um arquivo real no Banco).'
                            )
                        if journal_rec and journal_rec.get('source_fingerprint'):
                            target_fp = fingerprint(target_meta)
                            if target_fp != tuple(journal_rec['source_fingerprint']):
                                sc_reasons.append(
                                    'Conteúdo (MD5/tamanho) do destino no Banco diverge do registrado na incorporação.'
                                )
                            elif (
                                journal_rec.get('source_sha256')
                                and target_meta.get('sha256Checksum')
                                and target_meta['sha256Checksum'] != journal_rec['source_sha256']
                            ):
                                sc_reasons.append(
                                    'SHA-256 do destino no Banco diverge do registrado na incorporação.'
                                )

                expected_fp = None
                if journal_rec and journal_rec.get('source_fingerprint'):
                    expected_fp = list(journal_rec['source_fingerprint'])
                elif target_meta and fingerprint(target_meta):
                    expected_fp = list(fingerprint(target_meta))

                expected_sha = ''
                if journal_rec and journal_rec.get('source_sha256'):
                    expected_sha = journal_rec['source_sha256']
                elif target_meta and target_meta.get('sha256Checksum'):
                    expected_sha = target_meta['sha256Checksum']

                sc_reasons = _unique_reasons(sc_reasons)
                sc_eligible = len(sc_reasons) == 0
                sc_row = {
                    'id': sc_id,
                    'folder_id': fid,
                    'name': sc_name,
                    'parts': node['parts'] + [sc_name],
                    'description': sc_description,
                    'target_id': target_id,
                    'target_name': target_meta.get('name', '') if target_meta else '',
                    'origin_kind': origin_kind,
                    'marker': marker,
                    'can_trash': can_trash,
                    'expected_target_fingerprint': expected_fp,
                    'expected_target_sha256': expected_sha,
                    'eligible': sc_eligible,
                    'error': ' '.join(sc_reasons),
                    'state': 'pending' if sc_eligible else 'blocked',
                }
                all_shortcuts.append(sc_row)
                shortcuts_by_folder[fid].append(sc_row)

        # Classificação de baixo para cima (das subpastas mais profundas para a raiz)
        for fid in sorted(order, key=lambda item_id: -nodes[item_id]['depth']):
            node = nodes[fid]
            reasons = list(node['direct_reasons'])

            if not node['can_trash']:
                if source_drive is None:
                    reasons.append(
                        'Sem permissão para enviar esta pasta à Lixeira '
                        '(no Meu Drive, normalmente exige ser proprietário da pasta).'
                    )
                else:
                    reasons.append(
                        'Sem permissão para enviar esta pasta à Lixeira '
                        '(em Drive compartilhado, exige permissão de Administrador ou Gerenciador de conteúdo).'
                    )
            if node['real_files']:
                sample = ', '.join(f['name'] for f in node['real_files'][:3])
                extra = '…' if len(node['real_files']) > 3 else ''
                reasons.append(f'Contém {len(node["real_files"])} arquivo(s) real(is) ({sample}{extra}).')
            if node['unidentified_items']:
                reasons.append(
                    f'Contém {len(node["unidentified_items"])} item(ns) não identificado(s) ou inconsistente(s).'
                )

            direct_scs = shortcuts_by_folder.get(fid, [])
            blocked_scs = [s for s in direct_scs if not s['eligible']]
            if blocked_scs:
                ext_only = [
                    s for s in blocked_scs
                    if s['origin_kind'] == 'external' and 'preexistente' in s['error']
                ]
                other_blocked = [s for s in blocked_scs if s not in ext_only]
                if ext_only:
                    sample_ext = ', '.join(s['name'] for s in ext_only[:3])
                    extra = '…' if len(ext_only) > 3 else ''
                    reasons.append(
                        f'Contém {len(ext_only)} atalho(s) preexistente(s) não criados pela incorporação ({sample_ext}{extra}).'
                    )
                if other_blocked:
                    reasons.append(
                        f'Contém {len(other_blocked)} atalho(s) bloqueado(s): {other_blocked[0]["name"]} — {other_blocked[0]["error"]}'
                    )

            child_nodes = [nodes[cid] for cid in node['child_folder_ids']]
            blocked_children = [c for c in child_nodes if not c['eligible']]
            if blocked_children:
                sample_sub = ', '.join(c['name'] for c in blocked_children[:3])
                extra = '…' if len(blocked_children) > 3 else ''
                reasons.append(f'Subpasta(s) bloqueada(s): {sample_sub}{extra}.')

            reasons = _unique_reasons(reasons)
            node['eligible'] = len(reasons) == 0
            node['error'] = ' '.join(reasons)
            node['state'] = 'pending' if node['eligible'] else 'blocked'

            node['direct_shortcut_count'] = len(direct_scs)
            node['direct_external_shortcut_count'] = sum(s['origin_kind'] == 'external' for s in direct_scs)
            node['direct_real_file_count'] = len(node['real_files'])
            node['subtree_shortcut_count'] = len(direct_scs) + sum(c['subtree_shortcut_count'] for c in child_nodes)
            node['subtree_external_shortcut_count'] = (
                node['direct_external_shortcut_count']
                + sum(c['subtree_external_shortcut_count'] for c in child_nodes)
            )
            node['subtree_real_file_count'] = (
                node['direct_real_file_count']
                + sum(c['subtree_real_file_count'] for c in child_nodes)
            )
            node['subtree_folder_count'] = len(child_nodes) + sum(c['subtree_folder_count'] for c in child_nodes)

        ordered_folders: list[dict] = []
        for pos, fid in enumerate(order):
            node = nodes[fid]
            ordered_folders.append({
                'id': node['id'],
                'position': pos,
                'name': node['name'],
                'parts': node['parts'],
                'path_str': node['path_str'],
                'depth': node['depth'],
                'parents': node['parents'],
                'tree_parent_id': node['tree_parent_id'],
                'child_folder_ids': list(node['child_folder_ids']),
                'can_trash': node['can_trash'],
                'can_list_children': node['can_list_children'],
                'direct_shortcut_count': node['direct_shortcut_count'],
                'direct_external_shortcut_count': node['direct_external_shortcut_count'],
                'direct_real_file_count': node['direct_real_file_count'],
                'subtree_shortcut_count': node['subtree_shortcut_count'],
                'subtree_external_shortcut_count': node['subtree_external_shortcut_count'],
                'subtree_real_file_count': node['subtree_real_file_count'],
                'subtree_folder_count': node['subtree_folder_count'],
                'eligible': node['eligible'],
                'error': node['error'],
                'state': node['state'],
            })

        plan = {
            'id': uuid.uuid4().hex,
            'created': time.time(),
            'source': {
                'id': source_meta['id'],
                'name': source_meta.get('name', source_meta['id']),
                'parents': list(source_meta.get('parents') or []),
                'driveId': source_drive,
            },
            'source_drive': source_drive,
            'bank': self.bank,
            'archive_drive': self.archive_drive,
            'migration_job_id': linked_job_id,
            'include_external_shortcuts': bool(include_external_shortcuts),
            'folders': ordered_folders,
            'shortcuts': all_shortcuts,
            'summary': {
                'total_folders': len(ordered_folders),
                'eligible_folders': sum(f['eligible'] for f in ordered_folders),
                'blocked_folders': sum(not f['eligible'] for f in ordered_folders),
                'total_shortcuts': len(all_shortcuts),
                'eligible_shortcuts': sum(s['eligible'] for s in all_shortcuts),
                'external_shortcuts': sum(s['origin_kind'] == 'external' for s in all_shortcuts),
                'real_files': sum(f['direct_real_file_count'] for f in ordered_folders),
            },
        }

        journal = MigrationJournal(self.db_name)
        try:
            journal.save_cleanup_plan(plan)
        finally:
            journal.close()
        return plan

    @staticmethod
    def descendant_folder_ids(folders_by_id: dict[str, dict], folder_id_root: str) -> set[str]:
        descendants: set[str] = set()
        stack = list((folders_by_id.get(folder_id_root) or {}).get('child_folder_ids') or [])
        while stack:
            cid = stack.pop()
            if cid in descendants:
                continue
            descendants.add(cid)
            child = folders_by_id.get(cid)
            if child:
                stack.extend(child.get('child_folder_ids') or [])
        return descendants

    def execute(self, job: str, selected_folder_ids) -> dict:
        """Envia à Lixeira os atalhos verificados e depois as pastas vazias, de baixo para cima."""
        if self.cfg.is_read_only() or self.cfg.is_sandbox():
            raise ValueError('A limpeza exige modo Produção e permissão de escrita.')
        assert_queue_empty(self.db_name)

        journal_path = MigrationJournal.journal_path_for(self.db_name)
        result = {
            'shortcuts_trashed': 0,
            'folders_trashed': 0,
            'reconciled': 0,
            'errors': [],
            'uncertain': [],
            'cancelled': False,
            'journal': str(journal_path),
        }

        with journal_execution_lock(journal_path):
            journal = MigrationJournal(self.db_name)
            try:
                plan = journal.load_cleanup(job)
                if plan['bank'] != self.bank:
                    raise ValueError('O ID do Banco de Imagens configurado mudou desde a análise.')
                source_drive = self._source_drive_for(plan)
                if source_drive is not None and not plan.get('archive_drive'):
                    raise ValueError(
                        'Esta revisão antiga em Drive compartilhado não registra o ID de _TestesBanco; '
                        'faça uma nova análise antes de executar.'
                    )
                if plan.get('archive_drive') and plan['archive_drive'] != self.archive_drive:
                    raise ValueError('O ID de _TestesBanco configurado mudou desde a análise.')
                if self._is_protected_drive(source_drive):
                    raise ValueError('A limpeza não pode atuar no Banco de Imagens nem em _TestesBanco.')

                selected_ids = set(selected_folder_ids)
                if not selected_ids:
                    return result

                folders_by_id = {f['id']: f for f in plan['folders']}
                for fid in selected_ids:
                    if fid not in folders_by_id:
                        raise ValueError('Pasta selecionada não pertence a esta revisão de limpeza.')
                    folder = folders_by_id[fid]
                    if not folder.get('eligible') or folder.get('state') == 'blocked':
                        raise ValueError(
                            f'Pasta bloqueada não pode ser limpa: {folder.get("path_str", fid)}.'
                        )
                    descendants = self.descendant_folder_ids(folders_by_id, fid)
                    missing_desc = [
                        cid for cid in descendants
                        if cid not in selected_ids and folders_by_id[cid].get('state') != 'completed'
                    ]
                    if missing_desc:
                        raise ValueError(
                            f'Não é possível limpar "{folder["path_str"]}" sem incluir todas as suas subpastas.'
                        )

                # Revalida no diário se não surgiu nenhuma incorporação em aberto/incerta nas pastas selecionadas
                ctx = journal.migration_context_for_folders(
                    selected_ids,
                    linked_job_id=plan.get('migration_job_id') or None,
                )
                if ctx['blocked_folders']:
                    first_fid = next(iter(ctx['blocked_folders']))
                    first_name = folders_by_id.get(first_fid, {}).get('path_str', first_fid)
                    first_reason = ctx['blocked_folders'][first_fid][0]
                    raise ValueError(
                        f'Limpeza bloqueada por pendência no diário de incorporação em "{first_name}": {first_reason}'
                    )

                target_folders = [
                    folders_by_id[fid]
                    for fid in selected_ids
                    if folders_by_id[fid].get('state') != 'completed'
                ]
                if not target_folders:
                    return result

                # Ordem estritamente de baixo para cima: subpastas mais profundas primeiro
                target_folders.sort(key=lambda f: (-f['depth'], -f['position']))

                # Revalida toda a cadeia de ancestrais até a origem aprovada antes de qualquer gravação
                self._verify_ancestors_for_folders(folders_by_id, target_folders, source_drive)

                shortcuts_by_folder: dict[str, list[dict]] = defaultdict(list)
                for sc in plan['shortcuts']:
                    shortcuts_by_folder[sc['folder_id']].append(sc)

                total_folders = len(target_folders)
                for idx, folder in enumerate(target_folders):
                    self.check_cancelled()
                    self.progress(
                        int(idx * 100 / total_folders),
                        f'Limpando pasta {idx + 1:,}/{total_folders:,}: {folder["path_str"]}',
                    )
                    try:
                        self._clean_one_folder(
                            journal,
                            plan,
                            folders_by_id,
                            folder,
                            shortcuts_by_folder.get(folder['id'], []),
                            result,
                        )
                    except DedupCancelled:
                        raise
                    except Exception as exc:
                        if folder.get('state') != 'uncertain':
                            journal.cleanup_folder(job, folder, 'error', str(exc))
                        result['errors'].append(f'{folder["path_str"]}: {exc}')
                        break
            except DedupCancelled:
                result['cancelled'] = True
            finally:
                journal.close()
        return result

    def _verify_ancestors_for_folders(
        self,
        folders_by_id: dict[str, dict],
        folders: list[dict],
        source_drive: str | None = None,
    ) -> None:
        """Revalida ao vivo todos os ancestrais (até a raiz analisada) antes de mexer em um ramo."""
        ancestor_ids: list[str] = []
        seen: set[str] = set()
        for folder in folders:
            chain: list[str] = []
            cur = folder.get('tree_parent_id')
            while cur and cur not in seen and cur in folders_by_id:
                seen.add(cur)
                chain.append(cur)
                cur = folders_by_id[cur].get('tree_parent_id')
            ancestor_ids.extend(reversed(chain))

        for anc_id in ancestor_ids:
            self.check_cancelled()
            anc = folders_by_id[anc_id]
            fresh_anc = self.api.get(anc_id)
            if fresh_anc.get('trashed'):
                raise ValueError(
                    f'A pasta ancestral "{anc["path_str"]}" está na Lixeira; '
                    'faça uma nova análise antes de limpar.'
                )
            self._validate_folder_live(
                fresh_anc, anc, source_drive, require_can_trash=False, require_can_list=False,
            )

    def _clean_one_folder(
        self,
        journal: MigrationJournal,
        plan: dict,
        folders_by_id: dict[str, dict],
        folder: dict,
        folder_shortcuts: list[dict],
        result: dict,
    ) -> None:
        job = plan['id']
        fid = folder['id']
        source_drive = self._source_drive_for(plan)
        fresh_folder = self.api.get(fid)

        # 1. Reconciliação caso a pasta já tenha ido à Lixeira em tentativa interrompida
        if fresh_folder.get('trashed'):
            if folder.get('state') in ('trashing', 'uncertain', 'error') and fresh_folder.get('mimeType') == FOLDER_MIME:
                for sc in folder_shortcuts:
                    if sc.get('state') == 'completed':
                        continue
                    fresh_sc = self.api.get(sc['id'])
                    if not fresh_sc.get('trashed'):
                        raise ValueError(
                            f'Pasta "{folder["name"]}" está na Lixeira, mas o atalho "{sc["name"]}" '
                            'ainda consta ativo; confira manualmente no Drive.'
                        )
                    journal.cleanup_shortcut(job, sc, 'completed')
                    result['reconciled'] += 1
                journal.cleanup_folder(job, folder, 'completed')
                result['reconciled'] += 1
                return
            raise ValueError(
                f'Pasta "{folder["name"]}" já foi enviada à Lixeira por ação externa; faça uma nova análise.'
            )

        self._verify_ancestors_for_folders(folders_by_id, [folder], source_drive)
        self._validate_folder_live(fresh_folder, folder, source_drive)

        # 2. Antes de mexer nos atalhos, confirma ao vivo que não surgiu nenhum arquivo real ou subpasta inesperada
        live_children = self.api.children_of(fid, source_drive)
        planned_sc_ids = {sc['id'] for sc in folder_shortcuts}
        unexpected = [c for c in live_children if c.get('id') not in planned_sc_ids]
        if unexpected:
            sample = ', '.join(x.get('name', x.get('id', '')) for x in unexpected[:3])
            extra = '…' if len(unexpected) > 3 else ''
            raise ValueError(
                f'Pasta "{folder["name"]}" contém {len(unexpected)} item(ns) não previsto(s) '
                f'na prévia ({sample}{extra}). Nenhuma alteração feita nesta pasta.'
            )

        # 3. Envia cada atalho verificado à Lixeira por ID, confirmando o alvo no Banco
        #    e revalidando a pasta e seus ancestrais imediatamente antes de cada envio
        for sc in folder_shortcuts:
            if sc.get('state') == 'completed':
                continue
            self.check_cancelled()
            self._trash_one_shortcut(journal, plan, folders_by_id, folder, sc, result)

        # 4. Vincula o estado/ETag da pasta ANTES da listagem de vazio e confirma que não mudou após listar.
        #    A gravação usa o próprio snapshot anterior (If-Match), nunca um ETag mais novo obtido depois.
        self.check_cancelled()
        self._verify_ancestors_for_folders(folders_by_id, [folder], source_drive)
        snapshot_folder = self.api.get(fid)
        if snapshot_folder.get('trashed'):
            raise ValueError(
                f'Pasta "{folder["name"]}" mudou para a Lixeira externamente durante a limpeza.'
            )
        self._validate_folder_live(snapshot_folder, folder, source_drive)
        if not snapshot_folder.get('version') and not snapshot_folder.get('_etag'):
            raise ValueError(
                f'Não foi possível obter versão/ETag da pasta "{folder["name"]}" antes da conferência de vazio.'
            )

        remaining = self.api.children_of(fid, source_drive)
        if remaining:
            sample = ', '.join(x.get('name', x.get('id', '')) for x in remaining[:3])
            extra = '…' if len(remaining) > 3 else ''
            raise ValueError(
                f'Pasta "{folder["name"]}" não está vazia na releitura ao vivo '
                f'({len(remaining)} item(ns) restante(s): {sample}{extra}). Pasta preservada.'
            )

        verify_folder = self.api.get(fid)
        if verify_folder.get('trashed'):
            raise ValueError(
                f'Pasta "{folder["name"]}" mudou para a Lixeira externamente durante a limpeza.'
            )
        self._validate_folder_live(verify_folder, folder, source_drive)
        if (
            verify_folder.get('version') != snapshot_folder.get('version')
            or verify_folder.get('_etag') != snapshot_folder.get('_etag')
        ):
            raise ValueError(
                f'Pasta "{folder["name"]}" mudou durante a conferência de conteúdo '
                '(possível novo arquivo ou alteração concorrente). Limpeza interrompida sem excluir a pasta.'
            )

        journal.cleanup_folder(job, folder, 'trashing')
        try:
            self.api.update(snapshot_folder, body={'trashed': True})
        except Exception as exc:
            journal.cleanup_folder(job, folder, 'uncertain', f'Resposta incerta ao enviar pasta à Lixeira: {exc}')
            result['uncertain'].append(fid)
            raise RuntimeError(f'Resposta incerta ao enviar pasta à Lixeira: {exc}') from exc

        confirmed_folder = self.api.get(fid)
        if not confirmed_folder.get('trashed'):
            msg = 'Envio da pasta à Lixeira não foi confirmado na leitura de retorno.'
            journal.cleanup_folder(job, folder, 'uncertain', msg)
            result['uncertain'].append(fid)
            raise RuntimeError(msg)

        journal.cleanup_folder(job, folder, 'completed')
        result['folders_trashed'] += 1

    def _validate_folder_live(
        self,
        fresh_folder: dict,
        planned_folder: dict,
        source_drive: str | None = None,
        *,
        require_can_trash: bool = True,
        require_can_list: bool = True,
    ) -> None:
        if fresh_folder.get('mimeType') != FOLDER_MIME:
            raise ValueError(f'Item "{planned_folder["name"]}" não é mais uma pasta.')
        if self._is_protected_drive(source_drive) or self._is_protected_drive(fresh_folder.get('driveId')):
            raise ValueError('A limpeza não pode atuar no Banco de Imagens nem em _TestesBanco.')
        if fresh_folder.get('driveId') != source_drive:
            raise ValueError(
                f'Pasta "{planned_folder["name"]}" mudou de Drive desde a análise; faça uma nova análise.'
            )
        if fresh_folder.get('name') != planned_folder['name']:
            raise ValueError(
                f'Pasta "{planned_folder["name"]}" foi renomeada desde a análise; faça uma nova análise.'
            )
        if (fresh_folder.get('parents') or []) != (planned_folder.get('parents') or []):
            raise ValueError(
                f'Pasta "{planned_folder["name"]}" mudou de local desde a análise; faça uma nova análise.'
            )
        if source_drive is None:
            if self._is_own_my_drive_root(fresh_folder):
                raise ValueError('A raiz de Meu Drive nunca pode ser enviada à Lixeira.')
        elif fresh_folder.get('id') == source_drive or not fresh_folder.get('parents'):
            raise ValueError('A raiz de um Drive compartilhado nunca pode ser enviada à Lixeira.')
        if require_can_list and not (fresh_folder.get('capabilities') or {}).get('canListChildren'):
            raise ValueError(
                f'Sem confirmação de visibilidade do conteúdo da pasta "{planned_folder["name"]}" '
                '(canListChildren != True); pasta preservada.'
            )
        if require_can_trash and not (fresh_folder.get('capabilities') or {}).get('canTrash'):
            raise ValueError(
                f'Sem permissão para enviar a pasta "{planned_folder["name"]}" à Lixeira (canTrash = False).'
            )

    def _trash_one_shortcut(
        self,
        journal: MigrationJournal,
        plan: dict,
        folders_by_id: dict[str, dict],
        folder: dict,
        sc: dict,
        result: dict,
    ) -> None:
        job = plan['id']
        sc_id = sc['id']
        fid = folder['id']
        source_drive = self._source_drive_for(plan)
        fresh_sc = self.api.get(sc_id)

        if fresh_sc.get('trashed'):
            if sc.get('state') in ('trashing', 'uncertain', 'error') and fresh_sc.get('mimeType') == SHORTCUT:
                journal.cleanup_shortcut(job, sc, 'completed')
                result['reconciled'] += 1
                return
            raise ValueError(
                f'Atalho "{sc["name"]}" já foi enviado à Lixeira externamente; faça uma nova análise.'
            )

        if fresh_sc.get('mimeType') != SHORTCUT:
            raise ValueError(f'Item "{sc["name"]}" deixou de ser um atalho.')
        if fresh_sc.get('driveId') != source_drive or fresh_sc.get('parents') != [fid]:
            raise ValueError(f'Atalho "{sc["name"]}" mudou de pasta ou Drive desde a análise.')
        if fresh_sc.get('name') != sc['name']:
            raise ValueError(f'Atalho "{sc["name"]}" foi renomeado desde a análise.')
        if (fresh_sc.get('description') or '').strip():
            raise ValueError(
                f'Atalho "{sc["name"]}" possui descrição/tags preenchidas; '
                'limpeza bloqueada para não descartar essas informações.'
            )
        target_id = (fresh_sc.get('shortcutDetails') or {}).get('targetId') or ''
        if not target_id or target_id != sc.get('target_id'):
            raise ValueError(f'Destino do atalho "{sc["name"]}" mudou desde a análise.')
        if not plan.get('include_external_shortcuts'):
            expected_marker = sc.get('marker') or ''
            live_marker = (fresh_sc.get('appProperties') or {}).get(MARKER) or ''
            if expected_marker and live_marker != expected_marker:
                raise ValueError(f'Marcador de incorporação do atalho "{sc["name"]}" foi alterado.')
            if not expected_marker and sc.get('origin_kind') != 'migration':
                raise ValueError(f'Atalho "{sc["name"]}" não foi criado pela incorporação.')
        if not (fresh_sc.get('capabilities') or {}).get('canTrash'):
            raise ValueError(f'Sem permissão para enviar o atalho "{sc["name"]}" à Lixeira (canTrash = False).')

        # Revalida o destino real no Banco de Imagens imediatamente antes de remover o atalho
        fresh_target = self.api.get(target_id)
        if (
            fresh_target.get('trashed')
            or fresh_target.get('driveId') != self.bank
            or fresh_target.get('mimeType') in (FOLDER_MIME, SHORTCUT)
        ):
            raise ValueError(
                f'Destino do atalho "{sc["name"]}" não está mais confirmado como arquivo ativo no Banco de Imagens.'
            )
        expected_fp = sc.get('expected_target_fingerprint')
        if expected_fp is not None:
            live_fp = fingerprint(fresh_target)
            if not live_fp or list(live_fp) != list(expected_fp):
                raise ValueError(
                    f'Conteúdo (MD5/tamanho) do destino do atalho "{sc["name"]}" mudou no Banco de Imagens.'
                )
        expected_sha = sc.get('expected_target_sha256') or ''
        if expected_sha and fresh_target.get('sha256Checksum') and fresh_target['sha256Checksum'] != expected_sha:
            raise ValueError(
                f'SHA-256 do destino do atalho "{sc["name"]}" mudou no Banco de Imagens.'
            )

        # Prepara a escrita condicional e revalida a pasta e toda a cadeia de ancestrais
        # imediatamente antes de enviar o atalho à Lixeira.
        request = self.api.prepare_update_request(fresh_sc, body={'trashed': True})
        self._verify_ancestors_for_folders(folders_by_id, [folder], source_drive)
        live_folder = self.api.get(fid)
        if live_folder.get('trashed'):
            raise ValueError(
                f'Pasta "{folder["name"]}" mudou para a Lixeira externamente durante a limpeza.'
            )
        self._validate_folder_live(live_folder, folder, source_drive)
        self.check_cancelled()

        journal.cleanup_shortcut(job, sc, 'trashing')
        try:
            request.execute()
        except Exception as exc:
            journal.cleanup_shortcut(job, sc, 'uncertain', f'Resposta incerta ao enviar atalho à Lixeira: {exc}')
            result['uncertain'].append(sc_id)
            raise RuntimeError(f'Resposta incerta ao enviar atalho "{sc["name"]}" à Lixeira: {exc}') from exc

        confirmed_sc = self.api.get(sc_id)
        if not confirmed_sc.get('trashed'):
            msg = f'Envio do atalho "{sc["name"]}" à Lixeira não foi confirmado na leitura de retorno.'
            journal.cleanup_shortcut(job, sc, 'uncertain', msg)
            result['uncertain'].append(sc_id)
            raise RuntimeError(msg)

        journal.cleanup_shortcut(job, sc, 'completed')
        result['shortcuts_trashed'] += 1


class SourceFolderCleanupWorker(QObject):
    progress = pyqtSignal(int, str)
    finished = pyqtSignal(dict)
    failed = pyqtSignal(str)

    def __init__(
        self,
        service,
        db_name,
        *,
        source=None,
        migration_job_id=None,
        include_external_shortcuts=False,
        job=None,
        selected_folders=(),
    ):
        super().__init__()
        self.service = service
        self.db_name = db_name
        self.source = source
        self.migration_job_id = migration_job_id
        self.include_external_shortcuts = include_external_shortcuts
        self.job = job
        self.selected_folders = selected_folders
        self.cancelled = False

    def cancel(self):
        self.cancelled = True

    def run(self):
        try:
            engine = SourceFolderCleanup(
                self.service,
                self.db_name,
                ConfigManager(),
                lambda: self.cancelled,
                self.progress.emit,
            )
            if self.job:
                result = engine.execute(self.job, self.selected_folders)
            else:
                result = engine.scan(
                    self.source,
                    migration_job_id=self.migration_job_id,
                    include_external_shortcuts=self.include_external_shortcuts,
                )
            self.finished.emit(result)
        except DedupCancelled:
            self.finished.emit({'cancelled': True})
        except Exception as exc:
            self.failed.emit(str(exc))
