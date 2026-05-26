# VS Code Extension Bulk Downloader — Agent Instructions

> User-facing documentation: [README.md](README.md)

## Project Overview

Single-script Python tool that downloads all locally installed VS Code extensions
as `.vsix` files, for both **Windows (`win32-x64`)** and **Linux (`linux-x64`)**
targets, organised in separate subdirectories.

| File | Purpose |
|------|---------|
| `download.py` | Main script — discovery, download, CLI |
| `install_extension.ps1` | Batch-install downloaded `.vsix` files on Windows |
| `install_extension.sh` | Batch-install downloaded `.vsix` files on Linux/macOS |
| `visx/windows/` | Default output for Windows builds |
| `visx/linux/` | Default output for Linux builds |

> **Note:** The script filename is intentionally misspelled (`download.py`).
> Do **not** rename it.

---

## Running the Script

```bash
# Download all extensions (default output: ./vsix_downloads/)
python download.py

# Specify output directory
python download.py -o ./visx

# Filter by keyword (case-insensitive match on publisher.name)
python download.py --filter python -o ./visx

# Overwrite existing files; 8 concurrent threads
python download.py --overwrite --workers 8

# Custom extensions directory (e.g. VS Code Insiders)
python download.py --ext-dir "$env:USERPROFILE\.vscode-insiders\extensions"
```

**No third-party dependencies** — standard library only (`json`, `urllib`,
`concurrent.futures`, `argparse`, `pathlib`), plus [`requests`](https://pypi.org/project/requests/) for HTTP downloads.

---

## Architecture

### Extension Discovery

Extensions are read directly from `~/.vscode/extensions` by parsing each
subdirectory's `package.json` for `publisher`, `name`, and `version`.
The VS Code CLI (`code --list-extensions`) is **not used** — it does not pipe
output through Python's `subprocess` on Windows.

### Download Strategy

For each extension × platform pair:

1. Request `?targetPlatform=<platform>` from the Marketplace API.
2. If HTTP 404, fall back to the universal package (no `targetPlatform`).
3. File is named `publisher.name-version-platform.vsix` and written to
   `<output>/<platform-folder>/`.

### Key Constants

```python
MARKETPLACE_BASE_URL  # Marketplace REST endpoint template
PLATFORMS             # List of (platform_id, folder_name) pairs
```

To add a new platform (e.g. `darwin-arm64`), append an entry to `PLATFORMS`.

---

## Code Conventions

- **Python 3.8+** — uses `List`, `Dict`, `Tuple`, `Optional` from `typing` for annotations.
- **Type hints required** on all function signatures and non-trivial local variables
  (e.g. `extensions: list[tuple[str, str, str]] = []`, `futures: dict[Future[tuple[bool, str]], str]`).
- **Numpy-style docstrings** on all public functions (`Parameters`, `Returns` sections).
- **English-only** comments, docstrings, and `print` output.
- Inline comments explain *why*, not *what*.
- `# noqa: BLE001` suppresses broad-exception lint warnings on intentional catch-alls.

See [README.md](README.md) for user-facing usage documentation.

---

## Common Pitfalls

- `code.cmd` on Windows does not forward stdout through Python `subprocess`
  pipes — always use the `package.json` scan approach for extension discovery.
- The `.vsix` output directory is excluded from `.gitignore` by default; avoid
  committing large binary files.
- The Marketplace occasionally returns a universal package even when a
  platform-specific URL is requested — the `(universal fallback)` log note
  flags this case; it is not an error.
