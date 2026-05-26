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
import requests
from collections import deque
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from pathlib import Path
from typing import Dict, Deque, List, Optional, Tuple

# Retry strategy applied to every session: 3 attempts with exponential back-off.
# Covers transient SSL EOF errors, connection resets, and 5xx responses.
# backoff_factor=1 waits 0 s, 1 s, 2 s between successive retries.
_RETRY = Retry(
    total=3,
    backoff_factor=1,
    status_forcelist=[429, 500, 502, 503, 504],
)


MARKETPLACE_BASE_URL = (
    "https://marketplace.visualstudio.com/_apis/public/gallery/"
    "publishers/{publisher}/vsextensions/{extension}/{version}/vspackage"
)

# Supported target platforms: (marketplace platform ID, output subdirectory name)
PLATFORMS: List[Tuple[Optional[str], str]] = [
    ("win32-x64", "windows"),
    ("linux-x64", "linux"),
]

# Number of times a failed download task is re-queued before being counted as failed.
MAX_TASK_RETRIES = 2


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
    last_url: str = ""
    session = requests.Session()
    session.mount("https://", HTTPAdapter(max_retries=_RETRY))
    session.mount("http://", HTTPAdapter(max_retries=_RETRY))
    session.headers.update({
        # "User-Agent": "Mozilla/5.0 (compatible; VSCodeExtDownloader/1.0)",
        # "Accept": "application/octet-stream",
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7',
        'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
        'Accept-Encoding': 'gzip, deflate, br',
        'Connection': 'keep-alive',
        'Upgrade-Insecure-Requests': '1',
        # 'Referer': 'https://www.google.com/' # 如果网站有防盗链机制，加上从哪个页面跳转过来的
    })
    for url, label in urls_to_try:
        last_url = url
        try:
            response = session.get(url, timeout=60)
            if response.status_code == 404:
                last_err = "HTTP 404: Not Found"
                continue  # platform build not available, try next URL
            response.raise_for_status()
            dest.write_bytes(response.content)
            size_kb = len(response.content) / 1024
            fallback_note = " (universal fallback)" if platform and label == "universal" else ""
            return True, f"[done] {filename}  ({size_kb:.1f} KB){fallback_note}"
        except requests.HTTPError as e:
            last_err = f"HTTP {e.response.status_code}: {e.response.reason}"
            break
        except requests.RequestException as e:
            last_err = f"network error: {e}"
            break
        except Exception as e:  # noqa: BLE001
            last_err = f"unexpected error: {e}"
            break

    return False, f"[fail] {filename}  {last_err}\n         url: {last_url}"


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
        f"= {total_tasks} download task(s)\n"
    )

    # Write the full task list once before downloading starts.
    tasks_log = root_output / "tasks.log"
    with tasks_log.open("w", encoding="utf-8") as f:
        for p, n, v in extensions:
            f.write(f"{p}.{n}  {v}\n")
    print(f"Task list  → {tasks_log}")

    # Done log is written incrementally so partial results survive interruption.
    done_log = root_output / "done.log"

    counters: Dict[str, Dict[str, int]] = {
        folder_name: {"ok": 0, "fail": 0} for _, folder_name in PLATFORMS
    }

    # Each queue entry: (publisher, name, version, platform_id, folder_name, retries_left)
    # Failed tasks are re-appended to the tail up to MAX_TASK_RETRIES times.
    Task = Tuple[str, str, str, Optional[str], str, int]
    queue: deque[Task] = deque()
    for platform_id, folder_name in PLATFORMS:
        for p, n, v in extensions:
            queue.append((p, n, v, platform_id, folder_name, MAX_TASK_RETRIES))

    done = 0
    done_log_f = done_log.open("w", encoding="utf-8")
    try:
        while queue:
            p, n, v, platform_id, folder_name, retries_left = queue.popleft()
            ok, msg = download_extension(
                p, n, v, platform_id, platform_dirs[platform_id], args.overwrite
            )
            if ok:
                done += 1
                counters[folder_name]["ok"] += 1
                print(f"[{done}/{total_tasks}] [{folder_name:7s}] {msg}")
                # Record only actual downloads (not skips) in the done log.
                if msg.startswith("[done]"):
                    done_log_f.write(msg.split()[1] + "\n")
                    done_log_f.flush()
            elif retries_left > 0:
                # Re-queue at the tail so other tasks proceed first.
                queue.append((p, n, v, platform_id, folder_name, retries_left - 1))
                print(
                    f"[{done}/{total_tasks}] [{folder_name:7s}] {msg}"
                    f"  (retry later, {retries_left} attempt(s) remaining)"
                )
            else:
                done += 1
                counters[folder_name]["fail"] += 1
                print(f"[{done}/{total_tasks}] [{folder_name:7s}] {msg}")
    except KeyboardInterrupt:
        print("\nInterrupted by user.", flush=True)
        done_log_f.close()
        sys.exit(130)
    finally:
        done_log_f.close()

    print(f"Done log   → {done_log}")
    print("\n--- Download summary ---")
    for _, folder_name in PLATFORMS:
        c = counters[folder_name]
        print(f"  {folder_name:7s}: {c['ok']} succeeded, {c['fail']} failed")
    print(f"\nFiles saved to: {root_output}")


if __name__ == "__main__":
    main()
