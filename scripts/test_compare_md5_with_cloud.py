"""Testes unitarios para compare_md5_with_cloud.py."""
from __future__ import annotations

import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.compare_md5_with_cloud import classify_md5_against_cloud, load_md5_report


class CompareMd5WithCloudTests(unittest.TestCase):
    def _write_report(self, path: Path, lines: list[dict]):
        with gzip.open(path, 'wt', encoding='utf-8') as f:
            for obj in lines:
                f.write(json.dumps(obj, ensure_ascii=False) + '\n')

    def test_load_and_classify_matched_unmatched_and_not_verified(self):
        with tempfile.TemporaryDirectory() as td:
            rp = Path(td) / 'raiox_md5_test.jsonl.gz'
            self._write_report(rp, [
                {
                    'type': 'header', 'schema_version': 1, 'computer_name': 'PC',
                    'user_name': 'U', 'label': 'ESTUDIO', 'root_path': r'E:\Banco',
                    'list_count': 7, 'started_at_utc': '2026-12-02T18:00:00Z',
                },
                {'type': 'file', 'rel_path': r'2010\organizar\a.jpg', 'size': 100, 'mtime_utc': '2020-01-01T00:00:00Z', 'md5': 'aaa'},
                {'type': 'file', 'rel_path': r'2010\organizar\b.jpg', 'size': 200, 'mtime_utc': '2020-01-01T00:00:00Z', 'md5': 'bbb'},
                {'type': 'file', 'rel_path': r'2010\organizar\c.jpg', 'size': 300, 'mtime_utc': '2020-01-01T00:00:00Z', 'md5': 'ccc'},
                {'type': 'file', 'rel_path': r'2010\organizar\sem_match.jpg', 'size': 400, 'mtime_utc': '2020-01-01T00:00:00Z', 'md5': 'ddd'},
                {'type': 'missing', 'rel_path': r'2010\organizar\sumiu.jpg'},
                {'type': 'online_only', 'rel_path': r'2010\organizar\nuvem.jpg', 'size': 500},
                {'type': 'changed_during_read', 'rel_path': r'2010\organizar\mudou.jpg', 'size_before': 10, 'size_after': 20},
                {
                    'type': 'summary', 'cancelled': False, 'finished_at_utc': '2026-12-02T18:00:05Z', 'duration_sec': 5.0,
                    'totals': {
                        'listed': 7, 'processed': 7, 'hashed': 4, 'missing': 1,
                        'online_only': 1, 'changed_during_read': 1, 'errors': 0, 'total_bytes': 1000,
                    },
                },
            ])
            rep = load_md5_report(rp)
            self.assertFalse(rep['cancelled'])
            cloud = {
                'cloud_files_by_key': {
                    (('2010', 'organizar'), 'a.jpg'): [{'id': '1', 'name': 'a.jpg', 'size': 100, 'md5Checksum': 'aaa'}],
                    (('2010', 'israel'), 'b.jpg'): [{'id': '2', 'name': 'b.jpg', 'size': 200, 'md5Checksum': 'bbb'}],
                    (('2010', 'haiti'), 'c_renomeado.jpg'): [{'id': '3', 'name': 'c_renomeado.jpg', 'size': 300, 'md5Checksum': 'ccc'}],
                    (('2010', 'docs'), 'doc_sem_md5'): [{'id': '4', 'name': 'doc_sem_md5', 'size': 0}],
                }
            }
            res = classify_md5_against_cloud(rep, cloud)
            self.assertEqual(1, len(res['same_path_match']))
            self.assertEqual(1, len(res['elsewhere_same_name']))
            self.assertEqual(1, len(res['elsewhere_renamed']))
            self.assertEqual(1, len(res['unmatched_preserve_investigate']))
            self.assertEqual(1, len(res['missing']))
            self.assertEqual(2, res['not_verified_total'])
            self.assertEqual(1, res['cloud_without_md5'])

    def test_accepts_explicitly_cancelled_partial_report_and_flags_it(self):
        with tempfile.TemporaryDirectory() as td:
            rp = Path(td) / 'raiox_md5_PARCIAL.jsonl.gz'
            self._write_report(rp, [
                {
                    'type': 'header', 'schema_version': 1, 'computer_name': 'PC',
                    'user_name': 'U', 'label': 'ESTUDIO', 'root_path': r'E:\Banco',
                    'list_count': 10, 'started_at_utc': '2026-12-02T18:00:00Z',
                },
                {'type': 'file', 'rel_path': r'2010\organizar\a.jpg', 'size': 100, 'mtime_utc': '2020-01-01T00:00:00Z', 'md5': 'aaa'},
                {
                    'type': 'summary', 'cancelled': True, 'finished_at_utc': '2026-12-02T18:00:01Z', 'duration_sec': 1.0,
                    'totals': {
                        'listed': 10, 'processed': 1, 'hashed': 1, 'missing': 0,
                        'online_only': 0, 'changed_during_read': 0, 'errors': 0, 'total_bytes': 100,
                    },
                },
            ])
            rep = load_md5_report(rp)
            self.assertTrue(rep['cancelled'])

    def test_rejects_truncated_or_inconsistent_report(self):
        with tempfile.TemporaryDirectory() as td:
            rp = Path(td) / 'truncated.jsonl.gz'
            self._write_report(rp, [
                {
                    'type': 'header', 'schema_version': 1, 'computer_name': 'PC',
                    'user_name': 'U', 'label': 'ESTUDIO', 'root_path': r'E:\Banco',
                    'list_count': 1, 'started_at_utc': '2026-12-02T18:00:00Z',
                },
            ])
            with self.assertRaises(ValueError):
                load_md5_report(rp)


if __name__ == '__main__':
    unittest.main()
