"""Exercise the real reader and MCP entrypoint with an installed vendor sample when available."""

import hashlib
import json
import sys
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from caxa_mcp.caxa_controller import CAXAController


class ExbMcpTests(IsolatedAsyncioTestCase):
    async def test_vendor_sample_through_real_stdio(self):
        sample = Path(CAXAController().caxa_path).parent.parent / "Samples" / "samples02.exb"
        if find_spec("ezexb") is None or not sample.is_file():
            self.skipTest("Requires the EXB extra and installed CAXA vendor sample samples02.exb")
        original = sample.read_bytes()
        if hashlib.sha256(original).hexdigest() != "e9a6c3d134fe66747d71de8eb59e832b1f2f1461ef4b70cf4d5ff74b4bd210af":
            self.skipTest("This vendor sample differs from the qualified five-circle fixture")
        entry = Path(__file__).resolve().parents[1] / "server.py"
        with TemporaryDirectory(prefix="caxa-exb-mcp-") as directory:
            output = Path(directory) / "工程核验.exb"
            transport = StdioServerParameters(command=sys.executable, args=["-B", str(entry)])
            async with stdio_client(transport) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()

                    async def call(name, **params):
                        result = await session.call_tool(name, params)
                        self.assertFalse(result.isError, result.content)
                        return result.structuredContent or json.loads(result.content[0].text)

                    source = await call("caxa_inspect_exb", file_path=str(sample), diameter=16, layer="0层")
                    circles = source["circles"]["items"]
                    self.assertEqual(len(circles), 5)
                    args = dict(file_path=str(sample), output_path=str(output), space_id=circles[0]["space_id"],
                                centers=[c["center"][:2] for c in circles[:4]], layer="0层", old_diameter=16,
                                source_revision=source["revision"])
                    denied = await session.call_tool("caxa_prepare_exb_hole_resize", {**args, "new_diameter": 18})
                    self.assertTrue(denied.isError)
                    self.assertIn("would overlap", denied.content[0].text)
                    prepared = await call("caxa_prepare_exb_hole_resize", new_diameter=18.25, **args)
                    self.assertEqual(len(prepared["targets"]), 4)
                    self.assertEqual(Path(prepared["working_path"]).read_bytes(), original)
                    unsaved = await session.call_tool("caxa_verify_exb_hole_resize", {"edit_id": prepared["edit_id"]})
                    self.assertTrue(unsaved.isError)
                    self.assertIn("has not changed on disk", unsaved.content[0].text)
                    self.assertFalse(output.exists())
        self.assertEqual(sample.read_bytes(), original)
