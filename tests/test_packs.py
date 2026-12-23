"""Offline tests with synthetic headers only. No actual library is loaded."""

import asyncio
import hashlib
import io
import shutil
import tomllib
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from support import load_plugin_module

m = load_plugin_module("external_packs")
files = load_plugin_module("pack_files")
LINUX = m.HostPlatform("linux", "x86_64", ".so")


def fake_library(version="1.82.0"):
    data = bytearray(64)
    data[:6] = b"\x7fELF\x02\x01"
    data[16:20] = b"\x03\x00\x3e\x00"
    return bytes(data) + f"rustc version {version} (test)".encode()


def archive(entries):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as zf:
        for key, value in entries.items():
            zf.writestr(key, value)
    return data.getvalue()


class Packs(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path.cwd() / f".packs-{uuid4().hex}"
        self.root.mkdir()
        self.addCleanup(shutil.rmtree, self.root)
        self.p = m.ExternalPackManager(
            self.root, self.root / "home", host_rustc="1.82.0"
        )
        self.p.host = LINUX
        self.libs = self.p.libraries_dir
        self.libs.mkdir(parents=True)
        self.probe = self.enterContext(patch.object(m, "probe_library", AsyncMock()))

    async def test_real_child_requires_registration_and_clean_exit(self):
        # 真正创建子进程，用纯 Python 注册表替身模拟本体；不加载第三方原生代码。
        module = self.root / "meme_generator.py"
        spec = SimpleNamespace(origin=str(module))
        cases = [
            (
                "from types import SimpleNamespace as NS\ndef get_memes():return [NS(info=NS(key='ok',params=True))]",
                None,
            ),
            ("def get_memes():return []", RuntimeError),
            ("raise SystemExit(0)", RuntimeError),
            ("import os;os._exit(17)", RuntimeError),
            ("import time;time.sleep(30)", TimeoutError),
        ]
        with patch.object(files.importlib.util, "find_spec", return_value=spec):
            for source, error in cases:
                with self.subTest(source=source):
                    module.write_text(source, encoding="utf-8")
                    call = files.probe_library(
                        self.root,
                        "demo.so",
                        b"fixture",
                        0.2 if error is TimeoutError else 5,
                    )
                    if error:
                        with self.assertRaises(error):
                            await call
                    else:
                        await call
                    self.assertFalse(list(self.root.glob(".probe-*")))

    def test_repo(self):
        for value in (
            "https://github.com/Owner/repo.git",
            "Owner/repo",
            "https://proxy.example/https://github.com/Owner/repo/releases",
        ):
            self.assertEqual(m.parse_github_repo(value), ("Owner", "repo"))
        for value in (
            "foo/..",
            "a//b",
            "a/b/../c",
            "https://evil/?q=https://github.com/foo/bar",
            "a/b#c",
            "../a",
            "github.com.evil/a/b",
            "/foo/bar",
            42,
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                m.parse_github_repo(value)

    def test_selection(self):
        assets = [
            m.ReleaseAsset(name, "")
            for name in [
                "x86_64-darwin.zip",
                "x86_64-linux-1.82.01.so",
                "x86_64-linux-1.82.0.zip",
                "arm64-linux.zip",
            ]
        ]
        self.assertEqual(
            m.rank_library_assets(assets, LINUX, host_rustc="1.82.0")[0], assets[2]
        )
        self.assertFalse(
            m.rank_library_assets(assets, m.HostPlatform("windows", "x86_64", ".dll"))
        )
        self.assertFalse(m.matches_binary(fake_library(), ".so", "aarch64"))
        self.assertFalse(m.matches_binary(fake_library(), ".dll", "x86_64"))

    def test_no_version_guess(self):
        self.assertIsNone(m.detect_binary_rustc_version(fake_library("1.82.0-nightly")))
        self.assertIsNone(
            m.detect_binary_rustc_version(fake_library() + fake_library("1.83.0"))
        )
        with patch.object(m.importlib.util, "find_spec", return_value=None):
            self.assertIsNone(m.detect_local_meme_generator_rustc())

    def test_safe_extraction(self):
        self.assertEqual(files.MAX_DOWNLOAD, 1024**3)
        self.assertEqual(files._MAX_TOTAL, 2 * 1024**3)
        self.assertEqual(files._MAX_ENTRIES, 50000)
        data = archive(
            {
                "a/resources/images/ok.png": b"img",
                "a/resources/images/../../out": b"bad",
                "../resources/images/bad": b"bad",
                "fonts/C:bad": b"bad",
                "fonts/NUL": b"bad",
                "fonts/test.ttf": b"font",
                "../x.so": b"bad",
            }
        )
        self.assertEqual(
            m._extract_resources_from_archive(data, "source.zip", self.p.resources_dir),
            2,
        )
        self.assertFalse(list(files.library_candidates(data, "source.zip", ".so")))
        with patch.object(files, "_MAX_TOTAL", 1), self.assertRaises(ValueError):
            m._extract_resources_from_archive(data, "source.zip", self.p.resources_dir)

    async def test_mixed_archive_filters_before_rejecting_ambiguity(self):
        arm = bytearray(fake_library())
        arm[18:20] = (183).to_bytes(2, "little")
        asset = m.ReleaseAsset("linux.zip", "")
        entries = {
            "aarch64/a.so": arm,
            "old/b.so": fake_library("1.90.0"),
            "amd64/c.so": fake_library(),
        }
        self.p._download_bytes = AsyncMock(return_value=archive(entries))
        self.assertEqual(
            await self.p._download_library_asset("one", "test", asset),
            ("c.so", fake_library()),
        )
        self.p._download_bytes.return_value = archive(
            {**entries, "amd64/d.so": fake_library()}
        )
        with self.assertRaisesRegex(ValueError, "多个匹配"):
            await self.p._download_library_asset("one", "test", asset)

    def test_config(self):
        cfg = self.p.meme_home / "config.toml"
        cfg.write_text("[meme]\nload_external_memes = false # keep\n[foo]\nvalue=2\n")
        self.assertTrue(m.ensure_config_toml(self.p.meme_home))
        self.assertFalse(m.ensure_config_toml(self.p.meme_home))
        self.assertIn("# keep", cfg.read_text())
        self.assertEqual(tomllib.loads(cfg.read_text())["foo"]["value"], 2)
        cfg.write_text("invalid =")
        with self.assertRaises(ValueError):
            m.ensure_config_toml(self.p.meme_home)
        self.assertEqual(cfg.read_text(), "invalid =")

    async def test_builtins_skip_external_files_even_with_bad_repo_config(self):
        (self.libs / "other.so").write_bytes(b"inactive")
        (self.libs / "other.so.pending").write_bytes(b"unused")
        self.p.host_rustc = None
        with patch.object(m, "detect_local_meme_generator_rustc") as detect:
            self.assertEqual(await self.p.sync_all([]), [])
            for invalid in ("one/repo", [None], [""]):
                self.assertEqual((await self.p.sync_all(invalid))[0].status, "failed")
            detect.assert_not_called()
        self.probe.assert_not_awaited()
        self.assertEqual((self.libs / "other.so").read_bytes(), b"inactive")
        self.assertTrue((self.libs / "other.so.pending").exists())

    async def test_only_enabled_libraries_are_probed_or_quarantined(self):
        m.ensure_config_toml(self.p.meme_home)
        current = self.libs / "current.so"
        current.write_bytes(fake_library())
        (self.libs / "bad.so").write_bytes(fake_library("1.90.0"))
        (self.libs / "unknown.dll").write_bytes(b"bad")
        await self.p.sync_all([])
        self.assertEqual(list(self.libs.iterdir()), [current])
        self.probe.assert_awaited_once()
        self.probe.side_effect = RuntimeError("no registration")
        with (
            patch.object(m.os, "replace", side_effect=PermissionError),
            self.assertRaises(PermissionError),
        ):
            await self.p.sync_all([])
        await self.p.sync_all([])
        self.assertFalse(current.exists())

    async def test_invalid_list_does_not_uninstall_a_working_pack(self):
        m.ensure_config_toml(self.p.meme_home)
        target = self.libs / "a.so"
        target.write_bytes(fake_library())
        self.p.save_state({"one/test": {"library_file": target.name, "version": "v1"}})
        for invalid in ("one/test", [""], [None]):
            result = await self.p.sync_all(invalid)
            self.assertEqual(result[0].status, "failed")
            self.assertTrue(target.exists())
            self.assertIn("one/test", self.p.load_state())
        self.assertEqual(self.probe.await_count, 3)

    async def test_changed_digest_rejected_before_native_probe(self):
        m.ensure_config_toml(self.p.meme_home)
        target = self.libs / "a.so"
        target.write_bytes(fake_library() + b"changed")
        self.p.save_state(
            {
                "one/test": {
                    "library_file": target.name,
                    "sha256": hashlib.sha256(fake_library()).hexdigest(),
                }
            }
        )
        result = await self.p.sync_all(["one/test"], check_updates=False)
        self.assertEqual(result[0].status, "failed")
        self.probe.assert_not_awaited()
        self.assertFalse(target.exists())

    async def test_pending_update_is_checked_before_replacing_working_library(self):
        old, new = fake_library(), fake_library() + b"new"
        target = self.libs / "a.so"
        pending = self.libs / "a.so.pending"
        target.write_bytes(old)
        for succeeds in (False, True):
            pending.write_bytes(new)
            self.p.save_state(
                {
                    "one/test": {
                        "library_file": "a.so",
                        "version": "v2",
                        "sha256": hashlib.sha256(old).hexdigest(),
                        "pending_sha256": hashlib.sha256(new).hexdigest(),
                    }
                }
            )
            self.probe.side_effect = None if succeeds else TimeoutError()
            result = (await self.p.sync_all(["one/test"], check_updates=False))[0]
            self.assertEqual(result.status, "updated" if succeeds else "failed")
            self.assertEqual(target.read_bytes(), new if succeeds else old)
            self.assertFalse(pending.exists())
            self.assertNotIn("pending_sha256", self.p.load_state()["one/test"])

    async def test_bad_state(self):
        victim = self.root / "victim.so"
        victim.write_bytes(fake_library())
        self.p.save_state({"one/repo": {"library_file": str(victim)}})
        self.assertFalse(self.p.remove_pack("one/repo")[0])
        self.assertTrue(victim.is_file())
        self.p.save_state(
            {
                "one/repo": {"library_file": "lib.so"},
                "two/repo": {"library_file": "lib.so"},
            }
        )
        self.assertFalse(self.p.remove_pack("one/repo")[0])

    async def test_custom_directory_does_not_rewrite_or_move_unmanaged_files(self):
        self.p.managed_home = False
        foreign = self.libs / "foreign.so"
        foreign.write_bytes(fake_library("1.80.1"))
        await self.p.sync_all([])
        self.assertFalse((self.p.meme_home / "config.toml").exists())
        m.ensure_config_toml(self.p.meme_home)
        with self.assertRaises(ValueError):
            await self.p.sync_all([])
        self.assertTrue(foreign.is_file())
        foreign.write_bytes(fake_library())
        await self.p.sync_all([])
        self.probe.assert_awaited_once()

    async def test_transactions(self):
        async def release(owner, repo):
            return m.PackReleaseInfo(
                "v1",
                "v1",
                "release_api",
                [m.ReleaseAsset(f"{repo}-linux-x86_64.so", "")],
            )

        self.p.fetch_latest_info = release
        self.p._sync_resources = AsyncMock(return_value=1)
        self.p._download_library_asset = AsyncMock(
            side_effect=lambda owner, repo, *_: (repo + ".so", fake_library())
        )
        results = await asyncio.gather(
            self.p.sync_repo("ONE/Test"), self.p.sync_repo("two/Other")
        )
        self.assertEqual([r.status for r in results], ["installed", "installed"])
        state = self.p.load_state()
        self.assertEqual(set(state), {"one/test", "two/other"})
        self.p._download_library_asset = AsyncMock(
            return_value=("Test.so", fake_library("1.90.0"))
        )
        self.assertEqual((await self.p.sync_repo("one/test")).status, "failed")
        self.assertEqual(self.p.load_state(), state)
        self.p._download_library_asset = AsyncMock(
            return_value=("Test.so", fake_library() + b"new")
        )

        def reject_update(directory, name, data, timeout):
            if data.endswith(b"new"):
                raise RuntimeError("probe failed")

        self.probe.side_effect = reject_update
        self.assertEqual((await self.p.sync_repo("one/test")).status, "failed")
        self.assertEqual(self.p.load_state(), state)
        self.assertEqual((self.libs / "Test.so").read_bytes(), fake_library())
        self.probe.side_effect = None
        with patch.object(self.p, "save_state", side_effect=OSError):
            self.assertEqual((await self.p.sync_repo("one/test")).status, "failed")
        self.assertEqual((self.libs / "Test.so").read_bytes(), fake_library())
        self.assertTrue(self.p.remove_pack("one/TEST")[0])
        (self.libs / "Other.so").write_bytes(b"manual")
        self.assertFalse(self.p.remove_pack("two/Other")[0])
        self.assertTrue((self.libs / "Other.so").exists())

    async def test_download_auth(self):
        self.p.github_token = "offline-placeholder"
        with self.assertRaises(ValueError):
            await self.p._download_bytes(
                "https://api.github.com.evil/download", use_api_auth=True
            )
        session = MagicMock()
        self.p._get_session = AsyncMock(return_value=session)
        first, second = MagicMock(), MagicMock()
        first.__aenter__.return_value.status = 302
        first.__aenter__.return_value.headers = {
            "Location": "https://objects.githubusercontent.com/signed"
        }
        second.__aenter__.return_value.status = 404
        session.get.side_effect = [first, second]
        with self.assertRaises(RuntimeError):
            await self.p._download_bytes(
                "https://api.github.com/repos/a/b/actions/artifacts/42/zip",
                use_api_auth=True,
            )
        a, b = session.get.call_args_list
        self.assertIn("Authorization", a.kwargs["headers"])
        self.assertNotIn("Authorization", b.kwargs["headers"])
        self.assertFalse(a.kwargs["allow_redirects"])
        self.assertIs(a.kwargs["timeout"], self.p._download_timeout)
        self.assertIs(b.kwargs["timeout"], self.p._download_timeout)
        self.assertNotEqual(self.p._download_timeout, self.p._timeout)
