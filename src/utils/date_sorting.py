"""Regras centralizadas de classificação por data (pasta raiz de ano > EXIF Date Taken > data do arquivo > desempate estável).

Princípios:
- Nunca altera ``createdTime`` ou ``modifiedTime`` originais para forçar ordenação.
- Nunca abre arquivos do disco durante a ordenação (usa apenas colunas pré-calculadas no SQLite).
- Suporta qualquer ano de 4 dígitos (sem teto fixo de 1998–2026) e datas EXIF anteriores a 1970.
- Arquivos fora de uma pasta raiz de ano recebem ``folder_year = 0`` (mais antigos de todos).
"""

from __future__ import annotations

import os
import re
import sqlite3
import struct
from datetime import datetime, timezone

from PIL import Image

from src.utils.exif_utils import PHOTO_EXIF_EXTENSIONS, _ensure_heif_registered, media_is_resident

# Sentinela estritamente menor que qualquer timestamp válido (>= ano 1800)
# e compatível com SQLite INTEGER de 64 bits (0001-01-01T00:00:00Z).
NO_DATE_SENTINEL = -62135596800

_YEAR_SEGMENT_RE = re.compile(r'^\d{4}$')
_ARCHIVE_ROOT_NAMES = frozenset({'banco de imagens', '_testesbanco'})
_TIFF_EXIF_EXTENSIONS = frozenset({
    '.arw', '.dng', '.cr2', '.nef', '.orf', '.pef', '.srw', '.rw2', '.tif', '.tiff',
})

SQL_ORDER_CREATED_DESC = "folder_year DESC, sort_date DESC, name COLLATE NOCASE DESC, file_id DESC"
SQL_ORDER_CREATED_ASC = "folder_year ASC, sort_date ASC, name COLLATE NOCASE ASC, file_id ASC"


def _split_path_parts(path: str) -> list[str]:
    normalized = os.path.normpath(path)
    return [part for part in re.split(r'[\\/]+', normalized) if part]


def extract_root_year_from_path(path: str | None, root_paths: list[str] | tuple[str, ...] | None = None) -> int:
    """Extrai o ano (4 dígitos) da pasta raiz recursiva sob o acervo, ou 0 se ausente.

    - Insensível a maiúsculas/minúsculas (funciona após ``os.path.normcase`` no Windows).
    - Aceita qualquer ano de 4 dígitos (1000..9999), sem limite artificial como 1998–2026.
    - Retorna 0 quando o arquivo não está dentro de uma pasta raiz de ano
      (ex.: ``teste``, ``missionários``, ``teste\\2024\\foto.jpg``, arquivos soltos na raiz).
    """
    if not path or not isinstance(path, str):
        return 0

    parts = _split_path_parts(path)
    if not parts:
        return 0

    # 1. Raiz conhecida do acervo (ex.: "Banco de Imagens" ou sandbox "_TestesBanco")
    for idx, part in enumerate(parts):
        if part.casefold() in _ARCHIVE_ROOT_NAMES:
            if idx + 1 >= len(parts):
                return 0
            candidate = parts[idx + 1].strip()
            if _YEAR_SEGMENT_RE.fullmatch(candidate):
                year = int(candidate)
                if 1000 <= year <= 9999:
                    return year
            return 0

    # 2. Opcional: raízes configuradas explicitamente (útil em testes ou montagens customizadas)
    if root_paths:
        norm_path = os.path.normcase(os.path.normpath(path))
        for root in root_paths:
            if not root:
                continue
            norm_root = os.path.normcase(os.path.normpath(root))
            if norm_path.startswith(norm_root + os.sep):
                rel = norm_path[len(norm_root) + 1:]
                first = rel.split(os.sep, 1)[0].strip()
                if _YEAR_SEGMENT_RE.fullmatch(first):
                    year = int(first)
                    if 1000 <= year <= 9999:
                        return year
                return 0

    return 0


