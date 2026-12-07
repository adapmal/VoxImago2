"""Servico dedicado e priorizado de miniaturas (cache local proprio + nuvem para somente-online).

Regras obrigatorias preservadas:
1. O cache proprio do VoxImago (assets/thumbnail_cache) e sempre consultado primeiro.
2. Nenhuma mistura com o cache de miniaturas do Windows (Explorer/thumbcache).
3. Nenhuma limpeza ou conversao em massa de miniaturas existentes.
4. Rotacoes manuais (thumbnailRotation) sao preservadas e aplicadas antes da publicacao atomica.
5. Arquivos somente-online (ou em volume virtual do Google Drive Desktop) buscam a miniatura
   pronta do Google Drive pelo drive_id validado, sem abrir nem baixar o arquivo original.
"""

from __future__ import annotations

from dataclasses import dataclass
import heapq
import logging
import os
import re
import sqlite3
import threading
import time
from typing import Any, Callable
from urllib.parse import urlparse

from PyQt6.QtCore import QObject, pyqtSignal
import requests

from src.database.database import to_canonical_id
from src.drive.link_validation import LinkValidation, VALIDATED_LINK_STATUSES
from src.drive.match import extract_drive_file_id
from src.ui.thumbnails import (
    SUPPORTED_THUMBNAIL_EXTENSIONS,
    ThumbnailCache,
    ThumbnailManager,
    _inflight_key_lock,
    save_cloud_thumbnail_bytes,
)
from src.utils.exif_utils import classify_media_residency

PRIORITY_DETAILS = 0
PRIORITY_GRID = 1
PRIORITY_PREWARM = 2

THUMBNAIL_MODE_AUTO = 'auto'
THUMBNAIL_MODE_CLOUD_ONLY = 'cloud_only'
THUMBNAIL_MODE_PREFER_CLOUD = 'prefer_cloud'
THUMBNAIL_MODE_LOCAL_ONLY = 'local_only'
VALID_THUMBNAIL_MODES = frozenset({
    THUMBNAIL_MODE_AUTO,
    THUMBNAIL_MODE_CLOUD_ONLY,
    THUMBNAIL_MODE_PREFER_CLOUD,
    THUMBNAIL_MODE_LOCAL_ONLY,
})

_DRIVE_ID_RE = re.compile(r'^[A-Za-z0-9_-]{10,}$')
_THUMB_SIZE_RE = re.compile(r'=s\d+(?=$|[&#?])')
_GOOGLE_TRUSTED_SUFFIXES = ('.googleusercontent.com', '.googleapis.com', '.google.com')


@dataclass(frozen=True)
class ThumbnailOutcome:
    item_key: str
    cache_key: str
    status: str  # cached | generated_local | downloaded_cloud | unavailable_online_only | failed
    cache_path: str = ''
    detail: str = ''


def normalize_thumbnail_mode(value: str | None) -> str:
    mode = (value or '').strip().lower()
    return mode if mode in VALID_THUMBNAIL_MODES else THUMBNAIL_MODE_AUTO


def item_supports_thumbnail(file_item: dict[str, Any] | None) -> bool:
    if not file_item:
        return False
    mime = (file_item.get('mimeType') or '').strip().lower()
    if mime in ('folder', 'application/vnd.google-apps.folder', 'directory'):
        return False
    ref = (
        file_item.get('physical_path')
        or file_item.get('orig_path')
        or file_item.get('path')
        or file_item.get('name')
        or ''
    )
    ext = os.path.splitext(ref)[1].lower() if ref else ''
    return (
        ext in SUPPORTED_THUMBNAIL_EXTENSIONS
        or mime.startswith(('image/', 'video/'))
        or mime == 'application/pdf'
    )


def _resize_google_thumbnail_url(url: str, target_px: int = 320) -> str:
    if not url:
        return ''
    if _THUMB_SIZE_RE.search(url):
        return _THUMB_SIZE_RE.sub(f'=s{int(target_px)}', url, count=1)
    return url


def _is_trusted_google_https_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme != 'https':
        return False
    host = (parsed.hostname or '').casefold()
    return any(host == suf.lstrip('.') or host.endswith(suf) for suf in _GOOGLE_TRUSTED_SUFFIXES)


