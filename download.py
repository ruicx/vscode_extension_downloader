"""Download a VS Code offline bundle for Windows x64 and Linux x64/ARM64."""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import json
import re
import shutil
import sys
import tarfile
import xml.etree.ElementTree as ET
import zlib
from collections import Counter, deque
from collections.abc import Generator
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from queue import SimpleQueue
from tempfile import NamedTemporaryFile
from typing import TextIO
from zipfile import BadZipFile, ZipFile

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

UPDATE_URL = "https://update.code.visualstudio.com"
WINDOWS_INSTALLER_TARGET = "win32-x64"
GALLERY_URL = "https://marketplace.visualstudio.com/_apis/public/gallery"
MARKETPLACE_BASE_URL = (
    GALLERY_URL + "/publishers/{publisher}/vsextensions/{extension}/{version}/vspackage"
)
PLATFORMS = (("win32-x64", "windows"), ("linux-x64", "linux"), ("linux-arm64", "linux-arm64"))
UNIVERSAL_PLATFORMS = ("", "universal", "undefined")
REMOTE_SSH = "ms-vscode-remote.remote-ssh"
EXTENSION_ID = re.compile(r"[a-z0-9][a-z0-9-]*\.[a-z0-9][a-z0-9-]*", re.IGNORECASE | re.ASCII)
VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)(?:-([a-zA-Z0-9.-]+))?(?:\+[a-zA-Z0-9.-]+)?", re.ASCII)
MAX_TASK_RETRIES = 2


@dataclass(frozen=True)
class Vsix:
    """Describe a validated VSIX and its required or bundled extensions."""

    platform: str
    dependencies: tuple[str, ...]
    dependency_warnings: tuple[str, ...] = ()


class WrongPlatform(ValueError):
    """Indicate that a VSIX was built for a different target platform."""


class PackageUnavailable(ValueError):
    """Indicate that neither the requested target nor a universal VSIX exists."""


def default_ext_dir() -> Path:
    """Return the current user's default VS Code extensions directory."""
    return Path.home() / ".vscode" / "extensions"


def normalize_extension_id(value: object) -> str:
    """Return a case-insensitive Marketplace ID that is safe to use in paths.

    Raises
    ------
    ValueError
        The value is not a Marketplace extension ID.
    """
    if not isinstance(value, str) or not EXTENSION_ID.fullmatch(value):
        raise ValueError(f"invalid extension ID {value!r}")
    return value.lower()


def extension_record(extension_id: object, version: object) -> tuple[str, str]:
    """Validate an extension ID and version and normalize the ID to lowercase.

    Raises
    ------
    ValueError
        The ID or version is missing or cannot be used in a package path.
    """
    identifier = normalize_extension_id(extension_id)
    if not isinstance(version, str) or not VERSION.fullmatch(version):
        raise ValueError(f"invalid extension version {version!r} for {extension_id}")
    return identifier, version


def version_order(version: str) -> tuple[int, int, int, bool, tuple[tuple[int, int, str], ...]]:
    """Order versions from directory scans, preferring releases at the same base version."""
    match = VERSION.fullmatch(version)
    assert match is not None
    major, minor, patch, prerelease = match.groups()
    identifiers = tuple(
        (0, int(part), "") if part.isdecimal() else (1, 0, part)
        for part in (prerelease or "").split(".")
    )
    return int(major), int(minor), int(patch), prerelease is None, identifiers