def parse_exif_datetime_to_ts(raw_value) -> int | None:
    """Converte data EXIF ou ``imageMediaMetadata.time`` do Drive para timestamp Unix (UTC).

    Retorna ``None`` se ausente, zerada (``0000:00:00``) ou fora da faixa plausível (1800..9999).
    """
    if raw_value is None:
        return None
    if isinstance(raw_value, (int, float)) and not isinstance(raw_value, bool):
        ts = int(raw_value)
        # Aceita timestamps válidos entre 1800-01-01 e 9999-12-31
        if -5364662400 <= ts <= 253402300799:
            return ts
        return None
    if isinstance(raw_value, bytes):
        raw_value = raw_value.decode('utf-8', errors='ignore')
    text = str(raw_value).strip().rstrip('\x00').strip()
    if not text or text.startswith('0000:00:00') or text.startswith('0000-00-00'):
        return None

    # Normaliza separador ISO 'T' e remove frações/fuso ao final para parsing uniforme
    cleaned = text.replace('T', ' ')
    # Tentar ISO completo com offset quando presente (ex.: 2024-05-01T12:30:00Z)
    if re.match(r'^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}', text):
        try:
            iso_candidate = text
            if iso_candidate.endswith('Z'):
                iso_candidate = iso_candidate[:-1] + '+00:00'
            dt = datetime.fromisoformat(iso_candidate)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            else:
                dt = dt.astimezone(timezone.utc)
            if 1800 <= dt.year <= 9999:
                return int(dt.timestamp())
            return None
        except ValueError:
            pass

    for fmt, length in (
        ('%Y:%m:%d %H:%M:%S', 19),
        ('%Y-%m-%d %H:%M:%S', 19),
        ('%Y:%m:%d', 10),
        ('%Y-%m-%d', 10),
    ):
        if len(cleaned) < length:
            continue
        try:
            dt = datetime.strptime(cleaned[:length], fmt).replace(tzinfo=timezone.utc)
            if 1800 <= dt.year <= 9999:
                return int(dt.timestamp())
            return None
        except ValueError:
            continue
    return None


def compute_sort_date(
    exif_date_taken,
    modified_time,
    created_time,
) -> int:
    """Calcula o timestamp de ordenação sem alterar as datas originais do arquivo.

    Prioridade dentro do ano:
    1. EXIF Date Taken válido (``exif_date_taken``)
    2. Data de modificação do arquivo (``modified_time`` > 0)
    3. Data de criação do arquivo (``created_time`` > 0)
    4. ``NO_DATE_SENTINEL`` (quando nenhuma data válida está disponível)
    """
    if exif_date_taken is not None:
        try:
            exif_ts = int(exif_date_taken)
            if -5364662400 <= exif_ts <= 253402300799:
                return exif_ts
        except (TypeError, ValueError):
            pass

    for candidate in (modified_time, created_time):
        if candidate is None:
            continue
        try:
            ts = int(candidate)
            if ts > 0:
                return ts
        except (TypeError, ValueError):
            continue

    return NO_DATE_SENTINEL


def date_sort_key(item: dict) -> tuple[int, int, str, str]:
    """Chave de ordenação idêntica à usada no SQLite (zero acesso a disco)."""
    fy_val = item.get('folder_year')
    if fy_val is None:
        folder_year = extract_root_year_from_path(item.get('path'))
    else:
        try:
            folder_year = int(fy_val)
        except (TypeError, ValueError):
            folder_year = extract_root_year_from_path(item.get('path'))

    sd_val = item.get('sort_date')
    if sd_val is None:
        sort_date = compute_sort_date(
            item.get('exif_date_taken'),
            item.get('modifiedTime'),
            item.get('createdTime'),
        )
    else:
        try:
            sort_date = int(sd_val)
        except (TypeError, ValueError):
            sort_date = compute_sort_date(
                item.get('exif_date_taken'),
                item.get('modifiedTime'),
                item.get('createdTime'),
            )

    name_key = str(item.get('name') or '').lower()
    fid_key = str(item.get('id') or item.get('file_id') or '')
    return (folder_year, sort_date, name_key, fid_key)


