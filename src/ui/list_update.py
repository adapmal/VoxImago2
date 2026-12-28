import logging
import mimetypes
import os
import sqlite3
import threading
import time
from datetime import datetime, timezone

from PyQt6.QtCore import QObject, QThread, pyqtSignal

from src.utils.utils import filter_existing_files


class _ThreadIndexerAdapter:
    """Adaptador mínimo para `resolve_and_heal_local_path` sobre conexão SQLite privada."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.cursor = conn.cursor()

    def ensure_conn(self):
        return None


def sync_single_folder_snapshot(db_path: str, folder_path: str, cancel_check=None) -> dict:
    """
    Confere o conteúdo atual de `folder_path` no disco contra o catálogo SQLite
    usando uma conexão privada (segura para rodar em thread de segundo plano).

    Regras de segurança:
    - Cancelamento cooperativo via `cancel_check`: se cancelado antes da transação
      de gravação, aborta sem efetuar nenhuma escrita no banco.
    - Nunca chama `os.walk()` (usa `allow_disk_walk=False`).
    - Dentro de `BEGIN IMMEDIATE`, atualiza apenas campos de disco em registros já
      existentes — preservando integralmente metadados concorrentes (`description`,
      `thumbnailRotation`, `starred`, `webContentLink`, thumbnails).
    - Nunca exclui registros ausentes de `files`/`search_index`: marca-os em
      `local_missing_pending` até uma reconciliação posterior.
    """
    summary = {
        'folder_path': folder_path,
        'saved': 0,
        'added': 0,
        'healed': 0,
        'newly_pending': 0,
        'total_pending': 0,
        'cleared_pending': 0,
        'structure_changed': False,
        'changed': False,
        'cancelled': False,
    }

    def _is_cancelled() -> bool:
        return bool(cancel_check and cancel_check())

    if _is_cancelled():
        summary['cancelled'] = True
        return summary
    if not db_path or db_path == ':memory:' or not folder_path:
        return summary
    from src.utils.exif_utils import strip_win_long_path_prefix, win_long_path
    clean_folder = strip_win_long_path_prefix(folder_path)
    scan_folder = win_long_path(clean_folder)
    if not os.path.isdir(scan_folder):
        return summary

    try:
        valid_entries = []
        with os.scandir(scan_folder) as it:
            for idx_e, entry in enumerate(it):
                if (idx_e & 31) == 0 and _is_cancelled():
                    summary['cancelled'] = True
                    return summary
                if entry.name.lower() == 'desktop.ini':
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                    is_dir = entry.is_dir(follow_symlinks=False)
                except OSError:
                    continue
                valid_entries.append((entry.name, is_dir, int(st.st_mtime), int(st.st_ctime), int(st.st_size)))
    except OSError:
        return summary

    if _is_cancelled():
        summary['cancelled'] = True
        return summary

    from src.database.database import ensure_local_missing_pending_table, to_canonical_id
    from src.database.search import SearchEngine
    from src.drive.match import normalize_aggressive
    from src.services.path_reconciler import resolve_and_heal_local_path
    from src.utils.date_sorting import NO_DATE_SENTINEL, compute_sort_date
    from src.utils.utils import extrair_ano_banco_imagens

    # isolation_level=None permite controle explícito de BEGIN IMMEDIATE / COMMIT / ROLLBACK
    conn = sqlite3.connect(db_path, timeout=15.0, isolation_level=None)
    in_tx = False
    try:
        conn.execute("PRAGMA busy_timeout=15000")
        cursor = conn.cursor()

        norm_folder = os.path.normcase(os.path.normpath(clean_folder))
        raw_norm_folder = os.path.normpath(folder_path)
        norm_folder_slashes = raw_norm_folder.replace('\\', '/')
        possible_parents = (
            raw_norm_folder,
            norm_folder,
            norm_folder_slashes,
            norm_folder_slashes.lower(),
        )

        # Leitura inicial fora de lock de escrita (não trava a UI nem outras gravações)
        cursor.execute(
            """SELECT file_id, name, path, mimeType, modifiedTime, size, webContentLink
               FROM files
               WHERE parentId IN (?, ?, ?, ?) AND source = 'local'""",
            possible_parents,
        )
        db_entries = cursor.fetchall()
        db_by_name = {row[1].lower(): row for row in db_entries if row[1]}

        has_pending_table = bool(
            cursor.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='local_missing_pending' LIMIT 1"
            ).fetchone()
        )
        existing_pending_ids = set()
        if has_pending_table and db_entries:
            db_fids = [row[0] for row in db_entries]
            for i in range(0, len(db_fids), 500):
                batch = db_fids[i:i + 500]
                placeholders = ','.join('?' for _ in batch)
                existing_pending_ids.update(
                    r[0]
                    for r in cursor.execute(
                        f"SELECT file_id FROM local_missing_pending WHERE file_id IN ({placeholders})",
                        batch,
                    ).fetchall()
                )

        if _is_cancelled():
            summary['cancelled'] = True
            return summary

        file_cols = {row[1] for row in cursor.execute("PRAGMA table_info(files)").fetchall()}
        has_norm_cols = ('name_normalized' in file_cols and 'name_aggressive' in file_cols)
        has_date_sort_cols = {'folder_year', 'exif_date_taken', 'sort_date'}.issubset(file_cols)
        has_search_index = bool(
            cursor.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='search_index' LIMIT 1"
            ).fetchone()
        )
        norm_engine = SearchEngine(None)

        mimetypes.add_type('video/mp2t', '.mts')
        mimetypes.add_type('video/mp2t', '.m2ts')
        mimetypes.add_type('video/mp2t', '.ts')

        disk_upserts = []
        added_count = 0
        obsolete_casing_ids = []
        cleared_pending = []
        actual_names = set()

        for idx_v, (name, is_dir, modified, created, size) in enumerate(valid_entries):
            if (idx_v & 31) == 0 and _is_cancelled():
                summary['cancelled'] = True
                return summary
            entry_path = os.path.normcase(os.path.normpath(os.path.join(norm_folder, name)))
            actual_names.add(name.lower())
            db_row = db_by_name.get(name.lower())
            db_id_differs = bool(db_row and db_row[0] != entry_path)

            if db_row and db_row[0] in existing_pending_ids:
                cleared_pending.append(db_row[0])

            if not db_row or db_row[4] != modified or db_row[5] != size or db_id_differs:
                if not db_row:
                    added_count += 1
                try:
                    ano_caminho = extrair_ano_banco_imagens(entry_path) or 0
                except Exception:
                    ano_caminho = 0

                if is_dir:
                    mime_type = 'folder'
                else:
                    mime_guess, _ = mimetypes.guess_type(name)
                    mime_type = mime_guess or 'image/jpeg'

                disk_upserts.append({
                    'file_id': entry_path,
                    'old_casing_id': db_row[0] if (db_row and db_id_differs) else None,
                    'name': name,
                    'path': entry_path,
                    'mimeType': mime_type,
                    'size': size,
                    'modifiedTime': modified,
                    'createdTime': created,
                    'folder_year': ano_caminho,
                    'parentId': norm_folder,
                })
                if db_row and db_id_differs:
                    obsolete_casing_ids.append((db_row[0], entry_path))

        missing_candidates = [
            db_row for db_name, db_row in db_by_name.items() if db_name not in actual_names
        ]

        if _is_cancelled():
            summary['cancelled'] = True
            return summary

        if not disk_upserts and not cleared_pending and not missing_candidates:
            return summary

        # Transação única protegida por BEGIN IMMEDIATE + verificação de cancelamento antes de qualquer escrita
        cursor.execute("BEGIN IMMEDIATE")
        in_tx = True

        if _is_cancelled():
            cursor.execute("ROLLBACK")
            in_tx = False
            summary['cancelled'] = True
            return summary

        ensure_local_missing_pending_table(cursor)

        # Cura apenas com identidade comprovada no Drive (dentro da transação, sem os.walk)
        adapter = _ThreadIndexerAdapter(conn)
        healed_count = 0
        newly_pending = []
        all_missing_ids = []
        now_ts = int(time.time())

        for db_row in missing_candidates:
            if _is_cancelled():
                cursor.execute("ROLLBACK")
                in_tx = False
                summary['cancelled'] = True
                return summary
            fid = db_row[0]
            if db_row[3] != 'folder':
                # Re-ler link vivo dentro da transação antes de tentar cura
                live_row = cursor.execute(
                    "SELECT name, path, size, webContentLink FROM files WHERE file_id = ? AND source = 'local' LIMIT 1",
                    (fid,),
                ).fetchone()
                if not live_row:
                    continue
                healed = resolve_and_heal_local_path(
                    {
                        'file_id': fid,
                        'id': fid,
                        'name': live_row[0],
                        'path': live_row[1],
                        'size': live_row[2],
                        'webContentLink': live_row[3],
                    },
                    indexer=adapter,
                    allow_disk_walk=False,
                    commit=False,
                )
                if healed:
                    healed_count += 1
                    continue
            all_missing_ids.append(fid)
            if fid not in existing_pending_ids:
                newly_pending.append((
                    fid,
                    db_row[2] or fid,
                    norm_folder,
                    db_row[1] or '',
                    now_ts,
                    'missing_on_disk',
                ))

        if _is_cancelled():
            cursor.execute("ROLLBACK")
            in_tx = False
            summary['cancelled'] = True
            return summary

        # Aplicar atualizações/inserções preservando metadados vivos dentro da transação
        fts_delete_ids = set()
        fts_inserts_by_id = {}
        for idx_u, item in enumerate(disk_upserts):
            if (idx_u & 31) == 0 and _is_cancelled():
                cursor.execute("ROLLBACK")
                in_tx = False
                summary['cancelled'] = True
                return summary
            fid = item['file_id']
            old_casing_id = item['old_casing_id']
            name_norm = norm_engine.normalize_text(item['name'])
            name_agg = normalize_aggressive(item['name'])

            live_existing = cursor.execute(
                """SELECT name, description
                   FROM files
                   WHERE file_id = ? AND source = 'local' LIMIT 1""",
                (fid,),
            ).fetchone()

            if live_existing is not None:
                # Registro já existe: atualiza SOMENTE colunas de disco, nunca sobrescrevendo
                # description, thumbnailRotation, starred, webContentLink, exif_date_taken ou createdTime!
                live_name, live_desc = live_existing[0], live_existing[1] or ''
                date_set_sql = (
                    f", folder_year = ?, "
                    f"sort_date = COALESCE(exif_date_taken, NULLIF(?, 0), NULLIF(createdTime, 0), {NO_DATE_SENTINEL})"
                    if has_date_sort_cols
                    else ""
                )
                date_set_params = (item['folder_year'], item['modifiedTime']) if has_date_sort_cols else ()
                if has_norm_cols:
                    cursor.execute(
                        f"""UPDATE files
                            SET name = ?, path = ?, size = ?, modifiedTime = ?, parentId = ?,
                                name_normalized = ?, name_aggressive = ?{date_set_sql}
                            WHERE file_id = ? AND source = 'local'""",
                        (
                            item['name'], item['path'], item['size'], item['modifiedTime'],
                            item['parentId'], name_norm, name_agg, *date_set_params, fid,
                        ),
                    )
                else:
                    cursor.execute(
                        f"""UPDATE files
                            SET name = ?, path = ?, size = ?, modifiedTime = ?, parentId = ?{date_set_sql}
                            WHERE file_id = ? AND source = 'local'""",
                        (
                            item['name'], item['path'], item['size'], item['modifiedTime'],
                            item['parentId'], *date_set_params, fid,
                        ),
                    )
                if has_search_index and live_name != item['name']:
                    fts_delete_ids.add(fid)
                    fts_inserts_by_id[fid] = (
                        item['name'],
                        live_desc,
                        name_norm,
                        norm_engine.normalize_text(live_desc),
                        fid,
                    )
            else:
                # Migração de caixa antiga (old_casing_id -> fid): re-lê metadados vivos dentro do lock
                desc = ''
                thumb_link = ''
                thumb_path = ''
                web_link = None
                starred = 0
                rotation = 0
                mime_type = item['mimeType']
                created_time = item['createdTime']
                exif_ts = None
                exif_checked = None
                if old_casing_id:
                    old_cols = (
                        "description, thumbnailLink, thumbnailPath, webContentLink, "
                        "starred, thumbnailRotation, mimeType, createdTime"
                        + (", exif_date_taken, exif_checked_mtime" if has_date_sort_cols and 'exif_checked_mtime' in file_cols else "")
                    )
                    old_live = cursor.execute(
                        f"""SELECT {old_cols}
                            FROM files
                            WHERE file_id = ? AND source = 'local' LIMIT 1""",
                        (old_casing_id,),
                    ).fetchone()
                    if old_live:
                        desc = old_live[0] or ''
                        thumb_link = old_live[1] or ''
                        thumb_path = old_live[2] or ''
                        web_link = old_live[3]
                        starred = int(old_live[4] or 0)
                        rotation = int(old_live[5] or 0)
                        if old_live[6] and old_live[6] != 'folder' and mime_type != 'folder':
                            mime_type = old_live[6]
                        if old_live[7]:
                            created_time = old_live[7]
                        if len(old_live) > 9:
                            exif_ts = old_live[8]
                            exif_checked = old_live[9]

                insert_cols = [
                    'file_id', 'name', 'path', 'mimeType', 'source', 'description',
                    'thumbnailLink', 'thumbnailPath', 'size', 'modifiedTime', 'createdTime',
                    'parentId', 'webContentLink', 'starred', 'thumbnailRotation',
                ]
                insert_vals = [
                    fid, item['name'], item['path'], mime_type, 'local', desc,
                    thumb_link, thumb_path, item['size'], item['modifiedTime'], created_time,
                    item['parentId'], web_link, starred, rotation,
                ]
                if has_norm_cols:
                    insert_cols.extend(['name_normalized', 'name_aggressive'])
                    insert_vals.extend([name_norm, name_agg])
                if has_date_sort_cols:
                    insert_cols.extend(['folder_year', 'exif_date_taken', 'sort_date'])
                    insert_vals.extend([
                        item['folder_year'],
                        exif_ts,
                        compute_sort_date(exif_ts, item['modifiedTime'], created_time),
                    ])
                    if 'exif_checked_mtime' in file_cols:
                        insert_cols.append('exif_checked_mtime')
                        insert_vals.append(exif_checked)

                placeholders_ins = ', '.join('?' for _ in insert_cols)
                cursor.execute(
                    f"INSERT INTO files ({', '.join(insert_cols)}) VALUES ({placeholders_ins})",
                    insert_vals,
                )
                if has_search_index:
                    fts_delete_ids.add(fid)
                    fts_inserts_by_id[fid] = (
                        item['name'],
                        desc,
                        name_norm,
                        norm_engine.normalize_text(desc),
                        fid,
                    )

            cursor.execute("DELETE FROM local_missing_pending WHERE file_id = ?", (fid,))

        for idx_c, (old_fid, new_fid) in enumerate(obsolete_casing_ids):
            if (idx_c & 31) == 0 and _is_cancelled():
                cursor.execute("ROLLBACK")
                in_tx = False
                summary['cancelled'] = True
                return summary
            cursor.execute("DELETE FROM files WHERE file_id = ?", (old_fid,))
            if has_search_index:
                fts_delete_ids.add(old_fid)
                fts_inserts_by_id.pop(old_fid, None)
            cursor.execute("DELETE FROM local_missing_pending WHERE file_id = ?", (old_fid,))
            try:
                cursor.execute(
                    "UPDATE OR IGNORE drive_link_validation SET local_file_id = ? WHERE local_file_id = ?",
                    (to_canonical_id(new_fid), old_fid),
                )
            except Exception:
                pass

        if has_search_index and (fts_delete_ids or fts_inserts_by_id):
            if _is_cancelled():
                cursor.execute("ROLLBACK")
                in_tx = False
                summary['cancelled'] = True
                return summary
            if fts_delete_ids:
                # FTS5 não indexa file_id: DELETE em lote via tabela temporária faz 1 única varredura
                # da tabela virtual em vez de N*M varreduras que bloqueiam o SQLite em pastas grandes.
                cursor.execute(
                    "CREATE TEMP TABLE IF NOT EXISTS _sync_fts_del(file_id TEXT PRIMARY KEY)"
                )
                cursor.execute("DELETE FROM _sync_fts_del")
                cursor.executemany(
                    "INSERT OR IGNORE INTO _sync_fts_del(file_id) VALUES (?)",
                    [(del_fid,) for del_fid in fts_delete_ids],
                )
                if _is_cancelled():
                    cursor.execute("ROLLBACK")
                    in_tx = False
                    summary['cancelled'] = True
                    return summary
                cursor.execute(
                    "DELETE FROM search_index WHERE file_id IN (SELECT file_id FROM _sync_fts_del)"
                )
                cursor.execute("DELETE FROM _sync_fts_del")
            if fts_inserts_by_id:
                if _is_cancelled():
                    cursor.execute("ROLLBACK")
                    in_tx = False
                    summary['cancelled'] = True
                    return summary
                cursor.executemany(
                    """INSERT INTO search_index
                       (name, description, normalized_name, normalized_description, file_id, source)
                       VALUES (?, ?, ?, ?, ?, 'local')""",
                    list(fts_inserts_by_id.values()),
                )

        if cleared_pending:
            cursor.executemany(
                "DELETE FROM local_missing_pending WHERE file_id = ?",
                [(fid,) for fid in cleared_pending],
            )

        if newly_pending:
            cursor.executemany(
                """INSERT OR REPLACE INTO local_missing_pending
                   (file_id, path, parentId, name, detected_at, reason)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                newly_pending,
            )

        if _is_cancelled():
            cursor.execute("ROLLBACK")
            in_tx = False
            summary['cancelled'] = True
            return summary

        cursor.execute("COMMIT")
        in_tx = False

        structure_changed = bool(
            added_count or obsolete_casing_ids or healed_count or newly_pending or cleared_pending
        )
        summary.update({
            'saved': len(disk_upserts),
            'added': added_count,
            'healed': healed_count,
            'newly_pending': len(newly_pending),
            'total_pending': len(all_missing_ids),
            'cleared_pending': len(cleared_pending),
            'structure_changed': structure_changed,
            'changed': bool(disk_upserts or structure_changed),
        })
        if summary['changed']:
            logging.info(
                "⚡ [ASYNC FOLDER CHECK] +%d atualizados, %d curados, %d novos pendentes (%d total ausentes), %d restaurados em %s",
                summary['saved'],
                summary['healed'],
                summary['newly_pending'],
                summary['total_pending'],
                summary['cleared_pending'],
                norm_folder,
            )
        return summary
    except Exception as exc:
        if in_tx:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
        logging.warning("Erro em sync_single_folder_snapshot(%s): %s", folder_path, exc)
        return summary
    finally:
        conn.close()