def get_installed_extensions(ext_dir: Path) -> dict[str, str]:
    """Find installed packages across profiles, preferring versions in the default index.

    Parameters
    ----------
    ext_dir : Path
        VS Code extensions directory.

    Returns
    -------
    dict of str to str
        Extension IDs and the versions to download for each target.

    Raises
    ------
    OSError
        The extensions directory cannot be read.
    """
    if not ext_dir.is_dir():
        raise FileNotFoundError(f"extensions directory not found: {ext_dir}")
    registered: dict[str, str] = {}
    index_path = ext_dir / "extensions.json"
    if index_path.is_file():
        try:
            index = json.loads(index_path.read_text(encoding="utf-8-sig"))
            if not isinstance(index, list):
                raise ValueError("expected an array of installed extensions")
            registered = dict(
                extension_record(entry["identifier"]["id"], entry["version"])
                for entry in index
            )
        except (OSError, ValueError, KeyError, TypeError) as exc:
            print(f"[warn] Could not read {index_path}: {exc}; scanning extension directories.")

    obsolete: dict[str, object] = {}
    obsolete_path = ext_dir / ".obsolete"
    if obsolete_path.is_file():
        try:
            entries = json.loads(obsolete_path.read_text(encoding="utf-8-sig"))
            if isinstance(entries, dict):
                obsolete = entries
        except (OSError, ValueError) as exc:
            print(f"[warn] Could not read {obsolete_path}: {exc}")

    extensions: dict[str, str] = {}
    for package in sorted(ext_dir.glob("*/package.json")):
        if obsolete.get(package.parent.name.lower()):
            continue
        try:
            meta = json.loads(package.read_text(encoding="utf-8-sig"))
            extension_id, version = extension_record(
                f"{meta['publisher']}.{meta['name']}", meta["version"]
            )
        except (OSError, ValueError, KeyError, TypeError) as exc:
            print(f"[skip] {package.parent.name}: {exc}")
            continue
        if extension_id not in extensions or version_order(version) > version_order(extensions[extension_id]):
            extensions[extension_id] = version
    return {**extensions, **registered}


def build_url(publisher: str, name: str, version: str, platform: str | None) -> str:
    """Build the Marketplace URL for the exact version and optional platform."""
    url = MARKETPLACE_BASE_URL.format(publisher=publisher, extension=name, version=version)
    return f"{url}?targetPlatform={platform}" if platform else url


@contextmanager
def staged_file(destination: Path) -> Generator[Path, None, None]:
    """Publish a prepared file atomically in the destination directory."""
    with NamedTemporaryFile(dir=destination.parent, prefix=".download-", suffix=".part", delete=False) as stream:
        temporary = Path(stream.name)
    try:
        yield temporary
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def staged_download(
    session: requests.Session, url: str, destination: Path
) -> Generator[Path, None, None]:
    """Stream to a temporary file and publish it after the caller's validation.

    Raises
    ------
    requests.RequestException
        The request or response failed.
    OSError
        The temporary or final file could not be written.
    """
    with staged_file(destination) as temporary:
        with session.get(url, stream=True, timeout=(15, 60)) as response:
            response.raise_for_status()
            with temporary.open("wb") as stream:
                for chunk in response.iter_content(chunk_size=256 * 1024):
                    stream.write(chunk)
        yield temporary


def read_vsix(path: Path, extension_id: str, version: str, platform: str) -> Vsix:
    """Check package identity and platform and read declared extension dependencies.

    Raises
    ------
    ValueError
        The file is malformed or its extension ID or version differs.
    WrongPlatform
        The file is a platform-specific build for a different target.
    """
    try:
        with ZipFile(path) as archive:
            manifest = json.loads(archive.read("extension/package.json"))
            identity = ET.fromstring(archive.read("extension.vsixmanifest")).find(
                "./{*}Metadata/{*}Identity"
            )
            if identity is None:
                raise ValueError("missing VSIX Identity element")
            package_record = extension_record(
                f"{manifest['publisher']}.{manifest['name']}", manifest["version"]
            )
            vsix_record = extension_record(
                f"{identity.get('Publisher')}.{identity.get('Id')}", identity.get("Version")
            )
            if package_record != (extension_id, version) or vsix_record != package_record:
                raise ValueError(
                    f"expected {extension_id}@{version}, got package {package_record} and VSIX {vsix_record}"
                )
            actual_platform = identity.get("TargetPlatform", "").lower()
            if actual_platform != platform and actual_platform not in UNIVERSAL_PLATFORMS:
                raise WrongPlatform(f"received {actual_platform} instead of {platform}")
            bad_member = archive.testzip()
            if bad_member:
                raise ValueError(f"damaged VSIX member: {bad_member}")
        dependencies: list[str] = []
        warnings: list[str] = []
        for key in ("extensionDependencies", "extensionPack"):
            entries = manifest.get(key, [])
            if not isinstance(entries, list):
                warnings.append(f"invalid {key}: expected an array")
                continue
            for dependency in entries:
                try:
                    dependencies.append(normalize_extension_id(dependency))
                except ValueError as exc:
                    warnings.append(f"{key}: {exc}")
        return Vsix(actual_platform, tuple(dependencies), tuple(warnings))
    except (BadZipFile, ET.ParseError, KeyError, TypeError, RuntimeError, zlib.error) as exc:
        raise ValueError(f"invalid VSIX: {exc}") from exc


