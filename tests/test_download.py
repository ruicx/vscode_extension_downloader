"""Regression tests for offline bundle discovery, integrity, and dependency resolution."""

from __future__ import annotations

import csv
import io
import json
import tarfile
import unittest
from collections import Counter
from contextlib import redirect_stderr
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch
from zipfile import ZipFile

import requests

import download


def sample_vsix(target: str, dependencies: tuple[str, ...] = ()) -> bytes:
    """Return a minimal valid VSIX with the given TargetPlatform."""
    stream = io.BytesIO()
    with ZipFile(stream, "w") as archive:
        archive.writestr(
            "extension.vsixmanifest",
            '<PackageManifest><Metadata><Identity Publisher="sample" Id="lint" '
            f'Version="1.0.0" TargetPlatform="{target}" /></Metadata></PackageManifest>',
        )
        archive.writestr(
            "extension/package.json",
            json.dumps({
                "publisher": "sample",
                "name": "lint",
                "version": "1.0.0",
                "extensionDependencies": list(dependencies),
            }),
        )
    return stream.getvalue()


class DownloadTests(unittest.TestCase):
    """Verify the offline bundle behavior with local artifacts and mock responses."""

    def test_first_run_pins_build_metadata(self) -> None:
        """Write build metadata once and reuse the same commit on the next run."""
        metadata = {"productVersion": "1.2.3", "version": "a" * 40, "sha256hash": "b" * 64}
        session = MagicMock(spec=requests.Session)
        response = session.get.return_value.__enter__.return_value
        response.json.return_value = metadata
        with TemporaryDirectory() as temporary:
            client = Path(temporary)
            expected = (metadata["productVersion"], metadata["version"], metadata["sha256hash"])
            self.assertEqual(download.vscode_build(session, client), expected)
            self.assertEqual(download.vscode_build(session, client), expected)
            pinned = json.loads((client / "build.json").read_text(encoding="utf-8"))
            self.assertEqual(pinned, {**metadata, "installerTarget": "win32-x64"})
        session.get.assert_called_once_with(
            f"{download.UPDATE_URL}/api/update/win32-x64/stable/latest", timeout=(15, 60)
        )

    def test_download_modes_only_run_requested_work(self) -> None:
        """Keep unrelated files intact and default to downloading both sets."""
        for mode, expect_vscode, expect_extensions in (
            (None, True, True),
            ("all", True, True),
            ("vscode", True, False),
            ("extensions", False, True),
        ):
            with self.subTest(mode=mode), TemporaryDirectory() as temporary:
                output = Path(temporary).resolve()
                tasks = output / "tasks.csv"
                done = output / "done.log"
                legacy_tasks = output / "tasks.log"
                legacy_tasks.write_text("legacy manifest", encoding="utf-8")
                for log in (tasks, done):
                    log.write_text("previous run", encoding="utf-8")
                args = ["download.py", "--output", str(output)]
                if mode is not None:
                    args.extend(("--mode", mode))
                with patch("sys.argv", args), patch.object(
                    download, "get_installed_extensions", return_value={"sample.lint": "1.0.0"}
                ) as discover, patch.object(
                    download, "download_vscode", return_value=(0, {}, set())
                ) as vscode, patch.object(
                    download, "cached_vscode_builtins", return_value=({}, set())
                ) as cached, patch.object(
                    download, "download_extensions", return_value=0
                ) as extensions:
                    self.assertEqual(download.main(), 0)
                self.assertEqual(vscode.called, expect_vscode)
                self.assertEqual(discover.called, expect_extensions)
                self.assertEqual(extensions.called, expect_extensions)
                self.assertEqual(cached.called, mode == "extensions")
                self.assertEqual(legacy_tasks.read_text(encoding="utf-8"), "legacy manifest")
                if expect_extensions:
                    self.assertEqual(extensions.call_args.args[4], ["sample.lint"])
                    self.assertEqual(tasks.read_text(encoding="utf-8"), "")
                else:
                    for log in (tasks, done):
                        self.assertEqual(log.read_text(encoding="utf-8"), "previous run")

    def test_extension_file_selects_ids_without_a_local_profile(self) -> None:
        """Read a UTF-8 list and pass normalized IDs to the downloader."""
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "extensions.txt"
            source.write_text(
                "# Selected extensions\n  # Build tools\n Sample.Lint \n\nsample.build # Optional\n",
                encoding="utf-8-sig",
            )
            args = [
                "download.py", "--mode", "extensions", "--extension-file", str(source),
                "--output", str(root / "bundle"),
            ]
            with patch("sys.argv", args), patch.object(
                download, "get_installed_extensions", side_effect=FileNotFoundError("missing profile")
            ), patch.object(
                download, "cached_vscode_builtins", return_value=({}, set())
            ), patch.object(download, "download_extensions", return_value=0) as extensions:
                self.assertEqual(download.main(), 0)
            self.assertEqual(extensions.call_args.args[1], {})
            self.assertEqual(extensions.call_args.args[4], ["sample.lint", "sample.build"])

    def test_extension_file_rejects_unusable_lists(self) -> None:
        """Stop before creating output when the requested list cannot be used."""
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "extensions.txt"
            output = root / "bundle"
            args = [
                "download.py", "--mode", "extensions", "--extension-file", str(source),
                "--output", str(output),
            ]
            for content, message in (
                (None, "Could not read extension list"),
                (" \n\n", "Extension list is empty"),
                ("# Only comments\n", "Extension list is empty"),
                ("sample.lint\ninvalid\n", "invalid extension ID"),
            ):
                with self.subTest(content=content):
                    if content is not None:
                        source.write_text(content, encoding="utf-8")
                    with patch("sys.argv", args), patch.object(
                        download, "get_installed_extensions", return_value={}
                    ), redirect_stderr(io.StringIO()) as stderr, self.assertRaises(SystemExit) as result:
                        download.main()
                    self.assertEqual(result.exception.code, 2)
                    self.assertIn(message, stderr.getvalue())
                    self.assertFalse(output.exists())

    def test_legacy_bundle_uses_system_installer_for_same_commit(self) -> None:
        """Replace the User Installer digest while preserving the pinned commit."""
        legacy = {"productVersion": "1.2.3", "version": "a" * 40, "sha256hash": "b" * 64}
        system = {**legacy, "sha256hash": "c" * 64}
        session = MagicMock(spec=requests.Session)
        session.get.return_value.__enter__.return_value.json.return_value = system
        with TemporaryDirectory() as temporary:
            client = Path(temporary)
            path = client / "build.json"
            path.write_text(json.dumps(legacy), encoding="utf-8")
            self.assertEqual(download.vscode_build(session, client), ("1.2.3", "a" * 40, "c" * 64))
            self.assertEqual(
                json.loads(path.read_text(encoding="utf-8")),
                {**system, "installerTarget": "win32-x64"},
            )
        session.get.assert_called_once_with(
            f"{download.UPDATE_URL}/api/versions/commit:{'a' * 40}/win32-x64/stable",
            timeout=(15, 60),
        )

    def test_legacy_bundle_keeps_metadata_if_system_commit_differs(self) -> None:
        """Reject metadata for a different commit before updating the bundle."""
        legacy = {"productVersion": "1.2.3", "version": "a" * 40, "sha256hash": "b" * 64}
        session = MagicMock(spec=requests.Session)
        response = session.get.return_value.__enter__.return_value
        response.json.return_value = {**legacy, "version": "c" * 40}
        with TemporaryDirectory() as temporary:
            client = Path(temporary)
            path = client / "build.json"
            path.write_text(json.dumps(legacy), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "does not match the pinned"):
                download.vscode_build(session, client)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), legacy)

    def test_profile_scan_includes_other_profiles_and_preserves_default_version(self) -> None:
        """Include additional profile packages and ignore obsolete directories."""
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "extensions.json").write_text(
                '[{"identifier":{"id":"sample.lint"},"version":"1.0.0"}]',
                encoding="utf-8",
            )
            (root / ".obsolete").write_text('{"sample.old-1.0.0": true}', encoding="utf-8")
            for name, version in (("lint", "2.0.0"), ("build", "1.0.0"), ("old", "1.0.0")):
                package = root / f"sample.{name}-{version}" / "package.json"
                package.parent.mkdir()
                package.write_text(
                    json.dumps({"publisher": "sample", "name": name, "version": version}),
                    encoding="utf-8",
                )
            installed = download.get_installed_extensions(root)
        self.assertEqual(installed, {"sample.lint": "1.0.0", "sample.build": "1.0.0"})

    def test_wrong_platform_uses_only_validated_universal_fallback(self) -> None:
        """Replace a mislabeled cache only after validating the fallback package."""
        with TemporaryDirectory() as temporary:
            destination = Path(temporary) / "sample.lint-1.0.0-linux-arm64.vsix"
            wrong_platform = sample_vsix("linux-x64")
            universal = sample_vsix("")
            destination.write_bytes(wrong_platform)
            session = MagicMock(spec=requests.Session)
            response = session.get.return_value.__enter__.return_value
            response.iter_content.side_effect = [iter([wrong_platform]), iter([universal])]
            status, package = download.download_extension(
                session, "sample.lint", "1.0.0", "linux-arm64", destination, False
            )
            self.assertEqual(destination.read_bytes(), universal)
        self.assertEqual((status, package.platform), ("downloaded", ""))
        self.assertEqual(session.get.call_count, 2)
        self.assertTrue(session.get.call_args_list[0].args[0].endswith("?targetPlatform=linux-arm64"))
        self.assertNotIn("targetPlatform", session.get.call_args_list[1].args[0])

    def test_failed_validation_preserves_existing_package(self) -> None:
        """Keep the previous file when a replacement is corrupt."""
        with TemporaryDirectory() as temporary:
            destination = Path(temporary) / "sample.lint-1.0.0-linux-arm64.vsix"
            valid = sample_vsix("linux-arm64")
            destination.write_bytes(valid)
            session = MagicMock(spec=requests.Session)
            response = session.get.return_value.__enter__.return_value
            response.iter_content.return_value = iter([b"not a zip archive"])
            with self.assertRaises(ValueError):
                download.download_extension(
                    session, "sample.lint", "1.0.0", "linux-arm64", destination, True
                )
            self.assertEqual(destination.read_bytes(), valid)
            self.assertEqual(list(destination.parent.iterdir()), [destination])

    def test_invalid_dependency_does_not_discard_parent_vsix(self) -> None:
        """Keep a valid package and warn about a dependency without its publisher."""
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "package.vsix"
            path.write_bytes(sample_vsix("", ("latex", "sample.valid")))
            package = download.read_vsix(path, "sample.lint", "1.0.0", "linux-arm64")
        self.assertEqual(package.dependencies, ("sample.valid",))
        self.assertEqual(package.dependency_warnings, ("extensionDependencies: invalid extension ID 'latex'",))

    def test_unpinned_dependency_uses_stable_compatible_version(self) -> None:
        """Reject versions for other architectures and prereleases in the version query."""
        versions = [
            {"version": "3.0.0", "targetPlatform": "win32-x64"},
            {
                "version": "2.0.0",
                "targetPlatform": "linux-arm64",
                "properties": [{"key": "Microsoft.VisualStudio.Code.PreRelease", "value": "true"}],
            },
            {"version": "1.0.0", "targetPlatform": None},
        ]
        session = MagicMock(spec=requests.Session)
        response = session.post.return_value.__enter__.return_value
        response.json.return_value = {"results": [{"extensions": [{"versions": versions}]}]}
        self.assertEqual(download.latest_extension_version(session, "sample.build", "linux-arm64"), "1.0.0")

    def test_cli_validation_checks_architecture_and_gzip_trailer(self) -> None:
        """Reject a renamed wrong-architecture CLI and a truncated archive."""
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "code.tar.gz"
            elf = b"\x7fELF\x02\x01" + bytes(12) + (183).to_bytes(2, "little")
            with tarfile.open(path, "w:gz") as archive:
                member = tarfile.TarInfo("code")
                member.size = len(elf)
                archive.addfile(member, io.BytesIO(elf))
            self.assertEqual(download.validate_vscode_file(path, "cli-alpine-arm64", "", None), set())
            with self.assertRaisesRegex(ValueError, "architecture"):
                download.validate_vscode_file(path, "cli-alpine-x64", "", None)
            path.write_bytes(path.read_bytes()[:-5])
            with self.assertRaisesRegex(ValueError, "invalid .tar.gz"):
                download.validate_vscode_file(path, "cli-alpine-arm64", "", None)

    def test_dependency_cycles_and_builtin_extensions(self) -> None:
        """Resolve a dependency cycle once per platform and use bundled dependencies."""
        warning = 'Malformed dependency, got "latex"\nCheck the extension manifest'
        packages = {
            download.REMOTE_SSH: download.Vsix("", ()),
            "sample.pack": download.Vsix("", ("sample.language", "vscode.git", "vscode.desktop")),
            "sample.language": download.Vsix("", ("sample.pack",), (warning,)),
        }

        def fetch_package(
            session: requests.Session,
            extension_id: str,
            version: str,
            platform: str,
            destination: Path,
            overwrite: bool,
        ) -> tuple[str, download.Vsix]:
            """Return the fixture package by ID regardless of thread completion order."""
            if extension_id == "sample.pack" and platform == "linux-arm64" and version == "1.0.0":
                raise download.PackageUnavailable("no ARM64 build for this version")
            return "downloaded", packages[extension_id]

        with TemporaryDirectory() as temporary, patch(
            "download.download_extension"
        ) as fetch, patch("download.latest_extension_version", return_value="0.9.0") as fallback:
            fetch.side_effect = fetch_package
            builtins = {platform: {"vscode.git"} for platform, _ in download.PLATFORMS}
            builtins["win32-x64"].add("vscode.desktop")
            tasks_csv, done_log = io.StringIO(newline=""), io.StringIO()
            result = download.download_extensions(
                Path(temporary),
                dict.fromkeys(packages, "1.0.0"),
                builtins,
                {"vscode.desktop"},
                ["sample.pack"],
                False,
                2,
                tasks_csv,
                done_log,
            )
        self.assertEqual(result, 0)
        identifiers = Counter(call.args[1] for call in fetch.call_args_list)
        self.assertEqual(identifiers, {download.REMOTE_SSH: 1, "sample.pack": 4, "sample.language": 3})
        tasks_csv.seek(0)
        rows = list(csv.DictReader(tasks_csv))
        statuses = Counter((row["id"], row["status"]) for row in rows)
        self.assertEqual(statuses["vscode.git", "bundled"], 3)
        self.assertEqual(statuses["vscode.desktop", "client-bundled"], 2)
        self.assertIn(
            "universal; stable fallback for installed version 1.0.0",
            [row["detail"] for row in rows],
        )
        self.assertEqual(
            [row["detail"] for row in rows if row["id"] == "sample.language"],
            [f"universal; {warning}"] * 3,
        )
        self.assertEqual(fallback.call_args.args[1:], ("sample.pack", "linux-arm64"))
