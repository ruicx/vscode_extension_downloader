#!/bin/bash
set -euo pipefail

if [[ $# -ne 1 ]]; then
    printf 'Usage: bash %s BUNDLE_DIRECTORY\n' "$0" >&2
    exit 2
fi

case "$(uname -s):$(uname -m)" in
    Linux:x86_64) platform=linux-x64; folder=linux ;;
    Linux:aarch64|Linux:arm64) platform=linux-arm64; folder=linux-arm64 ;;
    *) printf 'This installer requires an x86_64 or ARM64 Linux host.\n' >&2; exit 2 ;;
esac

bundle=$(cd -- "$1" && pwd -P)
command -v python3 >/dev/null || { printf 'Python 3 is required to read the bundle manifest.\n' >&2; exit 2; }
commit=$(python3 - "$bundle/client/build.json" <<'PY'
import json
import re
import sys
from pathlib import Path

commit = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8")).get("version", "")
if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
    sys.exit("Invalid VS Code commit in client/build.json.")
print(commit)
PY
)

server_root=${VSCODE_AGENT_FOLDER:-"$HOME/.vscode-server"}
server_dir="$server_root/cli/servers/Stable-$commit/server"
server_cli="$server_dir/bin/code-server"
remote_cli="$server_root/code-$commit"
archives="$bundle/server/$platform"

if [[ ! -x "$server_cli" || ! -x "$remote_cli" ]]; then
    mkdir -p -- "$(dirname -- "$server_dir")"
    stage=$(mktemp -d "$server_root/.offline-install.XXXXXXXX")
    trap 'rm -rf -- "$stage"' EXIT

    if [[ ! -x "$server_cli" ]]; then
        if [[ -e "$server_dir" ]]; then
            printf 'Existing Server directory is incomplete: %s\n' "$server_dir" >&2
            exit 1
        fi
        mkdir -- "$stage/server"
        tar -xzf "$archives/vscode-server-$platform-$commit.tar.gz" \
            --strip-components=1 -C "$stage/server"
        test -x "$stage/server/bin/code-server"
        test -x "$stage/server/node"
        mv -T -- "$stage/server" "$server_dir"
    fi

    if [[ ! -x "$remote_cli" ]]; then
        if [[ -e "$remote_cli" ]]; then
            printf 'Existing Remote - SSH CLI is incomplete: %s\n' "$remote_cli" >&2
            exit 1
        fi
        tar -xzf "$archives/vscode-cli-$platform-$commit.tar.gz" -C "$stage"
        test -x "$stage/code"
        mv -T -- "$stage/code" "$remote_cli"
    fi
fi

server_version=$("$server_cli" --version)
if ! grep -Fxq -- "$commit" <<< "$server_version"; then
    printf 'Server at %s does not match bundle commit %s.\n' "$server_dir" "$commit" >&2
    exit 1
fi

python3 - "$bundle" "$platform" "$folder" "$server_cli" "$server_root" <<'PY'
"""Install the Linux workspace packages directly into VS Code Server."""

from __future__ import annotations

import csv
import json
import re
import subprocess
import sys
from pathlib import Path
from zipfile import ZipFile

bundle, platform, folder, server_cli, server_root = sys.argv[1:]
root = Path(bundle)
cli = [server_cli, "--server-data-dir", server_root]
product = json.loads((Path(server_cli).parent.parent / "product.json").read_bytes())
product_kinds = {key.lower(): kinds for key, kinds in (product.get("extensionKind") or {}).items()}


def use_on_server(extension_id: str, manifest: dict[str, object]) -> bool:
    """Select workspace packages using the product and VSIX manifests."""
    contributes = manifest.get("contributes") or {}
    if isinstance(contributes, dict) and contributes.get("localizations"):
        return True

    kinds = product_kinds.get(extension_id) or manifest.get("extensionKind")
    if isinstance(kinds, str):
        kinds = [kinds]
    if isinstance(kinds, list) and kinds:
        desktop_kinds = [kind for kind in kinds if kind in ("ui", "workspace")]
        return bool(desktop_kinds and desktop_kinds[0] == "workspace")

    if manifest.get("main"):
        return True
    if manifest.get("browser"):
        return False
    if manifest.get("extensionDependencies") or manifest.get("extensionPack"):
        return True
    local_contributions = {"themes", "iconThemes", "productIconThemes", "keybindings", "snippets"}
    return not (isinstance(contributes, dict) and contributes and contributes.keys() <= local_contributions)


def installed_versions() -> set[str]:
    """Return the IDs and versions reported by the destination Server."""
    output = subprocess.check_output(cli + ["--list-extensions", "--show-versions"], text=True)
    return {line.strip().lower() for line in output.splitlines()}


selected: dict[str, Path] = {}
seen: set[str] = set()
tasks_path = root / "tasks.csv"
delimiter = ","
if not tasks_path.exists():
    tasks_path = root / "tasks.log"
    delimiter = "\t"
with tasks_path.open(encoding="utf-8", newline="") as stream:
    for row in csv.DictReader(stream, delimiter=delimiter):
        if row["platform"] != platform:
            continue
        extension_id, version = row["id"], row["version"]
        if row["status"] == "failed":
            sys.exit(f"The {platform} bundle has a failed download for {extension_id}. See {tasks_path.name}.")
        if row["status"] not in ("cached", "downloaded"):
            continue

        expected = f"{folder}/{extension_id}-{version}-{platform}.vsix"
        if (
            not re.fullmatch(r"[a-z0-9][a-z0-9-]*\.[a-z0-9][a-z0-9-]*", extension_id, re.I | re.ASCII)
            or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[a-zA-Z0-9.-]+)?(?:\+[a-zA-Z0-9.-]+)?", version)
            or row["file"] != expected
            or extension_id.lower() in seen
        ):
            sys.exit(f"Invalid or duplicate package entry for {extension_id} in {tasks_path.name}.")
        seen.add(extension_id.lower())

        with ZipFile(root / expected) as archive:
            manifest = json.loads(archive.read("extension/package.json"))
        identity = f"{manifest['publisher']}.{manifest['name']}".lower()
        if identity != extension_id.lower() or manifest["version"] != version:
            sys.exit(f"VSIX identity does not match {tasks_path.name}: {expected}.")
        if use_on_server(identity, manifest):
            selected[f"{identity}@{version.lower()}"] = root / expected

if not seen:
    sys.exit(f"No {platform} packages found in {tasks_path.name}.")
if not selected:
    print(f"The bundle contains no workspace packages for {platform}.")
    sys.exit(0)

installed = installed_versions()
pending = [str(path) for version, path in selected.items() if version not in installed]
failed = False
for start in range(0, len(pending), 12):
    command = cli + ["--do-not-include-pack-dependencies"]
    for path in pending[start : start + 12]:
        command.extend(("--install-extension", path))
    failed |= subprocess.run(command, check=False).returncode != 0

missing = sorted(selected.keys() - installed_versions())
if failed or missing:
    sys.exit("Installation did not fully match the bundle. Check the CLI output and these versions: " + ", ".join(missing))
print(f"Verified {len(selected)} workspace extensions in VS Code Server ({platform}).")
PY