def download_extension(
    session: requests.Session,
    extension_id: str,
    version: str,
    platform: str,
    destination: Path,
    overwrite: bool,
) -> tuple[str, Vsix]:
    """Download a platform build or universal fallback and validate cached packages.

    Raises
    ------
    ValueError
        Neither download yielded a valid package for the requested target.
    requests.RequestException
        The Marketplace request failed.
    OSError
        The file could not be read or written.
    """
    if destination.is_file() and not overwrite:
        try:
            return "cached", read_vsix(destination, extension_id, version, platform)
        except ValueError:
            pass

    publisher, name = extension_id.split(".")
    errors: list[str] = []
    for target in (platform, None):
        url = build_url(publisher, name, version, target)
        try:
            with staged_download(session, url, destination) as temporary:
                package = read_vsix(temporary, extension_id, version, platform)
            return "downloaded", package
        except requests.HTTPError as exc:
            if exc.response is None or exc.response.status_code != 404:
                raise
            errors.append(f"{target or 'universal'}: HTTP 404")
        except WrongPlatform as exc:
            errors.append(f"{target or 'universal'}: {exc}")
    raise PackageUnavailable("; ".join(errors))


def latest_extension_version(
    session: requests.Session, extension_id: str, platform: str
) -> str:
    """Resolve an unpinned extension to its newest stable build for the target.

    Raises
    ------
    ValueError
        Marketplace metadata contains no stable build for this platform.
    requests.RequestException
        The Marketplace query failed.
    """
    criteria = [
        {"filterType": 7, "value": extension_id},
        {"filterType": 8, "value": "Microsoft.VisualStudio.Code"},
    ]
    # IncludeVersions (1) and IncludeVersionProperties (16) expose prerelease metadata.
    with session.post(
        f"{GALLERY_URL}/extensionquery",
        json={"filters": [{"criteria": criteria, "pageSize": 1}], "flags": 17},
        headers={"Accept": "application/json;api-version=7.1-preview.1"},
        timeout=(15, 60),
    ) as response:
        response.raise_for_status()
        data = response.json()
    for result in data.get("results", []):
        for extension in result.get("extensions", []):
            for build in extension.get("versions", []):
                target = build.get("targetPlatform") or ""
                if target != platform and target not in UNIVERSAL_PLATFORMS:
                    continue
                if any(
                    entry.get("key") == "Microsoft.VisualStudio.Code.PreRelease"
                    and entry.get("value") == "true"
                    for entry in build.get("properties", [])
                ):
                    continue
                return extension_record(extension_id, build.get("version"))[1]
    raise PackageUnavailable(f"no stable Marketplace build for {platform}")


def vscode_build(session: requests.Session, client_dir: Path) -> tuple[str, str, str]:
    """Pin the Windows System Installer and upgrade metadata from older bundles.

    Returns
    -------
    tuple of str
        Product version, exact commit ID, and installer SHA-256.
    """
    metadata_path = client_dir / "build.json"
    has_metadata = metadata_path.is_file()
    metadata = json.loads(metadata_path.read_text(encoding="utf-8")) if has_metadata else {}
    if not isinstance(metadata, dict):
        raise ValueError("expected a VS Code build metadata object")
    pinned = (metadata.get("productVersion"), metadata.get("version")) if has_metadata else None
    refresh = metadata.get("installerTarget") != WINDOWS_INSTALLER_TARGET
    if refresh:
        if pinned is not None:
            pinned_commit = pinned[1]
            if not isinstance(pinned_commit, str) or not re.fullmatch(r"[0-9a-f]{40}", pinned_commit):
                raise ValueError("invalid pinned VS Code commit")
            url = f"{UPDATE_URL}/api/versions/commit:{pinned_commit}/{WINDOWS_INSTALLER_TARGET}/stable"
        else:
            url = f"{UPDATE_URL}/api/update/{WINDOWS_INSTALLER_TARGET}/stable/latest"
        with session.get(url, timeout=(15, 60)) as response:
            response.raise_for_status()
            metadata = response.json()
    if not isinstance(metadata, dict):
        raise ValueError("expected a VS Code build metadata object")
    version = metadata.get("productVersion")
    commit = metadata.get("version")
    digest = metadata.get("sha256hash")
    if not isinstance(version, str) or not VERSION.fullmatch(version):
        raise ValueError("invalid VS Code version")
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("invalid VS Code version or commit")
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("invalid VS Code installer SHA-256")
    if pinned is not None and (version, commit) != pinned:
        raise ValueError("System Installer metadata does not match the pinned VS Code build")
    if refresh:
        with staged_file(metadata_path) as temporary:
            temporary.write_text(
                json.dumps(
                    {
                        "productVersion": version,
                        "version": commit,
                        "sha256hash": digest,
                        "installerTarget": WINDOWS_INSTALLER_TARGET,
                    },
                    indent=2,
                ) + "\n",
                encoding="utf-8",
            )
    return version, commit, digest


