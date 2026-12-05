"""Compara inventarios completos de Raio-X (InSync e Google Drive Desktop) contra o Google Drive e entre si.

Uso:
  python scripts/compare_xray_reports.py raiox_PC1.jsonl.gz raiox_PC2.jsonl.gz [raiox_PC3.jsonl.gz ...]
  python scripts/compare_xray_reports.py --save-cloud-snapshot cloud.json.gz raiox_PC1.jsonl.gz ...
  python scripts/compare_xray_reports.py --cloud-snapshot cloud.json.gz raiox_PC1.jsonl.gz ...
"""
from __future__ import annotations

import argparse
import gzip
import json
import sys
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

from src.services.insync_suffix_repair import (
    FOLDER_MIME,
    build_drive_folder_index,
    strip_single_trailing_copy_suffix,
)
from src.services.xray_report import (
    SUPPORTED_V1_VERSION,
    SUPPORTED_V2_VERSION,
    fold,
    load_xray_report,
    norm_rel,
)
from src.utils.config_manager import ConfigManager

SHORTCUT_MIME = 'application/vnd.google-apps.shortcut'


def _under_any_prefix(parts: tuple[str, ...], prefixes: set[tuple[str, ...]]) -> bool:
    for prefix in prefixes:
        if len(parts) >= len(prefix) and parts[:len(prefix)] == prefix:
            return True
    return False


def fetch_cloud_items(bank_id: str) -> list[dict]:
    creds = Credentials.from_authorized_user_file(str(ROOT / 'config' / 'token.json'))
    if creds.expired and creds.refresh_token:
        creds.refresh(GoogleAuthRequest())
    svc = build('drive', 'v3', credentials=creds, cache_discovery=False)

    items = []
    token = None
    while True:
        kw = dict(
            q='trashed = false',
            pageSize=1000,
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
            corpora='drive',
            driveId=bank_id,
            fields='nextPageToken,incompleteSearch,files(id,name,mimeType,parents,driveId,size,md5Checksum)',
        )
        if token:
            kw['pageToken'] = token
        resp = svc.files().list(**kw).execute()
        if resp.get('incompleteSearch'):
            raise RuntimeError('Inventário da nuvem retornou incompleteSearch=True; comparação abortada.')
        items.extend(resp.get('files', []))
        token = resp.get('nextPageToken')
        if not token:
            break
    return items


def build_cloud_index(items: list[dict], bank_id: str):
    """Constrói índice da nuvem preservando ambiguidades de pasta (e descendentes) e de arquivo."""
    folder_by_path, children_by_parent = build_drive_folder_index(items, bank_id)

    # Identifica explicitamente todas as pastas homônimas na nuvem (BFS desde a raiz),
    # pois build_drive_folder_index descarta caminhos ambíguos em vez de registrá-los.
    ambiguous_cloud_folders: set[tuple[str, ...]] = {
        parts for parts, fid in folder_by_path.items() if fid is None
    }
    stack: list[tuple[str, tuple[str, ...]]] = [(bank_id, ())]
    visited_folders: set[str] = {bank_id}
    while stack:
        pid, parts = stack.pop()
        subfolders_by_name: dict[str, list[dict]] = defaultdict(list)
        for child in children_by_parent.get(pid, ()):
            if child.get('trashed') or child.get('mimeType') != FOLDER_MIME:
                continue
            subfolders_by_name[fold(child.get('name', ''))].append(child)
        for folded_name, grp in subfolders_by_name.items():
            sub_parts = parts + (folded_name,)
            if len(grp) > 1:
                ambiguous_cloud_folders.add(sub_parts)
                continue
            sfid = grp[0].get('id')
            if sfid and sfid not in visited_folders:
                visited_folders.add(sfid)
                stack.append((sfid, sub_parts))

    cloud_files_by_key: dict[tuple[tuple[str, ...], str], list[dict]] = defaultdict(list)
    cloud_counts: dict[tuple[str, ...], int] = {}
    for parts, fid in folder_by_path.items():
        if not fid or _under_any_prefix(parts, ambiguous_cloud_folders):
            continue
        files_here = [
            c for c in children_by_parent.get(fid, ())
            if c.get('mimeType') not in (FOLDER_MIME, SHORTCUT_MIME)
        ]
        cloud_counts[parts] = len(files_here)
        for c in files_here:
            cloud_files_by_key[(parts, fold(c.get('name', '')))].append(c)
    return {
        'folder_by_path': folder_by_path,
        'children_by_parent': children_by_parent,
        'ambiguous_cloud_folders': ambiguous_cloud_folders,
        'cloud_files_by_key': cloud_files_by_key,
        'cloud_counts': cloud_counts,
        'total_items': len(items),
    }