def diagnose_validated_drive_id(
    file_item: dict[str, Any],
    *,
    db_name: str | None = None,
) -> tuple[str | None, str, str]:
    """Diagnostica e resolve (drive_id, cached_thumbnail_link, reason) SOMENTE por vinculo validado.

    Regras fail-closed para arquivos locais:
    - Exige tabela ``drive_link_validation`` acessivel em ``db_name``.
    - Exige registro de validacao positiva (status em VALIDATED_LINK_STATUSES) para o MESMO drive_id.
    - Divergencia entre webContentLink do item/banco e drive_link_validation bloqueia a busca.
    - Ausencia de validacao ou qualquer erro de consulta bloqueia a busca (nunca usa ID nao validado).

    Motivos retornados em ``reason``:
      - ``'ok'``
      - ``'missing_drive_link'``
      - ``'unvalidated_link'``
      - ``'rejected_link'``
      - ``'mismatched_drive_id'``
      - ``'validation_db_unavailable'``
    """
    if not file_item:
        return None, '', 'missing_drive_link'

    source = (file_item.get('source') or '').strip().lower()
    cached_thumb = (file_item.get('thumbnailLink') or '').strip()

    if source == 'drive':
        raw_id = str(file_item.get('id') or file_item.get('file_id') or '').strip()
        if raw_id and _DRIVE_ID_RE.match(raw_id):
            return raw_id, cached_thumb, 'ok'
        return None, '', 'missing_drive_link'

    item_web_drive_id = extract_drive_file_id(
        file_item.get('webContentLink') or file_item.get('webViewLink') or ''
    )

    if not db_name or not os.path.exists(db_name):
        return None, '', ('validation_db_unavailable' if item_web_drive_id else 'missing_drive_link')

    raw_local_id = str(
        file_item.get('file_id')
        or file_item.get('id')
        or file_item.get('path')
        or ''
    ).strip()
    local_path = str(file_item.get('path') or raw_local_id or '').strip()
    canon_local_id = to_canonical_id(local_path) if local_path else ''
    candidates = [v for v in dict.fromkeys((canon_local_id, raw_local_id, local_path)) if v]
    if not candidates:
        return None, '', 'missing_drive_link'

    conn = None
    db_web_drive_id = None
    val_by_id: dict[str, LinkValidation] = {}
    val_table_missing = False
    try:
        conn = sqlite3.connect(f'file:{db_name}?mode=ro', uri=True, timeout=3.0)
        cur = conn.cursor()
        placeholders = ','.join('?' for _ in candidates)

        # 1. Consultar webContentLink e thumbnailLink na tabela files.
        cur.execute(
            f"SELECT COALESCE(webContentLink, ''), COALESCE(thumbnailLink, '') "
            f"FROM files WHERE file_id IN ({placeholders}) OR path IN ({placeholders}) LIMIT 1",
            candidates + candidates,
        )
        row = cur.fetchone()
        if row:
            db_web_drive_id = extract_drive_file_id(row[0])
            if not cached_thumb and row[1]:
                cached_thumb = str(row[1]).strip()

        # 2. Consultar validacao positiva na tabela drive_link_validation (erro -> bloqueia!).
        try:
            cur.execute(
                "SELECT local_file_id, drive_id, status, "
                "COALESCE(remote_md5, ''), COALESCE(local_md5, '') "
                f"FROM drive_link_validation WHERE local_file_id IN ({placeholders})",
                candidates,
            )
            val_by_id = {r[0]: LinkValidation(*r) for r in cur.fetchall()}
        except sqlite3.OperationalError as exc:
            if 'no such table' in str(exc).casefold():
                val_table_missing = True
            else:
                raise
    except Exception:
        logging.debug('Falha ao consultar drive_link_validation; busca na nuvem bloqueada (fail-closed).', exc_info=True)
        return None, '', 'validation_db_unavailable'
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    if not item_web_drive_id and not db_web_drive_id:
        return None, '', 'missing_drive_link'

    if val_table_missing:
        return None, '', 'unvalidated_link'

    val = None
    for cand in candidates:
        if cand in val_by_id:
            val = val_by_id[cand]
            break

    if val is None:
        return None, '', 'unvalidated_link'
    if val.status not in VALIDATED_LINK_STATUSES:
        return None, '', 'rejected_link'
    if not val.drive_id or not _DRIVE_ID_RE.match(val.drive_id):
        return None, '', 'mismatched_drive_id'

    # Exigir concordancia exata de ID entre webContentLink (item/banco) e drive_link_validation.
    if item_web_drive_id and item_web_drive_id != val.drive_id:
        return None, '', 'mismatched_drive_id'
    if db_web_drive_id and db_web_drive_id != val.drive_id:
        return None, '', 'mismatched_drive_id'

    return val.drive_id, cached_thumb, 'ok'