def _read_tiff_exif_date_ts(file_path: str) -> int | None:
    """Lê DateTimeOriginal/DateTimeDigitized/DateTime apenas dos primeiros 256 KB de arquivos TIFF/RAW."""
    try:
        with open(file_path, 'rb') as stream:
            data = stream.read(256 * 1024)
        if len(data) < 8:
            return None
        if data[:2] == b'II':
            endian = '<'
        elif data[:2] == b'MM':
            endian = '>'
        else:
            return None
        magic = struct.unpack_from(endian + 'H', data, 2)[0]
        if magic != 42:
            return None
        ifd0_off = struct.unpack_from(endian + 'I', data, 4)[0]

        def parse_ifd(off: int) -> dict[int, object]:
            if off <= 0 or off + 2 > len(data):
                return {}
            count = struct.unpack_from(endian + 'H', data, off)[0]
            out: dict[int, object] = {}
            pos = off + 2
            for _ in range(count):
                if pos + 12 > len(data):
                    break
                tag, typ, cnt = struct.unpack_from(endian + 'HHI', data, pos)
                val_bytes = data[pos + 8:pos + 12]
                pos += 12
                if typ == 2:  # ASCII
                    if cnt <= 4:
                        raw = val_bytes[:cnt]
                    else:
                        voff = struct.unpack_from(endian + 'I', val_bytes, 0)[0]
                        if voff + cnt <= len(data):
                            raw = data[voff:voff + cnt]
                        else:
                            raw = b''
                    out[tag] = raw.rstrip(b'\x00').decode('latin1', errors='ignore')
                elif typ == 4 and cnt == 1:  # LONG
                    out[tag] = struct.unpack_from(endian + 'I', val_bytes, 0)[0]
                elif typ == 3 and cnt == 1:  # SHORT
                    out[tag] = struct.unpack_from(endian + 'H', val_bytes, 0)[0]
            return out

        ifd0 = parse_ifd(ifd0_off)
        exif_off = ifd0.get(34665)
        if isinstance(exif_off, int):
            exif_ifd = parse_ifd(exif_off)
            for tag_id in (36867, 36868):
                ts = parse_exif_datetime_to_ts(exif_ifd.get(tag_id))
                if ts is not None:
                    return ts
        return parse_exif_datetime_to_ts(ifd0.get(306))
    except Exception:
        return None


def extract_exif_date_taken_ts(file_path: str | None) -> int | None:
    """Lê timestamp Unix (UTC) do EXIF Date Taken somente de arquivos locais residentes.

    Nunca hidrata arquivos somente-online do Google Drive Desktop nem acessa ``O:``.
    """
    if not file_path or not isinstance(file_path, str):
        return None
    ext = os.path.splitext(file_path)[1].lower()
    if ext not in PHOTO_EXIF_EXTENSIONS:
        return None
    if not media_is_resident(file_path):
        return None

    if ext in _TIFF_EXIF_EXTENSIONS:
        ts = _read_tiff_exif_date_ts(file_path)
        if ts is not None:
            return ts

    if ext in ('.heic', '.heif'):
        _ensure_heif_registered()

    try:
        with Image.open(file_path) as img:
            exif = img.getexif()
            if not exif:
                return None
            exif_ifd = exif.get_ifd(0x8769) if hasattr(exif, 'get_ifd') else {}
            raw_date = (
                (exif_ifd.get(36867) if exif_ifd else None)
                or (exif_ifd.get(36868) if exif_ifd else None)
                or exif.get(306)
            )
            return parse_exif_datetime_to_ts(raw_date)
    except Exception:
        return None


def ensure_date_sort_columns_and_indexes(cursor: sqlite3.Cursor) -> bool:
    """Garante as colunas e índices compostos de ordenação por data na tabela ``files``.

    Retorna ``True`` se alguma coluna nova foi criada nesta execução (sinalizando backfill inicial).
    """
    cursor.execute("PRAGMA table_info(files)")
    columns = {row[1] for row in cursor.fetchall()}
    added = False

    if 'folder_year' not in columns:
        cursor.execute("ALTER TABLE files ADD COLUMN folder_year INTEGER NOT NULL DEFAULT 0")
        added = True
    if 'exif_date_taken' not in columns:
        cursor.execute("ALTER TABLE files ADD COLUMN exif_date_taken INTEGER")
        added = True
    if 'sort_date' not in columns:
        cursor.execute(f"ALTER TABLE files ADD COLUMN sort_date INTEGER NOT NULL DEFAULT {NO_DATE_SENTINEL}")
        added = True
    if 'exif_checked_mtime' not in columns:
        cursor.execute("ALTER TABLE files ADD COLUMN exif_checked_mtime INTEGER")
        added = True

    cursor.execute(
        'CREATE INDEX IF NOT EXISTS idx_files_sort_date_source '
        'ON files(source, folder_year, sort_date, name COLLATE NOCASE, file_id)'
    )
    cursor.execute(
        'CREATE INDEX IF NOT EXISTS idx_files_sort_date_parent '
        'ON files(parentId, source, folder_year, sort_date, name COLLATE NOCASE, file_id)'
    )
    cursor.execute(
        'CREATE INDEX IF NOT EXISTS idx_files_sort_date_global '
        'ON files(folder_year, sort_date, name COLLATE NOCASE, file_id)'
    )
    return added


