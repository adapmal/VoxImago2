"""Preenchimento em segundo plano (cancelável e seguro para arquivos somente-online) do cache EXIF Date Taken.

Regras de segurança:
- Nunca abre arquivos na thread da interface e nunca é chamado durante a ordenação.
- Nunca hidrata placeholders somente-online do Google Drive Desktop (``media_is_resident``) nem acessa ``O:``.
- Nunca sobrescreve ``description``, ``thumbnailRotation``, ``starred``, ``modifiedTime`` ou ``createdTime``.
- Re-execuções pulam imediatamente arquivos já conferidos cujo ``modifiedTime`` não mudou.
"""

from __future__ import annotations

import logging
import ntpath
import os
import sqlite3
import threading
import time
from typing import Callable

from PyQt6.QtCore import QObject, pyqtSignal

from src.utils.date_sorting import (
    NO_DATE_SENTINEL,
    backfill_folder_year_and_sort_date,
    ensure_date_sort_columns_and_indexes,
    extract_exif_date_taken_ts,
)
from src.utils.exif_utils import PHOTO_EXIF_EXTENSIONS, media_is_resident


def backfill_local_exif_cache(
    db_name: str,
    *,
    cancel_check: Callable[[], bool] | None = None,
    progress_callback: Callable[[int, str], None] | None = None,
    batch_size: int = 200,
    folder_prefix: str | None = None,
) -> dict:
    """Lê apenas cabeçalhos EXIF de fotos locais residentes e salva ``exif_date_taken`` + ``sort_date``.

    Parâmetros:
        db_name: caminho do ``file_index.db``.
        cancel_check: função booleana consultada antes de cada arquivo e antes de cada transação.
        progress_callback: ``(percent: int, message: str)``.
        batch_size: tamanho do lote de gravação SQLite.
        folder_prefix: opcional, restringe a varredura a uma subárvore local específica.
    """
    t0 = time.perf_counter()
    summary = {
        'total_candidates': 0,
        'scanned': 0,
        'updated_with_exif': 0,
        'checked_no_exif': 0,
        'skipped_online_only': 0,
        'skipped_non_photo': 0,
        'skipped_missing': 0,
        'cancelled': False,
        'elapsed_s': 0.0,
    }

    def _cancelled() -> bool:
        return bool(cancel_check and cancel_check())

    conn = sqlite3.connect(db_name, timeout=30.0)
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA journal_mode=WAL")
        cursor = conn.cursor()
        added_cols = ensure_date_sort_columns_and_indexes(cursor)
        conn.commit()
        if added_cols:
            backfill_folder_year_and_sort_date(conn)

        where = [
            "source = 'local'",
            "(mimeType IS NULL OR mimeType != 'folder')",
            "path IS NOT NULL AND path != ''",
            "(exif_checked_mtime IS NULL OR exif_checked_mtime != COALESCE(modifiedTime, -1))",
        ]
        params: list = []
        if folder_prefix:
            norm_prefix = os.path.normcase(os.path.normpath(folder_prefix))
            escaped = norm_prefix.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
            where.append("(path = ? OR path LIKE ? ESCAPE '\\')")
            params.extend([norm_prefix, escaped + '\\\\' + '%'])

        rows = cursor.execute(
            f"SELECT file_id, path, modifiedTime FROM files WHERE {' AND '.join(where)}",
            params,
        ).fetchall()

        photo_candidates: list[tuple[str, str, int | None]] = []
        for fid, path, mtime in rows:
            if not path or ntpath.splitdrive(path)[0].upper() == 'O:':
                summary['skipped_non_photo'] += 1
                continue
            ext = os.path.splitext(path)[1].lower()
            if ext not in PHOTO_EXIF_EXTENSIONS:
                summary['skipped_non_photo'] += 1
                continue
            photo_candidates.append((fid, path, mtime))

        total = len(photo_candidates)
        summary['total_candidates'] = total
        if progress_callback:
            progress_callback(0, f"Preparando leitura EXIF de {total:,} foto(s) pendente(s)...")

        pending_updates: list[tuple[int | None, int, int | None, str]] = []

        def _flush_batch() -> bool:
            if not pending_updates:
                return True
            if _cancelled():
                return False
            cursor.execute("BEGIN IMMEDIATE")
            try:
                if _cancelled():
                    cursor.execute("ROLLBACK")
                    return False
                cursor.executemany(
                    f"""UPDATE files
                        SET exif_date_taken = COALESCE(?, exif_date_taken),
                            exif_checked_mtime = ?,
                            sort_date = COALESCE(
                                COALESCE(?, exif_date_taken),
                                NULLIF(modifiedTime, 0),
                                NULLIF(createdTime, 0),
                                {NO_DATE_SENTINEL}
                            )
                        WHERE file_id = ? AND source = 'local'""",
                    pending_updates,
                )
                cursor.execute("COMMIT")
            except Exception:
                try:
                    cursor.execute("ROLLBACK")
                except Exception:
                    pass
                raise
            pending_updates.clear()
            return True

        for idx, (fid, path, db_mtime) in enumerate(photo_candidates, start=1):
            if _cancelled():
                summary['cancelled'] = True
                break

            if not os.path.exists(path):
                summary['skipped_missing'] += 1
            elif not media_is_resident(path):
                # Nunca hidratar placeholder somente-online; deixamos exif_checked_mtime
                # inalterado para poder ler se o arquivo ficar residente no futuro.
                summary['skipped_online_only'] += 1
            else:
                exif_ts = extract_exif_date_taken_ts(path)
                checked_marker = int(db_mtime) if db_mtime is not None else -1
                pending_updates.append((exif_ts, checked_marker, exif_ts, fid))
                summary['scanned'] += 1
                if exif_ts is not None:
                    summary['updated_with_exif'] += 1
                else:
                    summary['checked_no_exif'] += 1

            if len(pending_updates) >= batch_size:
                if not _flush_batch():
                    summary['cancelled'] = True
                    break

            if progress_callback and (idx == 1 or idx % 100 == 0 or idx == total):
                pct = min(99, max(1, int(idx * 99 / max(1, total))))
                progress_callback(
                    pct,
                    f"Lendo cabeçalhos EXIF: {idx:,}/{total:,} "
                    f"(com Date Taken: {summary['updated_with_exif']:,}, "
                    f"somente-online ignorados: {summary['skipped_online_only']:,})...",
                )

        if not summary['cancelled'] and pending_updates:
            if not _flush_batch():
                summary['cancelled'] = True

        summary['elapsed_s'] = round(time.perf_counter() - t0, 3)
        if progress_callback and not summary['cancelled']:
            progress_callback(
                100,
                f"Cache EXIF atualizado: {summary['updated_with_exif']:,} com Date Taken, "
                f"{summary['checked_no_exif']:,} sem EXIF, "
                f"{summary['skipped_online_only']:,} somente-online ignorados.",
            )
        return summary
    finally:
        conn.close()


class ExifCacheWorker(QObject):
    """Worker Qt executável em QThread com progresso e cancelamento cooperativo."""

    progress_update = pyqtSignal(int, str)
    finished = pyqtSignal(dict)
    failed = pyqtSignal(str)

    def __init__(self, db_name: str, folder_prefix: str | None = None):
        super().__init__()
        self.db_name = db_name
        self.folder_prefix = folder_prefix
        self._cancel_event = threading.Event()

    def cancel(self):
        self._cancel_event.set()

    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def run(self):
        try:
            summary = backfill_local_exif_cache(
                self.db_name,
                cancel_check=self._cancel_event.is_set,
                progress_callback=lambda pct, msg: self.progress_update.emit(pct, msg),
                folder_prefix=self.folder_prefix,
            )
            self.finished.emit(summary)
        except Exception as exc:
            logging.exception("Erro ao preencher cache EXIF Date Taken.")
            self.failed.emit(str(exc))