def resolve_validated_drive_id(
    file_item: dict[str, Any],
    *,
    db_name: str | None = None,
) -> tuple[str | None, str]:
    """Wrapper compativel: retorna ``(drive_id, cached_thumbnail_link)`` apenas se validado."""
    drive_id, cached_thumb, _reason = diagnose_validated_drive_id(file_item, db_name=db_name)
    return drive_id, cached_thumb


def classify_thumbnail_block_reason(status: str, detail: str = '') -> str:
    """Classifica o motivo exato de bloqueio/indisponibilidade para diagnostico claro na UI."""
    st = (status or '').strip().lower()
    if st in ('cached', 'generated_local', 'downloaded_cloud'):
        return 'ok'
    det = (detail or '').strip().lower()
    if any(tok in det for tok in (
        'unvalidated_link',
        'rejected_link',
        'mismatched_drive_id',
        'validation_db_unavailable',
        'no_validated_drive_id',
    )):
        return 'unvalidated_link'
    if 'missing_drive_link' in det:
        return 'missing_drive_link'
    if any(tok in det for tok in (
        'auth_or_network',
        'drive_disconnected',
        'http_401',
        'http_403',
        'http_5',
        'http_error:',
    )):
        return 'auth_or_network'
    if any(tok in det for tok in ('drive_no_thumbnail', 'http_404', 'http_410')):
        return 'drive_no_thumbnail'
    if st == 'unavailable_online_only':
        return 'online_only_skipped'
    return 'failed'


def _extract_bearer_token(
    service,
    auth_lock: threading.Lock,
    *,
    force_refresh: bool = False,
) -> str | None:
    if service is None:
        return None
    creds = getattr(getattr(service, '_http', None), 'credentials', None)
    if creds is None:
        creds = getattr(service, '_credentials', None)
    if creds is None:
        return None
    with auth_lock:
        try:
            expired = bool(getattr(creds, 'expired', False))
            token = getattr(creds, 'token', None)
            refresh_token = getattr(creds, 'refresh_token', None)
            if (force_refresh or expired or not token) and refresh_token and hasattr(creds, 'refresh'):
                from google.auth.transport.requests import Request
                creds.refresh(Request())
            return getattr(creds, 'token', None)
        except Exception:
            logging.debug('Falha ao obter/renovar token OAuth para miniatura.', exc_info=True)
            return getattr(creds, 'token', None)


def _query_drive_thumbnail_link(
    service,
    drive_id: str,
    api_lock: threading.Lock,
) -> tuple[bool, str, str]:
    """Consulta thumbnailLink fresco via Drive API v3 (thread-safe via api_lock).

    Retorna ``(has_thumbnail, thumbnail_link, error_detail)``.
    """
    if service is None or not drive_id:
        return False, '', 'auth_or_network:drive_disconnected'
    try:
        with api_lock:
            meta = service.files().get(
                fileId=drive_id,
                supportsAllDrives=True,
                fields='id,hasThumbnail,thumbnailLink',
            ).execute()
        if not isinstance(meta, dict):
            return False, '', ''
        link = (meta.get('thumbnailLink') or '').strip()
        has_thumb = bool(meta.get('hasThumbnail', bool(link)))
        return (has_thumb and bool(link)), link, ''
    except Exception as exc:
        logging.debug('Falha ao consultar thumbnailLink no Drive para %s.', drive_id, exc_info=True)
        return False, '', f'auth_or_network:api_error:{exc}'