def validate_vscode_file(path: Path, target: str, commit: str, digest: str | None) -> set[str]:
    """Verify a VS Code artifact and return built-in extension IDs from Server packages.

    Raises
    ------
    ValueError
        The file has an incorrect checksum, architecture, commit, or archive payload.
    """
    if digest:
        sha256 = hashlib.sha256()
        with path.open("rb") as installer:
            for chunk in iter(lambda: installer.read(256 * 1024), b""):
                sha256.update(chunk)
        if sha256.hexdigest() != digest:
            raise ValueError("installer SHA-256 mismatch")
        return set()

    is_server = target.startswith("server-")
    executable = "node" if is_server else "code"
    required = {executable, "bin/code-server", "product.json"} if is_server else {executable}
    machine = 183 if target.endswith("arm64") else 62
    builtins: set[str] = set()
    try:
        with gzip.open(path, "rb") as compressed:
            with tarfile.open(fileobj=compressed, mode="r|") as archive:
                for member in archive:
                    parts = PurePosixPath(member.name).parts
                    parts = parts[1:] if is_server else parts
                    name = "/".join(parts)
                    is_extension = len(parts) == 3 and parts[0] == "extensions" and parts[2] == "package.json"
                    if name not in required and not is_extension:
                        continue
                    stream = archive.extractfile(member) if member.isfile() else None
                    if stream is None:
                        continue
                    with stream:
                        if name == executable:
                            header = stream.read(20)
                            if not header.startswith(b"\x7fELF\x02\x01") or int.from_bytes(header[18:20], "little") != machine:
                                raise ValueError(f"unexpected executable architecture for {target}")
                        elif name == "product.json":
                            product = json.load(stream)
                            if not isinstance(product, dict) or product.get("commit") != commit:
                                raise ValueError(f"Server commit does not match {commit}")
                        elif is_extension:
                            package = json.load(stream)
                            builtins.add(normalize_extension_id(f"{package['publisher']}.{package['name']}"))
                    required.discard(name)
            # Read to the gzip trailer, which verifies the entire stream's CRC and size.
            while compressed.read(256 * 1024):
                pass
    except (tarfile.TarError, EOFError, gzip.BadGzipFile, zlib.error, KeyError, TypeError) as exc:
        raise ValueError(f"invalid .tar.gz: {exc}") from exc
    if required:
        raise ValueError(f"missing archive members: {', '.join(sorted(required))}")
    return builtins


