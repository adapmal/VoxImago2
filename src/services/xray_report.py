"""Leitor e validador único de relatórios portáteis de Raio-X (v2 .jsonl.gz/.jsonl e v1 .json)."""
from __future__ import annotations

import gzip
import json
import unicodedata
from collections import Counter
from pathlib import Path

SUPPORTED_V2_VERSION = 2
SUPPORTED_V1_VERSION = 1


def fold(text: str) -> str:
    return unicodedata.normalize('NFC', str(text or '')).casefold()


def norm_rel(rel: str, root_path: str = '') -> tuple[str, ...]:
    raw = str(rel or '').replace('/', '\\').strip()
    if root_path:
        norm_root = str(root_path).replace('/', '\\').rstrip('\\')
        if fold(raw) == fold(norm_root):
            return ()
        if fold(raw).startswith(fold(norm_root) + '\\'):
            raw = raw[len(norm_root) + 1:]
    cleaned = raw.strip('\\')
    if not cleaned or cleaned == '.':
        return ()
    return tuple(fold(p) for p in cleaned.split('\\') if p)


def load_xray_report(report_path: Path) -> dict:
    """Valida integridade completa e lê relatórios v2 (.jsonl.gz / .jsonl) ou v1 (.json)."""
    report_path = Path(report_path)
    if not report_path.exists():
        raise FileNotFoundError(f'Relatório Raio-X não encontrado: {report_path}')

    name_low = report_path.name.lower()
    if name_low.endswith('.jsonl.gz') or name_low.endswith('.jsonl'):
        opener = gzip.open if name_low.endswith('.gz') else open
        header = None
        summary = None
        files = []
        folder_counts: dict[str, int] = {}
        incomplete_dirs: set[str] = set()
        actual_files_by_dir: Counter[str] = Counter()
        errors = []
        with opener(report_path, 'rt', encoding='utf-8-sig') as stream:
            for line_no, raw_line in enumerate(stream, 1):
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise ValueError(f'Relatório corrompido na linha {line_no}: {exc}') from exc
                if not isinstance(rec, dict):
                    raise ValueError(f'Registro inválido na linha {line_no}: esperado objeto JSON.')
                rtype = rec.get('type')
                if rtype == 'header':
                    if header is not None:
                        raise ValueError('Relatório inválido: cabeçalho duplicado.')
                    header = rec
                elif rtype == 'file':
                    if header is None:
                        raise ValueError('Relatório inválido: registro de arquivo antes do cabeçalho.')
                    files.append(rec)
                    actual_files_by_dir[rec.get('rel_folder', '')] += 1
                elif rtype == 'dir':
                    if header is None:
                        raise ValueError('Relatório inválido: registro de pasta antes do cabeçalho.')
                    rel_d = rec.get('rel', '')
                    if rel_d in folder_counts:
                        raise ValueError(f'Relatório inválido: registro de pasta duplicado para "{rel_d}".')
                    folder_counts[rel_d] = int(rec.get('file_count', 0))
                    if rec.get('incomplete'):
                        incomplete_dirs.add(rel_d)
                elif rtype == 'error':
                    errors.append(rec)
                elif rtype == 'summary':
                    if summary is not None:
                        raise ValueError('Relatório inválido: resumo final duplicado.')
                    summary = rec
                else:
                    raise ValueError(f'Tipo de registro desconhecido na linha {line_no}: {rtype!r}')

        if header is None:
            raise ValueError('Relatório incompleto: cabeçalho (header) ausente.')
        if header.get('schema_version') != SUPPORTED_V2_VERSION:
            raise ValueError(f'Versão de relatório não suportada: {header.get("schema_version")!r}.')
        if not header.get('started_at_utc') or not header.get('root_path'):
            raise ValueError('Relatório inválido: cabeçalho sem started_at_utc ou root_path.')
        if summary is None:
            raise ValueError('Relatório incompleto ou interrompido: resumo final (summary) ausente.')
        if not summary.get('finished_at_utc') or not isinstance(summary.get('totals'), dict):
            raise ValueError('Relatório inválido: resumo final sem finished_at_utc ou totals.')

        totals = summary['totals']
        required_total_keys = ('total_folders', 'total_files', 'access_errors', 'paren_files')
        for k in required_total_keys:
            if k not in totals or not isinstance(totals[k], int) or totals[k] < 0:
                raise ValueError(f'Relatório inválido: campo totals.{k} ausente ou inválido.')
        if len(files) != totals['total_files']:
            raise ValueError(
                f'Relatório inconsistente: totals.total_files={totals["total_files"]}, '
                f'mas foram lidos {len(files)} registros de arquivo.'
            )
        if len(errors) != totals['access_errors']:
            raise ValueError(
                f'Relatório inconsistente: totals.access_errors={totals["access_errors"]}, '
                f'mas foram lidos {len(errors)} registros de erro.'
            )

        root_p = header.get('root_path', '')
        err_rel_norm = {norm_rel(e.get('path', ''), root_path=root_p) for e in errors}
        for rel_d, reported_cnt in folder_counts.items():
            if actual_files_by_dir.get(rel_d, 0) != reported_cnt:
                raise ValueError(
                    f'Relatório inconsistente na pasta "{rel_d}": dir.file_count={reported_cnt}, '
                    f'mas foram lidos {actual_files_by_dir.get(rel_d, 0)} arquivo(s).'
                )
        for rel_d, actual_cnt in actual_files_by_dir.items():
            if rel_d not in folder_counts:
                if norm_rel(rel_d, root_path=root_p) in err_rel_norm:
                    folder_counts[rel_d] = actual_cnt
                    incomplete_dirs.add(rel_d)
                else:
                    raise ValueError(
                        f'Relatório inconsistente: {actual_cnt} arquivo(s) na pasta "{rel_d}" '
                        'sem registro de pasta (dir) nem erro de leitura.'
                    )
        if len(folder_counts) > totals['total_folders']:
            raise ValueError('Relatório inconsistente: mais registros de pasta do que totals.total_folders.')
        if totals['access_errors'] == 0 and len(folder_counts) != totals['total_folders']:
            raise ValueError(
                f'Relatório inconsistente: totals.total_folders={totals["total_folders"]}, '
                f'mas foram lidos {len(folder_counts)} registros de pasta (com 0 erros).'
            )

        return {
            'schema_version': SUPPORTED_V2_VERSION,
            'full_inventory': True,
            'computer_name': header.get('computer_name', ''),
            'label': header.get('label') or header.get('computer_name') or report_path.stem,
            'root_path': root_p,
            'started_at_utc': header.get('started_at_utc', ''),
            'finished_at_utc': summary.get('finished_at_utc', ''),
            'totals': totals,
            'files': files,
            'folder_file_counts': folder_counts,
            'incomplete_dirs': sorted(incomplete_dirs),
            'errors': errors,
        }

    # Formato v1 (.json)
    data = json.loads(report_path.read_text(encoding='utf-8-sig'))
    if not isinstance(data, dict):
        raise ValueError('Relatório v1 inválido: esperado objeto JSON.')
    if data.get('schema_version') != SUPPORTED_V1_VERSION:
        raise ValueError(f'Versão de relatório não suportada: {data.get("schema_version")!r}.')
    if not data.get('finished_at_utc') or not isinstance(data.get('totals'), dict):
        raise ValueError('Relatório v1 incompleto: finished_at_utc ou totals ausentes.')
    paren_files = data.get('paren_files')
    errors = data.get('errors')
    if not isinstance(paren_files, list) or not isinstance(errors, list):
        raise ValueError('Relatório v1 inválido: paren_files ou errors não são listas.')
    totals = data['totals']
    if len(paren_files) != totals.get('paren_files'):
        raise ValueError('Relatório v1 inconsistente: len(paren_files) diverge de totals.paren_files.')
    if len(errors) != totals.get('access_errors'):
        raise ValueError('Relatório v1 inconsistente: len(errors) diverge de totals.access_errors.')

    return {
        'schema_version': SUPPORTED_V1_VERSION,
        'full_inventory': False,
        'computer_name': data.get('computer_name', ''),
        'label': data.get('label') or data.get('computer_name') or report_path.stem,
        'root_path': data.get('root_path', ''),
        'started_at_utc': data.get('started_at_utc', ''),
        'finished_at_utc': data.get('finished_at_utc', ''),
        'totals': totals,
        'paren_files': paren_files,
        'folder_file_counts': data.get('folder_file_counts') or {},
        'incomplete_dirs': [],
        'errors': errors,
    }