def load_cloud(snapshot_path: Path | None, save_path: Path | None) -> dict:
    cfg = ConfigManager()
    bank_id = cfg.get('production_drive_id') or ''
    if snapshot_path:
        with gzip.open(snapshot_path, 'rt', encoding='utf-8') as f:
            payload = json.load(f)
        bank_id = payload['bank_id']
        items = payload['items']
    else:
        if not bank_id:
            raise SystemExit('Configure production_drive_id antes de comparar com a nuvem.')
        print('Carregando metadados do Google Drive (somente leitura)...')
        items = fetch_cloud_items(bank_id)
        if save_path:
            with gzip.open(save_path, 'wt', encoding='utf-8') as f:
                json.dump({'bank_id': bank_id, 'items': items}, f, ensure_ascii=False)
            print(f'Snapshot da nuvem salvo em: {save_path}')
    return build_cloud_index(items, bank_id)


def analyze_report(report_path: Path, cloud: dict, *, verbose: bool = True) -> dict:
    rep = load_xray_report(report_path)
    label = rep['label']
    totals = rep['totals']
    root_path = rep['root_path']
    error_prefixes = {norm_rel(e.get('path', ''), root_path=root_path) for e in rep['errors']}
    for inc_dir in rep.get('incomplete_dirs') or ():
        error_prefixes.add(norm_rel(inc_dir, root_path=root_path))

    folder_by_path = cloud['folder_by_path']
    children_by_parent = cloud['children_by_parent']
    ambiguous_cloud_folders = cloud['ambiguous_cloud_folders']
    cloud_files_by_key = cloud['cloud_files_by_key']
    cloud_counts = cloud['cloud_counts']

    if verbose:
        print(f'\n==================== {label} ({report_path.name}) ====================')
        print(f"  PC: {rep['computer_name']} | Coleta: {rep['started_at_utc']} | Raiz: {root_path}")
        print(
            f"  Pastas: {totals.get('total_folders', 0):,} | Arquivos: {totals.get('total_files', 0):,} | "
            f"Online-only: {totals.get('online_only', 0):,} | 0 bytes: {totals.get('zero_byte_files', 0):,} | "
            f"Com (n): {totals.get('paren_files', 0):,} | Erros leitura: {len(rep['errors']):,}"
        )

    stuck_keys: set[tuple[str, str]] = set()
    cats = Counter()
    stuck_samples = []

    missing_in_pc = []
    inconclusive_missing = []
    extra_in_pc = []
    inconclusive_extra = []
    size_mismatch = []
    ambiguous_cloud_names = []
    ambiguous_local_names = []
    unique_local_files: dict[tuple[tuple[str, ...], str], dict] = {}
    ambiguous_local_keys: set[tuple[tuple[str, ...], str]] = set()

    if rep['full_inventory']:
        local_by_folder: dict[tuple[str, ...], set[str]] = defaultdict(set)
        local_files_by_key: dict[tuple[tuple[str, ...], str], list[dict]] = defaultdict(list)
        for f in rep['files']:
            parts = norm_rel(f.get('rel_folder', ''))
            fn_f = fold(f.get('name', ''))
            local_by_folder[parts].add(fn_f)
            local_files_by_key[(parts, fn_f)].append(f)

        for key, loc_list in local_files_by_key.items():
            if len(loc_list) > 1:
                ambiguous_local_keys.add(key)
                ambiguous_local_names.append((key, loc_list))
            else:
                unique_local_files[key] = loc_list[0]

        # 1) Comparação completa de TODOS os arquivos (sem escolher cloud_list[0] em ambiguidades!)
        for key, cloud_list in cloud_files_by_key.items():
            parts, _fn = key
            if len(cloud_list) > 1:
                ambiguous_cloud_names.append((key, cloud_list))
                continue
            if key in ambiguous_local_keys:
                continue
            if key not in unique_local_files:
                if _under_any_prefix(parts, error_prefixes):
                    inconclusive_missing.append((key, cloud_list[0]))
                else:
                    missing_in_pc.append((key, cloud_list[0]))
            else:
                loc = unique_local_files[key]
                csz = int(cloud_list[0].get('size') or 0)
                lsz = int(loc.get('size', -1))
                if csz > 0 and lsz != csz:
                    size_mismatch.append((key, csz, lsz, loc.get('online_only')))

        for key, loc in unique_local_files.items():
            parts, _fn = key
            if key not in cloud_files_by_key:
                if _under_any_prefix(parts, ambiguous_cloud_folders):
                    inconclusive_extra.append((key, loc))
                else:
                    extra_in_pc.append((key, loc))

        if verbose:
            print('  Comparacao COMPLETA (todos os arquivos vs Nuvem):')
            print(f'    Faltando neste PC (confirmado)         : {len(missing_in_pc):,}')
            print(f'    Inconclusivos por erro de leitura      : {len(inconclusive_missing):,}')
            print(f'    Extras neste PC (nao existem na nuvem) : {len(extra_in_pc):,}')
            print(f'    Extras em pasta ambigua na nuvem       : {len(inconclusive_extra):,}')
            print(f'    Mesmo caminho com tamanho diferente    : {len(size_mismatch):,}')
            print(f'    Ambiguos na nuvem (homonimos)          : {len(ambiguous_cloud_names):,}')
            print(f'    Ambiguos localmente (colisao normaliz.): {len(ambiguous_local_names):,}')
            for (parts, _fn), cobj in missing_in_pc[:8]:
                print(f"      [FALTA_NO_PC] {'\\'.join(parts)}\\{cobj.get('name')}")
            for (parts, _fn), loc in extra_in_pc[:8]:
                print(f"      [EXTRA_NO_PC] {loc.get('rel_folder')}\\{loc.get('name')} (size={loc.get('size')})")
            for (parts, _fn), csz, lsz, online in size_mismatch[:8]:
                print(f"      [TAMANHO_DIF] {'\\'.join(parts)}\\{_fn}: nuvem={csz}, local={lsz}, online={online}")
            for (parts, _fn), clist in ambiguous_cloud_names[:8]:
                print(f"      [AMBIGUO_NUVEM] {'\\'.join(parts)}\\{clist[0].get('name')} ({len(clist)} arquivos no Drive)")

        paren_entries = []
        for f in rep['files']:
            stripped = strip_single_trailing_copy_suffix(f.get('name', ''))
            if stripped is None:
                continue
            parts = norm_rel(f.get('rel_folder', ''))
            paren_entries.append({
                'rel_folder': f.get('rel_folder', ''),
                'parts': parts,
                'name': f.get('name', ''),
                'base_name': stripped[0],
                'size': int(f.get('size', -1)),
                'has_base_sibling': fold(stripped[0]) in local_by_folder[parts],
                'online_only': bool(f.get('online_only')),
            })
    else:
        paren_entries = [
            {
                'rel_folder': e.get('rel_folder', ''),
                'parts': norm_rel(e.get('rel_folder', '')),
                'name': e.get('name', ''),
                'base_name': e.get('base_name', ''),
                'size': int(e.get('size', -1)),
                'has_base_sibling': bool(e.get('has_base_sibling')),
                'online_only': bool(e.get('online_only')),
            }
            for e in rep['paren_files']
        ]

    for entry in paren_entries:
        parts = entry['parts']
        fname = entry['name']
        base_name = entry['base_name']
        lsz = entry['size']
        has_base_local = entry['has_base_sibling']

        pid = folder_by_path.get(parts)
        if pid is None or _under_any_prefix(parts, ambiguous_cloud_folders):
            cat = 'FOLDER_MISSING_OR_AMBIGUOUS_IN_DRIVE'
        else:
            sibs = [
                c for c in children_by_parent.get(pid, ())
                if c.get('mimeType') not in (FOLDER_MIME, SHORTCUT_MIME)
            ]
            exact = [c for c in sibs if fold(c.get('name', '')) == fold(fname)]
            base = [c for c in sibs if fold(c.get('name', '')) == fold(base_name)]
            if len(exact) > 1:
                cat = 'HOMONYM_LITERAL_PAREN_IN_DRIVE'
            elif len(exact) == 1:
                cat = 'LITERAL_PAREN_IN_DRIVE'
            elif len(base) > 1:
                cat = 'HOMONYM_COLLISION_IN_DRIVE'
            elif len(base) == 1:
                rsz = int(base[0].get('size') or 0)
                if not has_base_local and lsz == rsz:
                    cat = 'CANDIDATE_STUCK_LOCAL_SAME_SIZE'
                elif not has_base_local:
                    cat = 'DIVERGENT_STUCK_LOCAL_DIFF_SIZE'
                elif lsz == rsz:
                    cat = 'LOCAL_DUP_BOTH_EXIST_SAME_SIZE'
                else:
                    cat = 'LOCAL_EXTRA_BOTH_EXIST_DIFF_SIZE'
            else:
                cat = 'LOCAL_ORPHAN_NOT_IN_DRIVE'

        cats[cat] += 1
        if cat != 'LITERAL_PAREN_IN_DRIVE':
            stuck_keys.add((fold(entry['rel_folder']), fold(fname)))
            if len(stuck_samples) < 12:
                stuck_samples.append((cat, entry['rel_folder'], fname, lsz, has_base_local, entry['online_only']))

    local_counts = {norm_rel(k): int(v) for k, v in (rep.get('folder_file_counts') or {}).items()}
    folder_diffs = []
    inconclusive_folders = []
    for parts in sorted(set(cloud_counts) | set(local_counts)):
        cc = cloud_counts.get(parts, 0)
        lc = local_counts.get(parts, 0)
        if cc != lc:
            row = ('\\'.join(parts) or '(raiz)', cc, lc, lc - cc)
            if _under_any_prefix(parts, error_prefixes) or _under_any_prefix(parts, ambiguous_cloud_folders):
                inconclusive_folders.append(row)
            else:
                folder_diffs.append(row)

    if verbose:
        print('  Classificacao dos arquivos com (n) vs Nuvem:')
        for k, v in cats.most_common():
            print(f'    [{v:4d}] {k}')
        if stuck_samples:
            print(f'  Amostra de divergencias (n) exclusivas deste PC ({len(stuck_keys)} no total):')
            for cat, rf, fn, sz, hb, onl in stuck_samples:
                print(f'    [{cat}] {rf}\\{fn} (size={sz}, has_base={hb}, online={onl})')
        print(
            f'  Pastas com contagem diferente da nuvem: {len(folder_diffs)} '
            f'(+ {len(inconclusive_folders)} inconclusivas por erro de leitura ou pasta ambigua na nuvem)'
        )
        if ambiguous_cloud_folders:
            print(f'  Pastas homonimas/ambiguas na nuvem     : {len(ambiguous_cloud_folders)}')
        for rel, cc, lc, delta in folder_diffs[:10]:
            print(f'    {rel}: nuvem={cc}, local={lc} (delta={delta:+d})')

    return {
        'label': label,
        'full_inventory': rep['full_inventory'],
        'error_prefixes': error_prefixes,
        'ambiguous_cloud_folders': sorted(ambiguous_cloud_folders),
        'unique_local_files': unique_local_files,
        'ambiguous_local_keys': ambiguous_local_keys,
        'missing_in_pc': missing_in_pc,
        'inconclusive_missing': inconclusive_missing,
        'extra_in_pc': extra_in_pc,
        'inconclusive_extra': inconclusive_extra,
        'size_mismatch': size_mismatch,
        'ambiguous_cloud_names': ambiguous_cloud_names,
        'ambiguous_local_names': ambiguous_local_names,
        'folder_diffs': folder_diffs,
        'inconclusive_folders': inconclusive_folders,
        'stuck_keys': stuck_keys,
        'cats': dict(cats),
    }


