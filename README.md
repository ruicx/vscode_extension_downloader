# VS Code Extension Bulk Downloader

Download all locally installed VS Code extensions as `.vsix` files — for both
**Windows (`win32-x64`)** and **Linux (`linux-x64`)** targets — in one command.
Useful for air-gapped environments or setting up a new machine without internet.

## Requirements

- Python **3.10+** (uses `str | None` union syntax)
- No third-party packages — standard library only

## Quick Start

```bash
# Download everything into ./vsix_downloads/
python downlaod.py

# Use a custom output directory
python downlaod.py -o ./visx
```

Output structure:

```
visx/
├── windows/   # win32-x64 builds
└── linux/     # linux-x64 builds
```

Each file is named `publisher.name-version-platform.vsix`.
Extensions without a platform-specific build are saved as a universal fallback
and are tagged `(universal fallback)` in the console output.

## CLI Reference

| Flag | Default | Description |
|------|---------|-------------|
| `-o`, `--output` | `./vsix_downloads` | Root output directory |
| `--ext-dir` | `~/.vscode/extensions` | VS Code extensions directory to scan |
| `--filter KEYWORD` | _(all)_ | Case-insensitive filter on `publisher.name` |
| `--overwrite` | off | Re-download and overwrite existing files |
| `--workers N` | `4` | Concurrent download threads |

### Examples

```bash
# Only Python-related extensions, 8 threads
python downlaod.py --filter python -o ./visx --workers 8

# Overwrite all files (re-download)
python downlaod.py -o ./visx --overwrite

# VS Code Insiders extensions (Windows)
python downlaod.py --ext-dir "$env:USERPROFILE\.vscode-insiders\extensions"
```

## Installing the Downloaded Extensions

**Windows** — run from the `windows/` directory:

```powershell
.\install_extension.ps1
```

**Linux / macOS** — run from the `linux/` directory:

```bash
bash install_extension.sh
```

## Adding More Platforms

Edit the `PLATFORMS` list at the top of `downlaod.py`:

```python
PLATFORMS: list[tuple[str | None, str]] = [
    ("win32-x64",   "windows"),
    ("linux-x64",   "linux"),
    ("darwin-arm64", "mac-arm"),   # add new entries here
]
```

## How It Works

1. **Discovery** — scans `~/.vscode/extensions` and reads each extension's
   `package.json` for `publisher`, `name`, and `version`. The VS Code CLI
   (`code --list-extensions`) is intentionally avoided because it does not pipe
   output through Python's `subprocess` on Windows.

2. **Download** — for each extension × platform:
   - Requests `?targetPlatform=<platform>` from the VS Code Marketplace REST API.
   - Falls back to the universal package on HTTP 404.
   - Writes the `.vsix` file to the platform subdirectory.

3. **Concurrency** — all tasks across all platforms are dispatched into a single
   `ThreadPoolExecutor`, so Windows and Linux downloads run in parallel.
