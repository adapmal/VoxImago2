"""Correção segura de sufixos locais '(n)' deixados pelo InSync após conflitos antigos no Drive.

Fluxo por mini-lotes:
1. Análise (somente leitura): localiza arquivos locais terminando em ' (n)' antes da extensão
   (preservando anos 1900..2100), confirma que o nome base (sem o último '(n)') NÃO existe
   na pasta local, confirma no Google Drive ao vivo que existe EXATAMENTE 1 arquivo com o nome
   base naquela pasta (se houver 2+, indica o Desambiguador) e comprova MD5 + tamanho idênticos.
2. Execução (somente após aprovação explícita):
   - Etapa 1: renomeia no Drive para um nome temporário único (.__insync_fix__) e aguarda o InSync
     refletir no HD (com timeout e reversão automática para o nome original caso não sincronize).
   - Etapa 2: renomeia de volta no Drive para o nome original e aguarda o InSync confirmar no HD,
     verificando o MD5 final e atualizando o índice local SQLite.
"""
from __future__ import annotations

import hashlib
import json
import ntpath
import os
import re
import sqlite3
import stat
import time
import unicodedata
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from pathlib import Path

from PyQt6.QtCore import QLockFile, QObject, pyqtSignal
from googleapiclient.errors import HttpError

from src.database.database import FileIndexer, to_canonical_id
from src.database.search import SearchEngine
from src.drive.match import normalize_aggressive
from src.services.drive_retry import execute_drive_read
from src.services.hash_deduplicator import (
    DedupCancelled,
    FOLDER_MIME,
    escape_query,
    parse_tags,
    private_service,
)
from src.services.name_history import NameHistory
from src.services.shortcut_migration import MigrationAPI
from src.services.snapshot_management import assert_queue_empty, local_backup
from src.services.xray_report import load_xray_report, norm_rel as _xray_norm_rel
from src.utils.config_manager import ConfigManager

ONLINE_ONLY_ATTRIBUTES = 0x1000 | 0x40000 | 0x400000
_SINGLE_TRAILING_COPY_RE = re.compile(r'^(.*?)(\s*\((\d+)\))$')
INSYNC_SCAN_FIELDS = (
    'id,name,mimeType,parents,driveId,trashed,size,md5Checksum,'
    'webViewLink,capabilities(canEdit)'
)
TEMP_MARKER = '.__insync_fix__'


@dataclass
class InsyncSuffixItem:
    local_path: str
    folder_path: str
    rel_folder: str
    local_name: str
    base_name: str
    drive_id: str = ''
    drive_name: str = ''
    drive_parent_id: str = ''
    drive_web_link: str = ''
    temp_name: str = ''
    size: int = 0
    local_md5: str = ''
    remote_md5: str = ''
    status: str = 'blocked'  # eligible | blocked | needs_disambiguation | completed | failed | rolled_back
    reason: str = ''
    extra_old_names: list[str] = field(default_factory=list)
    candidate_other_pc_names: list[str] = field(default_factory=list)


def _fold(text: str) -> str:
    return unicodedata.normalize('NFC', str(text or '')).casefold()


def strip_single_trailing_copy_suffix(filename: str | None) -> tuple[str, int] | None:
    """Remove apenas UM sufixo ' (n)' ao final do nome base (preservando anos 1900..2100).

    Exemplos:
      'foto (2).jpg' -> ('foto.jpg', 2)
      'fernando nunes (2) (2).jpg' -> ('fernando nunes (2).jpg', 2)
      'foto (2021).jpg' -> None
    """
    raw = str(filename or '')
    if not raw:
        return None
    stem, ext = ntpath.splitext(raw)
    match = _SINGLE_TRAILING_COPY_RE.match(stem)
    if not match:
        return None
    base_stem = match.group(1).rstrip()
    num = int(match.group(3))
    if not base_stem or num <= 0 or (1900 <= num <= 2100):
        return None
    return f'{base_stem}{ext}', num


def _is_online_only(path: str) -> bool:
    try:
        info = os.stat(path)
    except OSError:
        return False
    if not stat.S_ISREG(info.st_mode):
        return False
    return bool(getattr(info, 'st_file_attributes', 0) & ONLINE_ONLY_ATTRIBUTES)