class FolderSyncThread(QThread):
    """Confere o disco da pasta aberta em segundo plano com cancelamento cooperativo."""

    syncCompleted = pyqtSignal(int, str, dict)

    def __init__(self, generation: int, db_path: str, folder_path: str, parent: QObject | None = None):
        super().__init__(parent)
        self.generation = generation
        self.db_path = db_path
        self.folder_path = folder_path
        self._cancel_event = threading.Event()

    def cancel(self):
        self._cancel_event.set()

    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def run(self):
        if self._cancel_event.is_set():
            return
        result = sync_single_folder_snapshot(
            self.db_path,
            self.folder_path,
            cancel_check=self._cancel_event.is_set,
        )
        if not self._cancel_event.is_set() and not result.get('cancelled'):
            self.syncCompleted.emit(self.generation, self.folder_path, result)


class list_update:
    @staticmethod
    def _sort_files(files, sort_order):
        from src.utils.date_sorting import date_sort_key
        if sort_order == "created_desc":
            return sorted(files, key=date_sort_key, reverse=True)
        elif sort_order == "created_asc":
            return sorted(files, key=date_sort_key)
        elif sort_order == "modified_desc":
            return sorted(
                files,
                key=lambda x: (x.get("modifiedTime") or 0, (x.get("name") or "").lower(), str(x.get("id") or "")),
                reverse=True,
            )
        elif sort_order == "modified_asc":
            return sorted(
                files,
                key=lambda x: (x.get("modifiedTime") or 0, (x.get("name") or "").lower(), str(x.get("id") or "")),
            )
        elif sort_order == "name_asc":
            return sorted(files, key=lambda x: ((x.get("name") or "").lower(), str(x.get("id") or "")))
        elif sort_order == "name_desc":
            return sorted(files, key=lambda x: ((x.get("name") or "").lower(), str(x.get("id") or "")), reverse=True)
        elif sort_order == "size_asc":
            return sorted(files, key=lambda x: (x.get("size") or 0, (x.get("name") or "").lower(), str(x.get("id") or "")))
        elif sort_order == "size_desc":
            return sorted(files, key=lambda x: (x.get("size") or 0, (x.get("name") or "").lower(), str(x.get("id") or "")), reverse=True)
        return files

    @staticmethod
    def _apply_virtual_staging_overlay(app, files, norm_filter):
        """
        Aplica a camada virtual da Fila de Staging (Proxy Virtual):
        - Oculta arquivos que possuem 'move' pendente saindo da pasta atual.
        - Injeta arquivos que possuem 'move' pendente entrando na pasta atual.
        - Sobrepõe descrições/tags pendentes na memória para busca e exibição consistentes.
        """
        from src.ui.staging_queue import StagingQueue
        staging_queue = StagingQueue()
        if not staging_queue.items:
            return files

        moved_away_ids = set()
        moved_in_staged_items = []
        deleted_ids = set()
        desc_overlay = {}  # {file_id / path_lower: updated_description}

        for it in staging_queue.items:
            if getattr(it, 'execution_state', 'pending') in ('local_applied', 'waiting_cloud'):
                continue  # O catálogo já representa o efeito real; não recriar uma prévia antiga.
            fid_key = os.path.normcase(os.path.normpath(it.file_id)) if it.file_id else ''
            path_key = os.path.normcase(os.path.normpath(it.path)) if it.path else ''

            if it.action_type == 'move':
                moved_away_ids.add(fid_key)
                if path_key:
                    moved_away_ids.add(path_key)
                if it.old_value:
                    moved_away_ids.add(os.path.normcase(os.path.normpath(it.old_value)))

                if norm_filter:
                    dst_folder = os.path.normcase(os.path.normpath(os.path.dirname(it.new_value)))
                    if dst_folder == norm_filter:
                        moved_in_staged_items.append(it)

            elif it.action_type == 'delete':
                deleted_ids.add(fid_key)
                if path_key:
                    deleted_ids.add(path_key)

            elif it.action_type in ('add_tags', 'remove_tags', 'set_description'):
                curr_desc = desc_overlay.get(fid_key, it.old_value or '')
                if it.action_type == 'set_description':
                    new_desc = it.new_value
                elif it.action_type == 'add_tags':
                    new_desc = f"{curr_desc} {it.new_value}".strip()
                elif it.action_type == 'remove_tags':
                    new_desc = curr_desc
                desc_overlay[fid_key] = new_desc
                if path_key:
                    desc_overlay[path_key] = new_desc

        # 1. Filtrar e atualizar arquivos existentes
        filtered_files = []
        for f in files:
            raw_fid = f.get('file_id') or f.get('id') or ''
            fid = os.path.normcase(os.path.normpath(raw_fid)) if raw_fid else ''
            fpath = os.path.normcase(os.path.normpath(f.get('path', ''))) if f.get('path') else ''

            # Se foi movido para fora desta pasta, não exibe aqui
            if (fid and fid in moved_away_ids) or (fpath and fpath in moved_away_ids):
                continue

            # Sobrepor tags/descrição pendentes da fila
            if fid and fid in desc_overlay:
                f['description'] = desc_overlay[fid]
            elif fpath and fpath in desc_overlay:
                f['description'] = desc_overlay[fpath]

            if (fid and fid in deleted_ids) or (fpath and fpath in deleted_ids):
                f['is_staged_delete'] = True

            filtered_files.append(f)

        # 2. Injetar arquivos que foram movidos para dentro desta pasta
        if norm_filter and moved_in_staged_items:
            existing_ids = {f.get('file_id') or f.get('id') for f in filtered_files}
            for it in moved_in_staged_items:
                if it.file_id not in existing_ids:
                    # Buscar dados originais no banco SQLite se disponível
                    file_row = None
                    if hasattr(app, 'indexer') and app.indexer:
                        try:
                            from src.utils.date_sorting import compute_sort_date, extract_root_year_from_path
                            app.indexer.ensure_conn()
                            cols = {row[1] for row in app.indexer.cursor.execute("PRAGMA table_info(files)").fetchall()}
                            has_dcols = {'folder_year', 'exif_date_taken', 'sort_date'}.issubset(cols)
                            sel = (
                                "file_id, name, path, mimeType, source, description, thumbnailLink, thumbnailPath, "
                                "size, modifiedTime, createdTime, parentId, starred, webContentLink, thumbnailRotation"
                                + (", exif_date_taken, sort_date" if has_dcols else "")
                            )
                            app.indexer.cursor.execute(
                                f"SELECT {sel} FROM files WHERE file_id = ? OR path = ? LIMIT 1",
                                (it.file_id, it.path)
                            )
                            r = app.indexer.cursor.fetchone()
                            if r:
                                fid_val = r[0]
                                desc_val = desc_overlay.get(fid_val, r[5] or '')
                                exif_val = r[15] if len(r) > 15 else None
                                sort_val = r[16] if len(r) > 16 else compute_sort_date(exif_val, r[9], r[10])
                                file_row = {
                                    'id': r[0],
                                    'name': r[1],
                                    'path': it.new_value,
                                    'physical_path': it.old_value or it.path,
                                    'orig_path': it.old_value or it.path,
                                    'mimeType': r[3],
                                    'source': r[4],
                                    'description': desc_val,
                                    'thumbnailLink': r[6],
                                    'thumbnailPath': r[7],
                                    'size': r[8],
                                    'modifiedTime': r[9],
                                    'createdTime': r[10],
                                    'folder_year': extract_root_year_from_path(it.new_value),
                                    'exif_date_taken': exif_val,
                                    'sort_date': sort_val,
                                    'parentId': os.path.dirname(it.new_value),
                                    'starred': bool(r[12]),
                                    'webContentLink': r[13],
                                    'thumbnailRotation': int(r[14] or 0),
                                    'is_staged_move': True
                                }
                        except Exception:
                            file_row = None

                    if not file_row:
                        file_row = {
                            'id': it.file_id,
                            'name': it.file_name,
                            'path': it.new_value,
                            'physical_path': it.old_value or it.path,
                            'orig_path': it.old_value or it.path,
                            'mimeType': 'image/jpeg',
                            'source': 'local',
                            'description': desc_overlay.get(it.file_id, ''),
                            'thumbnailLink': '',
                            'thumbnailPath': '',
                            'size': 0,
                            'modifiedTime': int(it.timestamp),
                            'createdTime': int(it.timestamp),
                            'parentId': os.path.dirname(it.new_value),
                            'starred': False,
                            'webContentLink': None,
                            'thumbnailRotation': 0,
                            'is_staged_move': True
                        }
                    filtered_files.append(file_row)
                    existing_ids.add(it.file_id)

        return filtered_files

    @staticmethod
    def _load_files_for_filters(app, source):
        folder_id = app.current_folder_id
        filter_type = app.current_filter

        from src.utils.config_manager import ConfigManager
        config_mgr = ConfigManager()
        norm_filter = os.path.normpath(app.current_folder_path_filter).lower() if getattr(app, 'current_folder_path_filter', None) else None
        norm_sandbox = os.path.normpath(config_mgr.get_sandbox_path()).lower() if config_mgr.is_sandbox() else None

        # O sandbox filter deve ser absoluto sempre que estiver ativo
        if norm_sandbox:
            app.advanced_filters['sandbox_filter'] = norm_sandbox
        else:
            app.advanced_filters.pop('sandbox_filter', None)

        # Se há um filtro de pasta ativo selecionado na árvore e a busca está vazia:
        if norm_filter and not app.search_term:
            app.advanced_filters['path_filter'] = norm_filter
            filter_type = 'all'
            files = app.search_engine.load_files_paged(
                'local', app.current_page, app.page_size, None, app.current_sort, filter_type, None, app.advanced_filters, explorer_special=app.explorer_special_active
            )
            files = list_update._apply_virtual_staging_overlay(app, files, norm_filter)
            return list_update._sort_files(files, app.current_sort)

        if not app.search_term and folder_id is None:
            app.advanced_filters['path_filter'] = norm_filter

            if app.advanced_filters.get('is_starred') or app.advanced_filters.get('extension') not in [None, '']:
                filter_type = 'all'

            # Ordena o conjunto completo (local ou local+drive juntos) no SQLite ANTES de paginar,
            # evitando misturar páginas ordenadas separadamente.
            combined_source = None if (app.is_authenticated and app.show_drive_metadata) else 'local'
            all_files = app.search_engine.load_files_paged(
                combined_source, app.current_page, app.page_size, None, app.current_sort, filter_type, None, app.advanced_filters, explorer_special=app.explorer_special_active
            )

            all_files = list_update._apply_virtual_staging_overlay(app, all_files, norm_filter)
            return list_update._sort_files(all_files, app.current_sort)
        else:
            app.advanced_filters['path_filter'] = norm_filter
            
            if app.advanced_filters.get('extension'):
                filter_type = 'all'
            files = app.search_engine.load_files_paged(
                source, app.current_page, app.page_size, app.search_term,
                app.current_sort, filter_type, folder_id, app.advanced_filters, explorer_special=app.explorer_special_active
            )
            if not app.show_drive_metadata:
                files = [f for f in files if not (
                    f.get('source') == 'drive' and not f.get('path'))]

            files = list_update._apply_virtual_staging_overlay(app, files, norm_filter)
            return list_update._sort_files(files, app.current_sort)

    @staticmethod
    def clear_display(app):
        app.is_loading = False
        app.all_loaded_label.hide()
        app.file_list_model.setFiles([])

        if hasattr(app.details_panel, 'thumbnail_thread') and app.details_panel.thumbnail_thread:
            try:
                if app.details_panel.thumbnail_thread.isRunning():
                    app.details_panel.thumbnail_thread.quit()
                    if not app.details_panel.thumbnail_thread.wait(50):
                        app.details_panel.thumbnail_thread.terminate()
            except Exception:
                pass

        app.details_panel.thumbnail_worker = None
        app.details_panel.thumbnail_thread = None

    @staticmethod
    def load_next_batch(app):
        if getattr(app, '_closing', False) or app.is_loading or app.all_files_loaded:
            return

        app.is_loading = True
        app.loading_label.show()
        if hasattr(app, 'progress_bar') and app.progress_bar:
            app.progress_bar.setVisible(True)
            app.progress_bar.setRange(0, 0)
        if hasattr(app, 'status_bar') and app.status_bar:
            app.status_bar.showMessage("Carregando arquivos...", 0)

        try:
            if hasattr(app, 'indexer') and app.indexer:
                app.indexer.ensure_conn()

            # Carrega imediatamente do catálogo SQLite (zero bloqueio de disco na thread da UI)
            # e agenda a conferência da pasta em segundo plano quando na página inicial.
            should_schedule_sync = bool(
                app.current_page == 0 and getattr(app, 'current_folder_path_filter', None)
            )
            folder_to_sync = app.current_folder_path_filter if should_schedule_sync else None
            tree = getattr(app, 'folder_tree', None)
            if folder_to_sync and tree and getattr(tree, 'is_pending_folder', lambda p: False)(folder_to_sync):
                folder_to_sync = None

            search_all_sources = bool(
                app.search_term and app.is_authenticated)
            source = app.current_view if not search_all_sources else None

            files_raw = list_update._load_files_for_filters(app, source)
            files_to_add = files_raw

            if not files_to_add:
                app.all_files_loaded = True
                if not app.file_list_model.rowCount():
                    app.loading_label.setText("Nenhum arquivo encontrado.")
                    app.loading_label.show()
                else:
                    app.loading_label.hide()
                    app.all_loaded_label.show()
            else:
                app.file_list_model.addFiles(files_to_add)
                if len(files_to_add) < app.page_size:
                    app.all_files_loaded = True
                    app.all_loaded_label.show()
                app.current_page += 1
                app.loading_label.hide()

            if folder_to_sync:
                list_update._schedule_background_folder_sync(app, folder_to_sync)

        except Exception as e:
            print(f"Erro ao carregar arquivos: {e}")
            import traceback
            traceback.print_exc()
            app.loading_label.setText("Erro ao carregar arquivos.")
            app.loading_label.show()
        finally:
            app.is_loading = False
            if hasattr(app, 'scroll_loading'):
                app.scroll_loading = False
            if hasattr(app, 'progress_bar') and app.progress_bar:
                app.progress_bar.setVisible(False)
            if hasattr(app, 'status_bar') and app.status_bar:
                app.status_bar.showMessage("Arquivos carregados.", 3000)

    @staticmethod
    def update_file_list(app, source=None):
        list_update.clear_display(app)
        if source is None:
            source = app.current_view
        files = list_update._load_files_for_filters(app, source)
        app.file_list_model.setFiles(files)
        app.all_files_loaded = len(files) < app.page_size
        app.current_page = 1 if files else 0

    @staticmethod
    def _schedule_background_folder_sync(app, folder_path):
        """Agenda conferência da pasta em segundo plano mantendo no máximo 1 worker ativo."""
        if getattr(app, '_closing', False) or getattr(app, 'maintenance_running', False):
            return
        db_path = getattr(getattr(app, 'indexer', None), 'db_name', None)
        if not db_path or db_path == ':memory:' or not folder_path:
            return
        if not isinstance(app, QObject):
            return

        gen = getattr(app, '_folder_sync_generation', 0) + 1
        app._folder_sync_generation = gen
        threads = getattr(app, '_folder_sync_threads', None)
        if threads is None:
            threads = []
            app._folder_sync_threads = threads

        active = getattr(app, '_folder_sync_active_thread', None)
        if active is not None and active.isRunning():
            # Limite estrito de 1 worker simultâneo: cancela o atual e coalesce só o destino mais recente
            active.cancel()
            app._folder_sync_pending_request = (gen, db_path, folder_path)
            return

        app._folder_sync_pending_request = None
        list_update._launch_folder_sync_worker(app, gen, db_path, folder_path)

    @staticmethod
    def _launch_folder_sync_worker(app, gen, db_path, folder_path):
        if getattr(app, '_closing', False) or getattr(app, 'maintenance_running', False):
            app._folder_sync_pending_request = None
            return
        threads = getattr(app, '_folder_sync_threads', None)
        if threads is None:
            threads = []
            app._folder_sync_threads = threads

        worker = FolderSyncThread(gen, db_path, folder_path, parent=app)
        app._folder_sync_active_thread = worker

        def _on_completed(done_gen, done_folder, result):
            list_update._on_background_folder_sync_completed(app, done_gen, done_folder, result)

        def _cleanup():
            try:
                if getattr(app, '_folder_sync_active_thread', None) is worker:
                    app._folder_sync_active_thread = None
                if worker in threads:
                    threads.remove(worker)
            except Exception:
                pass
            worker.deleteLater()
            pending = getattr(app, '_folder_sync_pending_request', None)
            if pending is not None and not getattr(app, '_closing', False):
                app._folder_sync_pending_request = None
                p_gen, p_db, p_folder = pending
                if p_gen == getattr(app, '_folder_sync_generation', None):
                    list_update._launch_folder_sync_worker(app, p_gen, p_db, p_folder)

        worker.syncCompleted.connect(_on_completed)
        worker.finished.connect(_cleanup)
        threads.append(worker)
        worker.start()

    @staticmethod
    def _on_background_folder_sync_completed(app, generation, folder_path, result):
        if getattr(app, '_closing', False):
            return
        if generation != getattr(app, '_folder_sync_generation', None):
            return
        current_folder = getattr(app, 'current_folder_path_filter', None) or ''
        if os.path.normcase(os.path.normpath(current_folder)) != os.path.normcase(os.path.normpath(folder_path)):
            return

        if result.get('changed') and hasattr(app, 'search_engine') and app.search_engine:
            app.search_engine.clear_cache()

        if result.get('structure_changed'):
            # Preservar páginas já carregadas, posição de scroll e seleção atual ao atualizar a lista
            loaded_pages = max(1, int(getattr(app, 'current_page', 1) or 1))
            page_size = int(getattr(app, 'page_size', 100) or 100)
            view = getattr(app, 'file_list_view', None)
            sb = view.verticalScrollBar() if (view is not None and hasattr(view, 'verticalScrollBar')) else None
            scroll_before = sb.value() if sb is not None else None
            selected_ids = set()
            if view is not None and hasattr(view, 'selectedIndexes'):
                from PyQt6.QtCore import Qt
                for idx in view.selectedIndexes():
                    data = idx.data(Qt.ItemDataRole.UserRole)
                    if isinstance(data, dict):
                        fid = data.get('id') or data.get('file_id')
                        if fid:
                            selected_ids.add(os.path.normcase(os.path.normpath(str(fid))))

            search_all_sources = bool(getattr(app, 'search_term', None) and getattr(app, 'is_authenticated', False))
            source = getattr(app, 'current_view', 'local') if not search_all_sources else None
            combined_files = []
            reached_end = False
            for pg in range(loaded_pages):
                app.current_page = pg
                batch = list_update._load_files_for_filters(app, source)
                combined_files.extend(batch)
                if len(batch) < page_size:
                    reached_end = True
                    break

            app.file_list_model.setFiles(combined_files)
            app.all_files_loaded = reached_end
            app.current_page = (len(combined_files) + page_size - 1) // page_size if combined_files else 0
            if hasattr(app, 'loading_label') and app.loading_label:
                if not combined_files:
                    app.loading_label.setText("Nenhum arquivo encontrado.")
                    app.loading_label.show()
                else:
                    app.loading_label.hide()
            if hasattr(app, 'all_loaded_label') and app.all_loaded_label:
                app.all_loaded_label.setVisible(bool(combined_files and app.all_files_loaded))

            if selected_ids and view is not None and hasattr(view, 'selectionModel') and view.selectionModel():
                from PyQt6.QtCore import QItemSelection, QItemSelectionModel, Qt
                sel = QItemSelection()
                model = app.file_list_model
                for r in range(model.rowCount()):
                    idx = model.index(r, 0)
                    data = idx.data(Qt.ItemDataRole.UserRole)
                    fid = (data.get('id') or data.get('file_id')) if isinstance(data, dict) else None
                    if fid and os.path.normcase(os.path.normpath(str(fid))) in selected_ids:
                        sel.select(idx, idx)
                if not sel.isEmpty():
                    view.selectionModel().select(sel, QItemSelectionModel.SelectionFlag.ClearAndSelect)
            if sb is not None and scroll_before is not None:
                sb.setValue(min(scroll_before, sb.maximum()))

        pending = int(result.get('total_pending') or 0)
        if pending > 0 and hasattr(app, 'status_bar') and app.status_bar:
            app.status_bar.showMessage(
                f"Pasta conferida: {pending} registro(s) ausente(s) preservado(s) para conferência (Reconciliação de Caminhos).",
                6000,
            )

    @staticmethod
    def _sync_single_folder_on_the_fly(app, folder_path):
        """Compatibilidade para chamadas síncronas/testes: executa a conferência segura sem os.walk nem exclusões."""
        db_path = getattr(getattr(app, 'indexer', None), 'db_name', None)
        result = sync_single_folder_snapshot(db_path, folder_path)
        if result.get('changed') and hasattr(app, 'search_engine') and app.search_engine:
            app.search_engine.clear_cache()
        return result
