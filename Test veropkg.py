#!/usr/bin/env python3
"""
veropkg - Veronic Linux Package Manager
Version 0.3.0
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import logging
import os
import re
import shutil
import ssl
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional, Union

try:
    import fcntl
    HAS_FCNTL = True
except ImportError:
    HAS_FCNTL = False

try:
    from packaging import version
    from packaging.specifiers import InvalidSpecifier, SpecifierSet
except ImportError:
    print("Missing dependency: python-packaging")
    print("  pip install packaging")
    sys.exit(1)

__version__ = "0.3.0"

# ---------------------------------------------------------------------------
# Paths & Limits
# ---------------------------------------------------------------------------

ROOT            = Path("./veropkg_data")
CACHE_DIR       = ROOT / "cache"
DB_DIR          = ROOT / "db"
TRANSACTION_DIR = ROOT / "transactions"
LOCKFILE        = ROOT / "veropkg.lock"

INSTALLED_DB = DB_DIR / "installed.json"
FILES_DB     = DB_DIR / "files.json"
REPO_DB      = DB_DIR / "repo.json"

SYSTEM_ROOT  = Path(os.environ.get("VEROPKG_ROOT", str(ROOT / "system")))
SANDBOX_HOME = Path.home() / ".local/share/veronic_apps"

REPO_URL = "https://repo.veronic.linux/packages.json"

MAX_DOWNLOAD_BYTES = 512 * 1024 * 1024   # 512 MB per package
MAX_REPO_BYTES     = 10  * 1024 * 1024   # 10 MB repo index
CHUNK_SIZE         = 65536
META_FILENAME      = ".vero-meta.json"

_PKG_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._+\-]*$")
_DEP_RE = re.compile(r"^([a-zA-Z0-9][a-zA-Z0-9._+\-]*)\s*(.*)$")

DEFAULT_REPO: dict[str, dict[str, Any]] = {
    "glibc":   {"version": "2.38",  "deps": [],                    "url": "demo", "sha256": "demo"},
    "wayland": {"version": "1.22",  "deps": ["glibc"],             "url": "demo", "sha256": "demo"},
    "mesa":    {"version": "24.0",  "deps": ["glibc", "wayland"],  "url": "demo", "sha256": "demo"},
    "firefox": {"version": "123.0", "deps": ["mesa"],              "url": "demo", "sha256": "demo"},
}

log = logging.getLogger("veropkg")

# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class VeroPkgError(Exception):
    pass


class DependencyError(VeroPkgError):
    pass


class SecurityError(VeroPkgError):
    pass


class ChecksumError(SecurityError):
    pass


class FileConflictError(VeroPkgError):
    pass


class PackageNotFoundError(VeroPkgError):
    pass


class ValidationError(VeroPkgError):
    pass


class NetworkError(VeroPkgError):
    pass


class LockError(VeroPkgError):
    pass


# ---------------------------------------------------------------------------
# Input, Path & Crypto Helpers
# ---------------------------------------------------------------------------


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def validate_package_name(name: str) -> str:
    if not name:
        raise ValidationError("Package name cannot be empty.")
    if len(name) > 128:
        raise ValidationError(f"Package name too long ({len(name)} chars, max 128): {name!r}")
    if not _PKG_RE.match(name):
        raise ValidationError(
            f"Invalid package name: {name!r}. "
            "Must start with alphanumeric and contain only [a-zA-Z0-9._+-]."
        )
    return name


def parse_dep_spec(dep_spec: str) -> tuple[str, Optional[SpecifierSet]]:
    match = _DEP_RE.match(dep_spec.strip())
    if not match:
        raise ValidationError(f"Invalid dependency specification: {dep_spec!r}")
    dep_name = validate_package_name(match.group(1))
    spec_str = match.group(2).strip()
    if not spec_str:
        return dep_name, None
    try:
        return dep_name, SpecifierSet(spec_str)
    except InvalidSpecifier as exc:
        raise ValidationError(f"Invalid version specifier in {dep_spec!r}: {exc}") from exc


def ensure_dirs() -> None:
    for d in (CACHE_DIR, DB_DIR, TRANSACTION_DIR, SYSTEM_ROOT):
        d.mkdir(parents=True, exist_ok=True)
    for path, default in ((INSTALLED_DB, {}), (FILES_DB, {}), (REPO_DB, DEFAULT_REPO)):
        if not path.exists():
            atomic_save_json(path, default)


def atomic_save_json(path: Union[Path, str], data: dict[str, Any]) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", delete=False, dir=target.parent, suffix=".tmp"
    ) as tmp:
        json.dump(data, tmp, indent=4)
        tmp.flush()
        os.fsync(tmp.fileno())
        tmp_name = tmp.name
    os.replace(tmp_name, target)


def load_json(path: Union[Path, str]) -> dict[str, Any]:
    p = Path(path)
    if not p.exists():
        return {}
    with open(p, encoding="utf-8") as f:
        data = json.load(f)
    return data if isinstance(data, dict) else {}


def sha256sum(path: Union[Path, str]) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(CHUNK_SIZE), b""):
            h.update(chunk)
    return h.hexdigest()


def require_root() -> None:
    if os.name == "nt":
        return
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        raise VeroPkgError("Root privileges required. Re-run with sudo.")


def make_ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def _download_to_file(
    url: str,
    dest: Path,
    max_bytes: int = MAX_DOWNLOAD_BYTES,
    timeout: int = 60,
) -> None:
    ctx = make_ssl_context()
    req = urllib.request.Request(url, headers={"User-Agent": f"veropkg/{__version__}"})
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=timeout) as resp:
            content_len = (
                resp.headers.get("Content-Length")
                if hasattr(resp, "headers") and resp.headers
                else None
            )
            if content_len and content_len.isdigit() and int(content_len) > max_bytes:
                raise SecurityError(
                    f"Download size ({int(content_len):,} bytes) exceeds limit ({max_bytes:,} bytes)."
                )
            total = 0
            try:
                with open(dest, "wb") as fout:
                    while True:
                        chunk = resp.read(CHUNK_SIZE)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > max_bytes:
                            raise SecurityError(
                                f"Download exceeded maximum allowed size ({max_bytes:,} bytes)."
                            )
                        fout.write(chunk)
            except Exception:
                dest.unlink(missing_ok=True)
                raise
    except urllib.error.URLError as exc:
        raise NetworkError(f"Download failed for {url}: {exc.reason}") from exc


def is_safe_path(base: str, target: str) -> bool:
    base_real = os.path.realpath(os.path.abspath(base))
    target_real = os.path.realpath(os.path.abspath(target))
    return target_real == base_real or target_real.startswith(base_real + os.sep)


def _validate_tar_member(member: tarfile.TarInfo, dest: str, total_declared: int) -> int:
    if member.name.startswith("/") or member.name.startswith("\\"):
        raise SecurityError(f"Absolute archive path forbidden: {member.name!r}")
    target = os.path.join(dest, member.name)
    if not is_safe_path(dest, target):
        raise SecurityError(f"Path traversal in archive: {member.name!r}")
    if member.issym() or member.islnk():
        raise SecurityError(f"Symlinks/hardlinks forbidden: {member.name!r}")
    if member.isdev() or member.isfifo() or not (member.isreg() or member.isdir()):
        raise SecurityError(f"Special file type forbidden: {member.name!r}")
    if (
        member.size < 0
        or member.size > MAX_DOWNLOAD_BYTES
        or total_declared + member.size > MAX_DOWNLOAD_BYTES
    ):
        raise SecurityError(f"File too large ({member.size:,} bytes): {member.name!r}")
    return total_declared + member.size


def safe_extract(tar: tarfile.TarFile, dest: str) -> list[str]:
    """Extract *tar* into *dest* with full security checks and return extracted member names."""
    extracted: list[str] = []
    total_declared = 0
    total_written = 0

    for member in tar.getmembers():
        total_declared = _validate_tar_member(member, dest, total_declared)
        target = os.path.join(dest, member.name)
        safe_mode = (member.mode & 0o777) or 0o644

        if member.isdir():
            Path(target).mkdir(parents=True, exist_ok=True)
            continue

        src = tar.extractfile(member)
        if src is None:
            continue

        Path(target).parent.mkdir(parents=True, exist_ok=True)
        with open(target, "wb") as dst:
            while True:
                chunk = src.read(CHUNK_SIZE)
                if not chunk:
                    break
                total_written += len(chunk)
                if total_written > MAX_DOWNLOAD_BYTES:
                    raise SecurityError("Extracted content exceeded maximum allowed size.")
                dst.write(chunk)
        os.chmod(target, safe_mode)
        extracted.append(member.name)

    return extracted


def prune_transactions(keep_last: int = 10) -> int:
    """Remove older transaction backup directories, keeping the most recent *keep_last*."""
    if keep_last < 0:
        raise ValidationError("keep_last must be non-negative.")
    if not TRANSACTION_DIR.exists():
        return 0

    tx_dirs = sorted(
        (p for p in TRANSACTION_DIR.iterdir() if p.is_dir()),
        key=lambda p: p.name,
    )
    if len(tx_dirs) <= keep_last:
        return 0

    to_remove = tx_dirs[: len(tx_dirs) - keep_last] if keep_last > 0 else tx_dirs
    removed = 0
    for tx_dir in to_remove:
        shutil.rmtree(tx_dir, ignore_errors=True)
        if not tx_dir.exists():
            removed += 1
    return removed


# ---------------------------------------------------------------------------
# Locking, Repository, Resolver & Transaction
# ---------------------------------------------------------------------------


class PackageLock:
    def __enter__(self) -> PackageLock:
        LOCKFILE.parent.mkdir(parents=True, exist_ok=True)
        self._fd = open(LOCKFILE, "a+", encoding="utf-8")
        if HAS_FCNTL:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                self._fd.close()
                raise LockError(
                    f"Another veropkg process is running (lock: {LOCKFILE}). "
                    "Wait for it to finish or remove the lock file if stale."
                ) from exc
        self._fd.seek(0)
        self._fd.truncate()
        self._fd.write(f"{os.getpid()}\n")
        self._fd.flush()
        return self

    def __exit__(self, *_: Any) -> None:
        try:
            if HAS_FCNTL:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
        finally:
            self._fd.close()


class Repository:
    def __init__(self) -> None:
        self.repo: dict[str, Any] = load_json(REPO_DB)

    def sync(self) -> None:
        print(f"Syncing repository from {REPO_URL} ...")
        try:
            ctx = make_ssl_context()
            req = urllib.request.Request(REPO_URL, headers={"User-Agent": f"veropkg/{__version__}"})
            with urllib.request.urlopen(req, context=ctx, timeout=30) as resp:
                if resp.status != 200:
                    raise VeroPkgError(f"HTTP {resp.status} from repository server")
                raw = resp.read(MAX_REPO_BYTES + 1)
                if len(raw) > MAX_REPO_BYTES:
                    raise SecurityError(f"Repository index exceeds {MAX_REPO_BYTES:,} byte limit.")

            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValidationError("Repository index root must be a JSON object.")
            atomic_save_json(REPO_DB, data)
            self.repo = data
            print(f"Repository updated ({len(data)} packages)")
            log.debug("Repo synced: %d packages", len(data))

        except urllib.error.URLError as e:
            raise NetworkError(f"Failed to connect to repository: {e.reason}") from e
        except VeroPkgError:
            raise
        except Exception as exc:
            log.warning("Sync failed: %s", exc)
            print(f"  Sync failed: {exc}")
            print("  Using cached repository.")


class DependencyResolver:
    def __init__(self, repo: dict[str, Any]) -> None:
        self.repo = repo

    def resolve(self, target: str) -> list[str]:
        if target not in self.repo:
            raise PackageNotFoundError(f"Package not found: {target!r}")

        result: list[str] = []
        visited: set[str] = set()
        stack: list[str] = []

        def dfs(pkg: str) -> None:
            if pkg in stack:
                cycle = " -> ".join(stack) + f" -> {pkg}"
                raise DependencyError(f"Circular dependency detected: {cycle}")
            if pkg in visited:
                return

            stack.append(pkg)
            for dep_spec in self.repo[pkg].get("deps", []):
                dep_name, spec = parse_dep_spec(dep_spec)
                if dep_name not in self.repo:
                    raise DependencyError(f"Missing dependency {dep_name!r} required by {pkg!r}")
                if spec is not None:
                    dep_ver = version.parse(self.repo[dep_name]["version"])
                    if not spec.contains(dep_ver, prereleases=True):
                        raise DependencyError(
                            f"Dependency {dep_spec!r} required by {pkg!r} "
                            f"not satisfied (repo has {dep_ver})."
                        )
                dfs(dep_name)
            stack.pop()
            visited.add(pkg)
            result.append(pkg)

        dfs(target)
        return result

    def reverse_deps(self, target: str, installed: dict[str, Any]) -> list[str]:
        dependents: list[str] = []
        for pkg, meta in self.repo.items():
            if pkg not in installed:
                continue
            dep_names = {parse_dep_spec(d)[0] for d in meta.get("deps", [])}
            if target in dep_names:
                dependents.append(pkg)
        return dependents


class Transaction:
    def __init__(self) -> None:
        self.id = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S%f")
        self.path = TRANSACTION_DIR / self.id
        self.path.mkdir(parents=True, exist_ok=True)
        self._rollback_log: list[dict[str, str]] = []
        self._created_files: list[str] = []
        self._committed = False

    def __enter__(self) -> Transaction:
        return self

    def __exit__(self, exc_type: Any, *_: Any) -> None:
        if exc_type is not None or not self._committed:
            self._rollback()

    def backup(self, target: Path) -> None:
        p = Path(target)
        if not p.exists():
            return
        abs_p = p.resolve()
        rel = abs_p.relative_to(abs_p.anchor)
        bak = self.path / rel
        bak.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(abs_p, bak)
        self._rollback_log.append({"original": str(abs_p), "backup": str(bak)})

    def register_created(self, path: Path) -> None:
        self._created_files.append(str(Path(path).resolve()))

    def commit(self, keep_last: int = 10) -> None:
        self._committed = True
        if keep_last > 0:
            prune_transactions(keep_last=keep_last)

    def _rollback(self) -> None:
        log.warning("Rolling back transaction %s", self.id)
        print("  Rolling back changes ...")

        for path_str in reversed(self._created_files):
            p = Path(path_str)
            if p.exists():
                try:
                    p.unlink()
                except Exception as exc:
                    log.error("Rollback: could not remove %s: %s", p, exc)

        for item in reversed(self._rollback_log):
            orig, bak = Path(item["original"]), Path(item["backup"])
            if bak.exists():
                try:
                    orig.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(bak, orig)
                except Exception as exc:
                    log.error("Rollback: could not restore %s: %s", orig, exc)

        print("  Rollback complete.")


# ---------------------------------------------------------------------------
# PackageBuilder & Installer
# ---------------------------------------------------------------------------


class PackageBuilder:
    @staticmethod
    def build(
        source_dir: Union[Path, str], output: Optional[Union[Path, str]] = None
    ) -> tuple[Path, str]:
        src_path = Path(source_dir)
        manifest_path = src_path / "vero.json"
        if not manifest_path.is_file():
            raise VeroPkgError(f"Missing manifest: {manifest_path}")

        manifest = load_json(manifest_path)
        pkg_name = validate_package_name(str(manifest.get("name", "")))
        raw_ver = str(manifest.get("version", "")).strip()
        if not raw_ver:
            raise ValidationError("Manifest 'version' cannot be empty.")
        version.parse(raw_ver)

        deps = manifest.get("deps", [])
        if not isinstance(deps, list):
            raise ValidationError("Manifest 'deps' must be a list.")
        for dep in deps:
            parse_dep_spec(str(dep))

        rootfs = src_path / "rootfs"
        if not rootfs.is_dir():
            raise VeroPkgError(f"Missing rootfs directory: {rootfs}")

        files = [p for p in sorted(rootfs.rglob("*")) if not p.is_dir()]
        if not files:
            raise VeroPkgError(f"No files found inside {rootfs}")

        out_path = Path(output) if output else Path(f"{pkg_name}-{raw_ver}.vpkg")
        out_path.parent.mkdir(parents=True, exist_ok=True)

        meta_bytes = json.dumps(
            {
                "name": pkg_name,
                "version": raw_ver,
                "deps": deps,
                "description": manifest.get("description", ""),
            },
            indent=2,
        ).encode("utf-8")

        with tarfile.open(out_path, "w:gz") as tar:
            meta_info = tarfile.TarInfo(name=META_FILENAME)
            meta_info.size = len(meta_bytes)
            meta_info.mode = 0o644
            tar.addfile(meta_info, io.BytesIO(meta_bytes))

            for item in files:
                if item.is_symlink():
                    raise SecurityError(f"Symlinks forbidden in package build: {item}")
                rel = item.relative_to(rootfs).as_posix()
                tar.add(item, arcname=rel, recursive=False)

        digest = sha256sum(out_path)
        return out_path, digest


class Installer:
    def __init__(self, repo: dict[str, Any]) -> None:
        self.repo = repo
        self.installed = load_json(INSTALLED_DB)
        self.files_db = load_json(FILES_DB)

    def _save_dbs_transactional(self, tx: Transaction) -> None:
        tx.backup(INSTALLED_DB)
        tx.backup(FILES_DB)
        atomic_save_json(INSTALLED_DB, self.installed)
        atomic_save_json(FILES_DB, self.files_db)

    def install(self, target: str) -> None:
        candidate = Path(target)
        if target.endswith(".vpkg") and candidate.is_file():
            self.install_local(candidate)
            return

        pkg = validate_package_name(target)
        plan = DependencyResolver(self.repo).resolve(pkg)

        to_install = [p for p in plan if p not in self.installed]
        if not to_install:
            print(f"{pkg} is already installed.")
            return

        print(f"\nInstallation plan ({len(to_install)} package(s)):")
        for i, p in enumerate(to_install, 1):
            label = "" if p == pkg else "  [dependency]"
            print(f"  [{i}/{len(to_install)}] {p} ({self.repo[p]['version']}){label}")
        print()

        with Transaction() as tx:
            for p in to_install:
                self._install_one(p, tx, auto=(p != pkg))
            self._save_dbs_transactional(tx)
            tx.commit()

        print(f"\n✓ {pkg} installed successfully.")

    def install_local(self, vpkg_path: Union[Path, str]) -> None:
        archive = Path(vpkg_path)
        if not archive.is_file():
            raise PackageNotFoundError(f"Package archive not found: {archive}")

        with tarfile.open(archive) as tar:
            try:
                meta_member = tar.getmember(META_FILENAME)
            except KeyError as exc:
                raise ValidationError(
                    f"Local archive {archive.name!r} is missing {META_FILENAME}."
                ) from exc
            if not meta_member.isreg():
                raise SecurityError(f"Invalid {META_FILENAME} entry in archive.")
            if meta_member.size > MAX_REPO_BYTES:
                raise SecurityError("Package metadata exceeds allowed size.")
            fobj = tar.extractfile(meta_member)
            if fobj is None:
                raise ValidationError(f"Could not read {META_FILENAME} from {archive.name!r}.")
            meta = json.loads(fobj.read().decode("utf-8"))

        pkg = validate_package_name(str(meta.get("name", "")))
        pkg_ver = str(meta.get("version", "")).strip()
        if not pkg_ver:
            raise ValidationError("Package metadata 'version' cannot be empty.")
        version.parse(pkg_ver)

        deps_to_install = self._resolve_local_deps(meta.get("deps", []))

        with Transaction() as tx:
            for dep in deps_to_install:
                self._install_one(dep, tx, auto=True)
            self._extract_and_stage_package(pkg, pkg_ver, archive, tx, auto=False, is_demo=False)
            self._save_dbs_transactional(tx)
            tx.commit()

        print(f"\n✓ {pkg} ({pkg_ver}) installed from {archive.name}.")

    def _resolve_local_deps(self, deps: list[str]) -> list[str]:
        plan: list[str] = []
        resolver = DependencyResolver(self.repo)
        for dep_spec in deps:
            dep_name, spec = parse_dep_spec(str(dep_spec))
            if dep_name in self.installed:
                if spec is not None:
                    inst_ver = version.parse(self.installed[dep_name]["version"])
                    if not spec.contains(inst_ver, prereleases=True):
                        raise DependencyError(
                            f"Installed dependency {dep_name} ({inst_ver}) does not satisfy {dep_spec!r}."
                        )
                continue
            for p in resolver.resolve(dep_name):
                if p not in self.installed and p not in plan:
                    plan.append(p)
        return plan

    def _prepare_package_archive(self, pkg: str, meta: dict[str, Any]) -> tuple[Path, bool]:
        package_path = CACHE_DIR / f"{pkg}-{meta['version']}.vpkg"
        url = meta["url"]
        expected = meta.get("sha256")

        print(f"  Downloading {pkg} {meta['version']} ...")
        log.debug("  url = %s", url)

        if url == "demo":
            with tarfile.open(package_path, "w:gz") as tar:
                content = f"#!/bin/sh\necho '{pkg} running'\n".encode("utf-8")
                info = tarfile.TarInfo(name=f"usr/bin/{pkg}")
                info.size = len(content)
                info.mode = 0o755
                tar.addfile(info, io.BytesIO(content))
            return package_path, True

        if not expected or expected == "demo":
            raise ChecksumError(
                f"Missing required SHA256 checksum for non-demo package {pkg!r}."
            )

        if package_path.exists() and sha256sum(package_path) == expected:
            log.debug("  Using verified cached archive: %s", package_path)
            return package_path, False

        _download_to_file(url, package_path, max_bytes=MAX_DOWNLOAD_BYTES)

        print(f"  Verifying {pkg} ...")
        actual = sha256sum(package_path)
        if actual != expected:
            package_path.unlink(missing_ok=True)
            raise ChecksumError(
                f"SHA256 mismatch for {pkg}:\n"
                f"  expected {expected}\n"
                f"  got      {actual}"
            )
        log.debug("  SHA256 OK")
        return package_path, False

    def _install_one(self, pkg: str, tx: Transaction, auto: bool = False) -> None:
        meta = self.repo[pkg]
        package_path, is_demo = self._prepare_package_archive(pkg, meta)
        self._extract_and_stage_package(
            pkg, meta["version"], package_path, tx, auto=auto, is_demo=is_demo
        )

    def _extract_and_stage_package(
        self,
        pkg: str,
        pkg_version: str,
        package_path: Path,
        tx: Transaction,
        auto: bool = False,
        is_demo: bool = False,
    ) -> None:
        staging: Optional[str] = None
        print(f"  Extracting {pkg} ...")
        try:
            staging = tempfile.mkdtemp(prefix="veropkg-")
            with tarfile.open(package_path) as tar:
                extracted = safe_extract(tar, staging)

            manifest: list[str] = []
            file_hashes: dict[str, str] = {}
            root_real = SYSTEM_ROOT.resolve()

            for relpath in extracted:
                if relpath == META_FILENAME:
                    continue
                src = Path(staging) / relpath
                if src.is_dir():
                    continue

                dest = (SYSTEM_ROOT / relpath).resolve()
                if not is_safe_path(str(root_real), str(dest)):
                    raise SecurityError(f"Destination escapes SYSTEM_ROOT: {dest}")

                owner = self.files_db.get(str(dest))
                if owner and owner != pkg:
                    raise FileConflictError(f"File conflict: {dest} is owned by {owner!r}")

                dest.parent.mkdir(parents=True, exist_ok=True)
                existed = dest.exists()
                if existed:
                    tx.backup(dest)

                shutil.copy2(src, dest)
                if not existed:
                    tx.register_created(dest)
                manifest.append(str(dest))
                file_hashes[str(dest)] = sha256sum(dest)
                self.files_db[str(dest)] = pkg

            self.installed[pkg] = {
                "version": pkg_version,
                "installed_at": utc_now_iso(),
                "auto_installed": auto,
                "is_demo": is_demo,
                "files": manifest,
                "hashes": file_hashes,
            }
            print(f"  ✓ {pkg}")
        finally:
            if staging and Path(staging).exists():
                shutil.rmtree(staging, ignore_errors=True)


# ---------------------------------------------------------------------------
# Remover & Upgrader
# ---------------------------------------------------------------------------


class Remover:
    def __init__(self, repo: dict[str, Any]) -> None:
        self.repo = repo
        self.installed = load_json(INSTALLED_DB)
        self.files_db = load_json(FILES_DB)

    def remove(self, pkg: str, force: bool = False) -> None:
        pkg = validate_package_name(pkg)
        if pkg not in self.installed:
            print(f"{pkg} is not installed.")
            return

        dependents = DependencyResolver(self.repo).reverse_deps(pkg, self.installed)
        if dependents and not force:
            print(f"Cannot remove {pkg!r} — required by:")
            for d in dependents:
                print(f"  {d}")
            print("\nPass --force to override (may break other packages).")
            return

        print(f"Removing {pkg} ...")
        with Transaction() as tx:
            for f in self.installed[pkg].get("files", []):
                p = Path(f)
                if p.exists():
                    tx.backup(p)
                    try:
                        p.unlink()
                    except Exception as exc:
                        log.warning("Could not remove %s: %s", p, exc)
                self.files_db.pop(f, None)

            del self.installed[pkg]
            tx.backup(INSTALLED_DB)
            tx.backup(FILES_DB)
            atomic_save_json(INSTALLED_DB, self.installed)
            atomic_save_json(FILES_DB, self.files_db)
            tx.commit()

        print(f"✓ Removed {pkg}.")

    def autoremove(self) -> None:
        removed: list[str] = []
        changed = True

        while changed:
            changed = False
            for pkg, meta in list(self.installed.items()):
                if not meta.get("auto_installed"):
                    continue
                if not DependencyResolver(self.repo).reverse_deps(pkg, self.installed):
                    print(f"  Removing unused dependency: {pkg}")
                    self.remove(pkg)
                    removed.append(pkg)
                    changed = True
                    break

        if removed:
            print(f"\n✓ Removed {len(removed)} unused package(s): {', '.join(removed)}")
        else:
            print("No unused packages to remove.")


class Upgrader:
    def __init__(self, repo: dict[str, Any]) -> None:
        self.repo = repo
        self.installed = load_json(INSTALLED_DB)
        self.files_db = load_json(FILES_DB)

    def upgrade_all(self) -> None:
        upgradable: list[str] = []
        for pkg, meta in self.installed.items():
            if pkg in self.repo:
                installed_ver = version.parse(meta["version"])
                repo_ver = version.parse(self.repo[pkg]["version"])
                if repo_ver > installed_ver:
                    upgradable.append(pkg)

        if not upgradable:
            print("All packages are up-to-date.")
            return

        print(f"Found {len(upgradable)} package(s) to upgrade: {', '.join(upgradable)}")
        for pkg in upgradable:
            self.upgrade_package(pkg)

    def upgrade_package(self, pkg: str) -> None:
        pkg = validate_package_name(pkg)
        self.installed = load_json(INSTALLED_DB)
        self.files_db = load_json(FILES_DB)

        if pkg not in self.installed:
            raise PackageNotFoundError(f"Package {pkg!r} is not installed.")
        if pkg not in self.repo:
            raise PackageNotFoundError(f"Package {pkg!r} is not in repository.")

        current_ver = version.parse(self.installed[pkg]["version"])
        target_ver = version.parse(self.repo[pkg]["version"])
        if target_ver <= current_ver:
            print(f"{pkg} ({current_ver}) is already up-to-date (repo: {target_ver}).")
            return

        plan = DependencyResolver(self.repo).resolve(pkg)
        to_process = [
            p
            for p in plan
            if p not in self.installed
            or version.parse(self.installed[p]["version"]) < version.parse(self.repo[p]["version"])
        ]

        old_files_map: dict[str, set[str]] = {
            p: set(self.installed[p].get("files", []))
            for p in to_process
            if p in self.installed
        }
        auto_flags: dict[str, bool] = {
            p: (
                bool(self.installed[p].get("auto_installed", False))
                if p in self.installed
                else (p != pkg)
            )
            for p in to_process
        }

        installer = Installer(self.repo)
        installer.installed = dict(self.installed)
        installer.files_db = dict(self.files_db)

        for p in to_process:
            for f in old_files_map.get(p, set()):
                if installer.files_db.get(f) == p:
                    del installer.files_db[f]

        print(f"\nUpgrading {pkg}: {current_ver} -> {target_ver}")
        with Transaction() as tx:
            for p in to_process:
                package_path, is_demo = installer._prepare_package_archive(p, self.repo[p])
                installer._extract_and_stage_package(
                    p,
                    self.repo[p]["version"],
                    package_path,
                    tx,
                    auto=auto_flags[p],
                    is_demo=is_demo,
                )
            self._cleanup_orphans(to_process, old_files_map, installer, tx)
            tx.backup(INSTALLED_DB)
            tx.backup(FILES_DB)
            atomic_save_json(INSTALLED_DB, installer.installed)
            atomic_save_json(FILES_DB, installer.files_db)
            tx.commit()

        self.installed = load_json(INSTALLED_DB)
        self.files_db = load_json(FILES_DB)
        print(f"✓ Upgraded {pkg} to {self.repo[pkg]['version']}.")

    def _cleanup_orphans(
        self,
        to_install: list[str],
        old_files_map: dict[str, set[str]],
        installer: Installer,
        tx: Transaction,
    ) -> None:
        for p in to_install:
            if p not in old_files_map:
                continue
            new_files = set(installer.installed.get(p, {}).get("files", []))
            for f in old_files_map[p] - new_files:
                if installer.files_db.get(f) == p:
                    del installer.files_db[f]
                p_path = Path(f)
                if p_path.exists():
                    tx.backup(p_path)
                    try:
                        p_path.unlink()
                    except Exception as exc:
                        log.warning("Could not remove orphaned file %s: %s", p_path, exc)


# ---------------------------------------------------------------------------
# Maintenance: clean & verify
# ---------------------------------------------------------------------------


def cmd_clean(include_transactions: bool = False, keep_installed: bool = False) -> tuple[int, int]:
    installed = load_json(INSTALLED_DB)
    keep_names = (
        {f"{pkg}-{meta['version']}.vpkg" for pkg, meta in installed.items()}
        if keep_installed
        else set()
    )

    removed_count = 0
    freed_bytes = 0
    if CACHE_DIR.exists():
        for item in CACHE_DIR.iterdir():
            if not item.is_file():
                continue
            if keep_installed and item.name in keep_names:
                continue
            size = item.stat().st_size
            item.unlink()
            removed_count += 1
            freed_bytes += size

    if include_transactions:
        removed_count += prune_transactions(keep_last=0)

    print(f"Cleaned {removed_count} item(s) ({freed_bytes:,} bytes freed).")
    return removed_count, freed_bytes


def verify_installed(target_pkg: Optional[str] = None) -> list[str]:
    """Return a list of missing or tampered file descriptions for installed packages."""
    installed = load_json(INSTALLED_DB)
    if target_pkg:
        pkg = validate_package_name(target_pkg)
        if pkg not in installed:
            raise PackageNotFoundError(f"Package {pkg!r} is not installed.")
        pkgs_to_check = [pkg]
    else:
        pkgs_to_check = sorted(installed.keys())

    issues: list[str] = []
    for pkg in pkgs_to_check:
        meta = installed[pkg]
        if meta.get("is_demo"):
            continue
        recorded_hashes: dict[str, str] = meta.get("hashes", {})
        for f_str in meta.get("files", []):
            p = Path(f_str)
            if not p.exists():
                issues.append(f"MISSING: {pkg}: {f_str}")
                continue
            expected_hash = recorded_hashes.get(f_str)
            if expected_hash and sha256sum(p) != expected_hash:
                issues.append(f"TAMPERED: {pkg}: {f_str}")

    return issues


# ---------------------------------------------------------------------------
# SandboxEngine (bubblewrap / bwrap)
# ---------------------------------------------------------------------------


class SandboxEngine:
    """Build and launch a bubblewrap (`bwrap`) sandbox command for *pkg*."""

    def __init__(self, pkg: str, sandbox_home: Path = SANDBOX_HOME) -> None:
        self.pkg = validate_package_name(pkg)
        self.sandbox_home = Path(sandbox_home)

    def build_cmd(self, args: Optional[list[str]] = None) -> list[str]:
        pkg_home = self.sandbox_home / self.pkg
        sys_root_real = str(SYSTEM_ROOT.resolve())

        cmd: list[str] = [
            "bwrap",
            "--unshare-net",
            "--die-with-parent",
            "--new-session",
            "--dev", "/dev",
            "--proc", "/proc",
            "--tmpfs", "/tmp",
            "--ro-bind", sys_root_real, "/vero",
            "--bind", str(pkg_home), str(Path.home()),
            "--setenv", "HOME", str(Path.home()),
            "--setenv", "PATH", "/vero/usr/bin:/vero/bin:/usr/local/bin:/usr/bin:/bin",
            "--chdir", str(Path.home()),
        ]

        for host_lib in ("/lib64", "/lib", "/usr/lib", "/usr/lib64"):
            if Path(host_lib).exists():
                cmd.extend(["--ro-bind", host_lib, host_lib])

        cmd.append(f"/vero/usr/bin/{self.pkg}")
        if args:
            cmd.extend(args)
        return cmd

    def launch(self, args: Optional[list[str]] = None) -> None:
        installed = load_json(INSTALLED_DB)
        if self.pkg not in installed:
            raise PackageNotFoundError(f"Package {self.pkg!r} is not installed.")
        (self.sandbox_home / self.pkg).mkdir(parents=True, exist_ok=True)
        cmd = self.build_cmd(args)
        try:
            os.execvp(cmd[0], cmd)
        except FileNotFoundError as exc:
            raise VeroPkgError("bubblewrap (`bwrap`) not found in PATH.") from exc


# ---------------------------------------------------------------------------
# Query Helpers & CLI
# ---------------------------------------------------------------------------


def cmd_list() -> None:
    installed = load_json(INSTALLED_DB)
    if not installed:
        print("No packages installed.")
        return
    for pkg in sorted(installed.keys()):
        meta = installed[pkg]
        tag = " [auto]" if meta.get("auto_installed") else ""
        print(f"  {pkg}  {meta.get('version', '?')}{tag}")


def cmd_info(pkg: str) -> None:
    pkg = validate_package_name(pkg)
    repo = load_json(REPO_DB)
    installed = load_json(INSTALLED_DB)
    if pkg not in repo and pkg not in installed:
        raise PackageNotFoundError(f"Package not found: {pkg!r}")

    rmeta = repo.get(pkg, {})
    imeta = installed.get(pkg, {})
    print(f"Package     : {pkg}")
    print(f"Repo Version: {rmeta.get('version', 'N/A')}")
    print(f"Installed   : {imeta.get('version', 'not installed')}")
    print(f"Deps        : {', '.join(rmeta.get('deps', [])) or 'none'}")
    if rmeta.get("description"):
        print(f"Description : {rmeta['description']}")


def cmd_search(query: str) -> None:
    repo = load_json(REPO_DB)
    q = query.lower()
    matches = [
        (name, meta)
        for name, meta in sorted(repo.items())
        if q in name.lower() or q in str(meta.get("description", "")).lower()
    ]
    if not matches:
        print(f"No packages matching {query!r}.")
        return
    for name, meta in matches:
        desc = f" - {meta['description']}" if meta.get("description") else ""
        print(f"  {name} ({meta.get('version', '?')}){desc}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="veropkg", description="Veronic Linux Package Manager")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging")

    sub = parser.add_subparsers(dest="command", required=False)

    sub.add_parser("sync", help="Sync repository metadata")

    p_install = sub.add_parser("install", help="Install a package by name or local .vpkg")
    p_install.add_argument("package", help="Package name or path to .vpkg")

    p_build = sub.add_parser("build", help="Build a .vpkg archive from a source directory")
    p_build.add_argument("source_dir", help="Directory containing vero.json and rootfs/")
    p_build.add_argument("-o", "--output", help="Output .vpkg path")

    p_remove = sub.add_parser("remove", help="Remove an installed package")
    p_remove.add_argument("package", help="Package name")
    p_remove.add_argument("--force", action="store_true", help="Ignore reverse dependencies")

    sub.add_parser("autoremove", help="Remove unused auto-installed dependencies")

    p_upgrade = sub.add_parser("upgrade", help="Upgrade installed packages")
    p_upgrade.add_argument("package", nargs="?", help="Optional single package to upgrade")

    p_clean = sub.add_parser("clean", help="Remove cached .vpkg archives")
    p_clean.add_argument("--transactions", action="store_true", help="Also prune transactions")
    p_clean.add_argument("--keep-installed", action="store_true", help="Keep installed archives")

    p_verify = sub.add_parser("verify", help="Verify installed file existence and SHA256 hashes")
    p_verify.add_argument("package", nargs="?", help="Optional single package to verify")

    sub.add_parser("list", help="List installed packages")

    p_info = sub.add_parser("info", help="Show details for a package")
    p_info.add_argument("package", help="Package name")

    p_search = sub.add_parser("search", help="Search packages in repository")
    p_search.add_argument("query", help="Search substring")

    p_run = sub.add_parser("run", help="Run an installed package inside bwrap sandbox")
    p_run.add_argument("package", help="Installed package name")
    p_run.add_argument("args", nargs=argparse.REMAINDER, help="Arguments passed to package binary")

    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if not args.command:
        parser.print_help()
        return 0

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="[%(levelname)s] %(name)s: %(message)s",
    )

    try:
        ensure_dirs()
        repo_obj = Repository()

        if args.command == "sync":
            require_root()
            with PackageLock():
                repo_obj.sync()
            return 0

        if args.command == "build":
            out_path, digest = PackageBuilder.build(args.source_dir, args.output)
            print(f"✓ Built {out_path} (sha256: {digest})")
            return 0

        if args.command == "install":
            require_root()
            with PackageLock():
                Installer(repo_obj.repo).install(args.package)
            return 0

        if args.command == "remove":
            require_root()
            with PackageLock():
                Remover(repo_obj.repo).remove(args.package, force=args.force)
            return 0

        if args.command == "autoremove":
            require_root()
            with PackageLock():
                Remover(repo_obj.repo).autoremove()
            return 0

        if args.command == "upgrade":
            require_root()
            with PackageLock():
                upgrader = Upgrader(repo_obj.repo)
                if args.package:
                    upgrader.upgrade_package(args.package)
                else:
                    upgrader.upgrade_all()
            return 0

        if args.command == "clean":
            require_root()
            with PackageLock():
                cmd_clean(
                    include_transactions=args.transactions,
                    keep_installed=args.keep_installed,
                )
            return 0

        if args.command == "verify":
            issues = verify_installed(args.package)
            for issue in issues:
                print(issue)
            return 0 if not issues else 1

        if args.command == "list":
            cmd_list()
            return 0

        if args.command == "info":
            cmd_info(args.package)
            return 0

        if args.command == "search":
            cmd_search(args.query)
            return 0

        if args.command == "run":
            pkg_args = args.args[1:] if args.args and args.args[0] == "--" else args.args
            SandboxEngine(args.package).launch(pkg_args)
            return 0

        return 1

    except VeroPkgError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