def fetch_cloud_thumbnail(
    file_item: dict[str, Any],
    service,
    *,
    db_name: str | None = None,
    fresh_links: dict[str, str] | None = None,
    http_session: requests.Session | None = None,
    api_lock: threading.Lock | None = None,
    auth_lock: threading.Lock | None = None,
    max_size: int = 300,
) -> tuple[str, str, str]:
    """Busca a miniatura pronta do Google Drive e salva no cache proprio do VoxImago.

    Retorna ``(status, cache_path, detail)``:
      - ``('cached', path, 'already_cached')``
      - ``('downloaded_cloud', path, 'ok')``
      - ``('unavailable_online_only', '', reason)``
      - ``('failed', '', reason)``
    """
    if ThumbnailCache.is_thumbnail_cached(file_item):
        return 'cached', ThumbnailCache.get_existing_thumbnail_cache_path(file_item), 'already_cached'

    if service is None:
        return 'unavailable_online_only', '', 'auth_or_network:drive_disconnected'

    drive_id, cached_link, diag_reason = diagnose_validated_drive_id(file_item, db_name=db_name)
    if not drive_id:
        return 'unavailable_online_only', '', diag_reason

    api_lk = api_lock or threading.Lock()
    auth_lk = auth_lock or threading.Lock()
    sess = http_session or requests.Session()

    queried_fresh = False
    thumb_url = ''
    if fresh_links is not None and drive_id in fresh_links:
        thumb_url = (fresh_links.get(drive_id) or '').strip()
        queried_fresh = True
        if not thumb_url:
            return 'unavailable_online_only', '', 'drive_no_thumbnail'
    elif cached_link:
        thumb_url = cached_link
    else:
        has_thumb, thumb_url, api_err = _query_drive_thumbnail_link(service, drive_id, api_lk)
        queried_fresh = True
        if api_err:
            return 'failed', '', api_err
        if not has_thumb or not thumb_url:
            return 'unavailable_online_only', '', 'drive_no_thumbnail'

    force_token_refresh = False
    for attempt in range(2):
        url_sized = _resize_google_thumbnail_url(thumb_url, max(256, max_size))
        if not _is_trusted_google_https_url(url_sized):
            return 'failed', '', 'untrusted_thumbnail_url'

        token = _extract_bearer_token(service, auth_lk, force_refresh=force_token_refresh)
        force_token_refresh = False
        headers = {'Authorization': f'Bearer {token}'} if token else {}
        try:
            resp = sess.get(url_sized, headers=headers, timeout=(8, 15))
        except Exception as exc:
            if attempt == 0:
                continue
            return 'failed', '', f'auth_or_network:http_error:{exc}'

        if resp.status_code == 200 and resp.content:
            saved = save_cloud_thumbnail_bytes(resp.content, file_item, max_size=max_size)
            if saved and os.path.exists(saved):
                return 'downloaded_cloud', saved, 'ok'
            return 'failed', '', 'invalid_cloud_image_bytes'

        # Link expirado (401/403/404/410) -> renovar link via API uma vez e tentar de novo.
        if resp.status_code in (401, 403, 404, 410) and attempt == 0:
            if resp.status_code == 401:
                force_token_refresh = True
            if not queried_fresh:
                has_thumb, new_link, api_err = _query_drive_thumbnail_link(service, drive_id, api_lk)
                queried_fresh = True
                if api_err:
                    return 'failed', '', api_err
                if not has_thumb or not new_link:
                    return 'unavailable_online_only', '', 'drive_no_thumbnail_after_refresh'
                thumb_url = new_link
                continue
            if resp.status_code == 401:
                continue

        if resp.status_code in (404, 410):
            return 'unavailable_online_only', '', f'http_{resp.status_code}'
        if resp.status_code in (401, 403) or resp.status_code >= 500:
            return 'failed', '', f'auth_or_network:http_{resp.status_code}'
        return 'failed', '', f'http_{resp.status_code}'

    return 'failed', '', 'exhausted_attempts'


