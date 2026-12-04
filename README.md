# VS Code Offline Bundle

Prepare the Windows x64 editor, Linux x64 and ARM64 Remote - SSH runtimes,
and VSIX files on an internet-connected computer. Copy the output directory to
the offline network.

## Download

Use Python 3.8 or newer on the connected computer.

```powershell
python -m pip install requests
python download.py
```

The default selection includes installed extensions across local VS Code
profiles. The downloader follows the extension pack members and dependencies
declared in each VSIX and tries the installed versions first. It selects a
stable Marketplace version when the installed version is unavailable for a
target or a dependency is missing from the source profiles. The Windows bundle
always includes Remote - SSH and its extension pack members.

```powershell
# Change the output directory
python download.py -o ./offline

# Prepare a small bundle for testing
python download.py --extension charliermarsh.ruff --extension ms-vscode.cpptools-extension-pack

# Filter installed extension IDs, including their dependencies
python download.py --filter python

# Adjust the number of concurrent VSIX downloads
python download.py --workers 8

# Scan an alternate extensions directory
python download.py --ext-dir "$env:USERPROFILE\.vscode-insiders\extensions"

# Re-download the files in the current bundle
python download.py --overwrite
```

```text
vsix_downloads/
├── client/
│   ├── build.json            # Pinned Stable version, commit, and installer SHA-256
│   └── VSCodeUserSetup-x64-<version>.exe
├── server/
│   ├── linux-x64/            # Server and Remote - SSH CLI archives
│   └── linux-arm64/          # Server and Remote - SSH CLI archives
├── windows/                  # Windows x64 VSIX files
├── linux/                    # Linux x64 VSIX files
├── linux-arm64/              # Linux ARM64 VSIX files
├── tasks.log                 # Tab-separated package results, including failures
└── done.log                  # Relative paths downloaded during this run
```

The first run selects the current Stable build and pins it in
`client/build.json`. Later runs use the same commit for the client, Server,
and remote CLI. Choose a new output directory to prepare a newer build. A
nonzero exit status means at least one requested artifact failed. The
`file` column in `tasks.log` lists the VSIX files validated for the current run.

VSIX filenames use `publisher.name-version-target.vsix`, where the target
is the requested platform. The `detail` column records whether the file is a
platform build or universal, and records version fallbacks and malformed
dependency declarations.
Directories can still contain packages from earlier runs, so use the paths listed
in the current log when transferring a subset.
Check the pinned client's extension compatibility when reopening an older
bundle with dependencies selected from the current Marketplace.

## Install on the offline network

1. Run the Windows installer from `client/`. Open a new PowerShell window
   and run `code --version`. The second line is the commit used in the remote
   archive filenames.
2. Install the Remote - SSH VSIX and its bundle members from `windows/`.
   Supply a local VSIX path for each package. On recent VS Code releases,
   `code --do-not-include-pack-dependencies --install-extension <path-to-vsix>`
   lets you install each file explicitly. Install the Windows-side extensions
   you want to use in the same way.
3. Use `uname -m` on each SSH host. Copy both files from `server/linux-x64/`
   to an `x86_64` host, or from `server/linux-arm64/` to an `aarch64` host.
   Preinstall as the same Linux user that will connect over SSH. The commands
   below use the default Stable install location with Remote - SSH's
   **Use Exec Server** setting enabled.

```bash
# Run in the directory holding both archives. Use linux-arm64 on aarch64.
platform=linux-x64
commit=COMMIT_FROM_CODE_VERSION
root="$HOME/.vscode-server"
server_dir="$root/cli/servers/Stable-$commit/server"
mkdir -p "$server_dir"
tar -xzf "vscode-server-$platform-$commit.tar.gz" --strip-components=1 -C "$server_dir"
cli_dir=$(mktemp -d)
tar -xzf "vscode-cli-$platform-$commit.tar.gz" -C "$cli_dir"
install -m 755 "$cli_dir/code" "$root/code-$commit"
test -x "$root/code-$commit" && test -x "$server_dir/bin/code-server"
```

4. Connect with Remote - SSH. In that window, use **Extensions: Install from
   VSIX…** for the workspace extensions, choosing files from `linux/` or
   `linux-arm64/`. Copy any separately declared dependencies and install them
   from the bundle as well.

Ubuntu 20.04, 22.04, 24.04, and openEuler 22 use the same archives for a given
architecture. Check the [Linux prerequisites](https://code.visualstudio.com/docs/remote/linux)
on each host. See the
[Remote - SSH offline preinstallation discussion](https://github.com/microsoft/vscode-remote-release/issues/9454)
for the upstream context on the Server directory layout.

To verify the example bundle in a clean SSH account, use Ruff's bundled binary
to lint and format a Python file. For C/C++, check IntelliSense, configure and
build a small CMake project, then hit a GDB breakpoint. The target host needs
a compiler, CMake, a build tool such as Make, and GDB for that test.
