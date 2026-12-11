#!/usr/bin/env python3
"""
test_veropkg.py — Test suite for veropkg.

Run:
    python -m pytest tests/test_veropkg.py -v
    # or
    python tests/test_veropkg.py
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import tarfile
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, Optional
from unittest.mock import MagicMock, patch

# Ensure local veropkg is imported instead of any system-wide install.
sys.path.insert(0, str(Path(__file__).parent.parent))

import veropkg as vp  # noqa: E402

# ---------------------------------------------------------------------------
# Shared fixtures & helpers
# ---------------------------------------------------------------------------

REPO: dict[str, dict[str, Any]] = {
    "glibc":      {"version": "2.38",  "deps": [],                   "url": "demo", "sha256": "demo"},
    "wayland":    {"version": "1.22",  "deps": ["glibc"],            "url": "demo", "sha256": "demo"},
    "mesa":       {"version": "24.0",  "deps": ["glibc", "wayland"], "url": "demo", "sha256": "demo"},
    "firefox":    {"version": "123.0", "deps": ["mesa"],             "url": "demo", "sha256": "demo"},
    "standalone": {"version": "1.0",   "deps": [],                   "url": "demo", "sha256": "demo"},
}

_PATH_ATTRS = (
    "ROOT",
    "CACHE_DIR",
    "DB_DIR",
    "TRANSACTION_DIR",
    "LOCKFILE",
    "INSTALLED_DB",
    "FILES_DB",
    "REPO_DB",
    "SYSTEM_ROOT",
)


@contextmanager
def isolated_veropkg_paths(base: Path, init_dirs: bool = True) -> Iterator[Path]:
    """Temporarily point all veropkg path globals at *base* and restore on exit."""
    original = {attr: getattr(vp, attr) for attr in _PATH_ATTRS}
    vp.ROOT = base
    vp.CACHE_DIR = base / "cache"
    vp.DB_DIR = base / "db"
    vp.TRANSACTION_DIR = base / "transactions"
    vp.LOCKFILE = base / "veropkg.lock"
    vp.INSTALLED_DB = vp.DB_DIR / "installed.json"
    vp.FILES_DB = vp.DB_DIR / "files.json"
    vp.REPO_DB = vp.DB_DIR / "repo.json"
    vp.SYSTEM_ROOT = base / "system"
    if init_dirs:
        vp.ensure_dirs()
    try:
        yield base
    finally:
        for attr, value in original.items():
            setattr(vp, attr, value)


class IsolatedVeroPkgTestCase(unittest.TestCase):
    """Base TestCase providing an isolated temporary veropkg root."""

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.base_dir = Path(self._tmpdir.name)
        ctx = isolated_veropkg_paths(self.base_dir, init_dirs=True)
        ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)


def build_tar_gz(tar_path: Path, populate: Callable[[tarfile.TarFile], None]) -> Path:
    """Create a `.tar.gz` at *tar_path* using *populate* and return *tar_path*."""
    with tarfile.open(tar_path, "w:gz") as tar:
        populate(tar)
    return tar_path


def add_bytes_member(tar: tarfile.TarFile, name: str, content: bytes) -> None:
    """Add an in-memory regular file member to *tar*."""
    info = tarfile.TarInfo(name=name)
    info.size = len(content)
    tar.addfile(info, io.BytesIO(content))


def make_mock_response(
    *,
    status: int = 200,
    body: bytes = b"",
    headers: Optional[dict[str, str]] = None,
) -> MagicMock:
    """Build a mock `urllib.request.urlopen` context-manager response."""
    resp = MagicMock()
    resp.__enter__ = lambda s: s
    resp.__exit__ = MagicMock(return_value=False)
    resp.status = status
    resp.headers = headers or {}
    resp.read = MagicMock(return_value=body)
    return resp


# ---------------------------------------------------------------------------
# Input validation & path safety
# ---------------------------------------------------------------------------


class TestValidatePackageName(unittest.TestCase):

    VALID = ["firefox", "lib32-glibc", "python3.11", "pkg+ext", "a", "X1"]
    INVALID = [
        "",
        "../../etc/passwd",
        "/absolute",
        "-starts-with-dash",
        "pkg;rm -rf /",
        "pkg$(whoami)",
        "`id`",
        "a" * 129,
        "has space",
        "has\nnewline",
    ]

    def test_valid_names_accepted(self) -> None:
        for name in self.VALID:
            with self.subTest(name=name):
                result = vp.validate_package_name(name)
                self.assertIsInstance(result, str)
                self.assertEqual(result, name)

    def test_invalid_names_rejected(self) -> None:
        for name in self.INVALID:
            with self.subTest(name=repr(name[:30])):
                with self.assertRaises(vp.ValidationError):
                    vp.validate_package_name(name)


class TestIsSafePath(unittest.TestCase):

    def test_allowed_paths(self) -> None:
        for target in ("/tmp/example", "/tmp/a/b/c", "/tmp"):
            with self.subTest(target=target):
                self.assertTrue(vp.is_safe_path("/tmp", target))

    @unittest.skipIf(os.name == "nt", "POSIX only")
    def test_posix_traversal_blocked(self) -> None:
        for target in ("/etc/passwd", "/tmp/../etc/passwd"):
            with self.subTest(target=target):
                self.assertFalse(vp.is_safe_path("/tmp", target))

    def test_prefix_collision_blocked(self) -> None:
        self.assertFalse(vp.is_safe_path("/tmp", "/tmp2/file"))
        self.assertFalse(vp.is_safe_path("/a", "/ab/file"))


# ---------------------------------------------------------------------------
# Hashing & JSON persistence
# ---------------------------------------------------------------------------


class TestSha256sum(unittest.TestCase):

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.tmp_dir = Path(self._tmpdir.name)

    def _write_sample(self, name: str, content: bytes) -> Path:
        path = self.tmp_dir / name
        path.write_bytes(content)
        return path

    def test_known_and_empty_hashes(self) -> None:
        for idx, payload in enumerate((b"hello world", b"")):
            with self.subTest(payload=payload):
                path = self._write_sample(f"sample_{idx}.bin", payload)
                expected = hashlib.sha256(payload).hexdigest()
                self.assertEqual(vp.sha256sum(path), expected)

    def test_digest_format_is_64_hex_chars(self) -> None:
        path = self._write_sample("data.bin", b"data")
        self.assertRegex(vp.sha256sum(path), r"^[0-9a-f]{64}$")


class TestJsonIO(unittest.TestCase):

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.tmp_dir = Path(self._tmpdir.name)

    def test_roundtrip_and_overwrite(self) -> None:
        path = self.tmp_dir / "data.json"
        vp.atomic_save_json(path, {"k": "v", "n": 1})
        self.assertEqual(vp.load_json(path), {"k": "v", "n": 1})

        vp.atomic_save_json(path, {"v": 2})
        self.assertEqual(vp.load_json(path)["v"], 2)

    def test_empty_dict_and_valid_json_output(self) -> None:
        empty_path = self.tmp_dir / "empty.json"
        vp.atomic_save_json(empty_path, {})
        self.assertEqual(vp.load_json(empty_path), {})

        nested_path = self.tmp_dir / "nested.json"
        vp.atomic_save_json(nested_path, {"nested": {"a": [1, 2, 3]}})
        parsed = json.loads(nested_path.read_text(encoding="utf-8"))
        self.assertEqual(parsed["nested"]["a"], [1, 2, 3])

    def test_load_missing_file_returns_empty_dict(self) -> None:
        self.assertEqual(vp.load_json("/nonexistent/missing.json"), {})


# ---------------------------------------------------------------------------
# Dependency resolution & version constraints
# ---------------------------------------------------------------------------


class TestDependencyResolver(unittest.TestCase):

    def setUp(self) -> None:
        self.resolver = vp.DependencyResolver(REPO)

    def test_resolve_single_and_standalone(self) -> None:
        self.assertEqual(self.resolver.resolve("glibc"), ["glibc"])
        self.assertEqual(self.resolver.resolve("standalone"), ["standalone"])

    def test_resolve_transitive_order_and_uniqueness(self) -> None:
        plan = self.resolver.resolve("firefox")
        for pkg in ("glibc", "wayland", "mesa", "firefox"):
            self.assertIn(pkg, plan)
        self.assertEqual(len(plan), len(set(plan)))
        self.assertLess(plan.index("glibc"), plan.index("wayland"))
        self.assertLess(plan.index("wayland"), plan.index("mesa"))
        self.assertLess(plan.index("mesa"), plan.index("firefox"))

    def test_unknown_package_raises(self) -> None:
        with self.assertRaises(vp.PackageNotFoundError):
            self.resolver.resolve("__nonexistent__")

    def test_circular_dependencies_raise(self) -> None:
        cycles = {
            "self": {"a": {"version": "1", "deps": ["a"], "url": "demo", "sha256": "demo"}},
            "two_way": {
                "a": {"version": "1", "deps": ["b"], "url": "demo", "sha256": "demo"},
                "b": {"version": "1", "deps": ["a"], "url": "demo", "sha256": "demo"},
            },
            "three_way": {
                "a": {"version": "1", "deps": ["b"], "url": "demo", "sha256": "demo"},
                "b": {"version": "1", "deps": ["c"], "url": "demo", "sha256": "demo"},
                "c": {"version": "1", "deps": ["a"], "url": "demo", "sha256": "demo"},
            },
        }
        for label, repo in cycles.items():
            with self.subTest(cycle=label):
                with self.assertRaises(vp.DependencyError):
                    vp.DependencyResolver(repo).resolve("a")

    def test_missing_dependency_raises(self) -> None:
        broken = {"pkg": {"version": "1", "deps": ["ghost"], "url": "demo", "sha256": "demo"}}
        with self.assertRaises(vp.DependencyError):
            vp.DependencyResolver(broken).resolve("pkg")

    def test_reverse_deps(self) -> None:
        installed = {"wayland": {}, "mesa": {}}
        dependents = self.resolver.reverse_deps("glibc", installed)
        self.assertIn("wayland", dependents)
        self.assertIn("mesa", dependents)
        self.assertNotIn("firefox", dependents)

        self.assertEqual(self.resolver.reverse_deps("firefox", {}), [])
        self.assertEqual(self.resolver.reverse_deps("firefox", {"firefox": {}}), [])

    def test_version_constraints(self) -> None:
        ok_repo = {
            "glibc": {"version": "2.38", "deps": [], "url": "demo", "sha256": "demo"},
            "app":   {"version": "1.0",  "deps": ["glibc>=2.38"], "url": "demo", "sha256": "demo"},
        }
        self.assertEqual(vp.DependencyResolver(ok_repo).resolve("app"), ["glibc", "app"])
        self.assertEqual(vp.DependencyResolver(ok_repo).reverse_deps("glibc", {"app": {}}), ["app"])

        bad_repo = {
            "glibc": {"version": "2.38", "deps": [], "url": "demo", "sha256": "demo"},
            "app":   {"version": "1.0",  "deps": ["glibc>=2.40"], "url": "demo", "sha256": "demo"},
        }
        with self.assertRaises(vp.DependencyError):
            vp.DependencyResolver(bad_repo).resolve("app")


# ---------------------------------------------------------------------------
# Archive extraction security
# ---------------------------------------------------------------------------


class TestSafeExtract(unittest.TestCase):

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.tmp_dir = Path(self._tmpdir.name)
        self.staging = self.tmp_dir / "staging"
        self.staging.mkdir()

    def _extract(self, populate: Callable[[tarfile.TarFile], None]) -> list[str]:
        archive = build_tar_gz(self.tmp_dir / "pkg.tar.gz", populate)
        with tarfile.open(archive) as tar:
            return vp.safe_extract(tar, str(self.staging))

    def test_normal_and_multiple_files(self) -> None:
        members = [
            ("usr/bin/foo", b"foo"),
            ("usr/bin/bar", b"bar"),
            ("etc/config", b"config"),
        ]

        def add_all(tar: tarfile.TarFile) -> None:
            for name, content in members:
                add_bytes_member(tar, name, content)

        files = self._extract(add_all)
        for name, _ in members:
            self.assertIn(name, files)
            self.assertTrue((self.staging / name).exists())

    def test_traversal_blocked(self) -> None:
        with self.assertRaises(vp.SecurityError):
            self._extract(lambda tar: add_bytes_member(tar, "../../../etc/evil", b"evil"))

    def test_symlink_blocked(self) -> None:
        def add_symlink(tar: tarfile.TarFile) -> None:
            info = tarfile.TarInfo(name="usr/bin/evil")
            info.type = tarfile.SYMTYPE
            info.linkname = "/etc/passwd"
            tar.addfile(info)

        with self.assertRaises(vp.SecurityError):
            self._extract(add_symlink)

    def test_hardlink_blocked(self) -> None:
        def add_hardlink(tar: tarfile.TarFile) -> None:
            add_bytes_member(tar, "target.txt", b"hello")
            link = tarfile.TarInfo(name="usr/bin/evil-link")
            link.type = tarfile.LNKTYPE
            link.linkname = "target.txt"
            tar.addfile(link)

        with self.assertRaises(vp.SecurityError):
            self._extract(add_hardlink)

    def test_oversized_member_blocked(self) -> None:
        def add_huge(tar: tarfile.TarFile) -> None:
            info = tarfile.TarInfo(name="huge")
            info.size = vp.MAX_DOWNLOAD_BYTES + 1
            tar.addfile(info, io.BytesIO(b""))

        with self.assertRaises(vp.SecurityError):
            self._extract(add_huge)


# ---------------------------------------------------------------------------
# Transactions, sandbox & locking
# ---------------------------------------------------------------------------


class TestTransaction(IsolatedVeroPkgTestCase):

    def test_commit_keeps_changes(self) -> None:
        target = self.base_dir / "file.txt"
        target.write_text("original", encoding="utf-8")

        with vp.Transaction() as tx:
            tx.backup(target)
            target.write_text("modified", encoding="utf-8")
            tx.commit()

        self.assertEqual(target.read_text(encoding="utf-8"), "modified")

    def test_exception_restores_backup_and_removes_created_files(self) -> None:
        existing = self.base_dir / "existing.txt"
        existing.write_text("original", encoding="utf-8")
        created = self.base_dir / "new_file.txt"

        with self.assertRaises(RuntimeError):
            with vp.Transaction() as tx:
                tx.backup(existing)
                existing.write_text("modified", encoding="utf-8")
                created.write_text("new", encoding="utf-8")
                tx.register_created(created)
                raise RuntimeError("boom")

        self.assertEqual(existing.read_text(encoding="utf-8"), "original")
        self.assertFalse(created.exists())


class TestSandboxEngine(unittest.TestCase):

    def test_bwrap_command_flags(self) -> None:
        cmd = vp.SandboxEngine("firefox").build_cmd()
        self.assertEqual(cmd[0], "bwrap")
        self.assertIn("--unshare-net", cmd)
        self.assertIn("--die-with-parent", cmd)
        self.assertIn("firefox", cmd[-1])

    def test_invalid_name_raises(self) -> None:
        with self.assertRaises(vp.ValidationError):
            vp.SandboxEngine("../../evil")

    def test_missing_bwrap_raises_veropkg_error(self) -> None:
        engine = vp.SandboxEngine("firefox")
        with patch("os.execvp", side_effect=FileNotFoundError):
            with self.assertRaises(vp.VeroPkgError):
                engine.launch()


class TestPackageLock(IsolatedVeroPkgTestCase):

    def test_lock_creates_lockfile(self) -> None:
        with vp.PackageLock():
            self.assertTrue(vp.LOCKFILE.exists())

    @unittest.skipUnless(vp.HAS_FCNTL, "fcntl not available")
    def test_double_lock_raises_lock_error(self) -> None:
        with vp.PackageLock():
            with self.assertRaises(vp.LockError):
                with vp.PackageLock():
                    pass


# ---------------------------------------------------------------------------
# Install / upgrade / remove lifecycle
# ---------------------------------------------------------------------------


class TestInstallRemoveUpgradeCycle(IsolatedVeroPkgTestCase):

    def test_install_single_and_idempotent(self) -> None:
        vp.Installer(REPO).install("glibc")
        vp.Installer(REPO).install("glibc")

        installed = vp.load_json(vp.INSTALLED_DB)
        self.assertIn("glibc", installed)
        self.assertEqual(installed["glibc"]["version"], "2.38")
        self.assertFalse(installed["glibc"]["auto_installed"])

    def test_install_pulls_dependencies_as_auto(self) -> None:
        vp.Installer(REPO).install("firefox")
        installed = vp.load_json(vp.INSTALLED_DB)
        for pkg in ("glibc", "wayland", "mesa", "firefox"):
            self.assertIn(pkg, installed)
        self.assertTrue(installed["glibc"]["auto_installed"])
        self.assertFalse(installed["firefox"]["auto_installed"])

    def test_remove_standalone(self) -> None:
        vp.Installer(REPO).install("standalone")
        vp.Remover(REPO).remove("standalone")
        self.assertNotIn("standalone", vp.load_json(vp.INSTALLED_DB))

    def test_remove_unknown_is_noop(self) -> None:
        vp.Remover(REPO).remove("nonexistent")

    def test_remove_blocked_by_dependent(self) -> None:
        vp.Installer(REPO).install("firefox")
        vp.Remover(REPO).remove("glibc")
        self.assertIn("glibc", vp.load_json(vp.INSTALLED_DB))

    def test_autoremove_cleans_orphans(self) -> None:
        vp.Installer(REPO).install("firefox")
        vp.Remover(REPO).remove("firefox", force=True)
        vp.Remover(REPO).autoremove()
        self.assertEqual(vp.load_json(vp.INSTALLED_DB), {})

    def test_upgrade_updates_version_and_cleans_orphans(self) -> None:
        v1_repo = {"app": {"version": "1.0", "deps": [], "url": "demo", "sha256": "demo"}}
        vp.Installer(v1_repo).install("app")

        old_file = vp.SYSTEM_ROOT / "usr/bin/app-old"
        old_file.write_text("old", encoding="utf-8")
        installed = vp.load_json(vp.INSTALLED_DB)
        files_db = vp.load_json(vp.FILES_DB)
        installed["app"]["files"].append(str(old_file))
        files_db[str(old_file)] = "app"
        vp.atomic_save_json(vp.INSTALLED_DB, installed)
        vp.atomic_save_json(vp.FILES_DB, files_db)

        v2_repo = {"app": {"version": "2.0", "deps": [], "url": "demo", "sha256": "demo"}}
        vp.Upgrader(v2_repo).upgrade_all()

        updated = vp.load_json(vp.INSTALLED_DB)
        self.assertEqual(updated["app"]["version"], "2.0")
        self.assertFalse(old_file.exists())
        self.assertNotIn(str(old_file), vp.load_json(vp.FILES_DB))


# ---------------------------------------------------------------------------
# Repository sync & download security
# ---------------------------------------------------------------------------


class TestRepositoryAndDownloadSecurity(IsolatedVeroPkgTestCase):

    def test_sync_updates_repo(self) -> None:
        payload = json.dumps({"pkg": {"version": "9.9", "deps": [], "url": "demo", "sha256": "demo"}}).encode()
        resp = make_mock_response(body=payload)

        with patch("urllib.request.urlopen", return_value=resp):
            repo = vp.Repository()
            repo.sync()

        loaded = vp.load_json(vp.REPO_DB)
        self.assertEqual(loaded["pkg"]["version"], "9.9")

    def test_sync_failure_preserves_cached_repo(self) -> None:
        vp.atomic_save_json(vp.REPO_DB, {"cached_pkg": {"version": "1.0", "deps": [], "url": "demo", "sha256": "demo"}})
        with patch("urllib.request.urlopen", side_effect=OSError("network error")):
            repo = vp.Repository()
            repo.sync()

        self.assertIn("cached_pkg", vp.load_json(vp.REPO_DB))

    def test_sync_exceeding_max_repo_bytes_raises(self) -> None:
        resp = make_mock_response(body=b"x" * (vp.MAX_REPO_BYTES + 1))
        with patch("urllib.request.urlopen", return_value=resp):
            with self.assertRaises(vp.SecurityError):
                vp.Repository().sync()

    def test_real_url_requires_sha256(self) -> None:
        bad_repo = {"pkg": {"version": "1.0", "deps": [], "url": "https://example.com/pkg.vpkg", "sha256": "demo"}}
        with self.assertRaises(vp.ChecksumError):
            vp.Installer(bad_repo).install("pkg")

    def test_download_exceeding_max_bytes_raises(self) -> None:
        resp = make_mock_response(headers={"Content-Length": "9999"})
        dest = self.base_dir / "out.vpkg"
        with patch("urllib.request.urlopen", return_value=resp):
            with self.assertRaises(vp.SecurityError):
                vp._download_to_file("https://example.com/big.vpkg", dest, max_bytes=1024)
        self.assertFalse(dest.exists())


# ---------------------------------------------------------------------------
# PackageBuilder, local install, clean, verify, and CLI
# ---------------------------------------------------------------------------


class TestPackageBuilderAndMaintenance(IsolatedVeroPkgTestCase):

    def test_build_install_local_and_verify(self) -> None:
        src = self.base_dir / "pkg_src"
        (src / "rootfs" / "usr" / "bin").mkdir(parents=True)
        (src / "vero.json").write_text(
            json.dumps({
                "name": "hello-vero",
                "version": "1.2.3",
                "deps": ["glibc"],
                "description": "Hello package",
            }),
            encoding="utf-8",
        )
        (src / "rootfs" / "usr" / "bin" / "hello-vero").write_text("#!/bin/sh\necho hi\n", encoding="utf-8")

        out_vpkg = self.base_dir / "hello-vero-1.2.3.vpkg"
        built_path, digest = vp.PackageBuilder.build(src, out_vpkg)
        self.assertTrue(built_path.exists())
        self.assertEqual(digest, vp.sha256sum(built_path))

        vp.Installer(REPO).install(str(built_path))
        installed = vp.load_json(vp.INSTALLED_DB)
        self.assertIn("hello-vero", installed)
        self.assertIn("glibc", installed)
        self.assertTrue((vp.SYSTEM_ROOT / "usr/bin/hello-vero").exists())
        self.assertFalse((vp.SYSTEM_ROOT / vp.META_FILENAME).exists())

        self.assertEqual(vp.verify_installed(), [])
        (vp.SYSTEM_ROOT / "usr/bin/hello-vero").unlink()
        self.assertEqual(len(vp.verify_installed("hello-vero")), 1)

    def test_local_package_blocks_dep_removal_and_cleans_orphans_on_reinstall(self) -> None:
        def make_vpkg(filename: str, version: str, files: dict[str, str], prefix: str = "") -> Path:
            pkg_path = self.base_dir / filename
            meta_bytes = json.dumps({
                "name": "local-app",
                "version": version,
                "deps": ["glibc"],
            }).encode("utf-8")

            def populate(tar: tarfile.TarFile) -> None:
                add_bytes_member(tar, f"{prefix}{vp.META_FILENAME}", meta_bytes)
                for rel, body in files.items():
                    add_bytes_member(tar, f"{prefix}{rel}", body.encode("utf-8"))

            return build_tar_gz(pkg_path, populate)

        v1 = make_vpkg("local-app-1.0.vpkg", "1.0", {"usr/bin/app": "v1", "usr/bin/old-tool": "old"}, prefix="./")
        vp.Installer(REPO).install(str(v1))
        self.assertFalse((vp.SYSTEM_ROOT / vp.META_FILENAME).exists())

        # glibc was auto-installed for local-app; remove/autoremove must keep it.
        vp.Remover(REPO).remove("glibc")
        self.assertIn("glibc", vp.load_json(vp.INSTALLED_DB))
        vp.Remover(REPO).autoremove()
        self.assertIn("glibc", vp.load_json(vp.INSTALLED_DB))

        # Reinstalling local-app 2.0 without old-tool removes old-tool cleanly.
        v2 = make_vpkg("local-app-2.0.vpkg", "2.0", {"usr/bin/app": "v2"})
        vp.Installer(REPO).install(str(v2))
        self.assertFalse((vp.SYSTEM_ROOT / "usr/bin/old-tool").exists())
        self.assertNotIn(str((vp.SYSTEM_ROOT / "usr/bin/old-tool").resolve()), vp.load_json(vp.FILES_DB))

    def test_missing_local_vpkg_raises_package_not_found(self) -> None:
        with self.assertRaises(vp.PackageNotFoundError):
            vp.Installer(REPO).install(str(self.base_dir / "missing.vpkg"))

    def test_sync_non_dict_json_raises_validation_error(self) -> None:
        resp = make_mock_response(body=b"[]")
        with patch("urllib.request.urlopen", return_value=resp):
            with self.assertRaises(vp.ValidationError):
                vp.Repository().sync()

    def test_remove_rolls_back_on_db_save_failure(self) -> None:
        vp.Installer(REPO).install("standalone")
        bin_path = vp.SYSTEM_ROOT / "usr/bin/standalone"
        self.assertTrue(bin_path.exists())

        with patch.object(vp, "atomic_save_json", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                vp.Remover(REPO).remove("standalone")

        self.assertTrue(bin_path.exists())
        self.assertIn("standalone", vp.load_json(vp.INSTALLED_DB))

    def test_clean_removes_cached_archives(self) -> None:
        vp.Installer(REPO).install("standalone")
        self.assertTrue(any(vp.CACHE_DIR.glob("*.vpkg")))

        removed, _ = vp.cmd_clean(include_transactions=True)
        self.assertGreaterEqual(removed, 1)
        self.assertEqual(list(vp.CACHE_DIR.glob("*.vpkg")), [])

    def test_help_does_not_create_data_dir(self) -> None:
        fresh_root = self.base_dir / "should_not_exist"
        with isolated_veropkg_paths(fresh_root, init_dirs=False):
            with patch("sys.stdout", new_callable=io.StringIO):
                vp.main([])
        self.assertFalse(fresh_root.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
