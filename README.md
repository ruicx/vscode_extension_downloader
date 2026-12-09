# VS Code Offline Bundle

Prepare the Windows x64 System Installer, Linux x64 and ARM64 Remote - SSH runtimes,
and VSIX files on an internet-connected computer. Copy the output directory to
the offline network.

## Download

Use Python 3.8 or newer on the connected computer.

```powershell
python -m pip install requests
python download.py
```

`--mode all` is the default. Use `--mode vscode` to prepare the Windows
System Installer and both Linux Server and CLI pairs. Use `--mode extensions`
to prepare VSIX files and their manifest. You can run the two modes separately
with the same output directory to build one offline bundle.

The default selection includes installed extensions across local VS Code
profiles. The downloader follows the extension pack members and dependencies
declared in each VSIX and tries the installed versions first. It selects a
stable Marketplace version when the installed version is unavailable for a
target or a dependency is missing from the source profiles. The Windows bundle
always includes Remote - SSH and its extension pack members.

```powershell
# Download the installer and Server/CLI files
python download.py --mode vscode

# Download extensions and their dependencies
python download.py --mode extensions

# Change the output directory
python download.py -o ./offline

# Prepare a small bundle for testing
python download.py --extension charliermarsh.ruff --extension ms-vscode.cpptools-extension-pack

# Select extensions from a text file
python download.py --mode extensions --extension-file ./extensions.txt

# Filter installed extension IDs, including their dependencies
python download.py --filter python

# Adjust the number of concurrent VSIX downloads
python download.py --workers 8

# Scan an alternate extensions directory
python download.py --ext-dir "$env:USERPROFILE\.vscode-insiders\extensions"

# Re-download the files in the current bundle
python download.py --overwrite
```

Save `extensions.txt` as UTF-8 with one extension ID per line. The downloader
ignores blank lines and everything from `#` to the end of the line. An extension
absent from the local profiles uses a stable Marketplace version.

```text
# Python tooling
charliermarsh.ruff # Linter and formatter
ms-vscode.cpptools-extension-pack
```

```text
vsix_downloads/
├── client/
│   ├── build.json            # Pinned Stable version, commit, and installer SHA-256
│   └── VSCodeSetup-x64-<version>.exe
├── server/
│   ├── linux-x64/            # Server and Remote - SSH CLI archives
│   └── linux-arm64/          # Server and Remote - SSH CLI archives
├── windows/                  # Windows x64 VSIX files
├── linux/                    # Linux x64 VSIX files
├── linux-arm64/              # Linux ARM64 VSIX files
├── tasks.csv                 # Comma-separated package manifest, including failures
└── done.log                  # Relative paths downloaded during this run
```

The first run that downloads VS Code selects the current Stable build and pins
it in `client/build.json`. Later runs use the same commit for the client, Server,
and remote CLI. Rerun the downloader to add the System Installer to an older
bundle at its pinned commit. Choose a new output directory to prepare a newer
build. A nonzero exit status means at least one requested artifact failed. The
`file` column in `tasks.csv` lists the VSIX files validated for the current run.
In extensions-only mode, the manifest can also record a known built-in dependency
to check on the target Server when its archive is unavailable locally.

For Ubuntu 18.04 ARM64, also run the following command on the connected computer
with Docker's Linux engine available. Use the same `-o` value as `download.py`.

```powershell
python prepare_ubuntu1804_arm64.py -o ./vsix_downloads
```

This adds `server/linux-arm64/ubuntu-18.04-arm64.tar.gz`. The script takes the
runtime libraries from a pinned Ubuntu 20.04 ARM64 image and includes PatchELF
0.18.0. Docker only creates and exports a container, so an x86-64 build computer
can generate the archive.

VSIX filenames use `publisher.name-version-target.vsix`, where the target
is the requested platform. The `detail` column records whether the file is a
platform build or universal, and records version fallbacks and malformed
dependency declarations.
Directories can still contain packages from earlier runs, so use the paths listed
in the current log when transferring a subset.
Check the pinned client's extension compatibility when reopening an older
bundle with dependencies selected from the current Marketplace.

## Install on the offline network

### Windows development machine

Run `VSCodeSetup-x64-<version>.exe` from `client/` with administrator
permissions. Then open PowerShell as the user who will use VS Code and run
the following command from the directory containing the script and bundle.

```powershell
.\install_extension.ps1 -BundlePath .\vsix_downloads
```

The script checks the installed Windows x64 VS Code against
`client/build.json`. It installs the Windows VSIX entries from `tasks.csv`,
including Remote - SSH and the extensions available for local projects, into
the default VS Code profile.

### Linux SSH host

Copy `install_extension.sh` and the bundle to each host. To reduce the
transfer, keep `tasks.csv`, `client/build.json`, the host's two archives
under `server/`, and its VSIX folder (`linux/` for x86_64 or
`linux-arm64/` for ARM64). Run the script with Bash and Python 3.6 or newer
as the user who will connect through Remote - SSH.

```bash
bash install_extension.sh ./vsix_downloads
```

The script detects the host architecture and preinstalls the matching Server
and CLI under `~/.vscode-server` for the default **Use Exec Server** mode.
It uses that Server to install workspace extensions before the first VS Code
connection. Extensions that prefer the local UI, browser-only extensions, and
packages that contribute only themes, icons, keybindings, or snippets normally
stay on the client. Language packs can install on both sides.

For **Ubuntu 18.04 ARM64**, also copy `server/linux-arm64/ubuntu-18.04-arm64.tar.gz`
and use the same install command. The target needs kernel 4.18 or newer, the
stock Python 3.6 or newer, and Bash as the connecting account's login shell.
Run the installer as that account. It installs the runtime under
`~/.vscode-server/ubuntu-18.04-arm64` and adds a marked block at the start of
`~/.bashrc` so non-interactive SSH sessions pass the runtime paths to VS Code.
If you use `VSCODE_AGENT_FOLDER`, keep it consistent with the Server location
used by the client. [Microsoft's compatibility workaround](https://code.visualstudio.com/docs/remote/faq#_can-i-run-vs-code-server-on-older-linux-distributions)

To roll back, disconnect and stop the Server for this host. Remove the marked
`VS Code Ubuntu 18.04 ARM64 runtime` block from `~/.bashrc`, then remove the
runtime directory and each `cli/servers/Stable-<commit>/server` directory
installed with the workaround. Each of those Server builds contains an
absolute linker path set during installation.

Both scripts prefer `tasks.csv` and use the tab-separated `tasks.log` for older
bundles without a CSV. They use bundled VSIX files for dependencies and verify
the installed versions. A newer version already installed can cause a version
mismatch report because the scripts use VS Code's default downgrade protection.

Ubuntu 20.04, 22.04, 24.04, and openEuler 22 use the same archives for a given
architecture. Check the [Linux prerequisites](https://code.visualstudio.com/docs/remote/linux)
on each host. See the
[Remote - SSH offline preinstallation discussion](https://github.com/microsoft/vscode-remote-release/issues/9454)
for the upstream context on the Server directory layout.

To verify the example bundle in a clean SSH account, use Ruff's bundled binary
to lint and format a Python file. For C/C++, check IntelliSense, configure and
build a small CMake project, then hit a GDB breakpoint. The target host needs
a compiler, CMake, a build tool such as Make, and GDB for that test.
