"""
VS Code Extension Bulk Downloader
==================================
Downloads all locally installed VS Code extensions as .vsix files.
Supports simultaneous download of Windows (win32-x64) and Linux (linux-x64)
builds, each stored in its own subdirectory.
"""

import json
import sys
import os
import argparse
import urllib.request
import urllib.error
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from concurrent.futures import Future, ThreadPoolExecutor, as_completed


MARKETPLACE_BASE_URL = (
    "https://marketplace.visualstudio.com/_apis/public/gallery/"
    "publishers/{publisher}/vsextensions/{extension}/{version}/vspackage"
)

# Supported target platforms: (marketplace platform ID, output subdirectory name)
PLATFORMS: List[Tuple[Optional[str], str]] = [
    ("win32-x64", "windows"),
    ("linux-x64", "linux"),
]


def default_ext_dir() -> Path:
    """Return the default VS Code extensions directory for the current user.

    Returns
    -------
    Path
        ``~/.vscode/extensions`` resolved via ``USERPROFILE`` (Windows) or
        ``HOME`` (Linux/macOS).
    """
    return Path(os.environ.get("USERPROFILE", os.environ.get("HOME", "~"))) / ".vscode" / "extensions"


def get_installed_extensions(ext_dir: Path) -> List[Tuple[str, str, str]]:
    """Scan a VS Code extensions directory and collect extension metadata.

    Each extension subdirectory is expected to contain a ``package.json``
    file with at least the ``publisher``, ``name``, and ``version`` fields.

    Parameters
    ----------
    ext_dir : Path
        Path to the VS Code extensions directory (e.g. ``~/.vscode/extensions``).

    Returns
    -------
    list of tuple of (str, str, str)
        A sorted list of ``(publisher, extension_name, version)`` tuples for
        every successfully parsed extension.
    """
    if not ext_dir.exists():
        sys.exit(f"Error: extensions directory not found: {ext_dir}")

    extensions: List[Tuple[str, str, str]] = []
    for d in sorted(ext_dir.iterdir()):
        pkg = d / "package.json"
        if not d.is_dir() or not pkg.exists():
            continue
        try:
            meta = json.loads(pkg.read_text(encoding="utf-8", errors="ignore"))
            publisher = meta.get("publisher", "").strip()
            name = meta.get("name", "").strip()
            version = meta.get("version", "").strip()
            if publisher and name and version:
                extensions.append((publisher, name, version))
        except Exception as e:  # noqa: BLE001
            print(f"  [skip] {d.name}: failed to parse package.json ({e})")
    return extensions


def build_url(publisher: str, name: str, version: str, platform: Optional[str]) -> str:
    """Construct the VS Code Marketplace download URL for an extension.

    Parameters
    ----------
    publisher : str
        Publisher identifier (e.g. ``ms-python``).
    name : str
        Extension name (e.g. ``python``).
    version : str
        Exact version string (e.g. ``2026.4.0``).
    platform : str or None
        Marketplace target platform string (e.g. ``win32-x64``, ``linux-x64``).
        Pass ``None`` to request the universal package.

    Returns
    -------
    str
        Fully qualified download URL, with ``?targetPlatform=`` appended when
        *platform* is not ``None``.
    """
    base = MARKETPLACE_BASE_URL.format(
        publisher=publisher, extension=name, version=version
    )
    if platform:
        base += f"?targetPlatform={platform}"
    return base


def download_extension(
    publisher: str,
    name: str,
    version: str,
    platform: Optional[str],
    output_dir: Path,
    overwrite: bool = False,
) -> Tuple[bool, str]:
    """Download a single VS Code extension from the Marketplace.

    Attempts to fetch the platform-specific build first.  If the Marketplace
    responds with HTTP 404 (no platform-specific package exists), the function
    automatically falls back to the universal build.

    Parameters
    ----------
    publisher : str
        Publisher identifier.
    name : str
        Extension name.
    version : str
        Exact version string.
    platform : str or None
        Target platform ID (e.g. ``win32-x64``).  ``None`` downloads the
        universal package directly without a fallback attempt.
    output_dir : Path
        Directory where the ``.vsix`` file will be saved.
    overwrite : bool, optional
        When ``False`` (default), skip the download if the destination file
        already exists.

    Returns
    -------
    tuple of (bool, str)
        A ``(success, message)`` pair.  *success* is ``True`` when the file
        was written (or already existed), ``False`` on error.
    """
    platform_tag = f"-{platform}" if platform else ""
    filename = f"{publisher}.{name}-{version}{platform_tag}.vsix"
    dest = output_dir / filename

    if dest.exists() and not overwrite:
        return True, f"[skip] {filename} (already exists)"

    # Try platform-specific build first; fall back to universal on HTTP 404.
    urls_to_try: List[Tuple[str, str]] = []
    if platform:
        urls_to_try.append((build_url(publisher, name, version, platform), "platform"))
    urls_to_try.append((build_url(publisher, name, version, None), "universal"))

    last_err: str = ""
    for url, label in urls_to_try:
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": "Mozilla/5.0 (compatible; VSCodeExtDownloader/1.0)",
                    "Accept": "application/octet-stream",
                },
            )
            with urllib.request.urlopen(req, timeout=60) as response:
                content = response.read()

            dest.write_bytes(content)
            size_kb = len(content) / 1024
            fallback_note = " (universal fallback)" if platform and label == "universal" else ""
            return True, f"[done] {filename}  ({size_kb:.1f} KB){fallback_note}"
        except urllib.error.HTTPError as e:
            last_err = f"HTTP {e.code}: {e.reason}"
            if e.code == 404:
                continue  # platform build not available, try next URL
            break
        except urllib.error.URLError as e:
            last_err = f"network error: {e.reason}"
            break
        except Exception as e:  # noqa: BLE001
            last_err = f"unexpected error: {e}"
            break

    return False, f"[fail] {filename}  {last_err}"


