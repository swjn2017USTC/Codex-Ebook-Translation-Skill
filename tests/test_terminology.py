"""Regression tests with invented terms and source fragments."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] /
                       'codex-ebook-translation-skill' / 'scripts'))
import terminology


PARTITION = 'philosophy/example-author/late-works'
SOURCES = [{'title': 'Synthetic test', 'url': 'https://example.org/terms',
            'supports': 'Fixture used only to test the record format'}]


def term(**changes):
    return {
        'id': 'example.alpha', 'partition': PARTITION, 'term': 'synthetic alpha',
        'language': 'en', 'kind': 'concept', 'chinese': '测试甲',
        'decision': 'project', 'scope': 'Synthetic test scope',
        'status': 'web-verified', 'sources': SOURCES, **changes,
    }


class TerminologyTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.library = self.root / 'library'
        self.partition = self.library / f'{PARTITION}.jsonl'
        self.source = self.root / 'source.json'
        self.source.write_text(json.dumps([{'text': 'We saw a synthetic alpha.'}]), encoding='utf-8')

    def merge(self, *records):
        incoming = self.root / 'candidate.jsonl'
        incoming.write_text(''.join(terminology.canonical(row) + '\n' for row in records),
                            encoding='utf-8')
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            terminology.merge(self.library, [incoming])

    def test_snapshot_cannot_overwrite_library(self):
        self.merge(term(), term(id='example.beta', term='synthetic beta'))
        before = self.partition.read_bytes()
        with self.assertRaisesRegex(ValueError, '共享库'):
            terminology.snapshot(self.library, self.source, self.partition.with_suffix('.md'), [PARTITION])
        with self.assertRaisesRegex(ValueError, '共享库'):
            terminology.snapshot(self.library, self.source, self.library / 'INDEX.md', [PARTITION])
        self.assertEqual(before, self.partition.read_bytes())

    def test_pending_title_can_be_resolved_under_same_id(self):
        unresolved = term(kind='work', chinese=None, status='pending', sources=[],
                          uses=[{'project': 'fixture', 'locator': 'unit-1'}])
        resolved = term(kind='work')
        self.merge(unresolved)
        self.merge(resolved)
        self.merge(unresolved)
        result, = terminology.rows(self.partition)
        self.assertEqual(result['id'], unresolved['id'])
        self.assertEqual(result['status'], 'web-verified')
        self.assertEqual(result['chinese'], '测试甲')
        self.assertEqual(result['uses'], unresolved['uses'])
        self.assertEqual(result['sources'], SOURCES)

    def test_verified_translation_is_protected_from_conflict(self):
        self.merge(term())
        original = self.partition.read_bytes()
        self.merge(term())
        self.assertEqual(self.partition.read_bytes(), original)
        self.merge(term(chinese='测试乙'))
        records = list(terminology.rows(self.partition))
        verified, = [row for row in records if row['status'] == 'web-verified']
        pending, = [row for row in records if row['status'] == 'pending']
        self.assertEqual(verified['chinese'], '测试甲')
        self.assertEqual(pending['conflict_with'], verified['id'])

    def test_unrelated_old_partition_is_retained_and_excluded(self):
        legacy_part = 'philosophy/other-author/early-works'
        legacy = self.library / f'{legacy_part}.jsonl'
        legacy.parent.mkdir(parents=True)
        legacy.write_bytes(b'{"old_field":"preserve"}\n')
        self.merge(term())
        self.assertEqual(legacy.read_bytes(), b'{"old_field":"preserve"}\n')
        self.assertIn('待整理分区', (self.library / 'INDEX.md').read_text(encoding='utf-8'))
        out = self.root / 'terms.md'
        with redirect_stdout(io.StringIO()):
            terminology.snapshot(self.library, self.source, out, ['philosophy/example-author'])
        self.assertIn('测试甲', out.read_text(encoding='utf-8'))
        with self.assertRaisesRegex(ValueError, 'early-works.jsonl'):
            terminology.snapshot(self.library, self.source, out, [legacy_part])

    def test_snapshot_matches_verified_direct_forms_only(self):
        def form(relation):
            return {'term': 'synthetic alpha', 'language': 'en', 'role': 'published-translation',
                    'relation': relation, 'work': 'Invented work', 'evidence': 'synthetic fixture'}
        self.merge(term(term='synthetic original', forms=[form('direct')]),
                   term(id='example.context', term='synthetic context', forms=[form('contextual')]),
                   term(id='example.attested', status='project-attested'))
        out = self.root / 'terms.md'
        with redirect_stdout(io.StringIO()):
            terminology.snapshot(self.library, self.source, out, [PARTITION])
        self.assertEqual([r['id'] for r in terminology.rows(out.with_suffix('.jsonl'))],
                         ['example.alpha'])


if __name__ == '__main__':
    unittest.main()