def resolve_thumbnail_for_item(
    file_item: dict[str, Any],
    *,
    service=None,
    db_name: str | None = None,
    mode: str = THUMBNAIL_MODE_AUTO,
    size: tuple[int, int] = (256, 256),
    force_download_original: bool = False,
    fresh_links: dict[str, str] | None = None,
    http_session: requests.Session | None = None,
    api_lock: threading.Lock | None = None,
    auth_lock: threading.Lock | None = None,
) -> ThumbnailOutcome:
    """Executa a ordem canonica de obtencao de miniatura no cache proprio do VoxImago.

    Ordem (modo 'auto'):
      1. Cache local proprio do VoxImago -> retorna imediatamente.
      2. Original residente localmente -> gera localmente otimizado.
      3. Original somente-online / volume virtual Drive Desktop / item 'drive' -> busca miniatura na nuvem.
      4. Indisponivel -> retorna 'unavailable_online_only' sem abrir o original (salvo force_download_original=True).
    """
    item_key = str(file_item.get('id') or file_item.get('file_id') or file_item.get('path') or '')
    cache_key = ThumbnailCache.get_thumbnail_cache_key(file_item)

    # 1. Regra 1: consultar cache proprio do VoxImago primeiro.
    if ThumbnailCache.is_thumbnail_cached(file_item):
        return ThumbnailOutcome(
            item_key=item_key,
            cache_key=cache_key,
            status='cached',
            cache_path=ThumbnailCache.get_existing_thumbnail_cache_path(file_item),
            detail='already_cached',
        )

    with _inflight_key_lock(cache_key):
        return _resolve_thumbnail_unlocked(
            file_item,
            item_key=item_key,
            cache_key=cache_key,
            service=service,
            db_name=db_name,
            mode=mode,
            size=size,
            force_download_original=force_download_original,
            fresh_links=fresh_links,
            http_session=http_session,
            api_lock=api_lock,
            auth_lock=auth_lock,
        )


