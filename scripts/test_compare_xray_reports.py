"""Testes unitários do comparador de relatórios portáteis de Raio-X (scripts/compare_xray_reports.py)."""
from __future__ import annotations

import gzip
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scripts.compare_xray_reports import (
    analyze_report,
    build_cloud_index,
    cross_compare_reports,
    load_xray_report,
)
from src.services.insync_suffix_repair import FOLDER_MIME


def _write_jsonl_gz(path: Path, records: list[dict]) -> Path:
    with gzip.open(path, 'wt', encoding='utf-8') as f:
        for rec in records:
            f.write(json.dumps(rec, ensure_ascii=False) + '\n')
    return path


class CompareXrayReportsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    @staticmethod
    def _folder(fid, name, parent, drive_id='bank'):
        return {
            'id': fid, 'name': name, 'mimeType': FOLDER_MIME,
            'parents': [parent], 'driveId': drive_id, 'trashed': False,
        }

    @staticmethod
    def _file(fid, name, parent, size, drive_id='bank'):
        return {
            'id': fid, 'name': name, 'mimeType': 'image/jpeg',
            'parents': [parent], 'driveId': drive_id, 'trashed': False,
            'size': str(size), 'md5Checksum': 'a' * 32,
        }

    def test_truncated_or_inconsistent_reports_are_rejected(self):
        # 1) Apenas cabeçalho, sem resumo final -> rejeitado!
        p_trunc = _write_jsonl_gz(self.dir / 'trunc.jsonl.gz', [
            {
                'type': 'header', 'schema_version': 2, 'computer_name': 'PC1',
                'label': 'PC1', 'root_path': r'L:\Banco', 'started_at_utc': '2026-12-02T00:00:00Z',
            }
        ])
        with self.assertRaisesRegex(ValueError, 'resumo final'):
            load_xray_report(p_trunc)

        # 2) Versão não suportada -> rejeitado!
        p_ver = _write_jsonl_gz(self.dir / 'ver99.jsonl.gz', [
            {
                'type': 'header', 'schema_version': 99, 'computer_name': 'PC1',
                'label': 'PC1', 'root_path': r'L:\Banco', 'started_at_utc': '2026-12-02T00:00:00Z',
            },
            {
                'type': 'summary', 'finished_at_utc': '2026-12-02T00:01:00Z',
                'totals': {'total_folders': 0, 'total_files': 0, 'access_errors': 0, 'paren_files': 0},
            },
        ])
        with self.assertRaisesRegex(ValueError, 'não suportada'):
            load_xray_report(p_ver)

        # 3) Contagem de arquivos no resumo diverge dos registros lidos -> rejeitado!
        p_mismatch = _write_jsonl_gz(self.dir / 'mismatch.jsonl.gz', [
            {
                'type': 'header', 'schema_version': 2, 'computer_name': 'PC1',
                'label': 'PC1', 'root_path': r'L:\Banco', 'started_at_utc': '2026-12-02T00:00:00Z',
            },
            {'type': 'dir', 'rel': '', 'name': '', 'file_count': 0},
            {
                'type': 'summary', 'finished_at_utc': '2026-12-02T00:01:00Z',
                'totals': {'total_folders': 1, 'total_files': 5, 'access_errors': 0, 'paren_files': 0},
            },
        ])
        with self.assertRaisesRegex(ValueError, 'inconsistente'):
            load_xray_report(p_mismatch)

    def test_read_error_marks_affected_subtree_inconclusive_instead_of_missing(self):
        cloud = build_cloud_index([
            self._folder('f2020', '2020', 'bank'),
            self._folder('f_ok', 'OK', 'f2020'),
            self._folder('f_err', 'Erro', 'f2020'),
            self._file('a1', 'a.jpg', 'f_ok', 100),
            self._file('b1', 'b.jpg', 'f_err', 200),
            self._file('c1', 'c.jpg', 'f_ok', 300),
        ], 'bank')

        # PC leu 2020\OK (só encontrou a.jpg; c.jpg realmente falta!) mas teve erro de leitura em 2020\Erro
        p_pc = _write_jsonl_gz(self.dir / 'pc_err.jsonl.gz', [
            {
                'type': 'header', 'schema_version': 2, 'computer_name': 'PC2',
                'label': 'PC2', 'root_path': r'G:\Banco', 'started_at_utc': '2026-12-02T00:00:00Z',
            },
            {'type': 'dir', 'rel': '', 'name': '', 'file_count': 0},
            {'type': 'dir', 'rel': '2020', 'name': '2020', 'file_count': 0},
            {'type': 'file', 'rel_folder': r'2020\OK', 'name': 'a.jpg', 'size': 100, 'online_only': True},
            {'type': 'dir', 'rel': r'2020\OK', 'name': 'OK', 'file_count': 1},
            {'type': 'error', 'path': r'2020\Erro', 'error': 'Access denied'},
            {
                'type': 'summary', 'finished_at_utc': '2026-12-02T00:01:00Z',
                'totals': {'total_folders': 4, 'total_files': 1, 'access_errors': 1, 'paren_files': 0},
            },
        ])

        res = analyze_report(p_pc, cloud, verbose=False)
        # c.jpg falta de verdade em 2020\OK; b.jpg em 2020\Erro é INCONCLUSIVO (não faltando!)
        self.assertEqual([(('2020', 'ok'), 'c.jpg')], [k for k, _ in res['missing_in_pc']])
        self.assertEqual([(('2020', 'erro'), 'b.jpg')], [k for k, _ in res['inconclusive_missing']])
        self.assertEqual(1, len(res['inconclusive_folders']))

    def test_ambiguous_cloud_homonyms_flagged_without_picking_first(self):
        cloud = build_cloud_index([
            self._folder('f2020', '2020', 'bank'),
            self._file('h1', 'foto.jpg', 'f2020', 100),
            self._file('h2', 'foto.jpg', 'f2020', 250),
        ], 'bank')

        p_pc = _write_jsonl_gz(self.dir / 'pc_hom.jsonl.gz', [
            {
                'type': 'header', 'schema_version': 2, 'computer_name': 'PC1',
                'label': 'PC1', 'root_path': r'L:\Banco', 'started_at_utc': '2026-12-02T00:00:00Z',
            },
            {'type': 'dir', 'rel': '', 'name': '', 'file_count': 0},
            {'type': 'file', 'rel_folder': '2020', 'name': 'foto.jpg', 'size': 100, 'online_only': False},
            {'type': 'dir', 'rel': '2020', 'name': '2020', 'file_count': 1},
            {
                'type': 'summary', 'finished_at_utc': '2026-12-02T00:01:00Z',
                'totals': {'total_folders': 2, 'total_files': 1, 'access_errors': 0, 'paren_files': 0},
            },
        ])

        res = analyze_report(p_pc, cloud, verbose=False)
        self.assertEqual(1, len(res['ambiguous_cloud_names']))
        self.assertEqual([], res['size_mismatch'])
        self.assertEqual([], res['missing_in_pc'])

    def test_full_cross_compare_between_two_pcs_compares_all_files_sizes_and_read_errors(self):
        cloud = build_cloud_index([
            self._folder('f2020', '2020', 'bank'),
            self._folder('f_err', 'Bloq', 'f2020'),
            self._file('f1', 'comum.jpg', 'f2020', 100),
            self._file('f2', 'tamanho.jpg', 'f2020', 500),
            self._file('f3', 'so_pc1.jpg', 'f2020', 300),
            self._file('f4', 'so_pc2.jpg', 'f2020', 400),
            self._file('f5', 'ramo_erro.jpg', 'f_err', 600),
        ], 'bank')

        p_pc1 = _write_jsonl_gz(self.dir / 'pc1.jsonl.gz', [
            {
                'type': 'header', 'schema_version': 2, 'computer_name': 'PC1',
                'label': 'PC1-InSync', 'root_path': r'L:\Banco', 'started_at_utc': '2026-12-02T00:00:00Z',
            },
            {'type': 'dir', 'rel': '', 'name': '', 'file_count': 0},
            {'type': 'file', 'rel_folder': '2020', 'name': 'comum.jpg', 'size': 100, 'online_only': False},
            {'type': 'file', 'rel_folder': '2020', 'name': 'tamanho.jpg', 'size': 500, 'online_only': False},
            {'type': 'file', 'rel_folder': '2020', 'name': 'so_pc1.jpg', 'size': 300, 'online_only': False},
            {'type': 'dir', 'rel': '2020', 'name': '2020', 'file_count': 3},
            {'type': 'file', 'rel_folder': r'2020\Bloq', 'name': 'ramo_erro.jpg', 'size': 600, 'online_only': False},
            {'type': 'dir', 'rel': r'2020\Bloq', 'name': 'Bloq', 'file_count': 1},
            {
                'type': 'summary', 'finished_at_utc': '2026-12-02T00:01:00Z',
                'totals': {'total_folders': 3, 'total_files': 4, 'access_errors': 0, 'paren_files': 0},
            },
        ])

        p_pc2 = _write_jsonl_gz(self.dir / 'pc2.jsonl.gz', [
            {
                'type': 'header', 'schema_version': 2, 'computer_name': 'PC2',
                'label': 'PC2-Drive', 'root_path': r'G:\Banco', 'started_at_utc': '2026-12-02T00:00:00Z',
            },
            {'type': 'dir', 'rel': '', 'name': '', 'file_count': 0},
            {'type': 'file', 'rel_folder': '2020', 'name': 'comum.jpg', 'size': 100, 'online_only': True},
            {'type': 'file', 'rel_folder': '2020', 'name': 'tamanho.jpg', 'size': 999, 'online_only': True},
            {'type': 'file', 'rel_folder': '2020', 'name': 'so_pc2.jpg', 'size': 400, 'online_only': True},
            {'type': 'dir', 'rel': '2020', 'name': '2020', 'file_count': 3},
            {'type': 'error', 'path': r'2020\Bloq', 'error': 'Offline timeout'},
            {
                'type': 'summary', 'finished_at_utc': '2026-12-02T00:01:00Z',
                'totals': {'total_folders': 3, 'total_files': 3, 'access_errors': 1, 'paren_files': 0},
            },
        ])

        s1 = analyze_report(p_pc1, cloud, verbose=False)
        s2 = analyze_report(p_pc2, cloud, verbose=False)
        cmp = cross_compare_reports(s1, s2)

        self.assertTrue(cmp['full_compared'])
        self.assertEqual(2, cmp['common_files'])
        self.assertEqual([(('2020',), 'so_pc1.jpg')], cmp['only_in_a'])
        self.assertEqual([(('2020',), 'so_pc2.jpg')], cmp['only_in_b'])
        self.assertEqual([(('2020', 'bloq'), 'ramo_erro.jpg')], cmp['inconclusive_in_b'])
        self.assertEqual([((('2020',), 'tamanho.jpg'), 500, 999)], cmp['size_diffs'])

    def test_homonymous_cloud_folders_and_descendants_marked_inconclusive_not_extra(self):
        cloud = build_cloud_index([
            self._folder('f_fotos_1', 'Fotos', 'bank'),
            self._folder('f_fotos_2', 'fotos', 'bank'),
            self._folder('f_sub', 'Sub', 'f_fotos_1'),
            self._folder('f2020', '2020', 'bank'),
            self._file('a1', 'a.jpg', 'f_fotos_1', 100),
            self._file('b1', 'b.jpg', 'f_sub', 200),
            self._file('c1', 'c.jpg', 'f_fotos_2', 300),
            self._file('ok1', 'ok.jpg', 'f2020', 400),
        ], 'bank')

        self.assertIn(('fotos',), cloud['ambiguous_cloud_folders'])

        p_pc = _write_jsonl_gz(self.dir / 'pc_hom_dir.jsonl.gz', [
            {
                'type': 'header', 'schema_version': 2, 'computer_name': 'PC1',
                'label': 'PC1', 'root_path': r'L:\Banco', 'started_at_utc': '2026-12-02T00:00:00Z',
            },
            {'type': 'dir', 'rel': '', 'name': '', 'file_count': 0, 'incomplete': False},
            {'type': 'file', 'rel_folder': 'Fotos', 'name': 'a.jpg', 'size': 100, 'online_only': False},
            {'type': 'dir', 'rel': 'Fotos', 'name': 'Fotos', 'file_count': 1, 'incomplete': False},
            {'type': 'file', 'rel_folder': r'Fotos\Sub', 'name': 'b.jpg', 'size': 200, 'online_only': False},
            {'type': 'dir', 'rel': r'Fotos\Sub', 'name': 'Sub', 'file_count': 1, 'incomplete': False},
            {'type': 'file', 'rel_folder': '2020', 'name': 'ok.jpg', 'size': 400, 'online_only': False},
            {'type': 'file', 'rel_folder': '2020', 'name': 'extra_real.jpg', 'size': 500, 'online_only': False},
            {'type': 'dir', 'rel': '2020', 'name': '2020', 'file_count': 2, 'incomplete': False},
            {
                'type': 'summary', 'finished_at_utc': '2026-12-02T00:01:00Z',
                'totals': {'total_folders': 4, 'total_files': 4, 'access_errors': 0, 'paren_files': 0},
            },
        ])

        res = analyze_report(p_pc, cloud, verbose=False)
        self.assertEqual([('fotos',)], res['ambiguous_cloud_folders'])
        self.assertEqual([(('2020',), 'extra_real.jpg')], [k for k, _ in res['extra_in_pc']])
        self.assertEqual(
            {(('fotos',), 'a.jpg'), (('fotos', 'sub'), 'b.jpg')},
            {k for k, _ in res['inconclusive_extra']},
        )
        self.assertEqual([('2020', 1, 2, 1)], res['folder_diffs'])
        self.assertEqual(
            {'fotos', r'fotos\sub'},
            {row[0] for row in res['inconclusive_folders']},
        )

    def test_partial_read_error_after_enumerating_files_preserves_report_and_marks_branch_inconclusive(self):
        cloud = build_cloud_index([
            self._folder('f2020', '2020', 'bank'),
            self._folder('f_ok', 'OK', 'f2020'),
            self._folder('f_parcial', 'Parcial', 'f2020'),
            self._folder('f_sub', 'Sub', 'f_parcial'),
            self._file('ok1', 'ok1.jpg', 'f_ok', 100),
            self._file('ok2', 'ok_falta.jpg', 'f_ok', 150),
            self._file('p1', 'p1.jpg', 'f_parcial', 200),
            self._file('p2', 'p2_nao_lido.jpg', 'f_parcial', 250),
            self._file('s1', 'sub1.jpg', 'f_sub', 300),
        ], 'bank')

        # Caso A: coletor atualizado grava dir com incomplete=True após erro parcial em 2020\Parcial
        p_new = _write_jsonl_gz(self.dir / 'pc_partial_new.jsonl.gz', [
            {
                'type': 'header', 'schema_version': 2, 'computer_name': 'PC2',
                'label': 'PC2-New', 'root_path': r'G:\Banco', 'started_at_utc': '2026-12-02T00:00:00Z',
            },
            {'type': 'dir', 'rel': '', 'name': '', 'file_count': 0, 'incomplete': False},
            {'type': 'dir', 'rel': '2020', 'name': '2020', 'file_count': 0, 'incomplete': False},
            {'type': 'file', 'rel_folder': r'2020\OK', 'name': 'ok1.jpg', 'size': 100, 'online_only': True},
            {'type': 'dir', 'rel': r'2020\OK', 'name': 'OK', 'file_count': 1, 'incomplete': False},
            {'type': 'file', 'rel_folder': r'2020\Parcial', 'name': 'p1.jpg', 'size': 200, 'online_only': True},
            {'type': 'error', 'path': r'2020\Parcial', 'error': 'I/O timeout mid-enumeration'},
            {'type': 'dir', 'rel': r'2020\Parcial', 'name': 'Parcial', 'file_count': 1, 'incomplete': True},
            {
                'type': 'summary', 'finished_at_utc': '2026-12-02T00:01:00Z',
                'totals': {'total_folders': 4, 'total_files': 2, 'access_errors': 1, 'paren_files': 0},
            },
        ])
        res_new = analyze_report(p_new, cloud, verbose=False)
        self.assertEqual([(('2020', 'ok'), 'ok_falta.jpg')], [k for k, _ in res_new['missing_in_pc']])
        self.assertEqual(
            {(('2020', 'parcial'), 'p2_nao_lido.jpg'), (('2020', 'parcial', 'sub'), 'sub1.jpg')},
            {k for k, _ in res_new['inconclusive_missing']},
        )
        self.assertEqual([(r'2020\ok', 2, 1, -1)], res_new['folder_diffs'])
        self.assertEqual(
            {r'2020\parcial', r'2020\parcial\sub'},
            {row[0] for row in res_new['inconclusive_folders']},
        )

        # Caso B: relatório legado/simulado sem registro dir para a pasta com erro parcial ainda é aproveitado
        p_legacy = _write_jsonl_gz(self.dir / 'pc_partial_legacy.jsonl.gz', [
            {
                'type': 'header', 'schema_version': 2, 'computer_name': 'PC2',
                'label': 'PC2-Legacy', 'root_path': r'G:\Banco', 'started_at_utc': '2026-12-02T00:00:00Z',
            },
            {'type': 'dir', 'rel': '', 'name': '', 'file_count': 0},
            {'type': 'dir', 'rel': '2020', 'name': '2020', 'file_count': 0},
            {'type': 'file', 'rel_folder': r'2020\OK', 'name': 'ok1.jpg', 'size': 100, 'online_only': True},
            {'type': 'dir', 'rel': r'2020\OK', 'name': 'OK', 'file_count': 1},
            {'type': 'file', 'rel_folder': r'2020\Parcial', 'name': 'p1.jpg', 'size': 200, 'online_only': True},
            {'type': 'error', 'path': r'2020\Parcial', 'error': 'I/O timeout mid-enumeration'},
            {
                'type': 'summary', 'finished_at_utc': '2026-12-02T00:01:00Z',
                'totals': {'total_folders': 4, 'total_files': 2, 'access_errors': 1, 'paren_files': 0},
            },
        ])
        res_legacy = analyze_report(p_legacy, cloud, verbose=False)
        self.assertEqual([(('2020', 'ok'), 'ok_falta.jpg')], [k for k, _ in res_legacy['missing_in_pc']])
        self.assertEqual(
            {(('2020', 'parcial'), 'p2_nao_lido.jpg'), (('2020', 'parcial', 'sub'), 'sub1.jpg')},
            {k for k, _ in res_legacy['inconclusive_missing']},
        )

        # Caso C: arquivo em pasta sem registro dir E sem erro de leitura continua sendo rejeitado
        p_bad = _write_jsonl_gz(self.dir / 'pc_orphan_file.jsonl.gz', [
            {
                'type': 'header', 'schema_version': 2, 'computer_name': 'PC2',
                'label': 'PC2-Bad', 'root_path': r'G:\Banco', 'started_at_utc': '2026-12-02T00:00:00Z',
            },
            {'type': 'dir', 'rel': '', 'name': '', 'file_count': 0},
            {'type': 'file', 'rel_folder': r'2020\SemDir', 'name': 'x.jpg', 'size': 10, 'online_only': False},
            {
                'type': 'summary', 'finished_at_utc': '2026-12-02T00:01:00Z',
                'totals': {'total_folders': 2, 'total_files': 1, 'access_errors': 0, 'paren_files': 0},
            },
        ])
        with self.assertRaisesRegex(ValueError, 'sem registro de pasta'):
            load_xray_report(p_bad)


if __name__ == '__main__':
    unittest.main()