def main() -> None:
    """Entry point: parse arguments, discover extensions, and run downloads."""
    parser = argparse.ArgumentParser(
        description=(
            "Download installed VS Code extensions as .vsix files. "
            "Windows and Linux builds are saved in separate subdirectories."
        )
    )
    parser.add_argument(
        "-o",
        "--output",
        default="vsix_downloads",
        help="Root output directory (default: ./vsix_downloads). "
             "Platform builds are placed in 'windows/' and 'linux/' subdirectories.",
    )
    parser.add_argument(
        "--ext-dir",
        default=None,
        help="VS Code extensions directory (default: ~/.vscode/extensions).",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite existing .vsix files.",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=4,
        help="Number of concurrent download threads (default: 4).",
    )
    parser.add_argument(
        "--filter",
        metavar="KEYWORD",
        help="Only download extensions whose 'publisher.name' contains KEYWORD "
             "(case-insensitive).",
    )
    args = parser.parse_args()

    ext_dir = Path(args.ext_dir).resolve() if args.ext_dir else default_ext_dir()
    root_output = Path(args.output).resolve()

    # Create a subdirectory for each target platform.
    platform_dirs: Dict[str, Path] = {}
    for platform_id, folder_name in PLATFORMS:
        d = root_output / folder_name
        d.mkdir(parents=True, exist_ok=True)
        platform_dirs[platform_id] = d

    print(f"Extensions directory : {ext_dir}")
    print(f"Root output directory: {root_output}")
    for platform_id, folder_name in PLATFORMS:
        print(f"  ├─ {folder_name}/  ({platform_id})")
    print()

    print("Scanning installed extensions...")
    extensions = get_installed_extensions(ext_dir)
    if not extensions:
        sys.exit("No installed extensions found.")

    if args.filter:
        kw = args.filter.lower()
        extensions = [
            (p, n, v) for p, n, v in extensions if kw in f"{p}.{n}".lower()
        ]
        if not extensions:
            sys.exit(f"No extensions matched the filter: {args.filter}")

    total_tasks = len(extensions) * len(PLATFORMS)
    print(
        f"Found {len(extensions)} extension(s) × {len(PLATFORMS)} platform(s) "
        f"= {total_tasks} download task(s)  [workers: {args.workers}]\n"
    )

    counters: Dict[str, Dict[str, int]] = {
        folder_name: {"ok": 0, "fail": 0} for _, folder_name in PLATFORMS
    }

    with ThreadPoolExecutor(max_workers=args.workers) as executor:
        futures: Dict[Future[Tuple[bool, str]], str] = {}
        for platform_id, folder_name in PLATFORMS:
            for p, n, v in extensions:
                fut = executor.submit(
                    download_extension,
                    p, n, v,
                    platform_id,
                    platform_dirs[platform_id],
                    args.overwrite,
                )
                futures[fut] = folder_name

        for future in as_completed(futures):
            folder_name = futures[future]
            ok, msg = future.result()
            print(f"[{folder_name:7s}] {msg}")
            if ok:
                counters[folder_name]["ok"] += 1
            else:
                counters[folder_name]["fail"] += 1

    print("\n--- Download summary ---")
    for _, folder_name in PLATFORMS:
        c = counters[folder_name]
        print(f"  {folder_name:7s}: {c['ok']} succeeded, {c['fail']} failed")
    print(f"\nFiles saved to: {root_output}")


if __name__ == "__main__":
    main()