def resolve_drive_folder_years(cursor: sqlite3.Cursor) -> dict[str, int]:
    """Resolve ``folder_year`` para registros ``source='drive'`` usando a cadeia ``parentId`` já no banco."""
    drive_rows = cursor.execute(
        "SELECT file_id, name, parentId, mimeType FROM files WHERE source = 'drive'"
    ).fetchall()
    if not drive_rows:
        return {}

    folders: dict[str, tuple[str, str]] = {}
    for fid, name, parent_id, mime in drive_rows:
        if mime in ('folder', 'application/vnd.google-apps.folder'):
            folders[fid] = (str(name or ''), str(parent_id or ''))

    year_cache: dict[str, int] = {}

    def folder_root_year(folder_id: str) -> int:
        if not folder_id:
            return 0
        if folder_id in year_cache:
            return year_cache[folder_id]
        chain = []
        visited = set()
        cur = folder_id
        while cur and cur not in visited and cur in folders:
            visited.add(cur)
            fname, parent = folders[cur]
            chain.append((cur, fname, parent))
            cur = parent
        # O nó mais alto conhecido na árvore do Drive (cujo pai não está na tabela de pastas)
        # corresponde à pasta raiz dentro do Drive compartilhado.
        resolved = 0
        if chain:
            top_name = chain[-1][1].strip()
            if _YEAR_SEGMENT_RE.fullmatch(top_name):
                yr = int(top_name)
                if 1000 <= yr <= 9999:
                    resolved = yr
            elif top_name.casefold() in _ARCHIVE_ROOT_NAMES and len(chain) >= 2:
                second_name = chain[-2][1].strip()
                if _YEAR_SEGMENT_RE.fullmatch(second_name):
                    yr = int(second_name)
                    if 1000 <= yr <= 9999:
                        resolved = yr
        for node_id, _, _ in chain:
            year_cache[node_id] = resolved
        return resolved

    result: dict[str, int] = {}
    for fid, name, parent_id, mime in drive_rows:
        if mime in ('folder', 'application/vnd.google-apps.folder'):
            result[fid] = folder_root_year(fid)
        else:
            result[fid] = folder_root_year(str(parent_id or ''))
    return result


def backfill_folder_year_and_sort_date(
    conn: sqlite3.Connection,
    *,
    only_unpopulated: bool = False,
    root_paths: list[str] | tuple[str, ...] | None = None,
    batch_size: int = 5000,
) -> int:
    """Preenche ``folder_year`` e ``sort_date`` exclusivamente a partir do SQLite (zero acesso a disco).

    Nunca modifica ``createdTime``, ``modifiedTime``, ``description`` ou outros metadados.
    """
    cursor = conn.cursor()
    ensure_date_sort_columns_and_indexes(cursor)

    drive_years = resolve_drive_folder_years(cursor)

    where_clause = (
        f"WHERE sort_date = {NO_DATE_SENTINEL} AND (exif_date_taken IS NOT NULL OR modifiedTime > 0 OR createdTime > 0)"
        if only_unpopulated
        else ""
    )
    rows = cursor.execute(
        f"SELECT file_id, source, path, exif_date_taken, modifiedTime, createdTime, folder_year, sort_date "
        f"FROM files {where_clause}"
    ).fetchall()

    updates: list[tuple[int, int, str]] = []
    for fid, source, path, exif_ts, mtime, ctime, cur_fy, cur_sd in rows:
        if source == 'drive' and not path:
            fy = drive_years.get(fid, 0)
        else:
            fy = extract_root_year_from_path(path, root_paths=root_paths)
        sd = compute_sort_date(exif_ts, mtime, ctime)
        if fy != cur_fy or sd != cur_sd:
            updates.append((fy, sd, fid))

    if not updates:
        return 0

    for i in range(0, len(updates), batch_size):
        chunk = updates[i:i + batch_size]
        with conn:
            cursor.executemany(
                "UPDATE files SET folder_year = ?, sort_date = ? WHERE file_id = ?",
                chunk,
            )
    return len(updates)