def local_windows_builtins(commit: str | None) -> tuple[set[str], set[str]]:
    """Read built-ins from the pinned Windows build or the local editor without a pin."""
    command = shutil.which("code") if sys.platform == "win32" else None
    if command is None:
        return set(), set()
    install = Path(command).resolve().parent.parent
    if commit is None:
        versioned = sorted(
            (folder for folder in install.glob("??????????") if re.fullmatch(r"[0-9a-f]{10}", folder.name)),
            key=lambda folder: folder.stat().st_mtime,
            reverse=True,
        )
    else:
        versioned = [install / commit[:10]]
    for root in (install, *versioned):
        app = root / "resources" / "app"
        try:
            product = json.loads((app / "product.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(product, dict) or not isinstance(product.get("commit"), str):
            continue
        if commit is not None and product["commit"] != commit:
            continue
        installed: set[str] = set()
        available_remotely: set[str] = set()
        for manifest in (app / "extensions").glob("*/package.json"):
            try:
                package = json.loads(manifest.read_text(encoding="utf-8-sig"))
                extension_id = normalize_extension_id(f"{package['publisher']}.{package['name']}")
            except (OSError, ValueError, KeyError, TypeError):
                continue
            installed.add(extension_id)
            if package.get("api") == "none" or not (package.get("main") or package.get("browser")):
                available_remotely.add(extension_id)
        return installed, available_remotely
    return set(), set()


def cached_vscode_builtins(output: Path) -> tuple[dict[str, set[str]], set[str]]:
    """Read available runtime inventories for an extensions-only download.

    Notes
    -----
    A fresh output directory can use the locally installed Windows editor.
    Existing Server archives are validated locally without contacting the
    update service.
    """
    metadata_path = output / "client" / "build.json"
    commit: str | None = None
    if metadata_path.is_file():
        try:
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            value = metadata.get("version") if isinstance(metadata, dict) else None
            if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}", value):
                raise ValueError("invalid pinned VS Code commit")
            commit = value
        except (OSError, ValueError) as exc:
            print(f"[warn] Could not read cached VS Code metadata: {exc}")

    windows, shared = local_windows_builtins(commit)
    builtins = {WINDOWS_INSTALLER_TARGET: windows}
    if commit is not None:
        for platform, _ in PLATFORMS:
            if not platform.startswith("linux-"):
                continue
            archive = output / "server" / platform / f"vscode-server-{platform}-{commit}.tar.gz"
            if archive.is_file():
                try:
                    builtins[platform] = validate_vscode_file(archive, f"server-{platform}", commit, None)
                except (OSError, ValueError) as exc:
                    print(f"[warn] Could not read built-ins from {archive.name}: {exc}")
    return builtins, shared


def download_vscode(
    session: requests.Session, output: Path, overwrite: bool
) -> tuple[int, dict[str, set[str]], set[str]]:
    """Fetch one Windows installer and the matching Server and CLI for both architectures.

    Returns
    -------
    tuple
        Failed artifact count, bundled extension IDs by platform, and Windows
        built-ins that can satisfy a remote dependency.
    """
    client_dir = output / "client"
    client_dir.mkdir(parents=True, exist_ok=True)
    try:
        version, commit, digest = vscode_build(session, client_dir)
    except (OSError, ValueError, requests.RequestException) as exc:
        print(f"[failed] VS Code build metadata: {exc}")
        return 5, {}, set()

    print(f"VS Code Stable {version} ({commit})")
    windows_builtins, shared_client_builtins = local_windows_builtins(commit)
    builtins = {"win32-x64": windows_builtins}
    artifacts: list[tuple[str, Path, str | None]] = [
        (WINDOWS_INSTALLER_TARGET, client_dir / f"VSCodeSetup-x64-{version}.exe", digest)
    ]
    for arch in ("x64", "arm64"):
        platform = f"linux-{arch}"
        directory = output / "server" / platform
        artifacts.extend([
            (f"server-{platform}", directory / f"vscode-server-{platform}-{commit}.tar.gz", None),
            (f"cli-alpine-{arch}", directory / f"vscode-cli-{platform}-{commit}.tar.gz", None),
        ])

    failures = 0
    for target, destination, checksum in artifacts:
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            packages: set[str] | None = None
            if destination.is_file() and not overwrite:
                try:
                    packages = validate_vscode_file(destination, target, commit, checksum)
                except ValueError:
                    pass
            status = "cached"
            if packages is None:
                url = f"{UPDATE_URL}/commit:{commit}/{target}/stable"
                with staged_download(session, url, destination) as temporary:
                    packages = validate_vscode_file(temporary, target, commit, checksum)
                status = "downloaded"
            if target.startswith("server-"):
                builtins[target[len("server-"):]] = packages
            print(f"[{status}] {destination.relative_to(output)}")
        except (OSError, ValueError, requests.RequestException) as exc:
            failures += 1
            print(f"[failed] {destination.relative_to(output)}: {exc}")
    return failures, builtins, shared_client_builtins


def retryable(error: requests.RequestException) -> bool:
    """Return whether a network failure or transient HTTP error can be retried."""
    if isinstance(error, requests.HTTPError) and error.response is not None:
        status = error.response.status_code
        return status == 429 or 500 <= status < 600
    return True


def download_session() -> requests.Session:
    """Create an HTTP session that retries transient failures on idempotent requests."""
    session = requests.Session()
    retries = Retry(total=3, backoff_factor=1, status_forcelist=[429, 500, 502, 503, 504])
    session.mount("https://", HTTPAdapter(max_retries=retries))
    return session


def download_extensions(
    output: Path,
    installed: dict[str, str],
    builtins: dict[str, set[str]],
    shared_client_builtins: set[str],
    selected: list[str],
    overwrite: bool,
    workers: int,
    tasks_csv: TextIO,
    done_log: TextIO,
) -> int:
    """Resolve and download selected extensions and their transitive dependencies.

    Returns
    -------
    int
        Number of failed extension and platform pairs.
    """
    tasks = csv.writer(tasks_csv)
    tasks.writerow(("platform", "id", "version", "status", "file", "detail"))
    folders = dict(PLATFORMS)
    queue: deque[tuple[str, str, int]] = deque()
    seen: dict[str, set[str]] = {}
    counts: dict[str, Counter[str]] = {}
    for platform, folder in PLATFORMS:
        (output / folder).mkdir(parents=True, exist_ok=True)
        roots = [REMOTE_SSH, *selected] if platform == "win32-x64" else selected
        seen[platform] = set(roots)
        counts[platform] = Counter()
        queue.extend((platform, extension_id, MAX_TASK_RETRIES) for extension_id in dict.fromkeys(roots))

    sessions: SimpleQueue[requests.Session] = SimpleQueue()

    def fetch_version(
        session: requests.Session, platform: str, extension_id: str, version: str
    ) -> tuple[str, str, str, Vsix]:
        """Fetch one exact extension version and return its bundle-relative path."""
        file = f"{folders[platform]}/{extension_id}-{version}-{platform}.vsix"
        status, package = download_extension(
            session, extension_id, version, platform, output / file, overwrite
        )
        return version, file, status, package

    def fetch(platform: str, extension_id: str) -> tuple[str, str, str, Vsix]:
        """Try the installed version first, then a stable build if that target is missing."""
        session = sessions.get()
        try:
            version = installed.get(extension_id)
            if version is None:
                version = latest_extension_version(session, extension_id, platform)
                return fetch_version(session, platform, extension_id, version)
            try:
                return fetch_version(session, platform, extension_id, version)
            except PackageUnavailable as unavailable:
                try:
                    fallback = latest_extension_version(session, extension_id, platform)
                except PackageUnavailable as exc:
                    raise PackageUnavailable(f"{unavailable}; {exc}") from exc
                if fallback == version:
                    raise
                return fetch_version(session, platform, extension_id, fallback)
        finally:
            sessions.put(session)

    with ExitStack() as stack, ThreadPoolExecutor(max_workers=workers) as executor:
        for _ in range(workers):
            sessions.put(stack.enter_context(download_session()))
        pending: dict[Future[tuple[str, str, str, Vsix]], tuple[str, str, int]] = {}
        while queue or pending:
            while queue and len(pending) < workers:
                job = queue.popleft()
                pending[executor.submit(fetch, job[0], job[1])] = job
            finished, _ = wait(pending, return_when=FIRST_COMPLETED)
            for completed in finished:
                platform, extension_id, retries_left = pending.pop(completed)
                version = installed.get(extension_id, "")
                file = ""
                try:
                    version, file, status, package = completed.result()
                except requests.RequestException as exc:
                    if retries_left and retryable(exc):
                        queue.append((platform, extension_id, retries_left - 1))
                        print(f"[retry] {platform} {extension_id}: {exc}")
                        continue
                    status, detail = "failed", str(exc)
                except (OSError, ValueError) as exc:
                    status, detail = "failed", str(exc)
                else:
                    detail = "universal" if package.platform in UNIVERSAL_PLATFORMS else package.platform
                    source_version = installed.get(extension_id)
                    if source_version and source_version != version:
                        detail += f"; stable fallback for installed version {source_version}"
                    if package.dependency_warnings:
                        detail = "; ".join((detail, *package.dependency_warnings))
                    for dependency in package.dependencies:
                        if dependency in seen[platform]:
                            continue
                        seen[platform].add(dependency)
                        if dependency in builtins.get(platform, ()):
                            tasks.writerow((platform, dependency, "", "bundled", "", "included with VS Code"))
                        elif dependency in shared_client_builtins:
                            tasks.writerow((platform, dependency, "", "client-bundled", "", "included with Windows VS Code"))
                        elif platform not in builtins and dependency in builtins.get(WINDOWS_INSTALLER_TARGET, ()):
                            tasks.writerow((platform, dependency, "", "runtime", "", "VS Code built-in; check on target Server"))
                        else:
                            queue.append((platform, dependency, MAX_TASK_RETRIES))

                tasks.writerow((platform, extension_id, version, status, file, detail))
                tasks_csv.flush()
                if status == "downloaded":
                    done_log.write(f"{file}\n")
                    done_log.flush()
                counts[platform][status] += 1
                print(f"[{status}] {platform} {extension_id}@{version or '?'}: {detail}")
    for platform, summary in counts.items():
        print(
            f"{platform}: {summary['downloaded']} downloaded, "
            f"{summary['cached']} cached, {summary['failed']} failed"
        )
    return sum(summary["failed"] for summary in counts.values())


def main() -> int:
    """Parse options, prepare a pinned offline bundle, and report missing files."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("-o", "--output", default="vsix_downloads", help="Bundle output directory.")
    parser.add_argument(
        "--mode", choices=("all", "vscode", "extensions"), default="all",
        help="Download both (default), only VS Code and Server/CLI, or only extensions.",
    )
    parser.add_argument("--ext-dir", type=Path, help="Extensions directory (default: ~/.vscode/extensions).")
    parser.add_argument("--overwrite", action="store_true", help="Replace cached downloads after validation.")
    parser.add_argument("--workers", type=int, default=8, help="Concurrent VSIX downloads (default: 8).")
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--filter", metavar="KEYWORD", help="Filter installed extension IDs by substring.")
    selection.add_argument(
        "--extension", action="append", metavar="ID", help="Choose an extension by ID. May be repeated."
    )
    selection.add_argument(
        "--extension-file", type=Path, metavar="FILE",
        help="Read one extension ID per line from a UTF-8 file, ignoring # comments.",
    )
    args = parser.parse_args()
    installed: dict[str, str] = {}
    selected: list[str] = []
    if args.mode != "vscode":
        if args.workers < 1:
            parser.error("--workers must be at least 1")
        extension_ids: list[str] = args.extension or []
        if args.extension_file is not None:
            try:
                lines = args.extension_file.read_text(encoding="utf-8-sig").splitlines()
            except (OSError, UnicodeError) as exc:
                parser.error(f"Could not read extension list {args.extension_file}: {exc}")
            entries = (line.partition("#")[0].strip() for line in lines)
            extension_ids = [entry for entry in entries if entry]
            if not extension_ids:
                parser.error(f"Extension list is empty: {args.extension_file}")

        ext_dir = args.ext_dir or default_ext_dir()
        try:
            installed = get_installed_extensions(ext_dir)
        except OSError as exc:
            if args.ext_dir is not None or not extension_ids:
                parser.error(str(exc))

        if extension_ids:
            try:
                selected = [normalize_extension_id(value) for value in extension_ids]
            except ValueError as exc:
                parser.error(str(exc))
        else:
            keyword = (args.filter or "").lower()
            selected = sorted(extension_id for extension_id in installed if keyword in extension_id)
            if not selected:
                parser.error("no installed extensions matched the selection")
        print(f"Extensions directory: {ext_dir}")
        print(f"Selected extensions: {len(set(selected))}")

    output = Path(args.output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    print(f"Bundle directory: {output}")
    artifact_failures = 0
    if args.mode == "extensions":
        builtins, shared_client_builtins = cached_vscode_builtins(output)
    else:
        with download_session() as session:
            artifact_failures, builtins, shared_client_builtins = download_vscode(
                session, output, args.overwrite
            )
        if args.mode == "vscode":
            print(f"Bundle summary: {artifact_failures} VS Code artifacts failed.")
            return int(bool(artifact_failures))
    with (output / "tasks.csv").open(
        "w", encoding="utf-8", newline=""
    ) as tasks_csv, (output / "done.log").open("w", encoding="utf-8") as done_log:
        extension_failures = download_extensions(
            output, installed, builtins, shared_client_builtins, selected, args.overwrite,
            args.workers, tasks_csv, done_log,
        )
    if args.mode == "extensions":
        print(f"Bundle summary: {extension_failures} VSIX tasks failed.")
    else:
        print(f"Bundle summary: {artifact_failures} VS Code artifacts and {extension_failures} VSIX tasks failed.")
    return int(bool(artifact_failures or extension_failures))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nInterrupted by user.", flush=True)
        sys.exit(130)