def _resolve_thumbnail_unlocked(
    file_item: dict[str, Any],
    *,
    item_key: str,
    cache_key: str,
    service=None,
    db_name: str | None = None,
    mode: str = THUMBNAIL_MODE_AUTO,
    size: tuple[int, int] = (256, 256),
    force_download_original: bool = False,
    fresh_links: dict[str, str] | None = None,
    http_session: requests.Session | None = None,
    api_lock: threading.Lock | None = None,
    auth_lock: threading.Lock | None = None,
) -> ThumbnailOutcome:
    # Re-checar apos obter o lock por chave (evita 2 downloads/geracoes simultaneas da mesma miniatura).
    if ThumbnailCache.is_thumbnail_cached(file_item):
        return ThumbnailOutcome(
            item_key=item_key,
            cache_key=cache_key,
            status='cached',
            cache_path=ThumbnailCache.get_existing_thumbnail_cache_path(file_item),
            detail='already_cached',
        )

    # Acao explicita do usuario: baixar original e gerar miniatura localmente.
    if force_download_original:
        generated = ThumbnailManager.generate_local_thumbnail(
            file_item, size=size, allow_non_resident=True
        )
        if generated and os.path.exists(generated):
            return ThumbnailOutcome(
                item_key=item_key,
                cache_key=cache_key,
                status='generated_local',
                cache_path=generated,
                detail='forced_local_download',
            )
        return ThumbnailOutcome(
            item_key=item_key,
            cache_key=cache_key,
            status='failed',
            detail='forced_local_generation_failed',
        )

    eff_mode = normalize_thumbnail_mode(mode)
    src = (file_item.get('source') or 'local').strip().lower()
    local_path = (
        file_item.get('physical_path')
        or file_item.get('orig_path')
        or file_item.get('path')
        or ''
    )

    # Item puramente de nuvem ('drive') ou sem caminho fisico -> buscar miniatura na nuvem.
    if src == 'drive' or not local_path:
        if eff_mode == THUMBNAIL_MODE_LOCAL_ONLY:
            return ThumbnailOutcome(item_key, cache_key, 'unavailable_online_only', detail='local_only_mode')
        st, path, detail = fetch_cloud_thumbnail(
            file_item,
            service,
            db_name=db_name,
            fresh_links=fresh_links,
            http_session=http_session,
            api_lock=api_lock,
            auth_lock=auth_lock,
            max_size=max(size),
        )
        return ThumbnailOutcome(item_key, cache_key, st, cache_path=path, detail=detail)

    # Modo 'cloud_only': SOMENTE miniaturas da nuvem, SEM qualquer fallback automatico para o original.
    if eff_mode == THUMBNAIL_MODE_CLOUD_ONLY:
        st, path, detail = fetch_cloud_thumbnail(
            file_item,
            service,
            db_name=db_name,
            fresh_links=fresh_links,
            http_session=http_session,
            api_lock=api_lock,
            auth_lock=auth_lock,
            max_size=max(size),
        )
        if st in ('cached', 'downloaded_cloud'):
            return ThumbnailOutcome(item_key, cache_key, st, cache_path=path, detail=detail)
        return ThumbnailOutcome(item_key, cache_key, 'unavailable_online_only', detail=f'cloud_only|{detail}')

    # Modo 'prefer_cloud': tenta nuvem primeiro; so recorre ao local se residencia for CONFIRMADA ('resident').
    if eff_mode == THUMBNAIL_MODE_PREFER_CLOUD:
        st, path, detail = fetch_cloud_thumbnail(
            file_item,
            service,
            db_name=db_name,
            fresh_links=fresh_links,
            http_session=http_session,
            api_lock=api_lock,
            auth_lock=auth_lock,
            max_size=max(size),
        )
        if st in ('cached', 'downloaded_cloud'):
            return ThumbnailOutcome(item_key, cache_key, st, cache_path=path, detail=detail)
        res_state, reason = classify_media_residency(local_path)
        if res_state == 'resident':
            generated = ThumbnailManager.generate_local_thumbnail(
                file_item, size=size, allow_non_resident=False
            )
            if generated and os.path.exists(generated):
                return ThumbnailOutcome(item_key, cache_key, 'generated_local', cache_path=generated, detail='cloud_fallback_local')
            return ThumbnailOutcome(item_key, cache_key, 'failed', detail='local_generation_failed')
        return ThumbnailOutcome(item_key, cache_key, 'unavailable_online_only', detail=f'{detail}|{res_state}:{reason}')

    # Modo 'auto' ou 'local_only': classifica residencia SEM abrir o arquivo.
    # Somente 'resident' confirmado autoriza geracao local; 'non_resident' e 'unknown' nunca abrem o original.
    res_state, reason = classify_media_residency(local_path)
    if res_state == 'resident':
        generated = ThumbnailManager.generate_local_thumbnail(
            file_item, size=size, allow_non_resident=False
        )
        if generated and os.path.exists(generated):
            return ThumbnailOutcome(item_key, cache_key, 'generated_local', cache_path=generated, detail='local_resident')
        # Se a geracao local falhou num arquivo residente confirmado e estamos em 'auto', tenta nuvem como fallback seguro.
        if eff_mode == THUMBNAIL_MODE_AUTO and service is not None:
            st, path, detail = fetch_cloud_thumbnail(
                file_item,
                service,
                db_name=db_name,
                fresh_links=fresh_links,
                http_session=http_session,
                api_lock=api_lock,
                auth_lock=auth_lock,
                max_size=max(size),
            )
            if st in ('cached', 'downloaded_cloud'):
                return ThumbnailOutcome(item_key, cache_key, st, cache_path=path, detail='local_fallback_cloud')
        return ThumbnailOutcome(item_key, cache_key, 'failed', detail='local_generation_failed')

    # Arquivo nao residente ou residencia desconhecida (fail-closed: nunca abrir original automaticamente!).
    if eff_mode == THUMBNAIL_MODE_LOCAL_ONLY:
        return ThumbnailOutcome(item_key, cache_key, 'unavailable_online_only', detail=f'{res_state}:{reason}')

    st, path, detail = fetch_cloud_thumbnail(
        file_item,
        service,
        db_name=db_name,
        fresh_links=fresh_links,
        http_session=http_session,
        api_lock=api_lock,
        auth_lock=auth_lock,
        max_size=max(size),
    )
    if st in ('cached', 'downloaded_cloud'):
        return ThumbnailOutcome(item_key, cache_key, st, cache_path=path, detail=detail)
    return ThumbnailOutcome(item_key, cache_key, 'unavailable_online_only', detail=f'{res_state}:{reason}|{detail}')


