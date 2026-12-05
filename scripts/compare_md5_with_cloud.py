"""Cruza um relatorio portatil raiox_md5_*.jsonl.gz contra o snapshot do Google Drive (por MD5 + tamanho).

Uso:
  python scripts/compare_md5_with_cloud.py --cloud-snapshot cloud_snapshot.json.gz raiox_md5_PC.jsonl.gz
"""
from __future__ import annotations

import argparse
import gzip
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.compare_xray_reports import load_cloud, norm_rel, fold


def load_md5_report(report_path: Path) -> dict:
    header = None
    summary = None
    files = []
    missing = []
    online_only = []
    changed_during_read = []
    errors = []

    with gzip.open(report_path, 'rt', encoding='utf-8-sig') as f:
        for line_no, raw in enumerate(f, start=1):
            raw = raw.strip()
            if not raw:
                continue
            obj = json.loads(raw)
            kind = obj.get('type')
            if kind == 'header':
                if header is not None:
                    raise ValueError(f'Cabecalho duplicado na linha {line_no}.')
                if obj.get('schema_version') != 1:
                    raise ValueError(f'Versao nao suportada: {obj.get("schema_version")!r}.')
                header = obj
            elif kind == 'file':
                files.append(obj)
            elif kind == 'missing':
                missing.append(obj)
            elif kind == 'online_only':
                online_only.append(obj)
            elif kind == 'changed_during_read':
                changed_during_read.append(obj)
            elif kind == 'error':
                errors.append(obj)
            elif kind == 'summary':
                if summary is not None:
                    raise ValueError(f'Resumo duplicado na linha {line_no}.')
                summary = obj

    if not header or not summary:
        raise ValueError('Relatorio MD5 incompleto: cabecalho ou resumo ausente.')
    totals = summary.get('totals') or {}
    if len(files) != totals.get('hashed'):
        raise ValueError(f'Contagem hashed inconsistente: lidos={len(files)} vs summary={totals.get("hashed")}.')
    if len(missing) != totals.get('missing'):
        raise ValueError(f'Contagem missing inconsistente: lidos={len(missing)} vs summary={totals.get("missing")}.')
    if len(online_only) != totals.get('online_only'):
        raise ValueError(f'Contagem online_only inconsistente: lidos={len(online_only)} vs summary={totals.get("online_only")}.')
    if 'changed_during_read' in totals and len(changed_during_read) != totals.get('changed_during_read'):
        raise ValueError(
            f'Contagem changed_during_read inconsistente: lidos={len(changed_during_read)} '
            f'vs summary={totals.get("changed_during_read")}.'
        )
    if len(errors) != totals.get('errors'):
        raise ValueError(f'Contagem errors inconsistente: lidos={len(errors)} vs summary={totals.get("errors")}.')

    cancelled = bool(summary.get('cancelled'))
    processed = totals.get('processed')
    listed = totals.get('listed')
    if not cancelled and processed is not None and listed is not None and processed != listed:
        raise ValueError(f'Relatorio marcado completo, mas processed={processed} != listed={listed}.')

    return {
        'header': header,
        'summary': summary,
        'cancelled': cancelled,
        'files': files,
        'missing': missing,
        'online_only': online_only,
        'changed_during_read': changed_during_read,
        'errors': errors,
    }


