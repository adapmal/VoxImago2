"""Preparacao cancelavel de miniaturas por pasta ("Preparar miniaturas desta pasta").

Atende tanto maquinas com arquivos locais (InSync) quanto maquinas com Google Drive
Desktop em modo somente-online, abastecendo apenas o cache proprio do VoxImago sem
modificar nem baixar arquivos originais automaticamente.
"""

from __future__ import annotations

from dataclasses import dataclass, asdict
import logging
import os
import sqlite3
import threading
import uuid
from typing import Any

from PyQt6.QtCore import QObject, pyqtSignal

from src.database.database import to_canonical_id
from src.services.drive_link_validator import (
    GoogleApiClientAdapter,
    MetadataValidationCancelled,
    analyze_metadata_link_validations,
    apply_metadata_link_validations,
    extract_local_rel_parts,
    index_local_folder_entries,
)
from src.services.snapshot_management import local_backup
from src.services.thumbnail_service import (
    PRIORITY_PREWARM,
    THUMBNAIL_MODE_AUTO,
    THUMBNAIL_MODE_CLOUD_ONLY,
    THUMBNAIL_MODE_LOCAL_ONLY,
    THUMBNAIL_MODE_PREFER_CLOUD,
    ThumbnailOutcome,
    ThumbnailService,
    classify_thumbnail_block_reason,
    item_supports_thumbnail,
    normalize_thumbnail_mode,
    resolve_thumbnail_for_item,
)
from src.ui.thumbnails import ThumbnailCache
from src.utils.exif_utils import classify_media_residency, strip_win_long_path_prefix, win_long_path


@dataclass
class PrewarmStats:
    total: int = 0
    done: int = 0
    cached: int = 0
    generated_local: int = 0
    downloaded_cloud: int = 0
    unavailable_online_only: int = 0
    blocked_unvalidated_link: int = 0
    blocked_missing_drive_link: int = 0
    blocked_no_cloud_thumbnail: int = 0
    blocked_auth_or_network: int = 0
    blocked_other_online_only: int = 0
    failed: int = 0
    failed_other: int = 0
    cancelled: bool = False

    def has_pending(self) -> bool:
        return (self.unavailable_online_only > 0) or (self.failed > 0)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _norm_path(path: str) -> str:
    return os.path.normcase(os.path.normpath(path))