class ThumbnailService(QObject):
    """Fila dedicada e priorizada para miniaturas (Painel > Grade > Pre-geracao).

    Isolada do QThreadPool global usado pelo EXIF, com paralelismo conservador.
    """

    thumbnailReady = pyqtSignal(str, str, str)  # (item_key, status, cache_path)

    def __init__(
        self,
        *,
        db_name: str | None = None,
        config_mgr=None,
        service_provider: Callable[[], Any] | None = None,
        max_workers: int = 3,
        negative_ttl_s: float = 60.0,
        parent=None,
    ):
        super().__init__(parent)
        self.db_name = db_name
        self.config_mgr = config_mgr
        self.service_provider = service_provider or (lambda: None)
        self.max_workers = max(1, min(int(max_workers), 6))
        self.negative_ttl_s = max(0.0, float(negative_ttl_s))

        self._cond = threading.Condition()
        self._heap: list[tuple[int, int, str, dict[str, Any]]] = []
        self._seq = 0
        self._queued_priority: dict[str, int] = {}
        self._running_keys: set[str] = set()
        self._negative_cache: dict[str, tuple[str, str, float]] = {}
        self._shutdown = False

        self._api_lock = threading.Lock()
        self._auth_lock = threading.Lock()
        self._active_sessions: list[requests.Session] = []
        self._workers: list[threading.Thread] = []
        for idx in range(self.max_workers):
            t = threading.Thread(
                target=self._worker_loop,
                name=f'VoxImagoThumbWorker-{idx + 1}',
                daemon=True,
            )
            t.start()
            self._workers.append(t)

    def _current_mode(self) -> str:
        if self.config_mgr is not None:
            return normalize_thumbnail_mode(self.config_mgr.get('thumbnail_mode', THUMBNAIL_MODE_AUTO))
        return THUMBNAIL_MODE_AUTO

    def clear_negative_cache(self) -> None:
        with self._cond:
            self._negative_cache.clear()

    def get_last_negative_info(self, file_item: dict[str, Any]) -> tuple[str, str] | None:
        if not file_item:
            return None
        cache_key = ThumbnailCache.get_thumbnail_cache_key(file_item)
        with self._cond:
            entry = self._negative_cache.get(cache_key)
            if not entry:
                return None
            st, det, ts = entry
            if (time.monotonic() - ts) <= self.negative_ttl_s:
                return st, det
            self._negative_cache.pop(cache_key, None)
            return None

    def get_last_negative_status(self, file_item: dict[str, Any]) -> str | None:
        info = self.get_last_negative_info(file_item)
        return info[0] if info is not None else None

    def get_last_negative_detail(self, file_item: dict[str, Any]) -> str:
        info = self.get_last_negative_info(file_item)
        return info[1] if info is not None else ''

    def request(
        self,
        file_item: dict[str, Any],
        *,
        priority: int = PRIORITY_GRID,
        size: tuple[int, int] = (256, 256),
        force_download_original: bool = False,
        fresh_links: dict[str, str] | None = None,
        batch_tag: str | None = None,
        on_done: Callable[[ThumbnailOutcome], None] | None = None,
        mode_override: str | None = None,
    ) -> bool:
        """Enfileira geracao/download de miniatura. Retorna True se aceito na fila."""
        if not file_item or self._shutdown:
            return False
        if not item_supports_thumbnail(file_item):
            return False

        cache_key = ThumbnailCache.get_thumbnail_cache_key(file_item)
        if not force_download_original and ThumbnailCache.is_thumbnail_cached(file_item):
            if on_done is not None:
                item_key = str(file_item.get('id') or file_item.get('file_id') or file_item.get('path') or '')
                on_done(ThumbnailOutcome(
                    item_key=item_key,
                    cache_key=cache_key,
                    status='cached',
                    cache_path=ThumbnailCache.get_existing_thumbnail_cache_path(file_item),
                    detail='already_cached',
                ))
            return False

        with self._cond:
            if self._shutdown:
                return False

            if force_download_original:
                self._negative_cache.pop(cache_key, None)
            elif priority != PRIORITY_PREWARM:
                neg = self._negative_cache.get(cache_key)
                if neg and (time.monotonic() - neg[2]) <= self.negative_ttl_s:
                    if priority == PRIORITY_DETAILS and on_done is None:
                        item_key = str(file_item.get('id') or file_item.get('file_id') or file_item.get('path') or '')
                        self.thumbnailReady.emit(item_key, neg[0], '')
                    return False

            # Se ja esta em execucao e nao ha callback de prewarm, nao duplicar.
            if cache_key in self._running_keys and on_done is None and not force_download_original:
                return False

            prev_prio = self._queued_priority.get(cache_key)
            if prev_prio is not None and prev_prio <= priority and on_done is None and not force_download_original:
                return False

            self._seq += 1
            order_key = self._seq if priority >= PRIORITY_PREWARM else -self._seq
            self._queued_priority[cache_key] = priority
            job = {
                'file_item': dict(file_item),
                'size': size,
                'force_download_original': force_download_original,
                'fresh_links': fresh_links,
                'batch_tag': batch_tag,
                'on_done': on_done,
                'mode_override': mode_override,
                'priority': priority,
            }
            heapq.heappush(self._heap, (priority, order_key, cache_key, job))
            self._cond.notify()
            return True

    def cancel_batch(self, batch_tag: str) -> int:
        """Remove imediatamente da fila tarefas ainda nao iniciadas de um lote (ex.: pre-geracao)."""
        if not batch_tag:
            return 0
        removed = 0
        with self._cond:
            kept = []
            for entry in self._heap:
                prio, order_key, ckey, job = entry
                if job.get('batch_tag') == batch_tag:
                    removed += 1
                    if self._queued_priority.get(ckey) == prio:
                        self._queued_priority.pop(ckey, None)
                else:
                    kept.append(entry)
            if removed:
                heapq.heapify(kept)
                self._heap = kept
        return removed

    def is_stopped(self) -> bool:
        return all(not t.is_alive() for t in self._workers)

    def request_shutdown(self) -> None:
        """Sinaliza encerramento imediato sem bloquear a thread chamadora."""
        with self._cond:
            self._shutdown = True
            self._heap.clear()
            self._queued_priority.clear()
            sessions_to_close = list(self._active_sessions)
            self._cond.notify_all()
        for sess in sessions_to_close:
            try:
                sess.close()
            except Exception:
                pass

    def shutdown(self, timeout: float = 3.0) -> bool:
        """Encerra a fila e aguarda workers ativos; retorna True apenas se todas as threads terminaram."""
        self.request_shutdown()
        deadline = time.monotonic() + max(0.0, float(timeout))
        for t in self._workers:
            remaining = max(0.0, deadline - time.monotonic())
            if remaining > 0 and t.is_alive():
                t.join(timeout=remaining)
        return self.is_stopped()

    def _worker_loop(self) -> None:
        session = requests.Session()
        with self._cond:
            self._active_sessions.append(session)
        try:
            while True:
                with self._cond:
                    while not self._heap and not self._shutdown:
                        self._cond.wait()
                    if self._shutdown:
                        return
                    prio, _order_key, cache_key, job = heapq.heappop(self._heap)
                    # Ignora entradas antigas substituidas por uma prioridade maior ja atendida.
                    current_queued = self._queued_priority.get(cache_key)
                    if current_queued is None and job.get('on_done') is None:
                        continue
                    if current_queued is not None and prio > current_queued and job.get('on_done') is None:
                        continue
                    self._queued_priority.pop(cache_key, None)
                    self._running_keys.add(cache_key)

                outcome: ThumbnailOutcome | None = None
                try:
                    mode = job.get('mode_override') or self._current_mode()
                    outcome = resolve_thumbnail_for_item(
                        job['file_item'],
                        service=self.service_provider(),
                        db_name=self.db_name,
                        mode=mode,
                        size=job['size'],
                        force_download_original=bool(job.get('force_download_original')),
                        fresh_links=job.get('fresh_links'),
                        http_session=session,
                        api_lock=self._api_lock,
                        auth_lock=self._auth_lock,
                    )
                except Exception as exc:
                    item_key = str(
                        job['file_item'].get('id')
                        or job['file_item'].get('file_id')
                        or job['file_item'].get('path')
                        or ''
                    )
                    outcome = ThumbnailOutcome(item_key, cache_key, 'failed', detail=str(exc))
                finally:
                    with self._cond:
                        self._running_keys.discard(cache_key)
                        if outcome is not None:
                            if outcome.status in ('unavailable_online_only', 'failed'):
                                self._negative_cache[cache_key] = (outcome.status, outcome.detail, time.monotonic())
                            else:
                                self._negative_cache.pop(cache_key, None)
                        is_shutting_down = self._shutdown

                if outcome is not None:
                    on_done = job.get('on_done')
                    if on_done is not None:
                        try:
                            on_done(outcome)
                        except Exception:
                            logging.debug('Erro no callback on_done da miniatura.', exc_info=True)
                    if not is_shutting_down:
                        try:
                            self.thumbnailReady.emit(outcome.item_key, outcome.status, outcome.cache_path)
                        except RuntimeError:
                            return
        finally:
            with self._cond:
                if session in self._active_sessions:
                    self._active_sessions.remove(session)
            try:
                session.close()
            except Exception:
                pass
