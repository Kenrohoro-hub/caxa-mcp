import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from caxa_mcp import design, part_series as series, title_excel


def examples():
    return [dict(name=k, data=[series._PREFIX+cols, row.copy()]) for k, (_,cols,_,row) in series._TABLES.items()]


class SeriesTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.book = self.root/'出图.xlsx'
        self.book.write_bytes(b'input')
        self.dest = self.root/'完成'
        self.tabs = examples()
        tabs = patch.object(title_excel, '_read_tabs', return_value=self.tabs)
        tabs.start()
        self.addCleanup(tabs.stop)

    def run_series(self, key=None, **kw):
        return series.caxa_generate_part_series(str(self.book), str(self.dest), preview_id=key, **kw)

    def test_schema_and_profile_sizes(self):
        r = self.run_series()
        self.assertEqual([x['entity_count'] for x in r['drawings']], [10,15,16])
        self.assertFalse(self.dest.exists())
        self.assertEqual(r['drawings'][2]['params']['steps'][1], {'d':45, 'l':60})
        for bad in ['../bad','abc.exb', 'AUX', '', 'ABC ', 'D:evil', 17]:
            self.tabs[0]['data'][1][0] = bad
            with self.subTest(name=bad), self.assertRaises(ValueError):
                self.run_series()
        self.tabs[0]['data'][1][0] = 'pl-001'
        with self.assertRaisesRegex(ValueError, 'unique'):
            self.run_series()

    def test_bad_rows_reject_entire_plan(self):
        for index, column, value in [(0, 7, 2.5), (0, 3, '=1+2'), (1, 1, False), (1, 6, 40), (2, 3, '20×40;')]:
            tabs = examples()
            tabs[index]['data'][1][column] = value
            with self.subTest(value=value), self.assertRaisesRegex(ValueError,'row 2'):
                list(series._rows(tabs, True))
        with self.assertRaises(ValueError):
            list(series._rows([], True))
        tabs = examples()[:1]
        tabs[0]['data'][0].reverse()
        with self.assertRaisesRegex(ValueError, 'headers'):
            list(series._rows(tabs, True))
        tabs = examples()[:1]
        tabs[0]['data'] += [[str(i), *tabs[0]['data'][1][1:]] for i in range(32)]
        with self.assertRaisesRegex(ValueError, 'unique'):
            list(series._rows(tabs, True))

    def test_copy_is_atomic_and_existing_directory_refused(self):
        key = self.run_series()['preview_id']
        with patch.object(series.draw, '_draw_verified', return_value=({'request_id':'ok'}, b'verified')) as writer:
            r = self.run_series(key)
        self.assertEqual(writer.call_count, 3)
        self.assertTrue(r['published'])
        self.assertEqual(len(list(self.dest.glob('*.exb'))), 3)
        self.assertEqual(len(json.loads((self.dest/'changes.json').read_text('utf8'))['drawings']), 3)
        self.assertEqual(self.book.read_bytes(), b'input')
        with self.assertRaises(FileExistsError):
            self.run_series(key)

    def test_unknown_second_receipt_stops_without_partial_or_retry(self):
        key = self.run_series()['preview_id']
        unknown = design._ReceiptError({'state':'outcome_unknown', 'request_id':'original'},'draw_copy')
        with patch.object(series.draw, '_draw_verified', side_effect=[({}, b'one'), unknown]) as writer:
            r = self.run_series(key)
        self.assertEqual(writer.call_count, 2)
        self.assertFalse(r['published'])
        self.assertEqual(r['request_id'],'original')
        self.assertEqual(set(self.root.iterdir()), {self.book})

    def test_revision_binding_before_and_during_write(self):
        key = self.run_series()['preview_id']
        self.book.write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError, 'Preview again'):
            self.run_series(key)
        self.book.write_bytes(b'input')
        def change(*args):
            self.book.write_bytes(b'edited')
            return {}, b'new'
        with patch.object(series.draw, '_draw_verified', side_effect=change):
            r = self.run_series(key)
        self.assertFalse(r['published'])
        self.assertFalse(self.dest.exists())

    def test_template_binding_and_copy_verification(self):
        base = self.root/'母版.exb'
        base.write_bytes(b'old')
        before = dict(paper_count=1, space_name='model', callouts_truncated=False, title=None,frame=None)
        with patch.object(design, '_request',return_value=(before,None)):
            key=self.run_series(template_path=str(base))['preview_id']
            base.write_bytes(b'other')
            with self.assertRaisesRegex(ValueError, 'Preview again'):
                self.run_series(key, template_path=str(base))
            base.write_bytes(b'old')
            with patch.object(series.draw, '_draw_verified',return_value=({},b'ok')) as writer:
                self.assertTrue(self.run_series(key,template_path=str(base))['published'])
                self.assertTrue(all(c.args[0]==b'old' and c.args[3].startswith('COPY\n') for c in writer.call_args_list))
