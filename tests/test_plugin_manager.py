"""CRX maintenance tests use isolated profiles and never start CAXA."""

from contextlib import redirect_stderr, redirect_stdout
import hashlib
from io import StringIO
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import venv
from xml.etree import ElementTree as ET

from caxa_mcp import plugin_manager as manager


class PluginManagerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="caxa-manager-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.profile = self.base / "用户 & local"
        self.profile.mkdir()
        self.bundle = self.base / "便携包"
        self.crx = self.bundle / "crx" / manager.MODULE
        self.crx.parent.mkdir(parents=True)
        self.manifest = self.bundle / "BUILD-INFO.txt"
        self.sidecar = self.crx.with_suffix(".crx.sha256")
        self.enterContext(patch.dict(os.environ, {"LOCALAPPDATA": str(self.profile), "USERPROFILE": str(self.profile)}))
        self.layout = manager._layout()
        self.layout.modules.mkdir(parents=True)
        self.host = self.enterContext(patch.object(manager, "_host_running", return_value=False))
        self.package_file = self.bundle / "caxa_mcp" / "plugin_manager.py"
        self.enterContext(patch.object(manager, "__file__", str(self.package_file)))

    def package(self, version="1.6", *, desktop=False, label=b""):
        binary = b'fixture "plugin_version":"' + version.encode("ascii") + b'"' + label
        self.crx.write_bytes(binary)
        digest = hashlib.sha256(binary).hexdigest()
        if desktop:
            self.manifest.unlink(missing_ok=True)
            self.sidecar.write_text(digest + "\n", encoding="ascii")
        else:
            self.manifest.write_text(f"Service version: 2.0.0.dev0\nCRX SHA256: {digest.upper()}\n",
                                     encoding="ascii")
        return binary

    def invoke(self, *args, code=0):
        output = StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            actual = manager.main(list(args))
        text = output.getvalue()
        self.assertEqual(actual, code, text)
        return text

    def test_verify_without_registration_never_starts_host(self):
        self.package()
        with patch("caxa_mcp.native.ensure_native_ready") as start:
            self.assertIn("尚未配置自动加载", self.invoke("verify", code=1))
            start.assert_not_called()

    def test_verify_rejects_mismatched_package_before_start(self):
        self.package()
        self.invoke("install")
        with patch("caxa_mcp.connection.local_digest", return_value="0"*64), \
                patch("caxa_mcp.native.ensure_native_ready") as start:
            self.assertIn("本机模块与当前程序不一致", self.invoke("verify", code=1))
            start.assert_not_called()

    def install_previous(self):
        self.package("1.5")
        with patch.object(manager, "TARGET_VERSION", "1.5"):
            self.invoke("install")
        return self.layout.module("1.5")

    def snapshot(self):
        return {p.relative_to(self.profile): p.read_bytes()
                for p in self.profile.rglob("*") if p.is_file()}

    def test_install_read_only_discovery_and_move_package(self):
        binary = self.package()
        self.layout.modules.rmdir()
        self.invoke("install")
        module = self.layout.module("1.6")
        self.assertEqual(module.read_bytes(), binary)
        data = self.layout.descriptor.read_bytes()
        self.assertIn(b"&amp;", data)
        xml = ET.fromstring(data)
        self.assertEqual(xml.tag, "Informations")
        self.assertEqual(xml.attrib, {"ver": "1.0"})
        self.assertEqual(xml.findtext("Identify"), manager.IDENTIFY)
        self.assertEqual(xml.findtext("FilePath"), str(module))
        self.assertEqual(xml.findtext("TemplateIDs/TemplateID"), "ID_DFT_TMPL")
        self.assertEqual(xml.findtext("Language/Lang"), "zh-CN")
        self.assertEqual(xml.findtext("PlatformVer"), "27.0")
        self.assertEqual(xml.findtext("ModuleVer"), "1.6.0.0")
        self.assertEqual(xml.findtext("AutoLoad"), "True")
        self.assertIn("title", xml.find("DisplayInfo/Default").attrib)
        before = self.snapshot()
        timestamp = self.layout.descriptor.stat().st_mtime_ns
        self.invoke("install")
        self.assertEqual(self.layout.descriptor.stat().st_mtime_ns, timestamp)
        self.bundle.rename(self.base / "移动后")
        self.host.side_effect = AssertionError("a read-only call queried the host")
        self.assertEqual(manager.managed_module(), module)
        self.assertIn("已通过磁盘完整性校验", self.invoke("check"))
        self.assertEqual(self.snapshot(), before)

    def test_upgrade_rollback_uninstall_preserve_versions_and_other_modules(self):
        unrelated = self.layout.modules / "MdlOther.info"
        unrelated.write_text("<Informations><Identify>other</Identify></Informations>", encoding="utf-8")
        previous = self.install_previous()
        previous_bytes = previous.read_bytes()
        binary = self.package(desktop=True)
        self.assertIn("其他版本", self.invoke("install", code=1))
        self.invoke("upgrade")
        current = self.layout.module("1.6")
        self.assertEqual(manager.managed_module(), current)
        self.assertEqual(current.read_bytes(), binary)
        self.assertEqual(previous.read_bytes(), previous_bytes)
        self.assertIn("保留版本 1.5 已通过校验", self.invoke("check"))

        self.crx.unlink()
        self.sidecar.unlink()
        self.invoke("rollback", "1.5")
        self.assertEqual(manager.managed_module(), previous)
        self.invoke("uninstall")
        self.assertIsNone(manager.managed_module())
        self.invoke("uninstall")
        self.assertEqual(current.read_bytes(), binary)
        self.assertEqual(previous.read_bytes(), previous_bytes)
        self.assertTrue(unrelated.exists())

    def test_bad_checksums_and_version_stop_before_any_write(self):
        self.package()
        self.sidecar.write_text(hashlib.sha256(self.crx.read_bytes()).hexdigest(), encoding="ascii")
        self.manifest.write_text("CRX SHA256: unset\n", encoding="ascii")
        self.assertIn("ASCII", self.invoke("install", code=1))
        self.manifest.write_text("CRX SHA256: " + "a" * 64 + "\n", encoding="ascii")
        self.assertIn("摘要不符", self.invoke("install", code=1))
        self.manifest.write_text("CRX SHA256: x\nCRX SHA256: y\n", encoding="ascii")
        self.assertIn("唯一", self.invoke("install", code=1))
        self.package("1.5", desktop=True)
        self.assertIn("预期版本 1.6", self.invoke("install", code=1))
        self.sidecar.unlink()
        self.assertIn("缺少文件", self.invoke("install", code=1))
        self.assertEqual(self.snapshot(), {})
        self.assertFalse(self.layout.store.exists())

    def test_repair_corrupt_or_missing_files_with_the_original_package(self):
        original = self.package(desktop=True)
        self.invoke("install")
        module = self.layout.module("1.6")
        for damaged in (b"truncated", b"", None):
            with self.subTest(damaged=damaged):
                if damaged is None:
                    module.unlink()
                else:
                    module.write_bytes(damaged)
                self.assertIsNone(manager.managed_module())
                self.invoke("check", code=1)
                self.invoke("repair")
                self.assertEqual(module.read_bytes(), original)
                self.assertEqual(manager.managed_module(), module)
        self.layout.descriptor.unlink()
        self.invoke("repair")
        self.assertEqual(manager.managed_module(), module)

    def test_same_version_different_digest_leaves_owned_files_untouched(self):
        self.package()
        self.invoke("install")
        self.package(desktop=True, label=b"different build")
        before = self.snapshot()
        for verb in ("install", "upgrade", "repair"):
            self.assertIn("不同摘要", self.invoke(verb, code=1))
        self.assertEqual(self.snapshot(), before)

    def test_foreign_descriptor_at_managed_name_cannot_be_replaced_or_removed(self):
        self.package()
        self.layout.descriptor.write_bytes(b"<Informations><Identify>other</Identify></Informations>")
        before = self.snapshot()
        for command in ("check", "install", "repair", "upgrade", "uninstall"):
            self.invoke(command, code=1)
        self.assertIsNone(manager.managed_module())
        self.assertEqual(self.snapshot(), before)

    def test_previous_store_requires_explicit_migration(self):
        self.package()
        old = manager._Layout(self.profile / "CAXA-MCP", self.layout.modules)
        self.layout.descriptor.write_bytes(manager._descriptor(old, "1.6"))
        before = self.snapshot()
        for command in ("check", "install", "repair", "upgrade", "uninstall"):
            self.assertIn("加载记录已更改", self.invoke(command, code=1))
        self.assertIsNone(manager.managed_module())
        self.assertEqual(self.snapshot(), before)

    def test_duplicate_legacy_module_record_blocks_loading_but_can_uninstall_owned_record(self):
        self.package()
        self.invoke("install")
        legacy = self.layout.modules / "MdlLegacy.info"
        xml = '<?xml version="1.0" encoding="utf-16"?><Informations><FilePath>C:\\old\\CAXANATIVECONTROL.CRX</FilePath></Informations>'
        legacy.write_text(xml, encoding="utf-16")
        before = self.snapshot()
        self.assertIsNone(manager.managed_module())
        self.assertIn("另一条 CRX 加载记录", self.invoke("check", code=1))
        self.invoke("repair", code=1)
        self.assertEqual(self.snapshot(), before)
        self.invoke("uninstall")
        self.assertEqual(legacy.read_text(encoding="utf-16"), xml)

    def test_foreign_version_directory_and_invalid_receipt_are_protected(self):
        self.package()
        module = self.layout.module("1.6")
        module.parent.mkdir(parents=True)
        module.write_bytes(b"unknown file")
        before = self.snapshot()
        self.invoke("install", code=1)
        self.invoke("repair", code=1)
        self.assertEqual(self.snapshot(), before)
        module.unlink()
        module.parent.rmdir()
        self.invoke("install")
        receipt = module.with_name(manager.RECEIPT)
        receipt.write_bytes(b"unrecognized receipt")
        before = self.snapshot()
        self.assertIsNone(manager.managed_module())
        self.invoke("repair", code=1)
        self.invoke("uninstall", code=1)
        self.assertEqual(self.snapshot(), before)

    def test_host_running_and_process_enumeration_failure_refuse_every_mutation(self):
        self.install_previous()
        self.package()
        before = self.snapshot()
        commands = [("install",), ("repair",), ("upgrade",), ("rollback", "1.4"), ("uninstall",)]
        for command in commands:
            with self.subTest(command=command):
                self.host.return_value = True
                self.assertIn("正在运行", self.invoke(*command, code=1))
        self.assertIn("已通过", self.invoke("check"))
        self.host.side_effect = OSError("process enumeration failed")
        self.assertIn("无法确认图板是否已退出", self.invoke("upgrade", code=1))
        self.assertEqual(self.snapshot(), before)

    def test_host_appearing_before_switch_preserves_previous_configuration(self):
        previous = self.install_previous()
        old_record = self.layout.descriptor.read_bytes()
        self.package()
        self.host.side_effect = [False, False, False, True]
        self.assertIn("正在运行", self.invoke("upgrade", code=1))
        self.assertEqual(self.layout.descriptor.read_bytes(), old_record)
        self.assertEqual(manager.managed_module(), previous)
        self.assertTrue(self.layout.module("1.6").exists())
        self.assertEqual(list(self.layout.modules.glob("*.tmp")), [])
        self.host.side_effect = None
        self.invoke("upgrade")
        self.assertEqual(manager.managed_module(), self.layout.module("1.6"))

    def test_commit_failure_leaves_previous_record_and_allows_retry(self):
        previous = self.install_previous()
        old_record = self.layout.descriptor.read_bytes()
        self.package()
        with patch.object(manager.os, "replace", side_effect=PermissionError("injected")):
            self.invoke("upgrade", code=1)
        self.assertEqual(self.layout.descriptor.read_bytes(), old_record)
        self.assertEqual(manager.managed_module(), previous)
        self.assertEqual(list(self.layout.modules.glob("*.tmp")), [])
        self.invoke("upgrade")
        self.assertEqual(manager.managed_module(), self.layout.module("1.6"))

    def test_mutated_record_is_detected_immediately_before_switch(self):
        self.install_previous()
        self.package()
        original = manager._publish_file

        def inject_change(*args, **kwargs):
            self.layout.descriptor.write_bytes(b"<Informations/>")
            return original(*args, **kwargs)

        with patch.object(manager, "_publish_file", side_effect=inject_change):
            self.invoke("upgrade", code=1)
        self.assertEqual(self.layout.descriptor.read_bytes(), b"<Informations/>")
        self.assertIsNone(manager.managed_module())

    def test_rollback_rejects_corrupt_target_and_path_traversal(self):
        previous = self.install_previous()
        self.package()
        self.invoke("upgrade")
        previous.write_bytes(b"corrupt")
        before = self.snapshot()
        self.assertIn("摘要不符", self.invoke("rollback", "1.5", code=1))
        self.invoke("rollback", "../1.5", code=1)
        self.assertEqual(self.snapshot(), before)

    def test_rollback_recovers_from_corrupt_active_module(self):
        previous = self.install_previous()
        self.package()
        self.invoke("upgrade")
        current = self.layout.module("1.6")
        current.write_bytes(b"corrupt")
        self.assertIsNone(manager.managed_module())
        self.invoke("rollback", "1.5")
        self.assertEqual(manager.managed_module(), previous)
        self.assertEqual(current.read_bytes(), b"corrupt")

    def test_linked_module_cannot_be_repaired_or_reported_as_managed(self):
        original = self.package()
        self.invoke("install")
        module = self.layout.module("1.6")
        outside = self.base / "other.crx"
        os.link(module, outside)
        self.assertIsNone(manager.managed_module())
        self.assertIn("链接", self.invoke("repair", code=1))
        self.assertEqual(outside.read_bytes(), original)

    def test_missing_host_profile_does_not_create_caxa_settings(self):
        self.package()
        self.layout.modules.rmdir()
        self.layout.modules.parent.rmdir()
        self.invoke("install", code=1)
        self.assertFalse(self.layout.modules.parent.exists())
        self.assertFalse(self.layout.store.exists())

    def test_cmd_entry_from_another_directory_in_temporary_package(self):
        self.package(desktop=True)
        self.package_file.parent.mkdir()
        project = Path(__file__).resolve().parents[1]
        shutil.copyfile(project / "caxa_mcp" / "plugin_manager.py", self.package_file)
        shutil.copyfile(project / "packaging" / "manage-crx.cmd", self.bundle / "manage-crx.cmd")
        venv.EnvBuilder(with_pip=False).create(self.bundle / "runtime-venv")
        # The source layout is used here to exercise a real interpreter without packaging.
        (self.bundle / "runtime-venv").rename(self.bundle / ".venv")
        before = self.snapshot()
        result = subprocess.run(
            [os.environ["COMSPEC"], "/d", "/c", r".\便携包\manage-crx.cmd", "check"],
            cwd=self.base, capture_output=True, encoding="utf-8", timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("没有受管加载记录", result.stdout)
        self.assertIn("随包 CRX 1.6 已通过摘要校验", result.stdout)
        self.assertEqual(self.snapshot(), before)
