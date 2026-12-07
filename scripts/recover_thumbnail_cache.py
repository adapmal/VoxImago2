"""Recuperacao conservadora do cache proprio de miniaturas do VoxImago.

Reassocia miniaturas ja existentes em ``assets/thumbnail_cache`` que ficaram
inacessiveis apos mudancas de maiusculas/minusculas ou separadores nos caminhos
de ``file_index.db``, cruzando um banco backup anterior com o banco atual.

Garantias obrigatorias:
- Somente leitura nos bancos SQLite (``mode=ro``): nunca modifica nenhum banco.
- Nunca abre, le nem baixa arquivos originais de midia no disco ou no Drive.
- Nunca apaga nem sobrescreve miniaturas existentes no cache (somente COPIA).
- Fluxo em 2 etapas: ``--mode analyze`` gera plano JSON auditavel com hash de
  integridade; ``--mode apply`` revalida origem, destino e banco atual antes de
  copiar, suportando ``--limit N`` para piloto controlado.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import ntpath
import os
import shutil
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.drive.match import extract_drive_file_id
from src.utils.exif_utils import strip_win_long_path_prefix


def _norm_rotation(value: Any) -> int:
    try:
        rot = int(value or 0) % 360
    except (TypeError, ValueError):
        return 0
    return rot if rot in (0, 90, 180, 270) else 0


def _norm_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _canon_path(path: str) -> str:
    cleaned = strip_win_long_path_prefix(str(path or ''))
    if not cleaned:
        return ''
    return ntpath.normcase(ntpath.normpath(cleaned))


def _local_thumb_key(path: str, mtime: int | str, size: int | str, rotation: int) -> str:
    rot = _norm_rotation(rotation)
    ext = os.path.splitext(path or '')[1].lower()
    renderer = '|tiff-tones-v2' if ext in ('.tif', '.tiff') else ''
    raw = f"{path}|{mtime}|{size}|rotation={rot}{renderer}"
    return hashlib.sha1(raw.encode('utf-8')).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _load_local_records(db_path: str) -> list[dict[str, Any]]:
    uri = f"file:{Path(db_path).resolve()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=10.0)
    try:
        cur = conn.cursor()
        cols = {row[1] for row in cur.execute("PRAGMA table_info(files)").fetchall()}
        has_rot = 'thumbnailRotation' in cols
        has_link = 'webContentLink' in cols
        rot_expr = "COALESCE(thumbnailRotation, 0)" if has_rot else "0"
        link_expr = "COALESCE(webContentLink, '')" if has_link else "''"
        rows = cur.execute(
            f"""
            SELECT file_id, COALESCE(name, ''), COALESCE(path, ''),
                   COALESCE(size, 0), COALESCE(modifiedTime, 0),
                   {rot_expr}, {link_expr}
            FROM files
            WHERE source = 'local' AND path IS NOT NULL AND path != ''
            """
        ).fetchall()
    finally:
        conn.close()

    records: list[dict[str, Any]] = []
    for row in rows:
        raw_path = str(row[2] or '')
        if not raw_path:
            continue
        link = str(row[6] or '')
        records.append({
            'file_id': str(row[0] or ''),
            'name': str(row[1] or '') or ntpath.basename(raw_path),
            'path': raw_path,
            'canon_path': _canon_path(raw_path),
            'size': _norm_int(row[3]),
            'modifiedTime': _norm_int(row[4]),
            'rotation': _norm_rotation(row[5]),
            'drive_id': extract_drive_file_id(link) or '',
        })
    return records


def _candidate_keys_for_record(rec: dict[str, Any]) -> list[str]:
    raw_path = strip_win_long_path_prefix(rec['path'])
    canon_path = _canon_path(raw_path)
    norm_only = ntpath.normpath(raw_path) if raw_path else ''
    mtime = str(rec['modifiedTime'])
    size = str(rec['size'])
    rot = rec['rotation']
    keys: list[str] = []
    seen: set[str] = set()
    for p in (raw_path, norm_only, canon_path):
        k = _local_thumb_key(p, mtime, size, rot)
        if k not in seen:
            seen.add(k)
            keys.append(k)
    return keys


def _find_cached_file(keys: list[str], existing_files: set[str]) -> tuple[str, str, str] | None:
    """Retorna (key, ext, filename) da primeira miniatura existente em existing_files."""
    for key in keys:
        for ext in ('png', 'jpg'):
            fname = f'{key}.{ext}'
            if fname in existing_files:
                return key, ext, fname
    return None


def _compute_plan_sha256(plan_body: dict[str, Any]) -> str:
    canonical = json.dumps(plan_body, sort_keys=True, ensure_ascii=False, separators=(',', ':'))
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


def analyze_thumbnail_cache_recovery(
    *,
    old_db: str,
    current_db: str,
    cache_dir: str,
) -> dict[str, Any]:
    """Analisa associacoes recuperaveis sem modificar nenhum banco ou arquivo."""
    old_db_abs = str(Path(old_db).resolve())
    cur_db_abs = str(Path(current_db).resolve())
    cache_path = Path(cache_dir).resolve()

    if not Path(old_db_abs).is_file():
        raise FileNotFoundError(f'Banco antigo nao encontrado: {old_db_abs}')
    if not Path(cur_db_abs).is_file():
        raise FileNotFoundError(f'Banco atual nao encontrado: {cur_db_abs}')
    if not cache_path.is_dir():
        raise FileNotFoundError(f'Diretorio de cache nao encontrado: {cache_path}')

    existing_files = {
        entry.name
        for entry in os.scandir(cache_path)
        if entry.is_file(follow_symlinks=False)
        and entry.name.lower().endswith(('.png', '.jpg'))
    }

    old_records = _load_local_records(old_db_abs)
    cur_records = _load_local_records(cur_db_abs)

    cur_by_canon: dict[str, list[dict[str, Any]]] = defaultdict(list)
    cur_by_drive: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for rec in cur_records:
        cur_by_canon[rec['canon_path']].append(rec)
        if rec['drive_id']:
            cur_by_drive[rec['drive_id']].append(rec)

    already_present: list[dict[str, Any]] = []
    case_or_sep_raw: list[dict[str, Any]] = []
    relocated_or_mtime: list[dict[str, Any]] = []
    missing_in_current: list[dict[str, Any]] = []
    ambiguous_or_conflict: list[dict[str, Any]] = []

    old_with_cache = 0
    seen_old_file_keys: set[tuple[str, str]] = set()

    for old in old_records:
        hit = _find_cached_file(_candidate_keys_for_record(old), existing_files)
        if hit is None:
            continue
        old_key, ext, old_fname = hit
        dedup_sig = (old['canon_path'], old_fname)
        if dedup_sig in seen_old_file_keys:
            continue
        seen_old_file_keys.add(dedup_sig)
        old_with_cache += 1

        cur_matches = cur_by_canon.get(old['canon_path'], [])
        if len(cur_matches) > 1:
            ambiguous_or_conflict.append({
                'group': 'ambiguous_or_conflict',
                'reason': 'multiple_current_by_canon_path',
                'old_path': old['path'],
                'old_key': old_key,
                'old_file': old_fname,
                'current_candidates': [m['file_id'] for m in cur_matches],
            })
            continue

        if len(cur_matches) == 1:
            cur = cur_matches[0]
            target_key = _local_thumb_key(
                cur['canon_path'], str(cur['modifiedTime']), str(cur['size']), cur['rotation']
            )
            target_fname = f'{target_key}.{ext}'
            # Verifica se o registro atual ja tem miniatura na chave canonica ou em qualquer chave candidata dele.
            if _find_cached_file(_candidate_keys_for_record(cur), existing_files) is not None:
                already_present.append({
                    'group': 'already_present',
                    'current_file_id': cur['file_id'],
                    'current_path': cur['path'],
                    'target_key': target_key,
                })
                continue

            if old['drive_id'] and cur['drive_id'] and old['drive_id'] != cur['drive_id']:
                ambiguous_or_conflict.append({
                    'group': 'ambiguous_or_conflict',
                    'reason': 'drive_id_mismatch',
                    'old_path': old['path'],
                    'current_file_id': cur['file_id'],
                    'current_path': cur['path'],
                    'old_drive_id': old['drive_id'],
                    'current_drive_id': cur['drive_id'],
                    'old_key': old_key,
                    'old_file': old_fname,
                    'target_key': target_key,
                })
                continue

            if old['rotation'] != cur['rotation']:
                ambiguous_or_conflict.append({
                    'group': 'ambiguous_or_conflict',
                    'reason': 'rotation_changed',
                    'old_path': old['path'],
                    'current_file_id': cur['file_id'],
                    'current_path': cur['path'],
                    'old_rotation': old['rotation'],
                    'current_rotation': cur['rotation'],
                    'old_key': old_key,
                    'old_file': old_fname,
                    'target_key': target_key,
                })
                continue

            if old['size'] != cur['size'] or old['modifiedTime'] != cur['modifiedTime']:
                relocated_or_mtime.append({
                    'group': 'relocated_or_mtime_changed',
                    'reason': 'mtime_or_size_changed',
                    'old_path': old['path'],
                    'current_file_id': cur['file_id'],
                    'current_path': cur['path'],
                    'old_size': old['size'],
                    'current_size': cur['size'],
                    'old_mtime': old['modifiedTime'],
                    'current_mtime': cur['modifiedTime'],
                    'rotation': cur['rotation'],
                    'drive_id': cur['drive_id'] or old['drive_id'],
                    'old_key': old_key,
                    'old_file': old_fname,
                    'target_key': target_key,
                    'target_file': target_fname,
                })
                continue

            src_sha256 = _sha256_file(cache_path / old_fname)
            case_or_sep_raw.append({
                'group': 'case_or_sep_only',
                'reason': 'exact_path_case_or_separator_only',
                'old_file_id': old['file_id'],
                'old_path': old['path'],
                'current_file_id': cur['file_id'],
                'current_path': cur['path'],
                'size': cur['size'],
                'modifiedTime': cur['modifiedTime'],
                'rotation': cur['rotation'],
                'drive_id': cur['drive_id'] or old['drive_id'],
                'old_key': old_key,
                'old_file': old_fname,
                'source_sha256': src_sha256,
                'target_key': target_key,
                'target_file': target_fname,
                'ext': ext,
            })
            continue

        # Nao encontrado pelo caminho normalizado -> conferir se foi realocado pelo drive_id
        if old['drive_id']:
            by_drv = cur_by_drive.get(old['drive_id'], [])
            if len(by_drv) == 1:
                cur = by_drv[0]
                target_key = _local_thumb_key(
                    cur['canon_path'], str(cur['modifiedTime']), str(cur['size']), cur['rotation']
                )
                if _find_cached_file(_candidate_keys_for_record(cur), existing_files) is not None:
                    already_present.append({
                        'group': 'already_present',
                        'current_file_id': cur['file_id'],
                        'current_path': cur['path'],
                        'target_key': target_key,
                    })
                else:
                    relocated_or_mtime.append({
                        'group': 'relocated_or_mtime_changed',
                        'reason': 'relocated_same_drive_id',
                        'old_path': old['path'],
                        'current_file_id': cur['file_id'],
                        'current_path': cur['path'],
                        'old_size': old['size'],
                        'current_size': cur['size'],
                        'old_mtime': old['modifiedTime'],
                        'current_mtime': cur['modifiedTime'],
                        'old_rotation': old['rotation'],
                        'current_rotation': cur['rotation'],
                        'drive_id': old['drive_id'],
                        'old_key': old_key,
                        'old_file': old_fname,
                        'target_key': target_key,
                        'target_file': f'{target_key}.{ext}',
                    })
                continue
            if len(by_drv) > 1:
                ambiguous_or_conflict.append({
                    'group': 'ambiguous_or_conflict',
                    'reason': 'multiple_current_by_drive_id',
                    'old_path': old['path'],
                    'drive_id': old['drive_id'],
                    'old_key': old_key,
                    'old_file': old_fname,
                    'current_candidates': [m['file_id'] for m in by_drv],
                })
                continue

        missing_in_current.append({
            'group': 'missing_in_current',
            'reason': 'not_found_in_current_db',
            'old_path': old['path'],
            'old_size': old['size'],
            'old_mtime': old['modifiedTime'],
            'rotation': old['rotation'],
            'drive_id': old['drive_id'],
            'old_key': old_key,
            'old_file': old_fname,
        })

    # Detectar colisoes de target_key dentro de case_or_sep_only
    by_target: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in case_or_sep_raw:
        by_target[item['target_key']].append(item)

    case_or_sep_only: list[dict[str, Any]] = []
    for target_key, bucket in by_target.items():
        if len(bucket) == 1:
            case_or_sep_only.append(bucket[0])
            continue
        unique_shas = {b['source_sha256'] for b in bucket}
        if len(unique_shas) == 1:
            bucket.sort(key=lambda x: (x['current_path'].casefold(), x['old_file']))
            case_or_sep_only.append(bucket[0])
        else:
            for b in bucket:
                ambiguous_or_conflict.append({
                    'group': 'ambiguous_or_conflict',
                    'reason': 'target_key_content_collision',
                    'old_path': b['old_path'],
                    'current_file_id': b['current_file_id'],
                    'current_path': b['current_path'],
                    'old_key': b['old_key'],
                    'old_file': b['old_file'],
                    'target_key': target_key,
                })

    case_or_sep_only.sort(key=lambda x: (x['current_path'].casefold(), x['target_key']))
    relocated_or_mtime.sort(key=lambda x: (x['current_path'].casefold(), x['old_key']))
    missing_in_current.sort(key=lambda x: (x['old_path'].casefold(), x['old_key']))
    ambiguous_or_conflict.sort(key=lambda x: (x.get('old_path', '').casefold(), x.get('old_key', '')))

    summary = {
        'cache_files_total': len(existing_files),
        'old_db_local_records': len(old_records),
        'current_db_local_records': len(cur_records),
        'old_records_with_cache': old_with_cache,
        'already_present': len(already_present),
        'case_or_sep_only': len(case_or_sep_only),
        'relocated_or_mtime_changed': len(relocated_or_mtime),
        'missing_in_current': len(missing_in_current),
        'ambiguous_or_conflict': len(ambiguous_or_conflict),
    }

    plan_body = {
        'version': 1,
        'old_db': old_db_abs,
        'current_db': cur_db_abs,
        'cache_dir': str(cache_path),
        'summary': summary,
        'case_or_sep_only': case_or_sep_only,
        'relocated_or_mtime_changed': relocated_or_mtime,
        'missing_in_current': missing_in_current,
        'ambiguous_or_conflict': ambiguous_or_conflict,
    }
    plan_sha256 = _compute_plan_sha256(plan_body)
    return {
        'generated_at': datetime.now(timezone.utc).isoformat(),
        'plan_sha256': plan_sha256,
        **plan_body,
    }


def _atomic_copy_no_overwrite(src: Path, dst: Path) -> bool:
    """Copia src -> dst sem nunca sobrescrever dst. Retorna False se dst ja existir."""
    if dst.exists():
        return False
    tmp = dst.parent / f'{dst.name}.recover.tmp.{os.getpid()}'
    try:
        shutil.copy2(src, tmp)
        if dst.exists():
            return False
        if sys.platform == 'win32':
            # No Windows, os.rename falha com FileExistsError se dst ja existir (atomico sem sobrescrita).
            os.rename(tmp, dst)
        else:
            os.link(tmp, dst)
            os.unlink(tmp)
        return True
    except FileExistsError:
        return False
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def apply_thumbnail_cache_recovery(
    plan: dict[str, Any],
    *,
    group: str = 'case_or_sep_only',
    limit: int = 0,
    select_keys: set[str] | None = None,
) -> dict[str, Any]:
    """Aplica copias seguras a partir de um plano congelado, sem apagar nem sobrescrever nada."""
    if group != 'case_or_sep_only':
        raise ValueError(
            f'Grupo nao autorizado para aplicacao automatica: {group!r}. '
            'Somente "case_or_sep_only" e permitido.'
        )

    expected_sha = str(plan.get('plan_sha256') or '')
    plan_body = {
        k: plan[k]
        for k in (
            'version',
            'old_db',
            'current_db',
            'cache_dir',
            'summary',
            'case_or_sep_only',
            'relocated_or_mtime_changed',
            'missing_in_current',
            'ambiguous_or_conflict',
        )
        if k in plan
    }
    actual_sha = _compute_plan_sha256(plan_body)
    if not expected_sha or expected_sha != actual_sha:
        raise ValueError('Integridade do plano falhou (plan_sha256 divergente). Gere uma nova analise.')

    cache_path = Path(plan['cache_dir']).resolve()
    cur_db_path = Path(plan['current_db']).resolve()
    if not cache_path.is_dir():
        raise FileNotFoundError(f'Diretorio de cache nao encontrado: {cache_path}')
    if not cur_db_path.is_file():
        raise FileNotFoundError(f'Banco atual nao encontrado: {cur_db_path}')

    # Releitura ao vivo do banco atual (somente leitura) para garantir que nada mudou desde a analise.
    live_cur = {rec['file_id']: rec for rec in _load_local_records(str(cur_db_path))}

    items = list(plan.get('case_or_sep_only', []))
    if select_keys:
        items = [
            it for it in items
            if it.get('target_key') in select_keys or it.get('old_key') in select_keys
        ]
    if limit and limit > 0:
        items = items[:limit]

    counts = Counter()
    details: list[dict[str, Any]] = []

    for item in items:
        fid = item['current_file_id']
        live = live_cur.get(fid)
        if live is None:
            counts['skipped_missing_in_live_db'] += 1
            details.append({'target_key': item['target_key'], 'status': 'skipped_missing_in_live_db', 'path': item['current_path']})
            continue

        if (
            live['canon_path'] != _canon_path(item['current_path'])
            or live['size'] != _norm_int(item['size'])
            or live['modifiedTime'] != _norm_int(item['modifiedTime'])
            or live['rotation'] != _norm_rotation(item['rotation'])
            or (live['drive_id'] and item.get('drive_id') and live['drive_id'] != item['drive_id'])
        ):
            counts['skipped_db_changed'] += 1
            details.append({'target_key': item['target_key'], 'status': 'skipped_db_changed', 'path': item['current_path']})
            continue

        src = cache_path / item['old_file']
        if not src.is_file() or src.stat().st_size <= 0:
            counts['skipped_source_missing'] += 1
            details.append({'target_key': item['target_key'], 'status': 'skipped_source_missing', 'old_file': item['old_file']})
            continue

        if _sha256_file(src) != item.get('source_sha256'):
            counts['skipped_source_hash_changed'] += 1
            details.append({'target_key': item['target_key'], 'status': 'skipped_source_hash_changed', 'old_file': item['old_file']})
            continue

        target_key = item['target_key']
        if (cache_path / f'{target_key}.png').exists() or (cache_path / f'{target_key}.jpg').exists():
            counts['skipped_target_exists'] += 1
            details.append({'target_key': target_key, 'status': 'skipped_target_exists', 'path': item['current_path']})
            continue

        dst = cache_path / item['target_file']
        copied = _atomic_copy_no_overwrite(src, dst)
        if not copied:
            counts['skipped_target_exists'] += 1
            details.append({'target_key': target_key, 'status': 'skipped_target_exists', 'path': item['current_path']})
            continue

        # Verificacao pos-copia: origem intacta e destino com mesmo SHA-256.
        if not src.is_file() or not dst.is_file() or _sha256_file(dst) != item['source_sha256']:
            counts['verify_failed'] += 1
            details.append({'target_key': target_key, 'status': 'verify_failed', 'path': item['current_path']})
            continue

        counts['copied'] += 1
        details.append({
            'target_key': target_key,
            'status': 'copied',
            'old_file': item['old_file'],
            'target_file': item['target_file'],
            'path': item['current_path'],
        })

    return {
        'applied_at': datetime.now(timezone.utc).isoformat(),
        'plan_sha256': expected_sha,
        'group': group,
        'selected_count': len(items),
        'counts': dict(counts),
        'details': details,
    }


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description='Analisa e recupera conservadoramente miniaturas antigas no cache proprio do VoxImago.',
    )
    parser.add_argument('--mode', choices=('analyze', 'apply'), required=True)
    parser.add_argument('--old-db', default='', help='Caminho do banco SQLite backup anterior (obrigatorio em analyze).')
    parser.add_argument('--current-db', default='data/file_index.db', help='Caminho do banco SQLite atual.')
    parser.add_argument('--cache-dir', default='assets/thumbnail_cache', help='Pasta de cache proprio de miniaturas.')
    parser.add_argument('--plan', required=True, help='Arquivo JSON do plano de recuperacao.')
    parser.add_argument('--group', default='case_or_sep_only', help='Grupo a aplicar (somente case_or_sep_only).')
    parser.add_argument('--limit', type=int, default=0, help='Limite maximo de copias em --mode apply (ex.: 5 para piloto).')
    parser.add_argument('--select-keys', default='', help='Lista separada por virgula de old_key ou target_key especificos.')
    parser.add_argument('--report', default='', help='Arquivo JSON opcional para gravar relatorio de --mode apply.')
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    plan_path = Path(args.plan)

    if args.mode == 'analyze':
        if not args.old_db:
            print('Erro: --old-db e obrigatorio no modo analyze.', file=sys.stderr)
            return 2
        plan = analyze_thumbnail_cache_recovery(
            old_db=args.old_db,
            current_db=args.current_db,
            cache_dir=args.cache_dir,
        )
        plan_path.parent.mkdir(parents=True, exist_ok=True)
        with open(plan_path, 'w', encoding='utf-8') as f:
            json.dump(plan, f, ensure_ascii=False, indent=2)
        s = plan['summary']
        print(f"[Analise concluida] Plano salvo em: {plan_path}")
        print(f"  plan_sha256                : {plan['plan_sha256']}")
        print(f"  Miniaturas no cache        : {s['cache_files_total']:,}")
        print(f"  Ja reconhecidas no atual   : {s['already_present']:,}")
        print(f"  Apenas caixa/separadores   : {s['case_or_sep_only']:,}  (candidatos seguros)")
        print(f"  Data/tamanho/pasta mudou   : {s['relocated_or_mtime_changed']:,}  (revisao separada)")
        print(f"  Ausentes no banco atual    : {s['missing_in_current']:,}  (preservados)")
        print(f"  Ambiguos/conflitos         : {s['ambiguous_or_conflict']:,}  (bloqueados)")
        return 0

    with open(plan_path, 'r', encoding='utf-8') as f:
        plan = json.load(f)
    select_keys = {k.strip() for k in args.select_keys.split(',') if k.strip()} if args.select_keys else None
    result = apply_thumbnail_cache_recovery(
        plan,
        group=args.group,
        limit=args.limit,
        select_keys=select_keys,
    )
    if args.report:
        rep_path = Path(args.report)
        rep_path.parent.mkdir(parents=True, exist_ok=True)
        with open(rep_path, 'w', encoding='utf-8') as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
    print(f"[Aplicacao concluida] selecionados={result['selected_count']} contadores={result['counts']}")
    return 1 if result['counts'].get('verify_failed', 0) > 0 else 0


if __name__ == '__main__':
    raise SystemExit(main())