def compute_local_md5(path: str, cancel_check=None) -> tuple[str, int, str]:
    """Retorna (md5_hex, size, erro_ou_vazio) verificando se o arquivo mudou durante a leitura."""
    try:
        before = os.stat(path)
    except OSError as exc:
        return '', 0, f'Arquivo local inacessível: {exc}'
    if not stat.S_ISREG(before.st_mode):
        return '', 0, 'Não é um arquivo regular.'
    if getattr(before, 'st_file_attributes', 0) & ONLINE_ONLY_ATTRIBUTES:
        return '', before.st_size, 'Arquivo marcado como somente online; não aberto.'
    digest = hashlib.md5()
    try:
        with open(path, 'rb') as stream:
            while True:
                if cancel_check and cancel_check():
                    raise DedupCancelled('Operação cancelada.')
                chunk = stream.read(4 * 1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
            fd_info = os.fstat(stream.fileno())
        after = os.stat(path)
    except DedupCancelled:
        raise
    except OSError as exc:
        return '', before.st_size, f'Erro ao ler arquivo local: {exc}'
    if (
        fd_info.st_size != before.st_size
        or fd_info.st_mtime_ns != before.st_mtime_ns
        or after.st_size != before.st_size
        or after.st_mtime_ns != before.st_mtime_ns
    ):
        return '', before.st_size, 'Arquivo local foi alterado durante a leitura.'
    return digest.hexdigest().lower(), before.st_size, ''


def make_safe_temp_name(drive_name: str, existing_folded_names: set[str]) -> str:
    stem, ext = ntpath.splitext(drive_name)
    candidate = f'{stem}{TEMP_MARKER}{ext}'
    counter = 1
    while _fold(candidate) in existing_folded_names:
        candidate = f'{stem}{TEMP_MARKER}{counter}{ext}'
        counter += 1
    return candidate


def _extract_rel_parts(local_path: str, roots: list[str]) -> tuple[str, ...] | None:
    norm_local = ntpath.normpath(str(local_path))
    fold_local = _fold(norm_local)
    matched = []
    for root in roots:
        norm_root = ntpath.normpath(str(root)).rstrip('\\/')
        fold_root = _fold(norm_root)
        if fold_local.startswith(fold_root + '\\') or fold_local.startswith(fold_root + '/'):
            matched.append((len(fold_root), fold_root))
    if not matched:
        return None
    matched.sort(key=lambda x: x[0], reverse=True)
    rel = fold_local[matched[0][0] + 1:]
    parts = [p for p in rel.replace('/', '\\').split('\\') if p]
    return tuple(parts) if parts else None


def build_drive_folder_index(items: list[dict], drive_id: str):
    """Constrói índice de pastas e filhos no Drive exigindo caminho único desde a raiz."""
    folders = {}
    children_by_parent: dict[str, list[dict]] = defaultdict(list)
    folder_siblings: dict[tuple[str, str], list[str]] = defaultdict(list)

    for item in items:
        fid = item.get('id')
        if not fid or item.get('trashed'):
            continue
        if drive_id and item.get('driveId') not in (None, '', drive_id):
            continue
        parents = item.get('parents') or []
        if len(parents) != 1:
            continue
        pid = parents[0]
        children_by_parent[pid].append(item)
        if item.get('mimeType') == FOLDER_MIME:
            folders[fid] = item
            folder_siblings[(pid, _fold(item.get('name', '')))].append(fid)

    folder_by_path: dict[tuple[str, ...], str | None] = {(): drive_id}
    for fid, folder in folders.items():
        rev = []
        cur = fid
        seen = set()
        valid = True
        while cur != drive_id:
            if cur in seen or cur not in folders:
                valid = False
                break
            seen.add(cur)
            f = folders[cur]
            parents = f.get('parents') or []
            if len(parents) != 1:
                valid = False
                break
            pid = parents[0]
            if len(folder_siblings[(pid, _fold(f.get('name', '')))]) > 1:
                valid = False
                break
            rev.append(_fold(f.get('name', '')))
            cur = pid
        if not valid:
            continue
        key = tuple(reversed(rev))
        if key in folder_by_path:
            folder_by_path[key] = None  # ambígua
        else:
            folder_by_path[key] = fid

    return folder_by_path, children_by_parent


def _resolve_active_roots_and_drive(config: ConfigManager) -> tuple[list[str], str]:
    if config.is_sandbox():
        root = config.get_sandbox_path()
        roots = [root] if root else []
    else:
        roots = config.get_resolved_scan_paths(persist=False)
    drive_id = config.get_current_drive_id() or ''
    excluded = config.get_excluded_drive_letters()
    filtered = []
    for r in roots:
        drv = ntpath.splitdrive(ntpath.normpath(r))[0].upper()
        if drv and drv in excluded:
            continue
        if os.path.isdir(r):
            filtered.append(ntpath.normpath(r))
    return filtered, drive_id


def _find_local_copy_suffix_files(roots: list[str], cancel_check=None) -> list[tuple[str, str, str, str]]:
    """Retorna lista de (local_path, folder_path, local_name, base_name) em todas as raízes."""
    found = []
    for root in roots:
        for dirpath, _dirnames, filenames in os.walk(root):
            if cancel_check and cancel_check():
                raise DedupCancelled('Análise cancelada.')
            for fname in filenames:
                stripped = strip_single_trailing_copy_suffix(fname)
                if stripped is None:
                    continue
                base_name, _num = stripped
                full_path = os.path.join(dirpath, fname)
                found.append((full_path, dirpath, fname, base_name))
    found.sort(key=lambda t: _fold(t[0]))
    return found


def scan_insync_suffix_candidates(
    *,
    roots: list[str],
    drive_id: str,
    drive_items: list[dict],
    cancel_check=None,
    progress_cb=None,
) -> list[InsyncSuffixItem]:
    """Analisa arquivos locais com '(n)' contra o inventário do Drive (somente leitura)."""
    if progress_cb:
        progress_cb(10, 'Procurando arquivos locais com sufixo (n)...')
    local_candidates = _find_local_copy_suffix_files(roots, cancel_check=cancel_check)
    if not local_candidates:
        if progress_cb:
            progress_cb(100, 'Nenhum arquivo com sufixo (n) encontrado.')
        return []

    if progress_cb:
        progress_cb(40, f'Conferindo {len(local_candidates)} arquivo(s) contra o Google Drive...')
    folder_by_path, children_by_parent = build_drive_folder_index(drive_items, drive_id)

    results: list[InsyncSuffixItem] = []
    total = len(local_candidates)
    for idx, (local_path, folder_path, local_name, base_name) in enumerate(local_candidates, 1):
        if cancel_check and cancel_check():
            raise DedupCancelled('Análise cancelada.')
        rel_parts = _extract_rel_parts(local_path, roots)
        rel_folder_parts = rel_parts[:-1] if rel_parts else ()
        rel_folder = '\\'.join(rel_folder_parts)
        item = InsyncSuffixItem(
            local_path=local_path,
            folder_path=folder_path,
            rel_folder=rel_folder,
            local_name=local_name,
            base_name=base_name,
        )

        # 1. Conferir se já existe arquivo com nome base na pasta local (case-insensitive)
        try:
            local_entries = os.listdir(folder_path)
        except OSError as exc:
            item.status = 'blocked'
            item.reason = f'Pasta local inacessível: {exc}'
            results.append(item)
            continue
        local_folded = {_fold(name) for name in local_entries}
        if _fold(base_name) in local_folded:
            item.status = 'blocked'
            item.reason = 'Já existe um arquivo com o nome base nesta pasta local.'
            results.append(item)
            continue

        # 2. Localizar pasta exata no Drive
        if rel_folder_parts not in folder_by_path or folder_by_path[rel_folder_parts] is None:
            item.status = 'blocked'
            item.reason = 'Pasta não encontrada ou duplicada no Google Drive.'
            results.append(item)
            continue
        parent_id = folder_by_path[rel_folder_parts]
        siblings = [
            child for child in children_by_parent.get(parent_id, ())
            if not child.get('trashed') and child.get('mimeType') != FOLDER_MIME
        ]

        # Se o próprio nome com '(n)' já existe no Drive, não é sufixo fantasma do InSync.
        if any(_fold(c.get('name', '')) == _fold(local_name) for c in siblings):
            item.status = 'blocked'
            item.reason = 'O arquivo com sufixo (n) existe no Google Drive; não é resíduo do InSync.'
            results.append(item)
            continue

        base_matches = [c for c in siblings if _fold(c.get('name', '')) == _fold(base_name)]
        if len(base_matches) > 1:
            item.status = 'needs_disambiguation'
            item.reason = (
                f'Há {len(base_matches)} arquivos com o nome "{base_name}" nesta pasta do Drive; '
                'use "Desambiguar nomes no Drive" primeiro.'
            )
            results.append(item)
            continue
        if len(base_matches) == 0:
            item.status = 'blocked'
            item.reason = 'Arquivo com o nome base não foi encontrado nesta pasta do Drive.'
            results.append(item)
            continue

        remote = base_matches[0]
        item.drive_id = remote['id']
        item.drive_name = remote.get('name', base_name)
        item.drive_parent_id = parent_id
        item.drive_web_link = remote.get('webViewLink') or f'https://drive.google.com/file/d/{remote["id"]}/view?usp=drivesdk'
        item.remote_md5 = (remote.get('md5Checksum') or '').lower()
        remote_size = int(remote.get('size') or 0)

        caps = remote.get('capabilities') or {}
        if caps.get('canEdit') is False:
            item.status = 'blocked'
            item.reason = 'Sem permissão de edição/renomeação no Google Drive.'
            results.append(item)
            continue

        if not item.remote_md5 or remote_size <= 0:
            item.status = 'blocked'
            item.reason = 'Arquivo no Drive sem tamanho ou MD5 disponível.'
            results.append(item)
            continue

        local_md5, local_size, md5_err = compute_local_md5(local_path, cancel_check=cancel_check)
        item.size = local_size
        item.local_md5 = local_md5
        if md5_err:
            item.status = 'blocked'
            item.reason = md5_err
            results.append(item)
            continue
        if local_size != remote_size or local_md5 != item.remote_md5:
            item.status = 'blocked'
            item.reason = 'Conteúdo (tamanho/MD5) do arquivo local difere do arquivo no Drive.'
            results.append(item)
            continue

        existing_names = local_folded | {_fold(c.get('name', '')) for c in siblings}
        item.temp_name = make_safe_temp_name(item.drive_name, existing_names)
        item.status = 'eligible'
        item.reason = 'Conteúdo idêntico (MD5) e único no Drive; pronto para ressincronizar no InSync.'
        results.append(item)
        if progress_cb and (idx == 1 or idx % 10 == 0 or idx == total):
            pct = 40 + int(60 * idx / max(1, total))
            progress_cb(pct, f'Analisados {idx}/{total} arquivo(s)...')

    return results


class PendingTempJournal:
    """Registra renomeios temporários em andamento para permitir restauração segura se interrompido."""

    def __init__(self, db_name: str):
        self.path = Path(db_name).resolve().parent / 'insync_suffix_repair' / 'pending_temp.json'
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def load(self) -> dict[str, dict]:
        if not self.path.exists():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding='utf-8'))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(
                f'Diário de nomes temporários ilegível ou corrompido ({self.path}): {exc}. '
                'O arquivo foi preservado sem alterações; resolva antes de iniciar novas operações.'
            ) from exc
        if not isinstance(data, dict):
            raise RuntimeError(
                f'Diário de nomes temporários com formato inválido ({self.path}): '
                'esperado objeto JSON. Preservado sem alterações.'
            )
        return data

    def save(self, data: dict[str, dict]) -> None:
        tmp = self.path.with_suffix('.json.tmp')
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
        os.replace(tmp, self.path)

    def add(
        self,
        drive_id: str,
        orig_name: str,
        temp_name: str,
        folder_path: str,
        parent_id: str = '',
        *,
        stage: str = 'temp_rename',
        old_names: list[str] | tuple[str, ...] = (),
        old_local_path: str = '',
        rel_folder: str = '',
        shared_drive_id: str = '',
        drive_web_link: str = '',
        remote_md5: str = '',
        size: int = 0,
    ) -> None:
        data = self.load()
        entry = {
            'drive_id': drive_id,
            'orig_name': orig_name,
            'temp_name': temp_name,
            'folder_path': folder_path,
            'parent_id': parent_id,
            'stage': stage,
            'recorded_at': time.time(),
        }
        if old_names:
            entry['old_names'] = [str(n) for n in old_names if str(n or '').strip()]
        if old_local_path:
            entry['old_local_path'] = old_local_path
        if rel_folder:
            entry['rel_folder'] = rel_folder
        if shared_drive_id:
            entry['shared_drive_id'] = shared_drive_id
        if drive_web_link:
            entry['drive_web_link'] = drive_web_link
        if remote_md5:
            entry['remote_md5'] = remote_md5
        if size:
            entry['size'] = int(size)
        data[drive_id] = entry
        self.save(data)

    def mark_pending_finalize(self, drive_id: str) -> None:
        data = self.load()
        if drive_id in data:
            data[drive_id]['stage'] = 'pending_finalize'
            data[drive_id]['restored_in_drive_at'] = time.time()
            data[drive_id].pop('blocked_reason', None)
            self.save(data)

    def mark_blocked(self, drive_id: str, reason: str) -> None:
        data = self.load()
        if drive_id in data:
            data[drive_id]['blocked_reason'] = str(reason)
            data[drive_id]['blocked_at'] = time.time()
            self.save(data)

    def add_verified_old_names(self, drive_id: str, names: list[str] | tuple[str, ...]) -> None:
        data = self.load()
        if drive_id not in data:
            return
        cur = list(data[drive_id].get('old_names') or ())
        seen = {_fold(n) for n in cur}
        for raw in names:
            cand = str(raw or '').strip()
            if cand and _fold(cand) not in seen:
                cur.append(cand)
                seen.add(_fold(cand))
        data[drive_id]['old_names'] = cur
        self.save(data)

    def remove(self, drive_id: str) -> None:
        data = self.load()
        if drive_id in data:
            del data[drive_id]
            self.save(data)


