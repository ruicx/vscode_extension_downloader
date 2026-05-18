"""
VS Code 扩展批量下载工具
将当前已安装的 VS Code 扩展下载为 .vsix 文件到指定目录
支持同时下载 Windows (win32-x64) 和 Linux (linux-x64) 版本，分目录存放
"""

import json
import sys
import os
import argparse
import urllib.request
import urllib.error
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed


MARKETPLACE_BASE_URL = (
    "https://marketplace.visualstudio.com/_apis/public/gallery/"
    "publishers/{publisher}/vsextensions/{extension}/{version}/vspackage"
)

# 支持的目标平台：(平台标识, 子目录名称)
PLATFORMS: list[tuple[str | None, str]] = [
    ("win32-x64", "windows"),
    ("linux-x64", "linux"),
]


def default_ext_dir() -> Path:
    """返回 VS Code 默认扩展安装目录。"""
    return Path(os.environ.get("USERPROFILE", os.environ.get("HOME", "~"))) / ".vscode" / "extensions"


def get_installed_extensions(ext_dir: Path) -> list[tuple[str, str, str]]:
    """
    扫描 VS Code 扩展目录，读取每个扩展的 package.json 获取元信息。
    返回 [(publisher, extension_name, version), ...]
    """
    if not ext_dir.exists():
        sys.exit(f"错误：扩展目录不存在：{ext_dir}")

    extensions = []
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
            print(f"  [跳过] {d.name}：无法解析 package.json（{e}）")
    return extensions


def build_url(publisher: str, name: str, version: str, platform: str | None) -> str:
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
    platform: str | None,
    output_dir: Path,
    overwrite: bool = False,
) -> tuple[bool, str]:
    """
    从 VS Code Marketplace 下载单个扩展（指定目标平台）。
    若平台专属版本不存在（HTTP 404），自动回退下载通用版本。
    返回 (成功与否, 消息)
    """
    platform_tag = f"-{platform}" if platform else ""
    filename = f"{publisher}.{name}-{version}{platform_tag}.vsix"
    dest = output_dir / filename

    if dest.exists() and not overwrite:
        return True, f"[跳过] {filename}（文件已存在）"

    # 优先尝试平台专属版本，失败则回退通用版本
    urls_to_try: list[tuple[str, str]] = []
    if platform:
        urls_to_try.append((build_url(publisher, name, version, platform), f"平台版({platform})"))
    urls_to_try.append((build_url(publisher, name, version, None), "通用版"))

    last_err = ""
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
            fallback_note = "（通用版）" if platform and label == "通用版" else ""
            return True, f"[完成] {filename}  ({size_kb:.1f} KB){fallback_note}"
        except urllib.error.HTTPError as e:
            last_err = f"HTTP {e.code}: {e.reason}"
            if e.code == 404:
                continue  # 平台版不存在，尝试下一个
            break
        except urllib.error.URLError as e:
            last_err = f"网络错误: {e.reason}"
            break
        except Exception as e:  # noqa: BLE001
            last_err = f"未知错误: {e}"
            break

    return False, f"[失败] {filename}  {last_err}"


def main() -> None:
    parser = argparse.ArgumentParser(
        description="将已安装的 VS Code 扩展批量下载为 .vsix 文件（支持多平台）"
    )
    parser.add_argument(
        "-o",
        "--output",
        default="vsix_downloads",
        help="根保存目录（默认：./vsix_downloads），windows/linux 版本分别存入子目录",
    )
    parser.add_argument(
        "--ext-dir",
        default=None,
        help="VS Code 扩展目录（默认：~/.vscode/extensions）",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="覆盖已存在的文件",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=4,
        help="并发下载线程数（默认：4）",
    )
    parser.add_argument(
        "--filter",
        metavar="KEYWORD",
        help="只下载 publisher.name 中包含该关键字的扩展（不区分大小写）",
    )
    args = parser.parse_args()

    ext_dir = Path(args.ext_dir).resolve() if args.ext_dir else default_ext_dir()
    root_output = Path(args.output).resolve()

    # 为每个平台创建子目录
    platform_dirs: dict[str, Path] = {}
    for platform_id, folder_name in PLATFORMS:
        d = root_output / folder_name
        d.mkdir(parents=True, exist_ok=True)
        platform_dirs[platform_id] = d

    print(f"扩展目录：{ext_dir}")
    print(f"根保存目录：{root_output}")
    for platform_id, folder_name in PLATFORMS:
        print(f"  ├─ {folder_name}/  ({platform_id})")
    print()

    print("正在获取已安装的扩展列表…")
    extensions = get_installed_extensions(ext_dir)
    if not extensions:
        sys.exit("未找到任何已安装的扩展。")

    if args.filter:
        kw = args.filter.lower()
        extensions = [
            (p, n, v) for p, n, v in extensions if kw in f"{p}.{n}".lower()
        ]
        if not extensions:
            sys.exit(f"没有扩展匹配关键字：{args.filter}")

    total_tasks = len(extensions) * len(PLATFORMS)
    print(f"共找到 {len(extensions)} 个扩展 × {len(PLATFORMS)} 个平台 = {total_tasks} 个下载任务")
    print(f"并发线程数：{args.workers}\n")

    counters: dict[str, dict[str, int]] = {
        folder_name: {"ok": 0, "fail": 0} for _, folder_name in PLATFORMS
    }

    with ThreadPoolExecutor(max_workers=args.workers) as executor:
        futures: dict = {}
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

    print("\n--- 下载结果 ---")
    for _, folder_name in PLATFORMS:
        c = counters[folder_name]
        print(f"  {folder_name:7s}：成功 {c['ok']} 个，失败 {c['fail']} 个")
    print(f"\n文件保存在：{root_output}")


if __name__ == "__main__":
    main()
