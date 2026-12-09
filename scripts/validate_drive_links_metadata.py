"""CLI de validacao e descoberta segura de vinculos Drive/local somente por metadados.

Uso seguro em etapas (zero abertura ou download de originais de midia):
  1) (Opcional) Indexar entradas locais ausentes da pasta (incluindo caminhos >260 chars):
     python scripts/validate_drive_links_metadata.py --mode index-folder --folder "<pasta>" --include-subfolders --dry-run
     python scripts/validate_drive_links_metadata.py --mode index-folder --folder "<pasta>" --include-subfolders
  2) Analisar (somente leitura no banco; use --discover-missing-links para propor vinculos ausentes):
     python scripts/validate_drive_links_metadata.py --mode analyze --folder "<pasta>" --include-subfolders --discover-missing-links --limit 5 --plan plano_val.json
  3) Aplicar (cria backup automatico do SQLite, revalida o Drive ao vivo e grava em transacao BEGIN IMMEDIATE):
     python scripts/validate_drive_links_metadata.py --mode apply --plan plano_val.json --limit 5
"""

from __future__ import annotations

import argparse
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import sys
import uuid

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.services.drive_link_validator import (
    OAuthTokenHttpAdapter,
    analyze_metadata_link_validations,
    apply_metadata_link_validations,
    index_local_folder_entries,
    resolve_scan_roots,
)