def cross_compare_reports(a: dict, b: dict) -> dict:
    """Cruzamento direto entre dois PCs: inventário COMPLETO (quando ambos v2) + divergências (n)."""
    out = {
        'label_a': a['label'],
        'label_b': b['label'],
        'stuck_common': sorted(a['stuck_keys'] & b['stuck_keys']),
        'stuck_only_a': sorted(a['stuck_keys'] - b['stuck_keys']),
        'stuck_only_b': sorted(b['stuck_keys'] - a['stuck_keys']),
        'full_compared': bool(a['full_inventory'] and b['full_inventory']),
    }
    if not out['full_compared']:
        return out

    files_a = a['unique_local_files']
    files_b = b['unique_local_files']
    amb = a['ambiguous_local_keys'] | b['ambiguous_local_keys']
    err_a = a['error_prefixes']
    err_b = b['error_prefixes']

    keys_a = set(files_a) - amb
    keys_b = set(files_b) - amb
    common_keys = keys_a & keys_b

    only_a = []
    inconclusive_in_b = []
    for k in sorted(keys_a - keys_b):
        if _under_any_prefix(k[0], err_b):
            inconclusive_in_b.append(k)
        else:
            only_a.append(k)

    only_b = []
    inconclusive_in_a = []
    for k in sorted(keys_b - keys_a):
        if _under_any_prefix(k[0], err_a):
            inconclusive_in_a.append(k)
        else:
            only_b.append(k)

    size_diffs = []
    for k in sorted(common_keys):
        sa = int(files_a[k].get('size', -1))
        sb = int(files_b[k].get('size', -1))
        if sa != sb:
            size_diffs.append((k, sa, sb))

    out.update({
        'common_files': len(common_keys),
        'only_in_a': only_a,
        'only_in_b': only_b,
        'inconclusive_in_a': inconclusive_in_a,
        'inconclusive_in_b': inconclusive_in_b,
        'size_diffs': size_diffs,
        'ambiguous_keys': sorted(amb),
    })
    return out