def _is_explicit_http_rejection(exc: Exception) -> bool:
    """Retorna True apenas quando o servidor rejeitou explicitamente a gravação (nada mudou)."""
    if isinstance(exc, HttpError):
        try:
            return int(exc.resp.status) in (400, 401, 403, 404, 412)
        except (AttributeError, TypeError, ValueError):
            return False
    return False


def _merge_local_descriptions(new_desc: str, old_desc: str) -> str:
    """Preserva descrição local sem perder tags quando old_row e new_row coexistem."""
    new_clean = (new_desc or '').strip()
    old_clean = (old_desc or '').strip()
    if not new_clean:
        return old_desc or ''
    if not old_clean or new_clean == old_clean:
        return new_desc or ''
    existing = parse_tags(new_clean)
    seen = {t.casefold() for t in existing}
    missing = [t for t in parse_tags(old_clean) if t.casefold() not in seen]
    if not missing:
        return new_desc or ''
    base = new_clean.rstrip(',;').rstrip()
    return f'{base}, {", ".join(missing)}' if base else ', '.join(missing)


def _assert_safe_restore_target(
    live_item: dict,
    orig_name: str,
    list_children_fn,
    expected_parent_id: str,
) -> None:
    """Garante que o arquivo continua na pasta esperada e que nenhum irmão ocupa orig_name."""
    if not expected_parent_id:
        raise RuntimeError(
            'Registro do diário sem pasta pai (parent_id); restauração automática bloqueada para revisão manual.'
        )
    parents = live_item.get('parents') or []
    if len(parents) != 1:
        raise RuntimeError('Arquivo sem pasta pai única no Google Drive; restauração bloqueada.')
    parent_id = parents[0]
    if parent_id != expected_parent_id:
        raise RuntimeError('Arquivo mudou de pasta no Google Drive; restauração bloqueada para revisão.')
    if list_children_fn is None:
        raise RuntimeError('Verificação de colisões na pasta do Drive indisponível; restauração bloqueada.')
    siblings = list_children_fn(parent_id)
    target_f = _fold(orig_name)
    collisions = [
        s for s in siblings
        if s.get('id') != live_item.get('id')
        and not s.get('trashed')
        and _fold(s.get('name', '')) == target_f
    ]
    if collisions:
        raise RuntimeError(
            f'Outro item já ocupa o nome "{orig_name}" nesta pasta do Drive; '
            'restauração bloqueada para evitar duplicidade.'
        )