def collect_folder_thumbnail_items(
    folder_path: str,
    *,
    db_name: str | None = None,
    include_subfolders: bool = False,
    cancel_check=None,
) -> list[dict[str, Any]]:
    """Coleta itens elegiveis da pasta a partir do banco local + metadados de diretorio (sem abrir arquivos)."""
    if not folder_path:
        return []
    abs_folder = os.path.normpath(os.path.abspath(folder_path))
    norm_folder = _norm_path(abs_folder)
    prefix = norm_folder.rstrip('\\/') + os.sep

    by_norm_path: dict[str, dict[str, Any]] = {}

    # 1. Ler do banco local (preserva webContentLink, thumbnailLink, thumbnailRotation, size e modifiedTime exatos).
    if db_name and os.path.exists(db_name):
        conn = None
        try:
            conn = sqlite3.connect(f'file:{db_name}?mode=ro', uri=True, timeout=5.0)
            cur = conn.cursor()
            like_prefix = abs_folder.rstrip('\\/') + os.sep + '%'
            cur.execute(
                """
                SELECT file_id, name, path, mimeType, source,
                       COALESCE(thumbnailLink, ''), COALESCE(size, 0),
                       COALESCE(modifiedTime, 0), COALESCE(webContentLink, ''),
                       COALESCE(thumbnailRotation, 0)
                FROM files
                WHERE source = 'local' AND path IS NOT NULL AND path LIKE ? COLLATE NOCASE
                ORDER BY name COLLATE NOCASE
                """,
                (like_prefix,),
            )
            for row in cur.fetchall():
                if cancel_check and cancel_check():
                    break
                raw_path = row[2] or ''
                if not raw_path:
                    continue
                np = _norm_path(raw_path)
                if not np.startswith(prefix):
                    continue
                if not include_subfolders:
                    if _norm_path(os.path.dirname(raw_path)) != norm_folder:
                        continue
                item = {
                    'id': row[0],
                    'file_id': row[0],
                    'name': row[1] or os.path.basename(raw_path),
                    'path': raw_path,
                    'mimeType': row[3] or '',
                    'source': row[4] or 'local',
                    'thumbnailLink': row[5] or '',
                    'size': int(row[6] or 0),
                    'modifiedTime': int(row[7] or 0),
                    'webContentLink': row[8] or '',
                    'thumbnailRotation': int(row[9] or 0),
                }
                if item_supports_thumbnail(item):
                    by_norm_path[np] = item
        except Exception:
            logging.debug('Falha ao consultar itens da pasta no SQLite para pre-geracao.', exc_info=True)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    # 2. Complementar com arquivos existentes na pasta ainda nao presentes no SQLite (somente scandir/stat, suporta MAX_PATH).
    if os.path.isdir(win_long_path(abs_folder)):
        stack = [strip_win_long_path_prefix(abs_folder)]
        while stack:
            if cancel_check and cancel_check():
                break
            cur_dir = stack.pop(0)
            try:
                with os.scandir(win_long_path(cur_dir)) as it:
                    entries = list(it)
            except OSError:
                continue
            entries.sort(key=lambda e: e.name.casefold())
            for entry in entries:
                if cancel_check and cancel_check():
                    break
                clean_entry_path = strip_win_long_path_prefix(entry.path)
                try:
                    if entry.is_dir(follow_symlinks=False):
                        if include_subfolders:
                            stack.append(clean_entry_path)
                        continue
                    if not entry.is_file(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                np = _norm_path(clean_entry_path)
                if np in by_norm_path:
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                canon_entry = to_canonical_id(clean_entry_path)
                item = {
                    'id': canon_entry,
                    'file_id': canon_entry,
                    'name': entry.name,
                    'path': canon_entry,
                    'mimeType': '',
                    'source': 'local',
                    'thumbnailLink': '',
                    'size': int(st.st_size),
                    'modifiedTime': int(st.st_mtime),
                    'webContentLink': '',
                    'thumbnailRotation': 0,
                }
                if item_supports_thumbnail(item):
                    by_norm_path[np] = item

    items = list(by_norm_path.values())
    items.sort(key=lambda x: ((x.get('path') or '').casefold(), (x.get('name') or '').casefold()))
    return items


def prefetch_folder_thumbnail_links(
    service,
    folder_path: str,
    *,
    drive_id: str | None = None,
    include_subfolders: bool = False,
    api_lock: threading.Lock | None = None,
    cancel_check=None,
    max_folders: int = 40,
) -> dict[str, str]:
    """Busca thumbnailLinks frescos da pasta no Google Drive em lote (chaveados por drive_id, nunca por nome)."""
    if service is None or not folder_path:
        return {}
    lock = api_lock or threading.Lock()
    try:
        from src.utils.utils import resolve_drive_folder_id_by_path
        with lock:
            root_drive_folder_id = resolve_drive_folder_id_by_path(service, folder_path)
    except Exception:
        logging.debug('Nao foi possivel resolver pasta no Drive para prefetch de miniaturas.', exc_info=True)
        return {}

    if not root_drive_folder_id:
        return {}

    links: dict[str, str] = {}
    queue = [root_drive_folder_id]
    visited: set[str] = set()
    base_kwargs: dict[str, Any] = {
        'supportsAllDrives': True,
        'includeItemsFromAllDrives': True,
        'pageSize': 1000,
    }
    if drive_id:
        base_kwargs['corpora'] = 'drive'
        base_kwargs['driveId'] = drive_id

    while queue and len(visited) < max_folders:
        if cancel_check and cancel_check():
            break
        cur_fid = queue.pop(0)
        if cur_fid in visited:
            continue
        visited.add(cur_fid)
        escaped = cur_fid.replace("'", "\\'")
        page_token = None
        while True:
            if cancel_check and cancel_check():
                break
            kw = dict(
                base_kwargs,
                q=f"'{escaped}' in parents and trashed = false",
                fields='nextPageToken,files(id,mimeType,hasThumbnail,thumbnailLink)',
            )
            if page_token:
                kw['pageToken'] = page_token
            try:
                with lock:
                    resp = service.files().list(**kw).execute()
            except Exception:
                logging.debug('Falha no prefetch de thumbnailLinks para pasta %s.', cur_fid, exc_info=True)
                break
            for f in resp.get('files', []):
                fid = f.get('id')
                if not fid:
                    continue
                if f.get('mimeType') == 'application/vnd.google-apps.folder':
                    if include_subfolders and fid not in visited:
                        queue.append(fid)
                    continue
                tlink = (f.get('thumbnailLink') or '').strip()
                has_t = bool(f.get('hasThumbnail', bool(tlink)))
                links[fid] = tlink if (has_t and tlink) else ''
            page_token = resp.get('nextPageToken')
            if not page_token:
                break

    return links


class FolderThumbnailPrewarmWorker(QObject):
    """Worker cancelavel para o dialogo 'Preparar miniaturas desta pasta'."""

    progress = pyqtSignal(dict, str)  # (stats_dict, status_message)
    finished = pyqtSignal(dict)       # stats_dict
    failed = pyqtSignal(str)

    def __init__(
        self,
        folder_path: str,
        *,
        db_name: str | None = None,
        thumbnail_service: ThumbnailService | None = None,
        service=None,
        drive_id: str | None = None,
        mode: str = THUMBNAIL_MODE_AUTO,
        include_subfolders: bool = False,
        max_inflight: int = 6,
    ):
        super().__init__()
        self.folder_path = folder_path
        self.db_name = db_name
        self.thumbnail_service = thumbnail_service
        self.service = service
        self.drive_id = drive_id
        self.mode = normalize_thumbnail_mode(mode)
        self.include_subfolders = bool(include_subfolders)
        self.max_inflight = max(1, int(max_inflight))
        self._cancel_event = threading.Event()
        self._batch_tag = f'prewarm-{uuid.uuid4().hex[:10]}'
        self._cond = threading.Condition()
        self._inflight = 0

    def _cancel_queued_in_service(self) -> None:
        if self.thumbnail_service is None:
            return
        removed = self.thumbnail_service.cancel_batch(self._batch_tag)
        with self._cond:
            if removed:
                self._inflight = max(0, self._inflight - removed)
            self._cond.notify_all()

    def cancel(self) -> None:
        self._cancel_event.set()
        self._cancel_queued_in_service()

    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def _record_outcome(self, stats: PrewarmStats, outcome: ThumbnailOutcome) -> None:
        stats.done += 1
        if outcome.status == 'cached':
            stats.cached += 1
        elif outcome.status == 'generated_local':
            stats.generated_local += 1
        elif outcome.status == 'downloaded_cloud':
            stats.downloaded_cloud += 1
        elif outcome.status == 'unavailable_online_only':
            stats.unavailable_online_only += 1
            reason = classify_thumbnail_block_reason(outcome.status, outcome.detail)
            if reason == 'unvalidated_link':
                stats.blocked_unvalidated_link += 1
            elif reason == 'missing_drive_link':
                stats.blocked_missing_drive_link += 1
            elif reason == 'drive_no_thumbnail':
                stats.blocked_no_cloud_thumbnail += 1
            elif reason == 'auth_or_network':
                stats.blocked_auth_or_network += 1
            else:
                stats.blocked_other_online_only += 1
        else:
            stats.failed += 1
            if classify_thumbnail_block_reason(outcome.status, outcome.detail) == 'auth_or_network':
                stats.blocked_auth_or_network += 1
            else:
                stats.failed_other += 1

    def run(self) -> None:
        stats = PrewarmStats()
        try:
            self.progress.emit(stats.to_dict(), 'Listando arquivos da pasta...')
            items = collect_folder_thumbnail_items(
                self.folder_path,
                db_name=self.db_name,
                include_subfolders=self.include_subfolders,
                cancel_check=self.is_cancelled,
            )
            if self.is_cancelled():
                stats.cancelled = True
                self.finished.emit(stats.to_dict())
                return

            stats.total = len(items)
            if not items:
                self.progress.emit(stats.to_dict(), 'Nenhuma mídia compatível encontrada nesta pasta.')
                self.finished.emit(stats.to_dict())
                return

            # 1. Separar o que ja esta no cache proprio do VoxImago (regra 1 & 4: nao refazer o que ja existe).
            pending: list[dict[str, Any]] = []
            for item in items:
                if self.is_cancelled():
                    stats.cancelled = True
                    self.finished.emit(stats.to_dict())
                    return
                if ThumbnailCache.is_thumbnail_cached(item):
                    stats.done += 1
                    stats.cached += 1
                else:
                    pending.append(item)

            self.progress.emit(
                stats.to_dict(),
                f'{stats.cached:,} já em cache · {len(pending):,} para preparar...',
            )
            if not pending:
                self.finished.emit(stats.to_dict())
                return

            # 2. Se houver necessidade de nuvem e Drive conectado, fazer prefetch em lote dos thumbnailLinks da pasta.
            fresh_links: dict[str, str] | None = None
            need_cloud = False
            if self.service is not None and self.mode != THUMBNAIL_MODE_LOCAL_ONLY:
                if self.mode in (THUMBNAIL_MODE_CLOUD_ONLY, THUMBNAIL_MODE_PREFER_CLOUD):
                    need_cloud = True
                else:
                    for sample in pending[:20]:
                        lpath = sample.get('path') or ''
                        if not lpath or classify_media_residency(lpath)[0] != 'resident':
                            need_cloud = True
                            break

            if need_cloud and not self.is_cancelled():
                self.progress.emit(stats.to_dict(), 'Consultando links de miniaturas no Google Drive...')
                api_lk = getattr(self.thumbnail_service, '_api_lock', None)
                fetched = prefetch_folder_thumbnail_links(
                    self.service,
                    self.folder_path,
                    drive_id=self.drive_id,
                    include_subfolders=self.include_subfolders,
                    api_lock=api_lk,
                    cancel_check=self.is_cancelled,
                )
                if fetched:
                    fresh_links = fetched

            if self.is_cancelled():
                stats.cancelled = True
                self.finished.emit(stats.to_dict())
                return

            # 3. Processar pendentes em baixa prioridade atraves do ThumbnailService compartilhado
            #    (mantem prioridade para painel/grade e preserva tudo ja salvo se cancelar).
            if self.thumbnail_service is not None:
                self._run_via_service(stats, pending, fresh_links)
            else:
                self._run_direct(stats, pending, fresh_links)

            stats.cancelled = self.is_cancelled()
            if stats.cancelled:
                final_msg = 'Preparação cancelada (miniaturas concluídas preservadas).'
            elif stats.has_pending():
                final_msg = 'Preparação concluída com pendências.'
            else:
                final_msg = 'Preparação de miniaturas concluída.'
            self.progress.emit(stats.to_dict(), final_msg)
            self.finished.emit(stats.to_dict())
        except Exception as exc:
            logging.exception('Erro durante preparacao de miniaturas da pasta.')
            self.failed.emit(str(exc))

    def _run_direct(
        self,
        stats: PrewarmStats,
        pending: list[dict[str, Any]],
        fresh_links: dict[str, str] | None,
    ) -> None:
        api_lock = threading.Lock()
        auth_lock = threading.Lock()
        for idx, item in enumerate(pending, 1):
            if self.is_cancelled():
                return
            outcome = resolve_thumbnail_for_item(
                item,
                service=self.service,
                db_name=self.db_name,
                mode=self.mode,
                size=(256, 256),
                fresh_links=fresh_links,
                api_lock=api_lock,
                auth_lock=auth_lock,
            )
            self._record_outcome(stats, outcome)
            if idx == 1 or idx % 5 == 0 or idx == len(pending):
                self.progress.emit(
                    stats.to_dict(),
                    f'Preparando ({stats.done:,}/{stats.total:,}): {item.get("name", "")}',
                )

    def _run_via_service(
        self,
        stats: PrewarmStats,
        pending: list[dict[str, Any]],
        fresh_links: dict[str, str] | None,
    ) -> None:
        last_name = ''

        def on_item_done(outcome: ThumbnailOutcome) -> None:
            with self._cond:
                self._record_outcome(stats, outcome)
                self._inflight = max(0, self._inflight - 1)
                snapshot = stats.to_dict()
                cur_name = last_name
                self._cond.notify_all()
            if snapshot['done'] == 1 or snapshot['done'] % 3 == 0 or snapshot['done'] == snapshot['total']:
                self.progress.emit(
                    snapshot,
                    f'Preparando ({snapshot["done"]:,}/{snapshot["total"]:,}): {cur_name}',
                )

        for item in pending:
            with self._cond:
                while self._inflight >= self.max_inflight and not self.is_cancelled():
                    self._cond.wait(timeout=0.1)
                if self.is_cancelled():
                    break
                self._inflight += 1
                last_name = item.get('name', '')

            item_finished = threading.Event()

            def _cb(outcome: ThumbnailOutcome, ev=item_finished) -> None:
                if not ev.is_set():
                    ev.set()
                    on_item_done(outcome)

            accepted = self.thumbnail_service.request(
                item,
                priority=PRIORITY_PREWARM,
                size=(256, 256),
                fresh_links=fresh_links,
                batch_tag=self._batch_tag,
                on_done=_cb,
                mode_override=self.mode,
            )
            if not accepted and not item_finished.is_set():
                with self._cond:
                    self._inflight = max(0, self._inflight - 1)
                    stats.done += 1
                    stats.failed += 1
                    self._cond.notify_all()

        # Se cancelou, limpar da fila tarefas nao iniciadas e aguardar apenas as em andamento terminarem.
        if self.is_cancelled():
            self._cancel_queued_in_service()

        with self._cond:
            while self._inflight > 0:
                self._cond.wait(timeout=0.2)
                if self.thumbnail_service._shutdown:
                    break


class FolderLinkValidationWorker(QObject):
    """Worker cancelavel para validacao direcionada de vinculos da pasta (somente metadados)."""

    progress = pyqtSignal(int, int, str)  # (done, total, status_message)
    finished = pyqtSignal(dict)           # summary dict
    failed = pyqtSignal(str)

    def __init__(
        self,
        folder_path: str,
        *,
        db_name: str,
        service,
        scan_roots: tuple[str, ...] | list[str],
        drive_id: str | None = None,
        include_subfolders: bool = False,
        api_lock: threading.Lock | None = None,
        repair_catalog: bool = False,
    ):
        super().__init__()
        self.folder_path = folder_path
        self.db_name = db_name
        self.service = service
        self.scan_roots = tuple(scan_roots or ())
        self.drive_id = drive_id
        self.include_subfolders = bool(include_subfolders)
        self.api_lock = api_lock
        self.repair_catalog = repair_catalog
        self._cancel_event = threading.Event()

    def cancel(self) -> None:
        self._cancel_event.set()

    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def run(self) -> None:
        result = {'cancelled': False, 'summary': {}, 'applied_counts': {},
                  'index_summary': {}, 'backup_path': '', 'skipped_total': 0,
                  'skipped_by_reason': {}}
        try:
            if self.is_cancelled():
                raise MetadataValidationCancelled()
            if self.repair_catalog:
                # Validar o escopo antes de qualquer acesso ao disco da pasta.
                if not self.drive_id or extract_local_rel_parts(self.folder_path, self.scan_roots) is None:
                    raise ValueError('Pasta fora da raiz configurada ou Drive nao configurado. Reparo bloqueado.')
                self.progress.emit(0, 0, 'Criando backup consistente do catálogo local...')
                result['backup_path'] = local_backup(self.db_name)
                if not result['backup_path']:
                    raise RuntimeError('Backup não confirmado; nenhuma alteração autorizada.')
                if self.is_cancelled():
                    raise MetadataValidationCancelled()
                self.progress.emit(0, 0, 'Incluindo entradas ausentes desta pasta (sem abrir originais)...')
                result['index_summary'] = index_local_folder_entries(
                    db_name=self.db_name, folder_path=self.folder_path,
                    include_subfolders=self.include_subfolders,
                    cancel_check=self.is_cancelled,
                    progress_callback=lambda n, name: self.progress.emit(
                        0, 0, f'Conferindo catálogo: {n:,} arquivos — {name}'),
                )
                if result['index_summary'].get('read_errors'):
                    raise RuntimeError('Leitura da pasta incompleta. Entradas já incluídas foram preservadas; '
                                       'corrija o acesso à pasta e repita o reparo antes de validar os vínculos.')
            self.progress.emit(0, 0, 'Consultando metadados dos vínculos no Google Drive (sem baixar originais)...')
            adapter = GoogleApiClientAdapter(
                self.service,
                api_lock=self.api_lock,
                cancel_check=self.is_cancelled,
            )

            def _on_prog(idx: int, total: int, name: str) -> None:
                if idx == 1 or idx % 5 == 0 or idx == total:
                    self.progress.emit(idx, total, f'Analisando vínculos ({idx:,}/{total:,}): {name}')

            plan = analyze_metadata_link_validations(
                db_name=self.db_name,
                adapter=adapter,
                scan_roots=self.scan_roots,
                expected_drive_id=self.drive_id,
                folder_path=self.folder_path,
                include_subfolders=self.include_subfolders,
                discover_missing_links=True,
                cancel_check=self.is_cancelled,
                progress_callback=_on_prog,
            )
            result['summary'] = plan.get('summary', {})
            if self.is_cancelled():
                raise MetadataValidationCancelled()

            def _on_apply_prog(idx: int, total: int, name: str) -> None:
                if idx == 1 or idx % 5 == 0 or idx == total:
                    self.progress.emit(idx, total, f'Revalidando e gravando ({idx:,}/{total:,}): {name}')

            applied = apply_metadata_link_validations(
                plan,
                adapter=adapter,
                db_name=self.db_name,
                verify_plan_sha=True,
                cancel_check=self.is_cancelled,
                progress_callback=_on_apply_prog,
            )
            result.update({
                'cancelled': False,
                'summary': plan.get('summary', {}),
                'applied_counts': applied.get('counts', {}),
                'linked_count': int(applied.get('linked_count', 0) or 0),
                'validated_existing_count': int(applied.get('validated_existing_count', 0) or 0),
                'skipped_total': int(applied.get('skipped_total', 0) or 0),
                'skipped_by_reason': dict(applied.get('skipped_by_reason') or {}),
            })
            self.finished.emit(result)
        except MetadataValidationCancelled:
            result['cancelled'] = True
            self.finished.emit(result)
        except Exception as exc:
            logging.exception('Erro durante validacao de vinculos por metadados.')
            if self.repair_catalog:
                result['error'] = str(exc)
                self.finished.emit(result)
            else:
                self.failed.emit(str(exc))
