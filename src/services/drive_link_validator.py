"""Validacao direcionada de vinculos Drive/local exclusivamente por metadados.

Objetivo:
- Validar vinculos (``webContentLink`` -> ``drive_id``) em ``drive_link_validation``
  para destravar o download leve de miniaturas prontas na nuvem, sem abrir,
  ler nem baixar nenhum arquivo original de midia.

Regras de seguranca (fail-closed):
- Nunca abre arquivos no disco nem calcula hashes locais.
- Indexacao explicita apenas adiciona entradas ausentes em ``files``; a aplicacao
  pode preencher vinculos vazios, junto com ``drive_link_validation`` na mesma transacao.
- Nunca sobrescreve decisoes negativas/rejeicoes ja gravadas em ``drive_link_validation``.
- Exige todos os criterios para aprovar ``trusted_metadata``:
  1. ``drive_id`` valido em ``webContentLink`` e unico em toda a tabela ``files`` local.
  2. Item existente no Drive, ``trashed=False``, nao-pasta, e no Shared Drive esperado (se configurado).
  3. Nome exatamente compativel (casefold NFC) e tamanho positivo identico (``local_size == remote_size > 0``).
  4. Cadeia completa de pastas ancestrais verificada ate a raiz do Drive (pai unico em cada nivel,
     nenhuma pasta na lixeira, sem ciclos) coincidindo com o caminho relativo local a partir das ``scan_roots``.
  5. Nenhum arquivo homonimo na mesma pasta remota do Drive.
- Qualquer ambiguidade, divergencia ou erro de API mantem o item bloqueado.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
import hashlib
import json
import logging
import ntpath
import os
from pathlib import Path
import sqlite3
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

from src.database.database import to_canonical_id
from src.drive.link_validation import (
    LinkValidation,
    VALIDATED_LINK_STATUSES,
    ensure_validation_table,
)
from src.drive.match import extract_drive_file_id
from src.utils.exif_utils import WalkCancelledError, strip_win_long_path_prefix, walk_long_path, win_long_path


FOLDER_MIME = 'application/vnd.google-apps.folder'
_LOCAL_FOLDER_MIMES = frozenset({'folder', 'application/vnd.google-apps.folder', 'directory'})


def _default_drive_web_link(drive_id: str) -> str:
    return f'https://drive.google.com/file/d/{drive_id}/view?usp=drivesdk'


class MetadataValidationCancelled(RuntimeError):
    """Cancelamento cooperativo solicitado pelo usuario."""


def _path_fold(value: str) -> str:
    return unicodedata.normalize('NFC', str(value or '')).casefold()


def _positive_int(value: Any) -> int:
    try:
        parsed = int(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0
    return parsed if parsed > 0 else 0


def _norm_path(path: str) -> str:
    cleaned = strip_win_long_path_prefix(str(path or ''))
    if not cleaned:
        return ''
    return ntpath.normcase(ntpath.normpath(cleaned))


def resolve_scan_roots(settings: dict[str, Any] | None = None, cli_roots: list[str] | tuple[str, ...] | None = None) -> tuple[str, ...]:
    raw: list[str] = []
    if cli_roots:
        raw.extend(cli_roots)
    elif isinstance(settings, dict):
        for key in ('scan_paths', 'scan_folders', 'local_folders'):
            val = settings.get(key) or []
            if isinstance(val, str):
                raw.append(val)
            else:
                raw.extend(val)
    roots: list[str] = []
    seen: set[str] = set()
    for path in raw:
        if not path:
            continue
        cleaned = ntpath.normpath(strip_win_long_path_prefix(str(path))).rstrip('\\/')
        folded = _path_fold(cleaned)
        if folded and folded not in seen:
            seen.add(folded)
            roots.append(cleaned)
    return tuple(roots)


def extract_local_rel_parts(local_path: str, scan_roots: tuple[str, ...] | list[str]) -> tuple[str, ...] | None:
    if not local_path or not scan_roots:
        return None
    norm_local = ntpath.normpath(strip_win_long_path_prefix(str(local_path)))
    drive_letter = ntpath.splitdrive(norm_local)[0].upper()
    if drive_letter == 'O:':
        return None
    fold_local = _path_fold(norm_local)
    matched: list[tuple[int, str]] = []
    for root in scan_roots:
        norm_root = ntpath.normpath(strip_win_long_path_prefix(str(root))).rstrip('\\/')
        fold_root = _path_fold(norm_root)
        if fold_local == fold_root:
            return ()
        if fold_local.startswith(fold_root + '\\') or fold_local.startswith(fold_root + '/'):
            matched.append((len(fold_root), fold_root))
    if not matched:
        return None
    matched.sort(key=lambda x: x[0], reverse=True)
    if len(matched) > 1 and matched[0][0] == matched[1][0]:
        return None
    rel = fold_local[len(matched[0][1]) + 1:]
    parts = [p for p in rel.replace('/', '\\').split('\\') if p]
    if not parts or any(p in ('.', '..') for p in parts):
        return None
    return tuple(parts)


class GoogleApiClientAdapter:
    """Adaptador thread-safe para o ``service`` googleapiclient usado pela interface PyQt."""

    def __init__(
        self,
        service,
        api_lock: threading.Lock | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ):
        self.service = service
        self.api_lock = api_lock or threading.Lock()
        self.cancel_check = cancel_check or (lambda: False)

    def _check_cancelled(self) -> None:
        if self.cancel_check():
            raise MetadataValidationCancelled('Validacao cancelada pelo usuario.')

    def get_item(self, file_id: str) -> dict[str, Any] | None:
        self._check_cancelled()
        try:
            with self.api_lock:
                return self.service.files().get(
                    fileId=file_id,
                    supportsAllDrives=True,
                    fields='id,name,size,mimeType,parents,driveId,trashed,md5Checksum,hasThumbnail,thumbnailLink',
                ).execute()
        except Exception as exc:
            status = getattr(getattr(exc, 'resp', None), 'status', None)
            if status == 404 or '404' in str(exc) or 'File not found' in str(exc):
                return None
            raise

    def get_drive_name(self, drive_id: str) -> str:
        if not drive_id:
            return ''
        self._check_cancelled()
        try:
            with self.api_lock:
                meta = self.service.drives().get(driveId=drive_id, fields='id,name').execute()
            return str(meta.get('name') or '') if isinstance(meta, dict) else ''
        except MetadataValidationCancelled:
            raise
        except Exception:
            return ''

    def list_children_items(self, parent_id: str, drive_id: str | None = None) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        escaped = str(parent_id).replace('\\', '\\\\').replace("'", "\\'")
        page_token = None
        while True:
            self._check_cancelled()
            kw: dict[str, Any] = {
                'supportsAllDrives': True,
                'includeItemsFromAllDrives': True,
                'q': f"'{escaped}' in parents and trashed = false",
                'pageSize': 1000,
                'fields': (
                    'nextPageToken,files(id,name,size,mimeType,parents,driveId,'
                    'trashed,md5Checksum,hasThumbnail,thumbnailLink,webViewLink)'
                ),
            }
            if drive_id:
                kw['corpora'] = 'drive'
                kw['driveId'] = drive_id
            if page_token:
                kw['pageToken'] = page_token
            with self.api_lock:
                resp = self.service.files().list(**kw).execute()
            for item in resp.get('files', ()):
                if isinstance(item, dict):
                    items.append(item)
            page_token = resp.get('nextPageToken')
            if not page_token:
                break
        return items

    def list_children_names(self, parent_id: str, drive_id: str | None = None) -> list[str]:
        names: list[str] = []
        escaped = str(parent_id).replace('\\', '\\\\').replace("'", "\\'")
        page_token = None
        while True:
            self._check_cancelled()
            kw: dict[str, Any] = {
                'supportsAllDrives': True,
                'includeItemsFromAllDrives': True,
                'q': f"'{escaped}' in parents and trashed = false",
                'pageSize': 1000,
                'fields': 'nextPageToken,files(id,name)',
            }
            if drive_id:
                kw['corpora'] = 'drive'
                kw['driveId'] = drive_id
            if page_token:
                kw['pageToken'] = page_token
            with self.api_lock:
                resp = self.service.files().list(**kw).execute()
            for item in resp.get('files', ()):
                names.append(str(item.get('name') or ''))
            page_token = resp.get('nextPageToken')
            if not page_token:
                break
        return names


class OAuthTokenHttpAdapter:
    """Adaptador leve via urllib usando apenas biblioteca padrao + config/token.json (para CLI)."""

    def __init__(self, token_path: str, cancel_check: Callable[[], bool] | None = None):
        self.token_path = str(token_path)
        self.cancel_check = cancel_check or (lambda: False)
        self._access_token: str | None = None

    def _refresh_token(self) -> str:
        with open(self.token_path, 'r', encoding='utf-8') as f:
            tok = json.load(f)
        for req in ('client_id', 'client_secret', 'refresh_token'):
            if not tok.get(req):
                raise RuntimeError('Token OAuth nao contem dados suficientes para renovacao.')
        body = urllib.parse.urlencode({
            'client_id': tok['client_id'],
            'client_secret': tok['client_secret'],
            'refresh_token': tok['refresh_token'],
            'grant_type': 'refresh_token',
        }).encode('ascii')
        req_obj = urllib.request.Request('https://oauth2.googleapis.com/token', data=body, method='POST')
        with urllib.request.urlopen(req_obj, timeout=30) as resp:
            payload = json.load(resp)
        access = payload.get('access_token')
        if not access:
            raise RuntimeError('Google OAuth nao retornou access_token.')
        self._access_token = str(access)
        return self._access_token

    def _get_token(self) -> str:
        if not self._access_token:
            return self._refresh_token()
        return self._access_token

    def _api_get(self, url: str) -> dict[str, Any] | None:
        refreshed = False
        last_exc: Exception | None = None
        for attempt in range(3):
            if self.cancel_check():
                raise MetadataValidationCancelled('Validacao cancelada pelo usuario.')
            token = self._get_token()
            req = urllib.request.Request(url, headers={'Authorization': f'Bearer {token}'}, method='GET')
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    return json.load(resp)
            except urllib.error.HTTPError as exc:
                last_exc = exc
                if exc.code == 404:
                    return None
                if exc.code == 401 and not refreshed:
                    self._refresh_token()
                    refreshed = True
                    continue
                if exc.code in (400, 401, 403):
                    raise RuntimeError(f'HTTP {exc.code}: {exc}') from exc
                time.sleep(min(2 ** attempt, 4))
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_exc = exc
                time.sleep(min(2 ** attempt, 4))
        raise RuntimeError(f'Falha na API do Drive: {last_exc}')

    def get_item(self, file_id: str) -> dict[str, Any] | None:
        fields = 'id,name,size,mimeType,parents,driveId,trashed,md5Checksum,hasThumbnail,thumbnailLink'
        params = urllib.parse.urlencode({'supportsAllDrives': 'true', 'fields': fields})
        url = f'https://www.googleapis.com/drive/v3/files/{urllib.parse.quote(file_id, safe="")}?{params}'
        return self._api_get(url)

    def get_drive_name(self, drive_id: str) -> str:
        if not drive_id:
            return ''
        params = urllib.parse.urlencode({'fields': 'id,name'})
        url = f'https://www.googleapis.com/drive/v3/drives/{urllib.parse.quote(drive_id, safe="")}?{params}'
        try:
            meta = self._api_get(url)
            return str(meta.get('name') or '') if isinstance(meta, dict) else ''
        except Exception:
            return ''

    def list_children_items(self, parent_id: str, drive_id: str | None = None) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        escaped = str(parent_id).replace('\\', '\\\\').replace("'", "\\'")
        page_token = None
        while True:
            if self.cancel_check():
                raise MetadataValidationCancelled('Validacao cancelada pelo usuario.')
            params: dict[str, str] = {
                'supportsAllDrives': 'true',
                'includeItemsFromAllDrives': 'true',
                'q': f"'{escaped}' in parents and trashed = false",
                'pageSize': '1000',
                'fields': (
                    'nextPageToken,files(id,name,size,mimeType,parents,driveId,'
                    'trashed,md5Checksum,hasThumbnail,thumbnailLink,webViewLink)'
                ),
            }
            if drive_id:
                params['corpora'] = 'drive'
                params['driveId'] = drive_id
            if page_token:
                params['pageToken'] = page_token
            url = 'https://www.googleapis.com/drive/v3/files?' + urllib.parse.urlencode(params)
            resp = self._api_get(url) or {}
            for item in resp.get('files', ()):
                if isinstance(item, dict):
                    items.append(item)
            page_token = resp.get('nextPageToken')
            if not page_token:
                break
        return items

    def list_children_names(self, parent_id: str, drive_id: str | None = None) -> list[str]:
        names: list[str] = []
        escaped = str(parent_id).replace('\\', '\\\\').replace("'", "\\'")
        page_token = None
        while True:
            if self.cancel_check():
                raise MetadataValidationCancelled('Validacao cancelada pelo usuario.')
            params: dict[str, str] = {
                'supportsAllDrives': 'true',
                'includeItemsFromAllDrives': 'true',
                'q': f"'{escaped}' in parents and trashed = false",
                'pageSize': '1000',
                'fields': 'nextPageToken,files(id,name)',
            }
            if drive_id:
                params['corpora'] = 'drive'
                params['driveId'] = drive_id
            if page_token:
                params['pageToken'] = page_token
            url = 'https://www.googleapis.com/drive/v3/files?' + urllib.parse.urlencode(params)
            resp = self._api_get(url) or {}
            for item in resp.get('files', ()):
                names.append(str(item.get('name') or ''))
            page_token = resp.get('nextPageToken')
            if not page_token:
                break
        return names


@dataclass(frozen=True)
class MetadataValidationDecision:
    local_file_id: str
    local_name: str
    local_path: str
    local_size: int
    drive_id: str
    decision: str  # eligible_trusted_metadata | already_validated | blocked
    reason: str
    remote_name: str = ''
    remote_size: int = 0
    remote_md5: str = ''
    remote_path: str = ''
    hierarchy_score: int = 0
    has_thumbnail: bool = False
    details: str = ''
    action: str = 'validate_existing_link'  # validate_existing_link | link_and_validate
    proposed_web_link: str = ''
    prev_validation_drive_id: str = ''
    prev_validation_status: str = ''


def _compute_plan_sha256(body: dict[str, Any]) -> str:
    canonical = json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(',', ':'))
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


def _resolve_ancestor_chain(
    adapter,
    parent_id: str,
    *,
    expected_drive_id: str | None,
    folder_cache: dict[str, dict[str, Any] | None],
    cancel_check: Callable[[], bool] | None = None,
    max_depth: int = 40,
) -> tuple[bool, tuple[tuple[str, str, str], ...], str]:
    """Sobe os pais no Drive ate a raiz, exigindo pai unico, nao-lixeira e sem ciclos.

    Retorna ``(ok, chain, error)`` onde ``chain`` contem tuplas
    ``(folder_id, parent_of_folder_id, folder_name)`` da raiz ate o pai imediato.
    """
    cancel = cancel_check or (lambda: False)
    chain_rev: list[tuple[str, str, str]] = []
    visited: set[str] = set()
    cur = str(parent_id or '')
    depth = 0
    while cur:
        if cancel():
            raise MetadataValidationCancelled('Validacao cancelada pelo usuario.')
        depth += 1
        if depth > max_depth:
            return False, (), 'hierarchy_too_deep'
        if expected_drive_id and cur == expected_drive_id:
            return True, tuple(reversed(chain_rev)), ''
        if cur in visited:
            return False, (), 'hierarchy_cycle'
        visited.add(cur)

        if cur not in folder_cache:
            folder_cache[cur] = adapter.get_item(cur)
        meta = folder_cache[cur]
        if meta is None:
            return False, (), 'missing_ancestor_folder'
        if meta.get('trashed'):
            return False, (), 'trashed_ancestor_folder'
        if meta.get('mimeType') != FOLDER_MIME:
            return False, (), 'ancestor_not_folder'
        meta_drv = meta.get('driveId') or ''
        if expected_drive_id and meta_drv and meta_drv != expected_drive_id:
            return False, (), 'ancestor_wrong_drive'

        folder_name = str(meta.get('name') or '')
        parents = meta.get('parents') or []
        if not parents:
            if expected_drive_id:
                return False, (), 'ancestor_root_mismatch'
            chain_rev.append((cur, '', folder_name))
            return True, tuple(reversed(chain_rev)), ''
        if len(parents) != 1:
            return False, (), 'ancestor_multiple_parents'
        next_parent = str(parents[0])
        chain_rev.append((cur, next_parent, folder_name))
        cur = next_parent

    return False, (), 'empty_parent'


def _verify_remote_item_metadata(
    *,
    local_file_id: str,
    local_name: str,
    local_path: str,
    local_size: int,
    drive_id: str,
    local_rel: tuple[str, ...],
    adapter,
    expected_drive_id: str | None,
    drive_name_fold: str,
    folder_cache: dict[str, dict[str, Any] | None],
    children_count_cache: dict[str, Counter[str]],
    cancel_check: Callable[[], bool] | None = None,
) -> MetadataValidationDecision:
    """Verifica ao vivo metadados remotos, cadeia completa e unicidade de CADA pasta ancestral e do arquivo."""
    cancel = cancel_check or (lambda: False)
    if cancel():
        raise MetadataValidationCancelled('Validacao cancelada pelo usuario.')

    try:
        remote = adapter.get_item(drive_id)
    except MetadataValidationCancelled:
        raise
    except Exception as exc:
        return MetadataValidationDecision(
            local_file_id, local_name, local_path, local_size, drive_id,
            'blocked', 'api_error',
            details=f'Erro ao consultar metadados no Drive: {exc}',
        )

    if remote is None:
        return MetadataValidationDecision(
            local_file_id, local_name, local_path, local_size, drive_id,
            'blocked', 'remote_missing',
            details='ID nao encontrado no Google Drive (404).',
        )

    if remote.get('trashed'):
        return MetadataValidationDecision(
            local_file_id, local_name, local_path, local_size, drive_id,
            'blocked', 'remote_trashed',
            details='Arquivo esta na lixeira do Google Drive.',
        )

    if remote.get('mimeType') == FOLDER_MIME:
        return MetadataValidationDecision(
            local_file_id, local_name, local_path, local_size, drive_id,
            'blocked', 'remote_is_folder',
            details='ID aponta para uma pasta, nao para um arquivo.',
        )

    remote_drv = str(remote.get('driveId') or '')
    if expected_drive_id and remote_drv != expected_drive_id:
        return MetadataValidationDecision(
            local_file_id, local_name, local_path, local_size, drive_id,
            'blocked', 'wrong_drive',
            remote_name=str(remote.get('name') or ''),
            remote_size=_positive_int(remote.get('size')),
            details=f'driveId remoto ({remote_drv or "MyDrive"}) difere do esperado ({expected_drive_id}).',
        )

    remote_name = str(remote.get('name') or '')
    remote_size = _positive_int(remote.get('size'))
    remote_md5 = str(remote.get('md5Checksum') or '').lower()
    has_thumb = bool(remote.get('hasThumbnail', bool(remote.get('thumbnailLink'))))

    if _path_fold(local_name) != _path_fold(remote_name):
        return MetadataValidationDecision(
            local_file_id, local_name, local_path, local_size, drive_id,
            'blocked', 'name_mismatch',
            remote_name=remote_name, remote_size=remote_size, remote_md5=remote_md5,
            has_thumbnail=has_thumb,
            details=f'Nome local ({local_name}) difere do Drive ({remote_name}).',
        )

    if remote_size <= 0 or local_size != remote_size:
        return MetadataValidationDecision(
            local_file_id, local_name, local_path, local_size, drive_id,
            'blocked', 'size_mismatch' if remote_size > 0 else 'zero_remote_size',
            remote_name=remote_name, remote_size=remote_size, remote_md5=remote_md5,
            has_thumbnail=has_thumb,
            details=f'Tamanho local ({local_size}) difere do Drive ({remote_size}).',
        )

    parents = remote.get('parents') or []
    if len(parents) != 1:
        return MetadataValidationDecision(
            local_file_id, local_name, local_path, local_size, drive_id,
            'blocked', 'invalid_remote_parents',
            remote_name=remote_name, remote_size=remote_size, remote_md5=remote_md5,
            has_thumbnail=has_thumb,
            details=f'Arquivo no Drive possui {len(parents)} pais (esperado exatamente 1).',
        )

    parent_id = str(parents[0])
    effective_drive_id = expected_drive_id or remote_drv or None
    try:
        chain_ok, ancestor_chain, chain_err = _resolve_ancestor_chain(
            adapter,
            parent_id,
            expected_drive_id=effective_drive_id,
            folder_cache=folder_cache,
            cancel_check=cancel,
        )
    except MetadataValidationCancelled:
        raise
    except Exception as exc:
        return MetadataValidationDecision(
            local_file_id, local_name, local_path, local_size, drive_id,
            'blocked', 'api_error',
            remote_name=remote_name, remote_size=remote_size, remote_md5=remote_md5,
            has_thumbnail=has_thumb,
            details=f'Erro ao consultar hierarquia de pastas no Drive: {exc}',
        )

    parent_parts = tuple(name for _fid, _pid, name in ancestor_chain)
    remote_full_parts = (*parent_parts, remote_name)
    remote_path_str = '/'.join(remote_full_parts)
    remote_parts_fold = tuple(_path_fold(p) for p in remote_full_parts)

    if not chain_ok:
        return MetadataValidationDecision(
            local_file_id, local_name, local_path, local_size, drive_id,
            'blocked', f'hierarchy_{chain_err}',
            remote_name=remote_name, remote_size=remote_size, remote_md5=remote_md5,
            remote_path=remote_path_str, has_thumbnail=has_thumb,
            details=f'Hierarquia remota nao verificada: {chain_err}.',
        )

    path_matches = (local_rel == remote_parts_fold)
    if not path_matches and drive_name_fold:
        path_matches = (local_rel == (drive_name_fold, *remote_parts_fold))

    if not path_matches:
        return MetadataValidationDecision(
            local_file_id, local_name, local_path, local_size, drive_id,
            'blocked', 'path_hierarchy_mismatch',
            remote_name=remote_name, remote_size=remote_size, remote_md5=remote_md5,
            remote_path=remote_path_str, has_thumbnail=has_thumb,
            details=f'Caminho local ({ "/".join(local_rel) }) difere do Drive ({remote_path_str}).',
        )

    # 1) Comprovar unicidade de CADA pasta ancestral dentro do seu respectivo pai (bloqueia pastas homonimas!).
    for _anc_id, anc_parent_id, anc_name in ancestor_chain:
        if cancel():
            raise MetadataValidationCancelled('Validacao cancelada pelo usuario.')
        if not anc_parent_id:
            continue
        try:
            if anc_parent_id not in children_count_cache:
                anc_children = adapter.list_children_names(anc_parent_id, drive_id=effective_drive_id)
                children_count_cache[anc_parent_id] = Counter(_path_fold(n) for n in anc_children if n)
        except MetadataValidationCancelled:
            raise
        except Exception as exc:
            return MetadataValidationDecision(
                local_file_id, local_name, local_path, local_size, drive_id,
                'blocked', 'api_error',
                remote_name=remote_name, remote_size=remote_size, remote_md5=remote_md5,
                remote_path=remote_path_str, has_thumbnail=has_thumb,
                details=f'Erro ao conferir homonimos na pasta ancestral ({anc_name}): {exc}',
            )
        if children_count_cache[anc_parent_id][_path_fold(anc_name)] != 1:
            return MetadataValidationDecision(
                local_file_id, local_name, local_path, local_size, drive_id,
                'blocked', 'homonymous_ancestor_folder',
                remote_name=remote_name, remote_size=remote_size, remote_md5=remote_md5,
                remote_path=remote_path_str, has_thumbnail=has_thumb,
                details=f'Existe pasta ancestral homonima ({anc_name}) na hierarquia do Drive; bloqueado por seguranca.',
            )

    # 2) Comprovar unicidade do arquivo folha na sua pasta pai remota.
    if cancel():
        raise MetadataValidationCancelled('Validacao cancelada pelo usuario.')
    try:
        if parent_id not in children_count_cache:
            child_names = adapter.list_children_names(parent_id, drive_id=effective_drive_id)
            children_count_cache[parent_id] = Counter(_path_fold(n) for n in child_names if n)
    except MetadataValidationCancelled:
        raise
    except Exception as exc:
        return MetadataValidationDecision(
            local_file_id, local_name, local_path, local_size, drive_id,
            'blocked', 'api_error',
            remote_name=remote_name, remote_size=remote_size, remote_md5=remote_md5,
            remote_path=remote_path_str, has_thumbnail=has_thumb,
            details=f'Erro ao conferir homonimos na pasta remota: {exc}',
        )

    if children_count_cache[parent_id][_path_fold(remote_name)] != 1:
        return MetadataValidationDecision(
            local_file_id, local_name, local_path, local_size, drive_id,
            'blocked', 'homonymous_remote_name',
            remote_name=remote_name, remote_size=remote_size, remote_md5=remote_md5,
            remote_path=remote_path_str, has_thumbnail=has_thumb,
            details='Existe arquivo homonimo na mesma pasta do Drive; bloqueado por seguranca.',
        )

    return MetadataValidationDecision(
        local_file_id=local_file_id,
        local_name=local_name,
        local_path=local_path,
        local_size=local_size,
        drive_id=drive_id,
        decision='eligible_trusted_metadata',
        reason='trusted_metadata',
        remote_name=remote_name,
        remote_size=remote_size,
        remote_md5=remote_md5,
        remote_path=remote_path_str,
        hierarchy_score=len(remote_parts_fold),
        has_thumbnail=has_thumb,
        details='Validacao direcionada por metadados: raiz do Drive, hierarquia completa sem pastas ou arquivos homonimos, unicidade, nome e tamanho coerentes (sem leitura do original).',
    )


def index_local_folder_entries(
    *,
    db_name: str,
    folder_path: str,
    include_subfolders: bool = True,
    dry_run: bool = False,
    cancel_check: Callable[[], bool] | None = None,
    progress_callback: Callable[[int, str], None] | None = None,
) -> dict[str, Any]:
    """Indexa entradas locais ausentes de uma pasta (suportando MAX_PATH >260 chars, sem abrir originais).

    Garantias:
    - Usa apenas ``scandir``/``stat`` via ``win_long_path`` (nunca abre nem hidrata midias).
    - Grava caminhos limpos (sem prefixo ``\\\\?\\``) e apenas ADICIONA itens ainda ausentes
      em ``files`` (nunca altera, sobrescreve nem remove registros existentes).
    - Em modo escrita (``dry_run=False``), executa tudo em transacao ``BEGIN IMMEDIATE``
      com rollback atomico em caso de cancelamento.
    """
    import mimetypes
    from src.database.search import SearchEngine
    from src.drive.match import normalize_aggressive
    from src.utils.date_sorting import compute_sort_date, extract_root_year_from_path

    cancel = cancel_check or (lambda: False)
    db_abs = str(Path(db_name).resolve())
    if not Path(db_abs).is_file():
        raise FileNotFoundError(f'Banco nao encontrado: {db_abs}')

    clean_root = strip_win_long_path_prefix(ntpath.normpath(os.path.abspath(folder_path)))
    if ntpath.splitdrive(clean_root)[0].upper() == 'O:':
        raise ValueError('A unidade O: esta excluida das operacoes locais.')
    if cancel():
        raise MetadataValidationCancelled('Indexacao local cancelada pelo usuario.')
    if not os.path.isdir(win_long_path(clean_root)):
        raise FileNotFoundError(f'Pasta local nao encontrada: {clean_root}')

    # 1. Ler somente-leitura os file_id/paths ja existentes para a pasta (sem segurar lock de escrita).
    existing_ids: set[str] = set()
    norm_folder = _norm_path(clean_root).rstrip('\\/')
    like_prefix = clean_root.rstrip('\\/') + '\\' + '%'
    ro_conn = sqlite3.connect(f'file:{db_abs}?mode=ro', uri=True, timeout=10.0)
    try:
        for (fid, pval) in ro_conn.execute(
            "SELECT file_id, COALESCE(path, '') FROM files "
            "WHERE source = 'local' AND (path LIKE ? COLLATE NOCASE OR file_id = ? OR LOWER(path) = ?)",
            (like_prefix, norm_folder, norm_folder),
        ).fetchall():
            if fid:
                existing_ids.add(_norm_path(fid))
            if pval:
                existing_ids.add(_norm_path(pval))
    finally:
        ro_conn.close()

    # 2. Varrer disco via scandir/stat com suporte a MAX_PATH (sem abrir arquivos!).
    mimetypes.add_type('video/mp2t', '.mts')
    mimetypes.add_type('video/mp2t', '.m2ts')
    mimetypes.add_type('video/mp2t', '.ts')

    disk_folders = 0
    disk_files = 0
    long_path_entries = 0
    already_in_db = 0
    new_folders: list[dict[str, Any]] = []
    new_files: list[dict[str, Any]] = []
    read_errors = 0
    read_error_details: list[dict[str, str]] = []
    scanned = 0

    def _on_walk_err(_path: str, _exc: OSError) -> None:
        nonlocal read_errors
        read_errors += 1
        if len(read_error_details) < 20:
            read_error_details.append({'path': strip_win_long_path_prefix(_path), 'error': str(_exc)})

    try:
        for cur_clean, dir_names, file_names in walk_long_path(
            clean_root, cancel_check=cancel, onerror=_on_walk_err, raise_on_cancel=True
        ):
            if cancel():
                raise MetadataValidationCancelled('Indexacao local cancelada pelo usuario.')
            if not include_subfolders:
                dir_names_to_record = list(dir_names)
                dir_names[:] = []  # nao desce para subpastas
            else:
                dir_names_to_record = list(dir_names)

            parent_canon = to_canonical_id(cur_clean)
            for dname in dir_names_to_record:
                if cancel():
                    raise MetadataValidationCancelled('Indexacao local cancelada pelo usuario.')
                full_d = os.path.join(cur_clean, dname)
                canon_d = to_canonical_id(full_d)
                disk_folders += 1
                if len(full_d) > 260:
                    long_path_entries += 1
                if _norm_path(canon_d) in existing_ids:
                    already_in_db += 1
                    continue
                try:
                    st_d = os.stat(win_long_path(full_d))
                except OSError as exc:
                    _on_walk_err(full_d, exc)
                    continue
                new_folders.append({
                    'file_id': canon_d,
                    'name': dname,
                    'path': canon_d,
                    'mimeType': 'folder',
                    'size': 0,
                    'modifiedTime': int(st_d.st_mtime),
                    'createdTime': int(st_d.st_ctime),
                    'parentId': parent_canon,
                    'folder_year': extract_root_year_from_path(canon_d) or 0,
                })

            for fname in file_names:
                if cancel():
                    raise MetadataValidationCancelled('Indexacao local cancelada pelo usuario.')
                if fname.lower() == 'desktop.ini':
                    continue
                full_f = os.path.join(cur_clean, fname)
                canon_f = to_canonical_id(full_f)
                disk_files += 1
                scanned += 1
                if len(full_f) > 260:
                    long_path_entries += 1
                if progress_callback and (scanned == 1 or scanned % 200 == 0):
                    progress_callback(scanned, fname)
                if _norm_path(canon_f) in existing_ids:
                    already_in_db += 1
                    continue
                try:
                    st_f = os.stat(win_long_path(full_f))
                except OSError as exc:
                    _on_walk_err(full_f, exc)
                    continue
                mime_guess, _ = mimetypes.guess_type(fname)
                new_files.append({
                    'file_id': canon_f,
                    'name': fname,
                    'path': canon_f,
                    'mimeType': mime_guess or 'file',
                    'size': int(st_f.st_size),
                    'modifiedTime': int(st_f.st_mtime),
                    'createdTime': int(st_f.st_ctime),
                    'parentId': parent_canon,
                    'folder_year': extract_root_year_from_path(canon_f) or 0,
                })
    except WalkCancelledError as exc:
        raise MetadataValidationCancelled('Indexacao local cancelada pelo usuario.') from exc

    inserted_folders = 0
    inserted_files = 0
    if not dry_run and (new_folders or new_files):
        norm_engine = SearchEngine(None)
        conn = sqlite3.connect(db_abs, timeout=15.0, isolation_level=None)
        tx_active = False
        try:
            cur = conn.cursor()
            cur.execute('BEGIN IMMEDIATE')
            tx_active = True

            file_cols = {r[1] for r in cur.execute('PRAGMA table_info(files)').fetchall()}
            has_norm_cols = {'name_normalized', 'name_aggressive'}.issubset(file_cols)
            has_date_cols = {'folder_year', 'exif_date_taken', 'sort_date'}.issubset(file_cols)
            has_exif_checked = 'exif_checked_mtime' in file_cols
            has_search_index = bool(
                cur.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='search_index'").fetchone()
            )

            for is_folder, batch in ((True, new_folders), (False, new_files)):
                for item in batch:
                    if cancel():
                        raise MetadataValidationCancelled('Indexacao local cancelada (rollback aplicado).')
                    fid = item['file_id']
                    # Reconfirmar dentro da transacao que o registro ainda nao existe (nunca sobrescrever!).
                    exists_live = cur.execute(
                        "SELECT 1 FROM files WHERE file_id = ? OR (source = 'local' AND LOWER(path) = ?) LIMIT 1",
                        (fid, fid),
                    ).fetchone()
                    if exists_live:
                        continue

                    name_norm = norm_engine.normalize_text(item['name'])
                    name_agg = normalize_aggressive(item['name'])
                    cols = [
                        'file_id', 'name', 'path', 'mimeType', 'source', 'description',
                        'thumbnailLink', 'thumbnailPath', 'size', 'modifiedTime', 'createdTime',
                        'parentId', 'webContentLink', 'starred', 'thumbnailRotation',
                    ]
                    vals: list[Any] = [
                        fid, item['name'], item['path'], item['mimeType'], 'local', '',
                        '', '', item['size'], item['modifiedTime'], item['createdTime'],
                        item['parentId'], None, 0, 0,
                    ]
                    # Manter somente colunas realmente existentes no schema do banco alvo.
                    filtered_cols = []
                    filtered_vals = []
                    for c, v in zip(cols, vals):
                        if c in file_cols:
                            filtered_cols.append(c)
                            filtered_vals.append(v)
                    if has_norm_cols:
                        filtered_cols.extend(['name_normalized', 'name_aggressive'])
                        filtered_vals.extend([name_norm, name_agg])
                    if has_date_cols:
                        filtered_cols.extend(['folder_year', 'exif_date_taken', 'sort_date'])
                        filtered_vals.extend([
                            item['folder_year'],
                            None,
                            compute_sort_date(None, item['modifiedTime'], item['createdTime']),
                        ])
                        if has_exif_checked:
                            filtered_cols.append('exif_checked_mtime')
                            filtered_vals.append(None)

                    ph = ', '.join('?' for _ in filtered_cols)
                    cur.execute(
                        f"INSERT INTO files ({', '.join(filtered_cols)}) VALUES ({ph})",
                        filtered_vals,
                    )
                    if has_search_index:
                        cur.execute("DELETE FROM search_index WHERE file_id = ?", (fid,))
                        cur.execute(
                            "INSERT INTO search_index (name, description, normalized_name, normalized_description, file_id, source) "
                            "VALUES (?, '', ?, '', ?, 'local')",
                            (item['name'], name_norm, fid),
                        )
                    if is_folder:
                        inserted_folders += 1
                    else:
                        inserted_files += 1

            if cancel():
                raise MetadataValidationCancelled('Indexacao local cancelada antes do commit (rollback aplicado).')
            conn.commit()
            tx_active = False
        except BaseException:
            if tx_active:
                try:
                    conn.rollback()
                except Exception:
                    pass
            raise
        finally:
            conn.close()

    return {
        'folder_path': clean_root,
        'include_subfolders': bool(include_subfolders),
        'dry_run': bool(dry_run),
        'disk_folders': disk_folders,
        'disk_files': disk_files,
        'long_path_entries': long_path_entries,
        'already_in_db': already_in_db,
        'new_folders': len(new_folders),
        'new_files': len(new_files),
        'inserted_folders': inserted_folders,
        'inserted_files': inserted_files,
        'read_errors': read_errors,
        'read_error_details': read_error_details,
    }


def _discover_remote_folder_subtree(
    *,
    adapter,
    folder_rel_parts: tuple[str, ...],
    expected_drive_id: str | None,
    drive_name_fold: str,
    include_subfolders: bool,
    folder_cache: dict[str, dict[str, Any] | None],
    children_count_cache: dict[str, Counter[str]],
    cancel_check: Callable[[], bool],
) -> dict[str, Any]:
    """Desce da raiz do Drive ate ``folder_rel_parts`` e mapeia arquivos unicos (sem homonimos em nenhum nivel)."""
    result: dict[str, Any] = {
        'root_error': '',
        'unique_files': {},        # remote_rel_fold -> item dict
        'blocked_files': {},       # remote_rel_fold -> reason
        'blocked_prefixes': {},    # prefix_tuple_fold -> reason
        'folders_visited': 0,
    }
    if not expected_drive_id:
        result['root_error'] = 'missing_expected_drive_id'
        return result
    if not hasattr(adapter, 'list_children_items'):
        result['root_error'] = 'adapter_missing_list_children_items'
        return result

    rel_segments = list(folder_rel_parts)
    if drive_name_fold and rel_segments and rel_segments[0] == drive_name_fold:
        rel_segments = rel_segments[1:]

    # 1. Descer a partir da raiz do Shared Drive comprovando unicidade de CADA pasta ancestral.
    cur_parent_id = expected_drive_id
    cur_rel_names: list[str] = []

    for seg in rel_segments:
        if cancel_check():
            raise MetadataValidationCancelled('Descoberta remota cancelada pelo usuario.')
        try:
            children = adapter.list_children_items(cur_parent_id, drive_id=expected_drive_id)
        except MetadataValidationCancelled:
            raise
        except Exception:
            result['root_error'] = 'api_error'
            return result

        name_counts = Counter(_path_fold(ch.get('name', '')) for ch in children if ch.get('name'))
        children_count_cache[cur_parent_id] = name_counts
        if name_counts[seg] == 0:
            result['root_error'] = 'remote_folder_not_found'
            return result
        if name_counts[seg] > 1:
            result['root_error'] = 'homonymous_ancestor_folder'
            return result

        matched = [ch for ch in children if _path_fold(ch.get('name', '')) == seg][0]
        if matched.get('trashed'):
            result['root_error'] = 'trashed_ancestor_folder'
            return result
        if matched.get('mimeType') != FOLDER_MIME:
            result['root_error'] = 'ancestor_not_folder'
            return result
        matched_id = str(matched.get('id') or '')
        if not matched_id:
            result['root_error'] = 'remote_folder_not_found'
            return result
        folder_cache[matched_id] = matched
        cur_rel_names.append(str(matched.get('name') or seg))
        cur_parent_id = matched_id

    # 2. Percorrer a pasta alvo (e subpastas se include_subfolders) em largura (BFS), exigindo unicidade em cada nivel.
    queue: list[tuple[str, tuple[str, ...]]] = [(cur_parent_id, tuple(cur_rel_names))]
    visited_folders: set[str] = set()

    while queue:
        if cancel_check():
            raise MetadataValidationCancelled('Descoberta remota cancelada pelo usuario.')
        fid, rel_names = queue.pop(0)
        if fid in visited_folders:
            continue
        visited_folders.add(fid)
        result['folders_visited'] += 1
        rel_fold_prefix = tuple(_path_fold(p) for p in rel_names)

        try:
            children = adapter.list_children_items(fid, drive_id=expected_drive_id)
        except MetadataValidationCancelled:
            raise
        except Exception:
            result['blocked_prefixes'][rel_fold_prefix] = 'api_error'
            continue

        name_counts = Counter(_path_fold(ch.get('name', '')) for ch in children if ch.get('name'))
        children_count_cache[fid] = name_counts

        for ch in children:
            if cancel_check():
                raise MetadataValidationCancelled('Descoberta remota cancelada pelo usuario.')
            if ch.get('trashed'):
                continue
            ch_id = str(ch.get('id') or '')
            ch_name = str(ch.get('name') or '')
            if not ch_id or not ch_name:
                continue
            ch_fold = _path_fold(ch_name)
            ch_rel_names = (*rel_names, ch_name)
            ch_rel_fold = (*rel_fold_prefix, ch_fold)

            if ch.get('mimeType') == FOLDER_MIME:
                if not include_subfolders:
                    continue
                if name_counts[ch_fold] != 1:
                    result['blocked_prefixes'][ch_rel_fold] = 'homonymous_ancestor_folder'
                    continue
                folder_cache[ch_id] = ch
                queue.append((ch_id, ch_rel_names))
                continue

            if name_counts[ch_fold] != 1:
                result['blocked_files'][ch_rel_fold] = 'homonymous_remote_name'
                continue

            ch_drv = str(ch.get('driveId') or '')
            if expected_drive_id and ch_drv and ch_drv != expected_drive_id:
                result['blocked_files'][ch_rel_fold] = 'wrong_drive'
                continue

            ch_parents = ch.get('parents') or []
            if ch_parents and len(ch_parents) != 1:
                result['blocked_files'][ch_rel_fold] = 'invalid_remote_parents'
                continue

            result['unique_files'][ch_rel_fold] = {
                **ch,
                '_remote_path_str': '/'.join(ch_rel_names),
                '_hierarchy_score': len(ch_rel_fold),
            }

    return result


def analyze_metadata_link_validations(
    *,
    db_name: str,
    adapter,
    scan_roots: tuple[str, ...] | list[str],
    expected_drive_id: str | None = None,
    expected_drive_name: str | None = None,
    folder_path: str | None = None,
    include_subfolders: bool = False,
    limit: int = 0,
    only_unvalidated: bool = True,
    discover_missing_links: bool = False,
    cancel_check: Callable[[], bool] | None = None,
    progress_callback: Callable[[int, int, str], None] | None = None,
) -> dict[str, Any]:
    """Analisa vinculos locais via metadados do Drive (somente leitura no banco, ZERO leitura de midia).

    Quando ``discover_missing_links=True`` e ``folder_path`` e informado, tambem consulta os
    metadados da pasta (e subpastas) no Drive para propor associacoes seguras (``link_and_validate``)
    para arquivos locais com ``webContentLink`` vazio, exigindo unicidade de todas as pastas
    ancestrais, arquivo folha sem homonimos, nome exato, tamanho identico e unicidade global no banco.
    """
    cancel = cancel_check or (lambda: False)
    db_abs = str(Path(db_name).resolve())
    if not Path(db_abs).is_file():
        raise FileNotFoundError(f'Banco nao encontrado: {db_abs}')

    roots = resolve_scan_roots(cli_roots=list(scan_roots))
    if not roots:
        raise ValueError('scan_roots obrigatorio para validacao segura da hierarquia completa.')

    conn = sqlite3.connect(f'file:{db_abs}?mode=ro', uri=True, timeout=10.0)
    try:
        cur = conn.cursor()
        # 1. Contar uso global de cada drive_id em TODOS os registros locais (para detectar duplicidades).
        drive_id_counts: Counter[str] = Counter()
        all_local_rows = cur.execute(
            """
            SELECT file_id, COALESCE(name, ''), COALESCE(path, ''),
                   COALESCE(size, 0), COALESCE(webContentLink, ''),
                   COALESCE(LOWER(mimeType), '')
            FROM files
            WHERE source = 'local' AND path IS NOT NULL AND path != ''
            ORDER BY path COLLATE NOCASE
            """
        ).fetchall()

        all_records: list[dict[str, Any]] = []
        for row in all_local_rows:
            did = extract_drive_file_id(row[4] or '') or ''
            if did:
                drive_id_counts[did] += 1
            if row[5] in _LOCAL_FOLDER_MIMES:
                continue
            all_records.append({
                'file_id': str(row[0] or ''),
                'name': str(row[1] or '') or ntpath.basename(str(row[2] or '')),
                'path': str(row[2] or ''),
                'size': _positive_int(row[3]),
                'drive_id': did,
            })

        # 2. Ler validacoes ja existentes (se a tabela existir).
        existing_val: dict[str, LinkValidation] = {}
        try:
            for vrow in cur.execute(
                "SELECT local_file_id, drive_id, status, "
                "COALESCE(remote_md5, ''), COALESCE(local_md5, '') "
                "FROM drive_link_validation"
            ).fetchall():
                existing_val[str(vrow[0])] = LinkValidation(*vrow)
        except sqlite3.OperationalError as exc:
            if 'no such table' not in str(exc).casefold():
                raise
    finally:
        conn.close()

    # 3. Filtrar por pasta (se especificado).
    target_records = all_records
    if folder_path:
        norm_folder = _norm_path(folder_path).rstrip('\\/')
        prefix = norm_folder + '\\'
        filtered: list[dict[str, Any]] = []
        for rec in all_records:
            np = _norm_path(rec['path'])
            if not np.startswith(prefix):
                continue
            if not include_subfolders:
                if _norm_path(ntpath.dirname(rec['path'])).rstrip('\\/') != norm_folder:
                    continue
            filtered.append(rec)
        target_records = filtered

    # 4. Separar ja validados (se only_unvalidated) e aplicar --limit sobre os candidatos a consultar no Drive.
    decisions: list[MetadataValidationDecision] = []
    to_inspect: list[dict[str, Any]] = []

    for rec in target_records:
        if cancel():
            raise MetadataValidationCancelled('Validacao cancelada pelo usuario.')
        did = rec['drive_id']
        prev = existing_val.get(rec['file_id'])
        if did and prev is not None and prev.drive_id == did and prev.status in VALIDATED_LINK_STATUSES:
            decisions.append(MetadataValidationDecision(
                local_file_id=rec['file_id'],
                local_name=rec['name'],
                local_path=rec['path'],
                local_size=rec['size'],
                drive_id=did,
                decision='already_validated',
                reason=f'already_{prev.status}',
                details='Vinculo ja validado positivamente.',
            ))
            if only_unvalidated:
                continue
        to_inspect.append(rec)

    if limit and limit > 0:
        to_inspect = to_inspect[:limit]

    # Resolver nome real do Shared Drive (para suportar scan_root = 'L:\\Drives Compartilhados' tambem).
    drive_name_fold = _path_fold(expected_drive_name) if expected_drive_name else ''
    if expected_drive_id and not drive_name_fold and hasattr(adapter, 'get_drive_name'):
        fetched_drive_name = adapter.get_drive_name(expected_drive_id)
        if fetched_drive_name:
            drive_name_fold = _path_fold(fetched_drive_name)

    folder_cache: dict[str, dict[str, Any] | None] = {}
    children_count_cache: dict[str, Counter[str]] = {}

    # 5. Se discover_missing_links=True e ha itens sem webContentLink na pasta, mapear a subarvore remota da pasta.
    discovered: dict[str, Any] | None = None
    has_missing_links = any(not rec['drive_id'] for rec in to_inspect)
    if discover_missing_links and has_missing_links and folder_path:
        folder_rel = extract_local_rel_parts(folder_path, roots)
        if folder_rel is not None:
            discovered = _discover_remote_folder_subtree(
                adapter=adapter,
                folder_rel_parts=folder_rel,
                expected_drive_id=expected_drive_id,
                drive_name_fold=drive_name_fold,
                include_subfolders=include_subfolders,
                folder_cache=folder_cache,
                children_count_cache=children_count_cache,
                cancel_check=cancel,
            )

    def _lookup_discovered_for_rel(local_rel: tuple[str, ...]) -> tuple[dict[str, Any] | None, str]:
        if discovered is None:
            return None, 'missing_drive_link'
        if discovered.get('root_error'):
            return None, str(discovered['root_error'])
        rel_key = local_rel
        if drive_name_fold and rel_key and rel_key[0] == drive_name_fold:
            rel_key = rel_key[1:]
        # Verificar se algum prefixo ancestral da subpasta foi bloqueado (ex.: subpasta homonima)
        for prefix_len in range(1, len(rel_key)):
            pref = rel_key[:prefix_len]
            if pref in discovered['blocked_prefixes']:
                return None, str(discovered['blocked_prefixes'][pref])
        if rel_key in discovered['blocked_files']:
            return None, str(discovered['blocked_files'][rel_key])
        found = discovered['unique_files'].get(rel_key)
        if found is None:
            return None, 'remote_not_found_by_path'
        return found, ''

    provisional_decisions: list[MetadataValidationDecision] = []
    total = len(to_inspect)

    for idx, rec in enumerate(to_inspect, 1):
        if cancel():
            raise MetadataValidationCancelled('Validacao cancelada pelo usuario.')
        if progress_callback:
            progress_callback(idx, total, rec['name'])

        fid = rec['file_id']
        did = rec['drive_id']
        prev = existing_val.get(fid)

        if not did:
            if not discover_missing_links:
                provisional_decisions.append(MetadataValidationDecision(
                    fid, rec['name'], rec['path'], rec['size'], '',
                    'blocked', 'missing_drive_link',
                    details='Arquivo local sem webContentLink com ID do Google Drive.',
                ))
                continue

            if rec['size'] <= 0:
                provisional_decisions.append(MetadataValidationDecision(
                    fid, rec['name'], rec['path'], rec['size'], '',
                    'blocked', 'zero_local_size',
                    details='Tamanho local ausente ou zero impede descobrir vinculo com seguranca.',
                ))
                continue

            local_rel = extract_local_rel_parts(rec['path'], roots)
            if local_rel is None:
                provisional_decisions.append(MetadataValidationDecision(
                    fid, rec['name'], rec['path'], rec['size'], '',
                    'blocked', 'outside_scan_root',
                    details='Caminho local fora das raizes configuradas (scan_roots).',
                ))
                continue

            # Caso especial: existe registro previo em drive_link_validation com webContentLink vazio -> usar como candidato a conferir!
            if prev is not None:
                if prev.status not in VALIDATED_LINK_STATUSES:
                    provisional_decisions.append(MetadataValidationDecision(
                        fid, rec['name'], rec['path'], rec['size'], prev.drive_id,
                        'blocked', 'existing_rejection_preserved',
                        details=f'Decisao anterior bloqueante preservada ({prev.status}).',
                    ))
                    continue

                cand_did = str(prev.drive_id or '').strip()
                if not cand_did:
                    provisional_decisions.append(MetadataValidationDecision(
                        fid, rec['name'], rec['path'], rec['size'], '',
                        'blocked', 'invalid_previous_validation',
                        details='Validacao previa sem drive_id utilizavel.',
                    ))
                    continue

                if drive_id_counts[cand_did] > 0:
                    provisional_decisions.append(MetadataValidationDecision(
                        fid, rec['name'], rec['path'], rec['size'], cand_did,
                        'blocked', 'duplicate_drive_id_in_local_db',
                        details=f'Candidato {cand_did} ja esta vinculado a outro registro local em files.',
                    ))
                    continue

                disc_item, disc_err = _lookup_discovered_for_rel(local_rel)
                if disc_item is not None and str(disc_item.get('id') or '') != cand_did:
                    provisional_decisions.append(MetadataValidationDecision(
                        fid, rec['name'], rec['path'], rec['size'], cand_did,
                        'blocked', 'existing_validation_drive_id_mismatch',
                        details=(
                            f'drive_id da validacao previa ({cand_did}) diverge do arquivo encontrado '
                            f'no caminho do Drive ({disc_item.get("id")}); bloqueado para revisao.'
                        ),
                    ))
                    continue

                ver = _verify_remote_item_metadata(
                    local_file_id=fid,
                    local_name=rec['name'],
                    local_path=rec['path'],
                    local_size=rec['size'],
                    drive_id=cand_did,
                    local_rel=local_rel,
                    adapter=adapter,
                    expected_drive_id=expected_drive_id,
                    drive_name_fold=drive_name_fold,
                    folder_cache=folder_cache,
                    children_count_cache=children_count_cache,
                    cancel_check=cancel,
                )
                if ver.decision != 'eligible_trusted_metadata':
                    provisional_decisions.append(ver)
                    continue

                wlink_prop = (
                    (disc_item.get('webViewLink') or '').strip() if disc_item else ''
                ) or _default_drive_web_link(cand_did)
                provisional_decisions.append(MetadataValidationDecision(
                    local_file_id=ver.local_file_id,
                    local_name=ver.local_name,
                    local_path=ver.local_path,
                    local_size=ver.local_size,
                    drive_id=cand_did,
                    decision='eligible_trusted_metadata',
                    reason='restored_from_verified_candidate',
                    remote_name=ver.remote_name,
                    remote_size=ver.remote_size,
                    remote_md5=ver.remote_md5,
                    remote_path=ver.remote_path,
                    hierarchy_score=ver.hierarchy_score,
                    has_thumbnail=ver.has_thumbnail,
                    details='Candidato de validacao previa conferido ao vivo no Drive (hierarquia unica, nome e tamanho coerentes); link ausente sera restaurado.',
                    action='link_and_validate',
                    proposed_web_link=wlink_prop,
                    prev_validation_drive_id=prev.drive_id,
                    prev_validation_status=prev.status,
                ))
                continue

            # Caso geral: sem webContentLink e sem validacao previa -> descobrir exclusivamente pela hierarquia unica da pasta no Drive.
            disc_item, disc_err = _lookup_discovered_for_rel(local_rel)
            if disc_item is None:
                provisional_decisions.append(MetadataValidationDecision(
                    fid, rec['name'], rec['path'], rec['size'], '',
                    'blocked', disc_err or 'remote_not_found_by_path',
                    details=f'Nao foi possivel descobrir vinculo seguro pela pasta no Drive ({disc_err or "not_found"}).',
                ))
                continue

            cand_did = str(disc_item.get('id') or '').strip()
            rname = str(disc_item.get('name') or '')
            rsize = _positive_int(disc_item.get('size'))
            rmd5 = str(disc_item.get('md5Checksum') or '').lower()
            rpath = str(disc_item.get('_remote_path_str') or '')
            rscore = int(disc_item.get('_hierarchy_score') or 0)
            has_thumb = bool(disc_item.get('hasThumbnail', bool(disc_item.get('thumbnailLink'))))

            if not cand_did:
                provisional_decisions.append(MetadataValidationDecision(
                    fid, rec['name'], rec['path'], rec['size'], '',
                    'blocked', 'remote_not_found_by_path',
                    details='Item remoto sem ID valido.',
                ))
                continue

            if _path_fold(rec['name']) != _path_fold(rname):
                provisional_decisions.append(MetadataValidationDecision(
                    fid, rec['name'], rec['path'], rec['size'], cand_did,
                    'blocked', 'name_mismatch',
                    remote_name=rname, remote_size=rsize, remote_md5=rmd5, remote_path=rpath,
                    has_thumbnail=has_thumb,
                    details=f'Nome local ({rec["name"]}) difere do Drive ({rname}).',
                ))
                continue

            if rsize <= 0 or rec['size'] != rsize:
                provisional_decisions.append(MetadataValidationDecision(
                    fid, rec['name'], rec['path'], rec['size'], cand_did,
                    'blocked', 'size_mismatch' if rsize > 0 else 'zero_remote_size',
                    remote_name=rname, remote_size=rsize, remote_md5=rmd5, remote_path=rpath,
                    has_thumbnail=has_thumb,
                    details=f'Tamanho local ({rec["size"]}) difere do Drive ({rsize}).',
                ))
                continue

            if drive_id_counts[cand_did] > 0:
                provisional_decisions.append(MetadataValidationDecision(
                    fid, rec['name'], rec['path'], rec['size'], cand_did,
                    'blocked', 'duplicate_drive_id_in_local_db',
                    remote_name=rname, remote_size=rsize, remote_md5=rmd5, remote_path=rpath,
                    has_thumbnail=has_thumb,
                    details=f'drive_id descoberto ({cand_did}) ja esta vinculado a outro arquivo local em files.',
                ))
                continue

            wlink_prop = (disc_item.get('webViewLink') or '').strip() or _default_drive_web_link(cand_did)
            provisional_decisions.append(MetadataValidationDecision(
                local_file_id=fid,
                local_name=rec['name'],
                local_path=rec['path'],
                local_size=rec['size'],
                drive_id=cand_did,
                decision='eligible_trusted_metadata',
                reason='discovered_by_metadata',
                remote_name=rname,
                remote_size=rsize,
                remote_md5=rmd5,
                remote_path=rpath,
                hierarchy_score=rscore,
                has_thumbnail=has_thumb,
                details='Vinculo descoberto por metadados da pasta no Drive: raiz, hierarquia completa sem homonimos, nome e tamanho identicos (sem leitura do original).',
                action='link_and_validate',
                proposed_web_link=wlink_prop,
            ))
            continue

        # Caso padrao: arquivo local ja possui webContentLink com drive_id.
        if prev is not None and prev.status not in VALIDATED_LINK_STATUSES:
            provisional_decisions.append(MetadataValidationDecision(
                fid, rec['name'], rec['path'], rec['size'], did,
                'blocked', 'existing_rejection_preserved',
                details=f'Decisao anterior bloqueante preservada ({prev.status} para {prev.drive_id}).',
            ))
            continue

        if prev is not None and prev.drive_id != did:
            provisional_decisions.append(MetadataValidationDecision(
                fid, rec['name'], rec['path'], rec['size'], did,
                'blocked', 'existing_validation_drive_id_mismatch',
                details=(
                    f'drive_id ja validado ({prev.drive_id}) diverge do webContentLink ({did}); '
                    'bloqueado para revisao.'
                ),
            ))
            continue

        if drive_id_counts[did] != 1:
            provisional_decisions.append(MetadataValidationDecision(
                fid, rec['name'], rec['path'], rec['size'], did,
                'blocked', 'duplicate_drive_id_in_local_db',
                details=f'Mesmo drive_id vinculado a {drive_id_counts[did]} arquivos locais.',
            ))
            continue

        if rec['size'] <= 0:
            provisional_decisions.append(MetadataValidationDecision(
                fid, rec['name'], rec['path'], rec['size'], did,
                'blocked', 'zero_local_size',
                details='Tamanho local ausente ou zero impede validar identidade.',
            ))
            continue

        local_rel = extract_local_rel_parts(rec['path'], roots)
        if local_rel is None:
            provisional_decisions.append(MetadataValidationDecision(
                fid, rec['name'], rec['path'], rec['size'], did,
                'blocked', 'outside_scan_root',
                details='Caminho local fora das raizes configuradas (scan_roots).',
            ))
            continue

        decision = _verify_remote_item_metadata(
            local_file_id=fid,
            local_name=rec['name'],
            local_path=rec['path'],
            local_size=rec['size'],
            drive_id=did,
            local_rel=local_rel,
            adapter=adapter,
            expected_drive_id=expected_drive_id,
            drive_name_fold=drive_name_fold,
            folder_cache=folder_cache,
            children_count_cache=children_count_cache,
            cancel_check=cancel,
        )
        if prev is not None and decision.decision == 'eligible_trusted_metadata':
            decision = replace(
                decision,
                prev_validation_drive_id=prev.drive_id,
                prev_validation_status=prev.status,
            )
        provisional_decisions.append(decision)

    # Garantir que nenhum drive_id descoberto no lote colida entre 2 itens elegiveis diferentes.
    elig_drive_counts = Counter(
        d.drive_id for d in provisional_decisions
        if d.decision == 'eligible_trusted_metadata' and d.drive_id
    )
    for d in provisional_decisions:
        if d.decision == 'eligible_trusted_metadata' and elig_drive_counts[d.drive_id] != 1:
            decisions.append(MetadataValidationDecision(
                local_file_id=d.local_file_id,
                local_name=d.local_name,
                local_path=d.local_path,
                local_size=d.local_size,
                drive_id=d.drive_id,
                decision='blocked',
                reason='duplicate_drive_id_in_batch',
                remote_name=d.remote_name,
                remote_size=d.remote_size,
                remote_md5=d.remote_md5,
                remote_path=d.remote_path,
                has_thumbnail=d.has_thumbnail,
                details='Mais de um arquivo local do lote apontou para o mesmo drive_id; bloqueado.',
            ))
        else:
            decisions.append(d)

    decision_counts = Counter(d.decision for d in decisions)
    blocked_reasons = Counter(d.reason for d in decisions if d.decision == 'blocked')
    eligible = [asdict(d) for d in decisions if d.decision == 'eligible_trusted_metadata']
    blocked = [asdict(d) for d in decisions if d.decision == 'blocked']
    already_val = [asdict(d) for d in decisions if d.decision == 'already_validated']

    summary = {
        'scanned_candidates': len(to_inspect),
        'already_validated': decision_counts.get('already_validated', 0),
        'eligible_trusted_metadata': decision_counts.get('eligible_trusted_metadata', 0),
        'eligible_validate_existing': sum(1 for d in eligible if d.get('action', 'validate_existing_link') == 'validate_existing_link'),
        'eligible_link_and_validate': sum(1 for d in eligible if d.get('action') == 'link_and_validate'),
        'eligible_restored_candidate': sum(1 for d in eligible if d.get('reason') == 'restored_from_verified_candidate'),
        'eligible_with_drive_thumbnail': sum(1 for d in eligible if d.get('has_thumbnail')),
        'blocked': decision_counts.get('blocked', 0),
        'blocked_by_reason': dict(blocked_reasons),
    }
    body = {
        'version': 3,
        'db_name': db_abs,
        'expected_drive_id': expected_drive_id or '',
        'expected_drive_name': drive_name_fold,
        'scan_roots': list(roots),
        'folder_path': folder_path or '',
        'include_subfolders': bool(include_subfolders),
        'discover_missing_links': bool(discover_missing_links),
        'summary': summary,
        'eligible': eligible,
        'blocked': blocked,
        'already_validated_count': len(already_val),
    }
    return {
        'generated_at': datetime.now(timezone.utc).isoformat(),
        'plan_sha256': _compute_plan_sha256(body),
        **body,
    }


def apply_metadata_link_validations(
    plan: dict[str, Any],
    *,
    adapter,
    db_name: str | None = None,
    limit: int = 0,
    verify_plan_sha: bool = True,
    cancel_check: Callable[[], bool] | None = None,
    progress_callback: Callable[[int, int, str], None] | None = None,
) -> dict[str, Any]:
    """Revalida ao vivo Drive e SQLite e grava ``trusted_metadata`` (e link ausente se ``link_and_validate``) em transacao protegida.

    Garantias:
    - Exige ``adapter`` para revalidar cada item no Google Drive antes de gravar
      (existencia, nao-lixeira, nome, tamanho, hierarquia completa sem pastas ou
      arquivos homonimos e concordancia com o plano).
    - Reconfirma unicidade global de ``drive_id`` e estado da linha em ``files``
      dentro de transacao SQLite ``BEGIN IMMEDIATE``.
    - Para ``action == 'link_and_validate'``, grava ``files.webContentLink`` e
      ``drive_link_validation`` juntos na mesma transacao atomica (somente se
      ``webContentLink`` continuar vazio e ``drive_id`` nao estiver em uso por outro local).
    - Para ``action == 'validate_existing_link'``, nunca altera a tabela ``files``.
    - Suporta cancelamento cooperativo em todas as etapas; se cancelado antes do
      commit, realiza rollback completo (zero gravacao parcial).
    """
    if adapter is None:
        raise ValueError('adapter obrigatorio: aplicacao do plano exige revalidacao ao vivo no Google Drive.')

    cancel = cancel_check or (lambda: False)
    if cancel():
        raise MetadataValidationCancelled('Validacao cancelada pelo usuario.')

    if verify_plan_sha:
        expected_sha = str(plan.get('plan_sha256') or '')
        body = {
            k: plan[k]
            for k in (
                'version',
                'db_name',
                'expected_drive_id',
                'expected_drive_name',
                'scan_roots',
                'folder_path',
                'include_subfolders',
                'discover_missing_links',
                'summary',
                'eligible',
                'blocked',
                'already_validated_count',
            )
            if k in plan
        }
        if not expected_sha or expected_sha != _compute_plan_sha256(body):
            raise ValueError('Integridade do plano falhou (plan_sha256 divergente). Gere nova analise.')

    target_db = str(Path(db_name or plan['db_name']).resolve())
    if not Path(target_db).is_file():
        raise FileNotFoundError(f'Banco nao encontrado: {target_db}')

    roots = resolve_scan_roots(cli_roots=list(plan.get('scan_roots') or ()))
    if not roots:
        raise ValueError('Plano invalido: scan_roots ausente para revalidacao da hierarquia.')

    expected_drive_id = str(plan.get('expected_drive_id') or '').strip() or None
    drive_name_fold = _path_fold(plan.get('expected_drive_name') or '')
    if expected_drive_id and not drive_name_fold and hasattr(adapter, 'get_drive_name'):
        fetched_drive_name = adapter.get_drive_name(expected_drive_id)
        if fetched_drive_name:
            drive_name_fold = _path_fold(fetched_drive_name)

    eligible = list(plan.get('eligible', []))
    if limit and limit > 0:
        eligible = eligible[:limit]

    counts: Counter[str] = Counter()
    linked_count = 0
    applied_items: list[dict[str, Any]] = []
    live_verified: list[tuple[dict[str, Any], MetadataValidationDecision]] = []

    # Etapa 1: Revalidacao ao vivo no Google Drive (caches limpos, sem segurar lock do SQLite).
    live_folder_cache: dict[str, dict[str, Any] | None] = {}
    live_children_cache: dict[str, Counter[str]] = {}
    total_sel = len(eligible)

    for idx, item in enumerate(eligible, 1):
        if cancel():
            raise MetadataValidationCancelled('Validacao cancelada durante revalidacao no Drive.')
        lid = str(item.get('local_file_id') or '')
        did = str(item.get('drive_id') or '')
        lpath = str(item.get('local_path') or '')
        lname = str(item.get('local_name') or '') or ntpath.basename(lpath)
        lsize = _positive_int(item.get('local_size'))
        if progress_callback:
            progress_callback(idx, total_sel, lname)

        if not lid or not did or not lpath or lsize <= 0:
            counts['skipped_invalid_entry'] += 1
            continue

        local_rel = extract_local_rel_parts(lpath, roots)
        if local_rel is None:
            counts['skipped_outside_scan_root'] += 1
            continue

        live_dec = _verify_remote_item_metadata(
            local_file_id=lid,
            local_name=lname,
            local_path=lpath,
            local_size=lsize,
            drive_id=did,
            local_rel=local_rel,
            adapter=adapter,
            expected_drive_id=expected_drive_id,
            drive_name_fold=drive_name_fold,
            folder_cache=live_folder_cache,
            children_count_cache=live_children_cache,
            cancel_check=cancel,
        )
        if live_dec.decision != 'eligible_trusted_metadata':
            counts[f'skipped_live_drive_{live_dec.reason}'] += 1
            continue

        # Confirmar que o estado remoto nao divergiu do que foi aprovado no plano.
        plan_rpath = str(item.get('remote_path') or '')
        plan_rsize = _positive_int(item.get('remote_size'))
        plan_rname = str(item.get('remote_name') or '')
        plan_rmd5 = str(item.get('remote_md5') or '').lower()
        if (
            (plan_rpath and _path_fold(live_dec.remote_path) != _path_fold(plan_rpath))
            or (plan_rsize and live_dec.remote_size != plan_rsize)
            or (plan_rname and _path_fold(live_dec.remote_name) != _path_fold(plan_rname))
            or (plan_rmd5 and live_dec.remote_md5 and live_dec.remote_md5 != plan_rmd5)
        ):
            counts['skipped_live_drive_changed'] += 1
            continue

        live_verified.append((item, live_dec))

    if cancel():
        raise MetadataValidationCancelled('Validacao cancelada antes da gravacao no banco.')

    # Etapa 2: Transacao protegida BEGIN IMMEDIATE no SQLite (reconfirma unicidade global + linhas locais).
    now_ts = int(time.time())
    conn = sqlite3.connect(target_db, timeout=15.0, isolation_level=None)
    tx_active = False
    try:
        cur = conn.cursor()
        cur.execute('BEGIN IMMEDIATE')
        tx_active = True
        ensure_validation_table(cur)

        if cancel():
            raise MetadataValidationCancelled('Validacao cancelada antes da gravacao (rollback aplicado).')

        # Reconfirmar unicidade GLOBAL de cada drive_id dentro da transacao protegida.
        live_drive_id_counts: Counter[str] = Counter()
        for (wlink,) in cur.execute(
            "SELECT webContentLink FROM files "
            "WHERE source = 'local' AND webContentLink IS NOT NULL AND webContentLink != ''"
        ).fetchall():
            extracted = extract_drive_file_id(wlink or '')
            if extracted:
                live_drive_id_counts[extracted] += 1

        claimed_new_drive_ids: set[str] = set()

        for item, live_dec in live_verified:
            if cancel():
                raise MetadataValidationCancelled('Validacao cancelada durante gravacao (rollback aplicado).')

            lid = live_dec.local_file_id
            did = live_dec.drive_id
            action = str(item.get('action') or 'validate_existing_link')

            # Reconfirmar ao vivo na tabela files que caminho, tamanho e webContentLink nao mudaram.
            frow = cur.execute(
                "SELECT COALESCE(path, ''), COALESCE(size, 0), COALESCE(webContentLink, '') "
                "FROM files WHERE file_id = ? AND source = 'local'",
                (lid,),
            ).fetchone()
            if not frow:
                counts['skipped_missing_in_files'] += 1
                continue
            live_did = extract_drive_file_id(frow[2] or '') or ''
            if (
                _positive_int(frow[1]) != live_dec.local_size
                or _norm_path(frow[0]) != _norm_path(live_dec.local_path)
            ):
                counts['skipped_db_changed'] += 1
                continue

            if action == 'link_and_validate':
                if live_did:
                    # Link ja foi preenchido entre analise e aplicacao -> nao sobrescrever!
                    counts['skipped_db_changed'] += 1
                    continue
                if live_drive_id_counts[did] != 0 or did in claimed_new_drive_ids:
                    counts['skipped_duplicate_drive_id_in_live_db'] += 1
                    continue
            else:
                if live_did != did:
                    counts['skipped_db_changed'] += 1
                    continue
                if live_drive_id_counts[did] != 1:
                    counts['skipped_duplicate_drive_id_in_live_db'] += 1
                    continue

            # Reconfirmar drive_link_validation dentro da transacao:
            # 1) Nunca sobrescrever QUALQUER rejeicao (mesmo ID ou outro ID!).
            # 2) Bloquear divergencia de ID e mudanca de validacao ocorrida depois da analise.
            vrow = cur.execute(
                "SELECT COALESCE(drive_id, ''), COALESCE(status, '') "
                "FROM drive_link_validation WHERE local_file_id = ?",
                (lid,),
            ).fetchone()
            live_val_did = str(vrow[0]) if vrow else ''
            live_val_status = str(vrow[1]) if vrow else ''
            if vrow and live_val_status not in VALIDATED_LINK_STATUSES:
                counts['skipped_existing_rejection'] += 1
                continue
            if vrow and live_val_did != did:
                counts['skipped_validation_drive_id_mismatch'] += 1
                continue
            plan_prev_did = str(item.get('prev_validation_drive_id') or '')
            plan_prev_status = str(item.get('prev_validation_status') or '')
            if (live_val_did, live_val_status) != (plan_prev_did, plan_prev_status):
                counts['skipped_validation_changed'] += 1
                continue

            if action == 'link_and_validate':
                new_link = str(item.get('proposed_web_link') or '').strip() or _default_drive_web_link(did)
                if extract_drive_file_id(new_link) != did:
                    new_link = _default_drive_web_link(did)
                cur.execute(
                    "UPDATE files SET webContentLink = ? "
                    "WHERE file_id = ? AND source = 'local' AND (webContentLink IS NULL OR TRIM(webContentLink) = '')",
                    (new_link, lid),
                )
                if cur.rowcount != 1:
                    counts['skipped_db_changed'] += 1
                    continue
                claimed_new_drive_ids.add(did)
                live_drive_id_counts[did] += 1
                linked_count += 1

            cur.execute(
                """
                INSERT INTO drive_link_validation (
                    local_file_id, drive_id, status, remote_name, remote_size,
                    remote_md5, local_md5, hierarchy_score, details, validated_at
                ) VALUES (?, ?, 'trusted_metadata', ?, ?, ?, '', ?, ?, ?)
                ON CONFLICT(local_file_id) DO UPDATE SET
                    drive_id = excluded.drive_id,
                    status = excluded.status,
                    remote_name = excluded.remote_name,
                    remote_size = excluded.remote_size,
                    remote_md5 = excluded.remote_md5,
                    hierarchy_score = excluded.hierarchy_score,
                    details = excluded.details,
                    validated_at = excluded.validated_at
                """,
                (
                    lid,
                    did,
                    live_dec.remote_name,
                    live_dec.remote_size,
                    live_dec.remote_md5,
                    live_dec.hierarchy_score,
                    live_dec.details,
                    now_ts,
                ),
            )
            counts['validated'] += 1
            applied_items.append({
                'local_file_id': lid,
                'drive_id': did,
                'local_path': live_dec.local_path,
                'action': action,
                'has_thumbnail': live_dec.has_thumbnail,
            })

        if cancel():
            raise MetadataValidationCancelled('Validacao cancelada antes do commit (rollback aplicado).')
        conn.commit()
        tx_active = False
    except BaseException:
        if tx_active:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        conn.close()

    skipped_by_reason = {k: int(v) for k, v in counts.items() if k != 'validated' and int(v) > 0}
    return {
        'applied_at': datetime.now(timezone.utc).isoformat(),
        'db_name': target_db,
        'selected_count': len(eligible),
        'counts': dict(counts),
        'linked_count': linked_count,
        'validated_existing_count': int(counts.get('validated', 0)) - linked_count,
        'skipped_total': sum(skipped_by_reason.values()),
        'skipped_by_reason': skipped_by_reason,
        'applied': applied_items,
    }