def classify_md5_against_cloud(report: dict, cloud: dict) -> dict:
    by_md5_size: dict[tuple[str, int], list[tuple[tuple[str, ...], dict]]] = defaultdict(list)
    cloud_without_md5 = 0
    for (parts, _), clist in cloud['cloud_files_by_key'].items():
        for c in clist:
            md5 = (c.get('md5Checksum') or '').lower()
            sz = int(c.get('size') or 0)
            if md5:
                by_md5_size[(md5, sz)].append((parts, c))
            else:
                cloud_without_md5 += 1

    same_path_match = []
    elsewhere_same_name = []
    elsewhere_renamed = []
    unmatched_preserve_investigate = []

    for rec in report['files']:
        rel = rec['rel_path']
        md5 = (rec.get('md5') or '').lower()
        sz = int(rec.get('size') or 0)
        parts_full = norm_rel(rel)
        local_folder = parts_full[:-1]
        local_name_f = parts_full[-1] if parts_full else ''

        hits = by_md5_size.get((md5, sz), [])
        if not hits:
            unmatched_preserve_investigate.append(rec)
            continue

        if any(p == local_folder and fold(c.get('name', '')) == local_name_f for p, c in hits):
            same_path_match.append((rec, hits))
        elif any(fold(c.get('name', '')) == local_name_f for _, c in hits):
            elsewhere_same_name.append((rec, hits))
        else:
            elsewhere_renamed.append((rec, hits))

    not_verified_total = (
        len(report['online_only'])
        + len(report['changed_during_read'])
        + len(report['errors'])
    )

    return {
        'cancelled': report['cancelled'],
        'cloud_without_md5': cloud_without_md5,
        'same_path_match': same_path_match,
        'elsewhere_same_name': elsewhere_same_name,
        'elsewhere_renamed': elsewhere_renamed,
        'unmatched_preserve_investigate': unmatched_preserve_investigate,
        'missing': report['missing'],
        'online_only': report['online_only'],
        'changed_during_read': report['changed_during_read'],
        'errors': report['errors'],
        'not_verified_total': not_verified_total,
    }


def main(argv: list[str]):
    parser = argparse.ArgumentParser(description='Cruza relatorio MD5 portatil contra o snapshot do Drive.')
    parser.add_argument('report', type=Path, help='Arquivo raiox_md5_*.jsonl.gz')
    parser.add_argument('--cloud-snapshot', type=Path, required=True, help='Snapshot .json.gz da nuvem')
    args = parser.parse_args(argv)

    cloud = load_cloud(args.cloud_snapshot, None)
    rep = load_md5_report(args.report)
    res = classify_md5_against_cloud(rep, cloud)

    hdr = rep['header']
    status_tag = 'PARCIAL (CANCELADO)' if res['cancelled'] else 'COMPLETO'
    matched_total = (
        len(res['same_path_match'])
        + len(res['elsewhere_same_name'])
        + len(res['elsewhere_renamed'])
    )
    print(f"=== Cruzamento MD5 vs Nuvem [{status_tag}]: {hdr.get('label')} ({hdr.get('computer_name')}) ===")
    print(f"  Raiz: {hdr.get('root_path')} | Lista: {hdr.get('list_count'):,} | Hashed: {len(rep['files']):,}")
    print(f"  Itens da nuvem sem md5Checksum no snapshot (nao comparaveis por hash): {res['cloud_without_md5']:,}")
    print(f"\n  [1] Correspondencia por MD5 + tamanho no inventario consultado : {matched_total:,}")
    print(f"        - Mesmo caminho na nuvem                                 : {len(res['same_path_match']):,}")
    print(f"        - Outra pasta (mesmo nome)                               : {len(res['elsewhere_same_name']):,}")
    print(f"        - Outra pasta / renomeado                                : {len(res['elsewhere_renamed']):,}")
    print(f"  [2] Sem correspondencia no inventario — PRESERVAR E INVESTIGAR : {len(res['unmatched_preserve_investigate']):,}")
    print(f"  [3] Nao verificado (online_only={len(res['online_only'])}, alterados={len(res['changed_during_read'])}, erros={len(res['errors'])}) : {res['not_verified_total']:,}")
    print(f"  [4] Ausentes no disco na hora do calculo                       : {len(res['missing']):,}")

    if res['unmatched_preserve_investigate']:
        by_fld = Counter(str(Path(r['rel_path']).parent) for r in res['unmatched_preserve_investigate'])
        print('\n  Pastas sem correspondencia no inventario consultado (nao excluir; investigar/preservar):')
        for fld, cnt in by_fld.most_common(15):
            print(f'    [{cnt:4d}] {fld}')
        print('  Amostra:')
        for r in res['unmatched_preserve_investigate'][:10]:
            print(f"    {r['rel_path']} (size={r['size']:,}, md5={r['md5']})")


if __name__ == '__main__':
    main(sys.argv[1:])