def _load_settings(settings_path: Path) -> dict:
    if not settings_path.is_file():
        return {}
    try:
        with open(settings_path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _resolve_drive_id(settings: dict, explicit_drive_id: str) -> str:
    if explicit_drive_id:
        return explicit_drive_id.strip()
    if settings.get('sandbox_mode'):
        return str(settings.get('sandbox_drive_id') or '0AIME28tN4AEHUk9PVA').strip()
    for key in ('production_drive_id', 'shared_drive_id', 'drive_id', 'selected_drive_id'):
        val = settings.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    drive_folders = settings.get('drive_folders') or []
    if isinstance(drive_folders, list):
        for entry in drive_folders:
            s = str(entry or '').strip()
            if s.startswith('0') and len(s) > 10:
                return s
    return '0AOB-ISqqs76_Uk9PVA'


def _create_sqlite_backup(db_path: Path, backup_dir: Path) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime('%Y%m%d_%H%M%S')
    dst = backup_dir / f'{db_path.stem}_pre_meta_validation_{ts}_{uuid.uuid4().hex[:8]}{db_path.suffix}'
    src_conn = sqlite3.connect(f'file:{db_path.resolve()}?mode=ro', uri=True, timeout=15.0)
    dst_conn = sqlite3.connect(str(dst))
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()
    return dst


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description='Indexa pasta local (MAX_PATH) e valida/descobre vinculos Drive/local somente por metadados (sem abrir originais).',
    )
    parser.add_argument('--mode', choices=('index-folder', 'analyze', 'apply'), required=True)
    parser.add_argument('--db', default='data/file_index.db', help='Caminho do banco SQLite.')
    parser.add_argument('--token', default='config/token.json', help='Caminho do token OAuth do Drive.')
    parser.add_argument('--settings', default='config/settings.json', help='Arquivo settings.json para scan_roots/drive_id.')
    parser.add_argument('--drive-id', default='', help='ID do Shared Drive esperado (opcional se em settings.json).')
    parser.add_argument('--scan-root', action='append', default=[], help='Raiz local configurada (pode repetir).')
    parser.add_argument('--folder', default='', help='Pasta local especifica a indexar/validar.')
    parser.add_argument('--include-subfolders', action='store_true', help='Incluir subpastas da pasta informada.')
    parser.add_argument('--discover-missing-links', action='store_true', help='Em analyze: descobre e propoe vinculos ausentes pela arvore do Drive.')
    parser.add_argument('--dry-run', action='store_true', help='Em index-folder: somente analisa sem alterar o banco.')
    parser.add_argument('--limit', type=int, default=0, help='Limite de itens (ex.: 5 para piloto).')
    parser.add_argument('--plan', default='', help='Arquivo JSON do plano de validacao (obrigatorio em analyze e apply).')
    parser.add_argument('--report', default='', help='Arquivo JSON opcional com resultado da operacao.')
    parser.add_argument('--no-backup', action='store_true', help='Pula backup automatico do SQLite ao gravar.')
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)

    if args.mode == 'index-folder':
        if not args.folder:
            print('Erro: --folder e obrigatorio no modo index-folder.', file=sys.stderr)
            return 2
        target_db = Path(args.db).resolve()
        if not args.dry_run and not args.no_backup:
            bkp = _create_sqlite_backup(target_db, target_db.parent / 'backups')
            print(f'[Backup SQLite] {bkp}', flush=True)

        res = index_local_folder_entries(
            db_name=str(target_db),
            folder_path=args.folder,
            include_subfolders=bool(args.include_subfolders),
            dry_run=bool(args.dry_run),
        )
        if args.report:
            rep_path = Path(args.report)
            rep_path.parent.mkdir(parents=True, exist_ok=True)
            with open(rep_path, 'w', encoding='utf-8') as f:
                json.dump(res, f, ensure_ascii=False, indent=2)
        tag = 'Dry-run index-folder' if args.dry_run else 'Index-folder concluido'
        print(
            f"[{tag}] disco(pastas={res['disk_folders']:,}, arquivos={res['disk_files']:,}, >260chars={res['long_path_entries']:,}) "
            f"ja_no_banco={res['already_in_db']:,} novos(pastas={res['new_folders']:,}, arquivos={res['new_files']:,}) "
            f"inseridos(pastas={res['inserted_folders']:,}, arquivos={res['inserted_files']:,}) "
            f"erros_de_leitura={res['read_errors']:,}"
        )
        return 1 if res['read_errors'] else 0

    if not args.plan:
        print('Erro: --plan e obrigatorio nos modos analyze e apply.', file=sys.stderr)
        return 2
    plan_path = Path(args.plan)

    if args.mode == 'analyze':
        settings = _load_settings(Path(args.settings))
        roots = resolve_scan_roots(settings=settings, cli_roots=args.scan_root or None)
        if not roots:
            print('Erro: nenhuma raiz local (scan_root) configurada em settings.json ou --scan-root.', file=sys.stderr)
            return 2
        expected_drive_id = _resolve_drive_id(settings, args.drive_id)
        token_path = Path(args.token)
        if not token_path.is_file():
            print(f'Erro: token OAuth nao encontrado: {token_path}', file=sys.stderr)
            return 2

        adapter = OAuthTokenHttpAdapter(str(token_path))

        def on_progress(idx: int, total: int, name: str) -> None:
            if idx == 1 or idx % 25 == 0 or idx == total:
                print(f'  [{idx:,}/{total:,}] {name}', flush=True)

        plan = analyze_metadata_link_validations(
            db_name=args.db,
            adapter=adapter,
            scan_roots=roots,
            expected_drive_id=expected_drive_id or None,
            folder_path=args.folder or None,
            include_subfolders=bool(args.include_subfolders),
            limit=int(args.limit or 0),
            discover_missing_links=bool(args.discover_missing_links),
            progress_callback=on_progress,
        )
        plan_path.parent.mkdir(parents=True, exist_ok=True)
        with open(plan_path, 'w', encoding='utf-8') as f:
            json.dump(plan, f, ensure_ascii=False, indent=2)

        s = plan['summary']
        print(f'[Analise concluida] Plano salvo em: {plan_path}')
        print(f"  plan_sha256                   : {plan['plan_sha256']}")
        print(f"  Consultados                   : {s['scanned_candidates']:,}")
        print(f"  Ja validados                  : {s['already_validated']:,}")
        print(f"  Aprovados (trusted_metadata)  : {s['eligible_trusted_metadata']:,} "
              f"(existentes={s.get('eligible_validate_existing', 0):,}, "
              f"vincular+validar={s.get('eligible_link_and_validate', 0):,}, "
              f"candidatos_restaurados={s.get('eligible_restored_candidate', 0):,}, "
              f"com_miniatura_drive={s['eligible_with_drive_thumbnail']:,})")
        print(f"  Bloqueados                    : {s['blocked']:,}")
        for reason, cnt in sorted((s.get('blocked_by_reason') or {}).items()):
            print(f'    - {reason}: {cnt:,}')
        return 0

    with open(plan_path, 'r', encoding='utf-8') as f:
        plan = json.load(f)

    token_path = Path(args.token)
    if not token_path.is_file():
        print(f'Erro: token OAuth obrigatorio para revalidar o Drive antes de aplicar: {token_path}', file=sys.stderr)
        return 2
    adapter = OAuthTokenHttpAdapter(str(token_path))

    target_db = Path(args.db if args.db != 'data/file_index.db' else plan.get('db_name', args.db)).resolve()
    if not args.no_backup:
        bkp = _create_sqlite_backup(target_db, target_db.parent / 'backups')
        print(f'[Backup SQLite] {bkp}', flush=True)

    def on_apply_progress(idx: int, total: int, name: str) -> None:
        if idx == 1 or idx % 25 == 0 or idx == total:
            print(f'  [Revalidando {idx:,}/{total:,}] {name}', flush=True)

    result = apply_metadata_link_validations(
        plan,
        adapter=adapter,
        db_name=str(target_db),
        limit=int(args.limit or 0),
        verify_plan_sha=True,
        progress_callback=on_apply_progress,
    )
    if args.report:
        rep_path = Path(args.report)
        rep_path.parent.mkdir(parents=True, exist_ok=True)
        with open(rep_path, 'w', encoding='utf-8') as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
    print(
        f"[Aplicacao concluida] selecionados={result['selected_count']} "
        f"validados={result['counts'].get('validated', 0)} "
        f"(novos_vinculos={result.get('linked_count', 0)}, existentes={result.get('validated_existing_count', 0)}) "
        f"pulados={result.get('skipped_total', 0)} "
        f"contadores={result['counts']}"
    )
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
