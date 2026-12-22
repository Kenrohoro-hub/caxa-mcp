from importlib.util import find_spec
import json
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase, skipUnless

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from caxa_mcp import requirements as req
from caxa_mcp.caxa_controller import CAXAController


def record(i, text, path=(), block='*Anony1'):
    return dict(raw_text=text, entity_id=i, insert_path=list(path), block_name=block)


class RequirementsTests(TestCase):
    def test_only_headings_and_their_own_two_text_insert(self):
        rows = [record(1, '参照装配图的技术要求'), record(2, '技 术 要 求：倒钝锐边'),
                record(3, '技术要求'), record(4, '未注公差'), record(5, '技术要求', (1, 2)),
                record(6, '1.去毛刺。', (1, 2)), record(7, '其他文字', (4, 2)),
                record(8, '技术要求', (5,), '*TITLE1'), record(9, 'A', (5,), '*TITLE1')]
        req._classify(rows)
        self.assertEqual([r['kind'] for r in rows], ['ordinary', 'inline_requirements', 'heading',
                         'ordinary', 'heading', 'block_body_candidate', 'ordinary', 'heading', 'ordinary'])
        self.assertEqual(rows[1]['text'], '倒钝锐边')
        self.assertEqual(rows[5]['heading_id'], 5)

    def test_no_guess_with_multiple_texts_or_uncertain_coordinates(self):
        rows = [record(i, s, (4,)) for i, s in enumerate(('技术要求', '1.说明', '其他文字'))]
        req._classify(rows)
        self.assertNotIn('body_id', rows[0])
        self.assertEqual(req._position((1, 2, 3), (0, 1, 0, 0, -1, 0, 0, 0, 0, 0, 1, 0, 10, 20, 0, 1)), [8, 21, 3])
        self.assertIsNone(req._position((1, 2, 3), (0,)*16))

    def test_scope_guards(self):
        with self.assertRaises(ValueError):
            req.caxa_read_technical_requirements('relative.exb')
        for kw in ({'offset': 1}, {'limit': 201}, {'contains': ' '}, {'space_name': 'Page'}):
            with self.assertRaises(ValueError):
                req.caxa_read_technical_requirements(str(Path(__file__).parent), **kw)


class RequirementsStdioTests(IsolatedAsyncioTestCase):
    @skipUnless(find_spec('ezexb'), 'requires EXB reader')
    async def test_visible_direct_block_unused_definitions_and_revision(self):
        source = Path(CAXAController().caxa_path).parent.parent / 'Samples' / 'S00-000'
        if not (source / 'HM-00-0001.exb').is_file():
            self.skipTest('requires vendor S00-000 drawings')
        with TemporaryDirectory() as tmp:
            folder = Path(tmp) / '技术 要求'
            folder.mkdir()
            for name in ('HM-00', 'HM-00-0001', 'HM-00-0004'):
                shutil.copyfile(source / (name + '.exb'), folder / (name + '.exb'))
            (folder / '不可解析.exb').write_bytes(b'bad')
            originals = {p: p.read_bytes() for p in folder.iterdir()}
            entry = Path(__file__).resolve().parents[1] / 'server.py'
            server = StdioServerParameters(command=sys.executable, args=['-B', '-u', str(entry)], cwd=tmp)
            async with stdio_client(server) as streams, ClientSession(*streams) as session:
                await session.initialize()
                async def read(path, **kw):
                    response = await session.call_tool('caxa_read_technical_requirements', dict(path=str(path), **kw))
                    self.assertFalse(response.isError, response.content[0].text[:500])
                    return response.structuredContent or json.loads(response.content[0].text)
                r = await read(folder, limit=1)
                self.assertEqual(r['state'], 'requirements_partial')
                self.assertEqual(r['counts'], {'heading': 1, 'block_body_candidate': 1, 'inline_requirements': 1})
                self.assertEqual(sum(f['state']=='unreadable' for f in r['files']), 1)
                page = await read(folder, offset=1, revision=r['revision'])
                records = {i['kind']: i for i in r['texts']['items'] + page['texts']['items']}
                self.assertEqual(records['block_body_candidate']['insert_path'], [51])
                self.assertAlmostEqual(records['block_body_candidate']['position'][0], -7.17547348, places=6)
                self.assertIn('去除毛刺', records['inline_requirements']['text'])
                self.assertNotIn('HM-00.exb', [i['file'] for i in records.values()])
                ordinary = await read(folder/'HM-00.exb', include_other_text=True, contains='功率')
                self.assertEqual(ordinary['counts'], {'ordinary': 1})
                self.assertFalse(ordinary['association_verified'])
                self.assertEqual(originals, {p: p.read_bytes() for p in folder.iterdir()})
                with self.assertRaisesRegex(ValueError, 'changed'):
                    req.caxa_read_technical_requirements(str(folder), contains='毛刺', revision=r['revision'])