def main(argv: list[str]):
    parser = argparse.ArgumentParser(description='Compara relatorios portateis de Raio-X contra o Google Drive.')
    parser.add_argument('reports', nargs='+', help='Arquivos raiox_*.jsonl.gz (ou .json)')
    parser.add_argument('--cloud-snapshot', type=Path, default=None, help='Usar snapshot .json.gz da nuvem ja salvo')
    parser.add_argument('--save-cloud-snapshot', type=Path, default=None, help='Salvar snapshot .json.gz da nuvem')
    args = parser.parse_args(argv)

    cloud = load_cloud(args.cloud_snapshot, args.save_cloud_snapshot)
    print(f"Nuvem carregada: {cloud['total_items']:,} itens ativos em {len(cloud['cloud_counts']):,} pastas.")

    summaries = [analyze_report(Path(rp), cloud, verbose=True) for rp in args.reports]

    if len(summaries) >= 2:
        print('\n==================== CRUZAMENTO DIRETO ENTRE PCs ====================')
        for i in range(len(summaries)):
            for j in range(i + 1, len(summaries)):
                cmp = cross_compare_reports(summaries[i], summaries[j])
                la, lb = cmp['label_a'], cmp['label_b']
                print(f'\n--- {la} vs {lb} ---')
                if cmp['full_compared']:
                    print(
                        f"  Inventario COMPLETO: em comum={cmp['common_files']:,} | "
                        f"so em {la}={len(cmp['only_in_a']):,} | so em {lb}={len(cmp['only_in_b']):,} | "
                        f"tamanho diferente={len(cmp['size_diffs']):,} | "
                        f"inconclusivos(A/B)={len(cmp['inconclusive_in_a']):,}/{len(cmp['inconclusive_in_b']):,} | "
                        f"ambiguos={len(cmp['ambiguous_keys']):,}"
                    )
                    for parts, fn in cmp['only_in_a'][:8]:
                        print(f"    [SO_EM_{la}] {'\\'.join(parts)}\\{fn}")
                    for parts, fn in cmp['only_in_b'][:8]:
                        print(f"    [SO_EM_{lb}] {'\\'.join(parts)}\\{fn}")
                    for (parts, fn), sa, sb in cmp['size_diffs'][:8]:
                        print(f"    [TAMANHO_DIF] {'\\'.join(parts)}\\{fn}: {la}={sa}, {lb}={sb}")
                print(
                    f"  Divergencias (n): em comum={len(cmp['stuck_common']):,} | "
                    f"so em {la}={len(cmp['stuck_only_a']):,} | so em {lb}={len(cmp['stuck_only_b']):,}"
                )


if __name__ == '__main__':
    main(sys.argv[1:])
