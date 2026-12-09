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
server_root=${VSCODE_AGENT_FOLDER:-"$HOME/.vscode-server"}
archives="$bundle/server/$platform"
runtime=
if [[ $platform == linux-arm64 && -r /etc/os-release ]] && (
    # shellcheck source=/dev/null
    . /etc/os-release
    [[ ${ID:-} == ubuntu && ${VERSION_ID:-} == 18.04 ]]
); then
    kernel=$(uname -r)
    if [[ ! $kernel =~ ^([0-9]+)\.([0-9]+) ]] ||
        (( BASH_REMATCH[1] < 4 || (BASH_REMATCH[1] == 4 && BASH_REMATCH[2] < 18) )); then
        printf 'Ubuntu 18.04 ARM64 requires Linux kernel 4.18 or newer (found %s).\n' "$kernel" >&2
        exit 2
    fi
    account=$(getent passwd "$(id -u)")
    if [[ ${account##*:} != */bash ]]; then
        printf 'Ubuntu 18.04 ARM64 requires Bash as the Remote - SSH account login shell.\n' >&2
        exit 2
    fi
    runtime_archive="$archives/ubuntu-18.04-arm64.tar.gz"
    if [[ ! -f "$runtime_archive" ]]; then
        printf 'Missing %s. Run prepare_ubuntu1804_arm64.py on the connected computer.\n' "$runtime_archive" >&2
        exit 2
    fi
    server_root=$(realpath -m -- "$server_root")
    runtime="$server_root/ubuntu-18.04-arm64"
fi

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

server_dir="$server_root/cli/servers/Stable-$commit/server"
server_cli="$server_dir/bin/code-server"
remote_cli="$server_root/code-$commit"
stage=
bashrc_stage=
trap '[[ -z $stage ]] || rm -rf -- "$stage"; [[ -z $bashrc_stage ]] || rm -f -- "$bashrc_stage"' EXIT

if [[ ! -x "$server_cli" || ! -x "$remote_cli" || ( -n $runtime && ! -d $runtime ) ]]; then
    mkdir -p -- "$(dirname -- "$server_dir")"
    stage=$(mktemp -d "$server_root/.offline-install.XXXXXXXX")

    if [[ -n $runtime && ! -d $runtime ]]; then
        mkdir -- "$stage/runtime"
        tar -xzf "$runtime_archive" -C "$stage/runtime"
        if [[ ! -x "$stage/runtime/bin/patchelf" || ! -x "$stage/runtime/lib/ld-linux-aarch64.so.1" ||
              ! -f "$stage/runtime/lib/libc.so.6" || ! -f "$stage/runtime/lib/libstdc++.so.6" ||
              ! -f "$stage/runtime/lib/libgcc_s.so.1" ]] ||
            ! "$stage/runtime/bin/patchelf" --version; then
            printf 'Invalid or incompatible Ubuntu 18.04 ARM64 runtime: %s\n' "$runtime_archive" >&2
            exit 1
        fi
        mv -T -- "$stage/runtime" "$runtime"
    fi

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

if [[ -n $runtime ]]; then
    export VSCODE_SERVER_CUSTOM_GLIBC_LINKER="$runtime/lib/ld-linux-aarch64.so.1"
    export VSCODE_SERVER_CUSTOM_GLIBC_PATH="$runtime/lib"
    export VSCODE_SERVER_PATCHELF_PATH="$runtime/bin/patchelf"
fi

if ! server_version=$("$server_cli" --version); then
    printf '%s\n' "$server_version" >&2
    exit 1
fi
if ! grep -Fxq -- "$commit" <<< "$server_version"; then
    printf 'Server at %s does not match bundle commit %s.\n' "$server_dir" "$commit" >&2
    exit 1
fi

if [[ -n $runtime ]]; then
    if ! interpreter=$("$VSCODE_SERVER_PATCHELF_PATH" --print-interpreter "$server_dir/node") ||
        [[ $interpreter != "$VSCODE_SERVER_CUSTOM_GLIBC_LINKER" ]] ||
        ! loaded=$("$VSCODE_SERVER_CUSTOM_GLIBC_LINKER" --list "$server_dir/node") ||
        ! grep -Fq -- "$runtime/lib/libc.so.6" <<< "$loaded" ||
        ! grep -Fq -- "$runtime/lib/libstdc++.so.6" <<< "$loaded"; then
        printf 'VS Code Server did not load the packaged Ubuntu ARM64 runtime.\n' >&2
        exit 1
    fi
fi

python3 - "$bundle" "$platform" "$folder" "$server_cli" "$server_root" <<'PY'
"""Install the Linux workspace packages directly into VS Code Server."""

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


def use_on_server(extension_id: str, manifest: "dict[str, object]") -> bool:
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


def installed_versions() -> "set[str]":
    """Return the IDs and versions reported by the destination Server."""
    output = subprocess.check_output(cli + ["--list-extensions", "--show-versions"], universal_newlines=True)
    return {line.strip().lower() for line in output.splitlines()}


selected: "dict[str, Path]" = {}
seen: "set[str]" = set()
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

if [[ -n $runtime ]]; then
    # Bash reads this file for SSH commands. Put the exports before any early return.
    bashrc=$(readlink -f -- "$HOME/.bashrc")
    bashrc_stage=$(mktemp -- "${bashrc}.vscode.XXXXXXXX")
    begin='# BEGIN VS Code Ubuntu 18.04 ARM64 runtime'
    end='# END VS Code Ubuntu 18.04 ARM64 runtime'
    {
        printf '%s\n' "$begin"
        printf 'export VSCODE_SERVER_CUSTOM_GLIBC_LINKER=%q\n' "$VSCODE_SERVER_CUSTOM_GLIBC_LINKER"
        printf 'export VSCODE_SERVER_CUSTOM_GLIBC_PATH=%q\n' "$VSCODE_SERVER_CUSTOM_GLIBC_PATH"
        printf 'export VSCODE_SERVER_PATCHELF_PATH=%q\n' "$VSCODE_SERVER_PATCHELF_PATH"
        printf '%s\n' "$end"
    } > "$bashrc_stage"
    if [[ -e "$bashrc" ]]; then
        if ! awk -v begin="$begin" -v end="$end" '
            $0 == begin { if (seen) exit 1; seen = inside = 1; next }
            $0 == end { if (!inside) exit 1; inside = 0; next }
            !inside { print }
            END { if (inside) exit 1 }
        ' "$bashrc" >> "$bashrc_stage"; then
            printf 'Cannot update the VS Code runtime block in %s.\n' "$bashrc" >&2
            exit 1
        fi
        chmod --reference="$bashrc" -- "$bashrc_stage"
    fi
    if ! cmp -s -- "$bashrc" "$bashrc_stage"; then
        mv -T -- "$bashrc_stage" "$bashrc"
    fi
fi