def _update_local_db_path_and_link(
    db_name: str,
    *,
    old_local_path: str,
    new_local_path: str,
    new_name: str,
    drive_id: str,
    drive_link: str,
    size: int,
    md5_hex: str,
) -> None:
    """Atualiza o registro local em files, search_index (FTS5) e drive_link_validation preservando metadados."""
    old_id = to_canonical_id(old_local_path)
    new_id = to_canonical_id(new_local_path)
    if not db_name or not os.path.exists(db_name):
        return

    norm_name = SearchEngine(None).normalize_text(new_name) if new_name else ''
    aggr_name = normalize_aggressive(new_name) if new_name else ''

    conn = sqlite3.connect(db_name, timeout=30)
    conn.execute('PRAGMA busy_timeout=30000')
    try:
        cur = conn.cursor()
        cur.execute('BEGIN IMMEDIATE')
        file_cols = {row[1] for row in cur.execute("PRAGMA table_info(files)").fetchall()}
        has_norm_cols = 'name_normalized' in file_cols and 'name_aggressive' in file_cols

        meta_cols = [
            col for col in ('description', 'starred', 'thumbnailRotation', 'thumbnailPath', 'thumbnailLink')
            if col in file_cols
        ]
        select_cols = ['file_id', *meta_cols]
        select_sql = f"SELECT {', '.join(select_cols)} FROM files WHERE file_id = ? AND source = 'local'"

        def _fetch_meta(fid: str) -> dict | None:
            row = cur.execute(select_sql, (fid,)).fetchone()
            return dict(zip(select_cols, row)) if row else None

        old_row = _fetch_meta(old_id)
        new_row = _fetch_meta(new_id)
        effective_desc = ''

        if old_row and not new_row:
            effective_desc = old_row.get('description') or ''
            set_parts = ['file_id = ?', 'name = ?', 'path = ?', 'webContentLink = ?']
            params: list = [new_id, new_name, new_local_path, drive_link]
            if has_norm_cols:
                set_parts.extend(['name_normalized = ?', 'name_aggressive = ?'])
                params.extend([norm_name, aggr_name])
            params.append(old_id)
            cur.execute(
                f"UPDATE files SET {', '.join(set_parts)} WHERE file_id = ? AND source = 'local'",
                params,
            )
        elif new_row:
            old_meta = old_row or {}
            effective_desc = _merge_local_descriptions(
                new_row.get('description') or '',
                old_meta.get('description') or '',
            )
            set_parts = ['name = ?', 'path = ?', 'webContentLink = ?']
            params = [new_name, new_local_path, drive_link]
            if has_norm_cols:
                set_parts.extend(['name_normalized = ?', 'name_aggressive = ?'])
                params.extend([norm_name, aggr_name])
            if 'description' in file_cols:
                set_parts.append('description = ?')
                params.append(effective_desc)
            if 'starred' in file_cols:
                merged_starred = int(bool(new_row.get('starred')) or bool(old_meta.get('starred')))
                set_parts.append('starred = ?')
                params.append(merged_starred)
            if 'thumbnailRotation' in file_cols:
                new_rot = int(new_row.get('thumbnailRotation') or 0)
                old_rot = int(old_meta.get('thumbnailRotation') or 0)
                set_parts.append('thumbnailRotation = ?')
                params.append(new_rot if new_rot else old_rot)
            if 'thumbnailPath' in file_cols:
                set_parts.append('thumbnailPath = ?')
                params.append(new_row.get('thumbnailPath') or old_meta.get('thumbnailPath'))
            if 'thumbnailLink' in file_cols:
                set_parts.append('thumbnailLink = ?')
                params.append(new_row.get('thumbnailLink') or old_meta.get('thumbnailLink'))
            params.append(new_id)
            cur.execute(
                f"UPDATE files SET {', '.join(set_parts)} WHERE file_id = ? AND source = 'local'",
                params,
            )
            if old_row and old_id != new_id:
                cur.execute("DELETE FROM files WHERE file_id = ? AND source = 'local'", (old_id,))

        has_si = cur.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='search_index'"
        ).fetchone()
        if has_si and (old_row or new_row):
            si_cols = {row[1] for row in cur.execute("PRAGMA table_info(search_index)").fetchall()}
            cur.execute("DELETE FROM search_index WHERE file_id = ? AND source = 'local'", (old_id,))
            if new_id != old_id:
                cur.execute("DELETE FROM search_index WHERE file_id = ? AND source = 'local'", (new_id,))
            if {'name', 'description', 'normalized_name', 'normalized_description', 'file_id', 'source'} <= si_cols:
                norm_desc = SearchEngine(None).normalize_text(effective_desc) if effective_desc else ''
                cur.execute(
                    "INSERT INTO search_index (name, description, normalized_name, normalized_description, file_id, source) "
                    "VALUES (?, ?, ?, ?, ?, 'local')",
                    (new_name, effective_desc, norm_name, norm_desc, new_id),
                )
            elif {'file_id', 'name', 'path', 'source'} <= si_cols:
                cur.execute(
                    "INSERT INTO search_index (file_id, name, path, source) VALUES (?, ?, ?, 'local')",
                    (new_id, new_name, new_local_path),
                )

        has_val = cur.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='drive_link_validation'"
        ).fetchone()
        if has_val:
            if old_id != new_id:
                cur.execute("DELETE FROM drive_link_validation WHERE local_file_id = ?", (old_id,))
            cur.execute(
                """
                INSERT INTO drive_link_validation (
                    local_file_id, drive_id, status, remote_name, remote_size,
                    remote_md5, local_md5, hierarchy_score, details, validated_at
                ) VALUES (?, ?, 'valid_hash', ?, ?, ?, ?, 1, 'insync_suffix_repair', ?)
                ON CONFLICT(local_file_id) DO UPDATE SET
                    drive_id=excluded.drive_id,
                    status=excluded.status,
                    remote_name=excluded.remote_name,
                    remote_size=excluded.remote_size,
                    remote_md5=excluded.remote_md5,
                    local_md5=excluded.local_md5,
                    details=excluded.details,
                    validated_at=excluded.validated_at
                """,
                (new_id, drive_id, new_name, size, md5_hex, md5_hex, int(time.time())),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def record_suffix_repair_history(
    db_name: str,
    *,
    drive_id: str,
    file_id: str,
    old_names: list[str] | tuple[str, ...],
    new_name: str,
    rel_folder: str = '',
    parent_id: str = '',
    md5_hex: str = '',
    size: int = 0,
    root_label: str = 'Banco de Imagens',
) -> int:
    """Registra no histórico portátil de nomes (name_history/history.db) todos os nomes antigos do arquivo."""
    if not db_name or not file_id or not new_name:
        return 0
    seen: set[str] = set()
    aliases: list[str] = []
    for raw in old_names:
        cand = str(raw or '').strip()
        if not cand or _fold(cand) == _fold(new_name):
            continue
        k = _fold(cand)
        if k not in seen:
            seen.add(k)
            aliases.append(cand)
    if not aliases:
        return 0

    parts = [p for p in str(rel_folder or '').replace('\\', '/').split('/') if p]
    prefix = '/'.join([root_label, *parts]) if root_label else '/'.join(parts)
    new_path = f'{prefix}/{new_name}' if prefix else new_name

    history = NameHistory(db_name)
    recorded = 0
    try:
        for old_name in aliases:
            digest = hashlib.sha1(old_name.encode('utf-8')).hexdigest()[:12]
            event_id = f'insync_suffix_repair:{file_id}:{digest}'
            old_path = f'{prefix}/{old_name}' if prefix else old_name
            before = {
                'id': file_id,
                'driveId': drive_id or '',
                'name': old_name,
                'parents': [parent_id] if parent_id else [],
                'md5Checksum': md5_hex or '',
                'size': str(size) if size is not None else '',
            }
            history.record(event_id, before, new_name, old_path=old_path, new_path=new_path)
            recorded += 1
    finally:
        history.close()
    return recorded


def discover_xray_variant_candidates(
    items: list[InsyncSuffixItem],
    report_paths: list[str | Path] | tuple[str | Path, ...],
    *,
    cloud_names_by_folder: dict[tuple[str, ...], set[str]] | None = None,
) -> int:
    """Identifica candidatas a variantes '(n)' em outros PCs reutilizando o validador único load_xray_report.

    NÃO preenche extra_old_names nem grava no history.db automaticamente: preenche apenas
    candidate_other_pc_names após validação completa do relatório (incluindo dir duplicado,
    file_count, total_folders e incomplete: true), mesmo tamanho, ausência do nome-base na
    pasta do outro PC, ausência de ambiguidade e ausência de erro de leitura.
    """
    if not items or not report_paths:
        return 0

    def _under_err(parts: tuple[str, ...], prefixes: set[tuple[str, ...]]) -> bool:
        return any(len(parts) >= len(pref) and parts[:len(pref)] == pref for pref in prefixes)

    candidates_by_key: dict[tuple[tuple[str, ...], str, int], list[str]] = defaultdict(list)
    seen_per_key: dict[tuple[tuple[str, ...], str, int], set[str]] = defaultdict(set)

    for rp in report_paths:
        rep = load_xray_report(Path(rp))
        root_p = rep.get('root_path', '')
        err_prefixes = {_xray_norm_rel(e.get('path', ''), root_path=root_p) for e in rep.get('errors') or ()}
        for inc_dir in rep.get('incomplete_dirs') or ():
            err_prefixes.add(_xray_norm_rel(inc_dir, root_path=root_p))

        per_report_matches: dict[tuple[tuple[str, ...], str], list[tuple[str, int]]] = defaultdict(list)
        ambiguous_keys: set[tuple[tuple[str, ...], str]] = set()
        names_in_folder: dict[tuple[str, ...], set[str]] = defaultdict(set)
        seen_local_keys: set[tuple[tuple[str, ...], str]] = set()

        if rep['full_inventory']:
            for f in rep['files']:
                parts = _xray_norm_rel(f.get('rel_folder', ''))
                fn = str(f.get('name', ''))
                fn_f = _fold(fn)
                if (parts, fn_f) in seen_local_keys:
                    ambiguous_keys.add((parts, fn_f))
                seen_local_keys.add((parts, fn_f))
                names_in_folder[parts].add(fn_f)

            for f in rep['files']:
                parts = _xray_norm_rel(f.get('rel_folder', ''))
                if _under_err(parts, err_prefixes):
                    continue
                fn = str(f.get('name', ''))
                fn_f = _fold(fn)
                if (parts, fn_f) in ambiguous_keys:
                    continue
                stripped = strip_single_trailing_copy_suffix(fn)
                if stripped is None:
                    continue
                base_f = _fold(stripped[0])
                if base_f in names_in_folder[parts]:
                    continue
                if cloud_names_by_folder is not None and fn_f in cloud_names_by_folder.get(parts, ()):
                    continue
                sz = int(f.get('size', -1))
                if sz <= 0:
                    continue
                per_report_matches[(parts, base_f)].append((fn, sz))
        else:
            for e in rep['paren_files']:
                parts = _xray_norm_rel(e.get('rel_folder', ''))
                if _under_err(parts, err_prefixes) or bool(e.get('has_base_sibling')):
                    continue
                fn = str(e.get('name', ''))
                fn_f = _fold(fn)
                stripped = strip_single_trailing_copy_suffix(fn)
                if stripped is None:
                    continue
                base_f = _fold(stripped[0])
                if cloud_names_by_folder is not None and fn_f in cloud_names_by_folder.get(parts, ()):
                    continue
                sz = int(e.get('size', -1))
                if sz <= 0:
                    continue
                per_report_matches[(parts, base_f)].append((fn, sz))

        for (parts, base_f), matches in per_report_matches.items():
            if len(matches) != 1:
                continue
            fn, sz = matches[0]
            k = (parts, base_f, sz)
            nf = _fold(fn)
            if nf not in seen_per_key[k]:
                seen_per_key[k].add(nf)
                candidates_by_key[k].append(fn)

    added_total = 0
    for it in items:
        if int(it.size or 0) <= 0:
            continue
        target_base = it.drive_name or it.base_name
        key = (_xray_norm_rel(it.rel_folder), _fold(target_base), int(it.size))
        observed = candidates_by_key.get(key)
        if not observed:
            continue
        existing = (
            {_fold(it.local_name), _fold(target_base)}
            | {_fold(n) for n in it.extra_old_names}
            | {_fold(n) for n in it.candidate_other_pc_names}
        )
        for variant in observed:
            vf = _fold(variant)
            if vf not in existing:
                it.candidate_other_pc_names.append(variant)
                existing.add(vf)
                added_total += 1
    return added_total


def confirm_other_pc_variants(
    item: InsyncSuffixItem,
    verified_names: list[str] | tuple[str, ...],
    *,
    db_name: str = '',
) -> int:
    """Promove nomes de outros PCs para extra_old_names SOMENTE após verificação (MD5 ou etapa temporária)."""
    target_base = item.drive_name or item.base_name
    existing = {_fold(item.local_name), _fold(target_base)} | {_fold(n) for n in item.extra_old_names}
    promoted: list[str] = []
    for raw in verified_names:
        cand = str(raw or '').strip()
        if not cand or _fold(cand) in existing:
            continue
        item.extra_old_names.append(cand)
        existing.add(_fold(cand))
        promoted.append(cand)
    if promoted and db_name and item.drive_id:
        PendingTempJournal(db_name).add_verified_old_names(item.drive_id, promoted)
    return len(promoted)


def _folder_has_name(folder_path: str, target_name: str) -> bool:
    try:
        entries = os.listdir(folder_path)
    except OSError:
        return False
    target_f = _fold(target_name)
    return any(_fold(e) == target_f for e in entries)


def _find_exact_name_in_folder(folder_path: str, target_name: str) -> str | None:
    try:
        entries = os.listdir(folder_path)
    except OSError:
        return None
    target_f = _fold(target_name)
    for e in entries:
        if _fold(e) == target_f:
            return os.path.join(folder_path, e)
    return None


def execute_insync_suffix_repair(
    items: list[InsyncSuffixItem],
    *,
    db_name: str,
    drive_id: str,
    get_item_fn,
    list_children_fn,
    rename_item_fn,
    wait_timeout_sec: float = 90.0,
    poll_interval_sec: float = 0.5,
    batch_size: int = 10,
    cancel_check=None,
    progress_cb=None,
    pause_before_step2_cb=None,
    create_backup: bool = True,
) -> dict:
    """Executa a ressincronização em 2 etapas (orig -> temp -> orig) por mini-lotes com rollback."""
    journal = PendingTempJournal(db_name)
    # Falha imediatamente antes de qualquer backup/escrita caso o diário esteja ilegível ou corrompido
    journal.load()
    if create_backup and db_name and os.path.exists(db_name):
        local_backup(db_name)

    stats = {
        'total_selected': len(items),
        'completed': 0,
        'rolled_back': 0,
        'failed': 0,
        'skipped': 0,
        'paused': False,
        'cancelled': False,
        'errors': [],
    }
    if not items:
        return stats

    total = len(items)
    done_so_far = 0
    for batch_start in range(0, total, max(1, batch_size)):
        if cancel_check and cancel_check():
            stats['cancelled'] = True
            break
        batch = items[batch_start:batch_start + max(1, batch_size)]

        # 1) Conferência ao vivo antes da Etapa 1 + renomear para temp no Drive
        step1_active: list[InsyncSuffixItem] = []
        for it in batch:
            if cancel_check and cancel_check():
                stats['cancelled'] = True
                break
            if not os.path.isfile(it.local_path):
                it.status = 'failed'
                it.reason = 'Arquivo local (n) não encontrado antes da execução.'
                stats['skipped'] += 1
                done_so_far += 1
                continue
            if _folder_has_name(it.folder_path, it.drive_name):
                it.status = 'failed'
                it.reason = 'Arquivo com nome base já existe na pasta local.'
                stats['skipped'] += 1
                done_so_far += 1
                continue
            try:
                live = get_item_fn(it.drive_id)
                sibs = list_children_fn(it.drive_parent_id)
            except DedupCancelled:
                stats['cancelled'] = True
                break
            except Exception as exc:
                it.status = 'failed'
                it.reason = f'Erro ao conferir item no Drive: {exc}'
                stats['failed'] += 1
                stats['errors'].append(f'{it.local_name}: {it.reason}')
                done_so_far += 1
                continue

            if not live or live.get('trashed'):
                it.status = 'failed'
                it.reason = 'Arquivo não encontrado ou na Lixeira do Drive.'
                stats['skipped'] += 1
                done_so_far += 1
                continue
            if _fold(live.get('name', '')) != _fold(it.drive_name):
                it.status = 'failed'
                it.reason = f'Nome no Drive mudou desde a análise ({live.get("name")}).'
                stats['skipped'] += 1
                done_so_far += 1
                continue
            if (live.get('md5Checksum') or '').lower() != it.remote_md5:
                it.status = 'failed'
                it.reason = 'Conteúdo (MD5) no Drive mudou desde a análise.'
                stats['skipped'] += 1
                done_so_far += 1
                continue
            same_name = [
                s for s in sibs
                if not s.get('trashed')
                and s.get('mimeType') != FOLDER_MIME
                and _fold(s.get('name', '')) == _fold(it.drive_name)
            ]
            if len(same_name) != 1 or same_name[0]['id'] != it.drive_id:
                it.status = 'needs_disambiguation'
                it.reason = 'Conflito de nomes surgiu na pasta do Drive; use Desambiguar nomes.'
                stats['skipped'] += 1
                done_so_far += 1
                continue
            existing_folded = {_fold(s.get('name', '')) for s in sibs if not s.get('trashed')}
            try:
                existing_folded |= {_fold(e) for e in os.listdir(it.folder_path)}
            except OSError:
                pass
            it.temp_name = make_safe_temp_name(it.drive_name, existing_folded)

            # Etapa 1: renomear no Drive -> temp_name (com ETag/If-Match do objeto recém-lido)
            if (live.get('parents') or []) != [it.drive_parent_id]:
                it.status = 'failed'
                it.reason = 'Arquivo mudou de pasta no Drive desde a análise.'
                stats['skipped'] += 1
                done_so_far += 1
                continue
            journal.add(
                it.drive_id,
                it.drive_name,
                it.temp_name,
                it.folder_path,
                parent_id=it.drive_parent_id,
                stage='temp_rename',
                old_names=[it.local_name, *list(it.extra_old_names or ())],
                old_local_path=it.local_path,
                rel_folder=it.rel_folder,
                shared_drive_id=drive_id,
                drive_web_link=it.drive_web_link,
                remote_md5=it.remote_md5,
                size=it.size,
            )
            try:
                rename_item_fn(live, it.temp_name)
            except DedupCancelled:
                journal.remove(it.drive_id)
                stats['cancelled'] = True
                break
            except Exception as exc:
                if _is_explicit_http_rejection(exc):
                    journal.remove(it.drive_id)
                it.status = 'failed'
                it.reason = f'Falha ao renomear para temporário no Drive: {exc}'
                stats['failed'] += 1
                stats['errors'].append(f'{it.local_name}: {it.reason}')
                done_so_far += 1
                continue
            step1_active.append(it)

        if not step1_active:
            if stats['cancelled']:
                break
            continue

        # 2) Espera 1: aguardar InSync refletir temp_name no HD
        if progress_cb:
            pct = int(100 * done_so_far / max(1, total))
            progress_cb(
                pct,
                f'Etapa 1/2: aguardando InSync sincronizar nome temporário ({len(step1_active)} arquivo(s))...',
            )
        pending_step1 = list(step1_active)
        synced_step1: list[InsyncSuffixItem] = []
        deadline1 = time.monotonic() + max(0.0, float(wait_timeout_sec))
        while pending_step1:
            still = []
            for it in pending_step1:
                if _folder_has_name(it.folder_path, it.temp_name) and not os.path.exists(it.local_path):
                    synced_step1.append(it)
                else:
                    still.append(it)
            pending_step1 = still
            if not pending_step1:
                break
            if cancel_check and cancel_check():
                stats['cancelled'] = True
                break
            if time.monotonic() >= deadline1:
                break
            time.sleep(min(poll_interval_sec, max(0.01, deadline1 - time.monotonic())))

        # Reverter imediatamente no Drive qualquer item que não concluiu a Etapa 1!
        for it in pending_step1:
            try:
                live_rb = get_item_fn(it.drive_id)
                if not live_rb or live_rb.get('trashed'):
                    raise RuntimeError('Arquivo não localizado ou movido à Lixeira antes do rollback.')
                if _fold(live_rb.get('name', '')) == _fold(it.drive_name):
                    _assert_safe_restore_target(
                        live_rb,
                        it.drive_name,
                        list_children_fn,
                        expected_parent_id=it.drive_parent_id,
                    )
                elif _fold(live_rb.get('name', '')) == _fold(it.temp_name):
                    _assert_safe_restore_target(
                        live_rb,
                        it.drive_name,
                        list_children_fn,
                        expected_parent_id=it.drive_parent_id,
                    )
                    rename_item_fn(live_rb, it.drive_name)
                else:
                    raise RuntimeError(
                        f'Nome no Drive mudou inesperadamente para "{live_rb.get("name")}" antes do rollback.'
                    )
                journal.remove(it.drive_id)
                it.status = 'rolled_back'
                it.reason = (
                    'Cancelado na etapa 1; nome original restaurado no Drive.'
                    if stats['cancelled']
                    else f'InSync não refletiu o nome temporário em {int(wait_timeout_sec)}s; nome original restaurado no Drive.'
                )
                stats['rolled_back'] += 1
            except Exception as exc:
                it.status = 'failed'
                it.reason = f'Timeout na etapa 1 e falha ao reverter no Drive ({it.temp_name}): {exc}'
                stats['failed'] += 1
                stats['errors'].append(f'{it.local_name}: {it.reason}')
            done_so_far += 1

        # Pausa explícita opcional após a Etapa 1 (para conferência humana em múltiplos PCs)
        if synced_step1 and pause_before_step2_cb is not None and not stats['cancelled']:
            proceed = bool(pause_before_step2_cb(list(synced_step1)))
            if not proceed:
                for it in synced_step1:
                    it.status = 'paused_temp'
                    it.reason = f'Pausado na Etapa 1 em "{it.temp_name}" aguardando confirmação antes da Etapa 2.'
                stats['paused'] = True
                break

        # 3) Etapa 2: renomear de volta no Drive -> drive_name original (ETag fresco + checagem de colisão)
        # (Mesmo se cancelado durante Espera 1, todos os que JÁ sincronizaram como temp precisam voltar ao nome original!)
        step2_active: list[InsyncSuffixItem] = []
        for it in synced_step1:
            try:
                live_step2 = get_item_fn(it.drive_id)
                if not live_step2 or live_step2.get('trashed'):
                    raise RuntimeError('Arquivo não localizado ou movido à Lixeira antes da Etapa 2.')
                if (live_step2.get('md5Checksum') or '').lower() != it.remote_md5:
                    raise RuntimeError('Conteúdo (MD5) no Drive mudou antes da Etapa 2.')
                if _folder_has_name(it.folder_path, it.drive_name):
                    raise RuntimeError(
                        f'Outro arquivo passou a ocupar "{it.drive_name}" na pasta local antes da Etapa 2.'
                    )
                if _fold(live_step2.get('name', '')) == _fold(it.drive_name):
                    _assert_safe_restore_target(
                        live_step2,
                        it.drive_name,
                        list_children_fn,
                        expected_parent_id=it.drive_parent_id,
                    )
                elif _fold(live_step2.get('name', '')) == _fold(it.temp_name):
                    _assert_safe_restore_target(
                        live_step2,
                        it.drive_name,
                        list_children_fn,
                        expected_parent_id=it.drive_parent_id,
                    )
                    rename_item_fn(live_step2, it.drive_name)
                else:
                    raise RuntimeError(
                        f'Nome no Drive mudou inesperadamente para "{live_step2.get("name")}" antes da Etapa 2.'
                    )
                # Mantém pendência recuperável (stage='pending_finalize') até confirmar catálogo + histórico!
                journal.mark_pending_finalize(it.drive_id)
                step2_active.append(it)
            except Exception as exc:
                it.status = 'failed'
                it.reason = f'Falha ao restaurar nome original no Drive ({it.temp_name} -> {it.drive_name}): {exc}'
                stats['failed'] += 1
                stats['errors'].append(f'{it.local_name}: {it.reason}')
                done_so_far += 1

        if not step2_active:
            if stats['cancelled']:
                break
            continue

        # 4) Espera 2: aguardar InSync refletir o nome original limpo no HD
        if progress_cb:
            pct = int(100 * done_so_far / max(1, total))
            progress_cb(
                pct,
                f'Etapa 2/2: aguardando InSync concluir nome final ({len(step2_active)} arquivo(s))...',
            )
        pending_step2 = list(step2_active)
        synced_step2: list[InsyncSuffixItem] = []
        deadline2 = time.monotonic() + max(0.0, float(wait_timeout_sec))
        while pending_step2:
            still = []
            for it in pending_step2:
                if _folder_has_name(it.folder_path, it.drive_name) and not _folder_has_name(it.folder_path, it.temp_name):
                    synced_step2.append(it)
                else:
                    still.append(it)
            pending_step2 = still
            if not pending_step2:
                break
            if time.monotonic() >= deadline2:
                break
            time.sleep(min(poll_interval_sec, max(0.01, deadline2 - time.monotonic())))

        for it in synced_step2:
            final_path = _find_exact_name_in_folder(it.folder_path, it.drive_name) or os.path.join(it.folder_path, it.drive_name)
            final_md5, final_size, err = compute_local_md5(final_path)
            if err or final_md5 != it.remote_md5:
                it.status = 'failed'
                it.reason = (
                    f'Nome final sincronizado, mas conferência MD5 falhou: {err or "MD5 divergente"} '
                    '(pendência preservada no diário).'
                )
                stats['failed'] += 1
                stats['errors'].append(f'{it.local_name}: {it.reason}')
            else:
                final_name = os.path.basename(final_path)
                effective_link = it.drive_web_link or (
                    f'https://drive.google.com/file/d/{it.drive_id}/view?usp=drivesdk' if it.drive_id else ''
                )
                try:
                    _update_local_db_path_and_link(
                        db_name,
                        old_local_path=it.local_path,
                        new_local_path=final_path,
                        new_name=final_name,
                        drive_id=it.drive_id,
                        drive_link=effective_link,
                        size=final_size,
                        md5_hex=final_md5,
                    )
                    record_suffix_repair_history(
                        db_name,
                        drive_id=drive_id,
                        file_id=it.drive_id,
                        old_names=[it.local_name, *list(it.extra_old_names or ())],
                        new_name=final_name,
                        rel_folder=it.rel_folder,
                        parent_id=it.drive_parent_id,
                        md5_hex=final_md5,
                        size=final_size,
                    )
                except Exception as exc:
                    # Nunca desfaz a renomeação bem-sucedida, mas mantém pendência recuperável e NÃO marca completed!
                    it.status = 'failed'
                    it.reason = (
                        f'Renomeação concluída no Drive e HD, mas falhou ao gravar catálogo/histórico '
                        f'(pendência preservada no diário para recuperação): {exc}'
                    )
                    stats['failed'] += 1
                    stats['errors'].append(f'{it.local_name}: {it.reason}')
                else:
                    journal.remove(it.drive_id)
                    it.status = 'completed'
                    it.reason = 'Corrigido com sucesso no Drive, InSync, índice local e histórico de nomes.'
                    stats['completed'] += 1
            done_so_far += 1

        for it in pending_step2:
            it.status = 'failed'
            it.reason = (
                f'Nome original já foi restaurado no Drive, mas o InSync ainda não renomeou "{it.temp_name}" '
                f'em {int(wait_timeout_sec)}s (pendência preservada no diário para finalizar catálogo/histórico).'
            )
            stats['failed'] += 1
            stats['errors'].append(f'{it.local_name}: {it.reason}')
            done_so_far += 1

        if progress_cb:
            progress_cb(int(100 * done_so_far / max(1, total)), f'Processados {done_so_far}/{total} arquivo(s)...')
        if stats['cancelled']:
            break

    return stats


def _finalize_pending_entry(db_name: str, fid: str, info: dict, live: dict) -> None:
    """Conclui a atualização de catálogo e histórico de nomes para uma pendência cujo Drive já está no nome final."""
    folder_path = info.get('folder_path', '')
    orig_name = info.get('orig_name', '')
    old_local_path = info.get('old_local_path', '')
    old_names = list(info.get('old_names') or ())
    remote_md5 = (info.get('remote_md5') or live.get('md5Checksum') or '').lower()
    shared_drive_id = info.get('shared_drive_id') or live.get('driveId') or ''
    rel_folder = info.get('rel_folder', '')
    parent_id = info.get('parent_id', '')
    effective_link = (
        info.get('drive_web_link')
        or live.get('webViewLink')
        or live.get('webContentLink')
        or f'https://drive.google.com/file/d/{fid}/view?usp=drivesdk'
    )

    if not folder_path or not _folder_has_name(folder_path, orig_name):
        raise RuntimeError(
            f'Arquivo "{orig_name}" ainda não sincronizou localmente em "{folder_path}"; '
            'aguarde o cliente sincronizar e execute a recuperação novamente para gravar catálogo e histórico.'
        )

    final_path = _find_exact_name_in_folder(folder_path, orig_name) or os.path.join(folder_path, orig_name)
    final_md5, final_size, err = compute_local_md5(final_path)
    if err:
        raise RuntimeError(f'Erro ao calcular MD5 local durante recuperação: {err}')
    if remote_md5 and final_md5 != remote_md5:
        raise RuntimeError('MD5 local diverge do esperado na recuperação; pendência preservada.')

    final_name = os.path.basename(final_path)
    if old_local_path:
        _update_local_db_path_and_link(
            db_name,
            old_local_path=old_local_path,
            new_local_path=final_path,
            new_name=final_name,
            drive_id=fid,
            drive_link=effective_link,
            size=final_size,
            md5_hex=final_md5,
        )
    if old_names:
        record_suffix_repair_history(
            db_name,
            drive_id=shared_drive_id,
            file_id=fid,
            old_names=old_names,
            new_name=final_name,
            rel_folder=rel_folder,
            parent_id=parent_id,
            md5_hex=final_md5,
            size=final_size,
        )


def restore_pending_temp_names(
    db_name: str,
    *,
    get_item_fn,
    rename_item_fn,
    list_children_fn=None,
) -> dict:
    """Restaura nomes originais no Drive e/ou finaliza catálogo e histórico de execuções interrompidas."""
    journal = PendingTempJournal(db_name)
    pending = journal.load()
    restored = 0
    errors = []
    for fid, info in list(pending.items()):
        orig_name = info.get('orig_name', '')
        temp_name = info.get('temp_name', '')
        expected_parent_id = info.get('parent_id', '')
        stage = info.get('stage') or 'temp_rename'
        has_history_meta = bool(info.get('old_names'))
        old_local_path = info.get('old_local_path', '')
        try:
            live = get_item_fn(fid)
            if not live or live.get('trashed'):
                reason = (
                    f'Arquivo ausente ou na Lixeira do Drive durante recuperação (stage={stage}); '
                    'entrada mantida bloqueada no diário para revisão manual sem descartar histórico.'
                )
                journal.mark_blocked(fid, reason)
                errors.append(f'{fid}: {reason}')
                continue

            if stage == 'pending_finalize':
                if _fold(live.get('name', '')) != _fold(orig_name):
                    raise RuntimeError(
                        f'Nome atual no Drive ({live.get("name")}) diverge do nome final esperado ({orig_name}).'
                    )
                _assert_safe_restore_target(
                    live,
                    orig_name,
                    list_children_fn,
                    expected_parent_id=expected_parent_id,
                )
                _finalize_pending_entry(db_name, fid, info, live)
                journal.remove(fid)
                restored += 1
                continue

            if _fold(live.get('name', '')) == _fold(orig_name):
                _assert_safe_restore_target(
                    live,
                    orig_name,
                    list_children_fn,
                    expected_parent_id=expected_parent_id,
                )
                if has_history_meta and (not old_local_path or not os.path.exists(old_local_path)):
                    journal.mark_pending_finalize(fid)
                    _finalize_pending_entry(db_name, fid, info, live)
                journal.remove(fid)
                restored += 1
                continue

            if _fold(live.get('name', '')) == _fold(temp_name):
                _assert_safe_restore_target(
                    live,
                    orig_name,
                    list_children_fn,
                    expected_parent_id=expected_parent_id,
                )
                rename_item_fn(live, orig_name)
                if has_history_meta and (not old_local_path or not os.path.exists(old_local_path)):
                    journal.mark_pending_finalize(fid)
                    _finalize_pending_entry(db_name, fid, info, live)
                journal.remove(fid)
                restored += 1
            else:
                errors.append(f'{fid}: nome atual inesperado ({live.get("name")}).')
        except Exception as exc:
            errors.append(f'{fid}: {exc}')
    return {'restored': restored, 'remaining': len(journal.load()), 'errors': errors}


class InsyncSuffixRepairWorker(QObject):
    """Worker em QThread para analisar, executar ou restaurar correções de sufixo '(n)'."""

    progress = pyqtSignal(int, str)
    finished = pyqtSignal(dict)
    failed = pyqtSignal(str)

    def __init__(
        self,
        db_name: str,
        service,
        *,
        mode: str = 'scan',  # scan | execute | restore
        items: list[InsyncSuffixItem] | None = None,
        wait_timeout_sec: float = 90.0,
        batch_size: int = 10,
    ):
        super().__init__()
        self.db_name = db_name
        self.service = service
        self.mode = mode
        self.items = list(items or [])
        self.wait_timeout_sec = wait_timeout_sec
        self.batch_size = batch_size
        self._cancelled = False

    def cancel(self):
        self._cancelled = True

    def _is_cancelled(self) -> bool:
        return self._cancelled

    def run(self):
        lock_path = Path(self.db_name).resolve().parent / 'insync_suffix_repair' / 'op.lock'
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock = QLockFile(str(lock_path))
        lock.setStaleLockTime(0)
        if not lock.tryLock(100):
            self.failed.emit('Já existe uma correção de sufixos do InSync em andamento.')
            return
        try:
            config = ConfigManager()
            roots, drive_id = _resolve_active_roots_and_drive(config)
            if not drive_id:
                raise ValueError('ID do Google Drive não configurado.')
            if not self.service:
                raise ValueError('Conecte-se ao Google Drive antes de continuar.')

            svc = private_service(self.service)
            api = MigrationAPI(
                svc,
                drive_id,
                cancelled=self._is_cancelled,
                on_wait=lambda msg: self.progress.emit(-1, msg),
            )

            def get_item(fid: str) -> dict:
                return api.get(fid)

            def list_children(pid: str) -> list[dict]:
                return list(api.listing(
                    f"'{escape_query(pid)}' in parents and trashed = false",
                    drive=drive_id,
                    fields=INSYNC_SCAN_FIELDS,
                ))

            def rename_item(item_or_fid, new_name: str) -> dict:
                target = item_or_fid if isinstance(item_or_fid, dict) else api.get(str(item_or_fid))
                return api.update(target, body={'name': new_name})

            if self.mode == 'scan':
                if not roots:
                    raise ValueError('Nenhuma pasta local configurada para o modo atual.')
                self.progress.emit(5, 'Baixando lista atual do Google Drive (somente leitura)...')
                drive_items = list(api.listing('trashed = false', drive=drive_id, fields=INSYNC_SCAN_FIELDS))
                results = scan_insync_suffix_candidates(
                    roots=roots,
                    drive_id=drive_id,
                    drive_items=drive_items,
                    cancel_check=self._is_cancelled,
                    progress_cb=lambda pct, msg: self.progress.emit(pct, msg),
                )
                self.progress.emit(100, 'Análise concluída.')
                self.finished.emit({'mode': 'scan', 'items': results})
                return

            if config.is_read_only():
                raise ValueError('Ative o Modo Edição para executar alterações no Google Drive.')
            assert_queue_empty(self.db_name)

            if self.mode == 'restore':
                self.progress.emit(10, 'Restaurando nomes temporários pendentes no Google Drive...')
                res = restore_pending_temp_names(
                    self.db_name,
                    get_item_fn=get_item,
                    rename_item_fn=rename_item,
                    list_children_fn=list_children,
                )
                self.progress.emit(100, 'Restauração concluída.')
                self.finished.emit({'mode': 'restore', **res})
                return

            stats = execute_insync_suffix_repair(
                self.items,
                db_name=self.db_name,
                drive_id=drive_id,
                get_item_fn=get_item,
                list_children_fn=list_children,
                rename_item_fn=rename_item,
                wait_timeout_sec=self.wait_timeout_sec,
                batch_size=self.batch_size,
                cancel_check=self._is_cancelled,
                progress_cb=lambda pct, msg: self.progress.emit(pct, msg),
                create_backup=True,
            )
            self.progress.emit(100, 'Execução concluída.')
            self.finished.emit({'mode': 'execute', 'items': self.items, **stats})
        except DedupCancelled as exc:
            self.finished.emit({'mode': self.mode, 'cancelled': True, 'message': str(exc), 'items': self.items})
        except Exception as exc:
            self.failed.emit(str(exc))
        finally:
            lock.unlock()
