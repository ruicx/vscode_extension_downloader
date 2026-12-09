"""Exercise the ARM64 bundle builder with small Docker export fixtures."""

from __future__ import annotations

import io
import tarfile
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from prepare_ubuntu1804_arm64 import REQUIRED_LIBRARIES, package_runtime

ARM64_ELF = b"\x7fELF\x02\x01" + bytes(12) + b"\xb7\x00"


def add_member(archive: tarfile.TarFile, name: str, data: bytes = ARM64_ELF, link: str = "") -> None:
    """Add a file or symbolic link to a fixture archive.

    Parameters
    ----------
    archive : tarfile.TarFile
        Destination fixture archive.
    name : str
        Member name.
    data : bytes
        File contents when creating a regular member.
    link : str
        Link target when creating a symbolic link.
    """
    member = tarfile.TarInfo(name)
    if link:
        member.type = tarfile.SYMTYPE
        member.linkname = link
        archive.addfile(member)
    else:
        member.size = len(data)
        member.mode = 0o755
        archive.addfile(member, io.BytesIO(data))


class RuntimePackageTests(unittest.TestCase):
    """Check merged Ubuntu paths and invalid package inputs."""

    def test_packages_merged_usr_libraries_and_rejects_bad_inputs(self) -> None:
        """Keep the loader alias usable and fail when a required file or target is invalid."""
        tool = io.BytesIO()
        with tarfile.open(fileobj=tool, mode="w:gz") as archive:
            add_member(archive, "./bin/patchelf")

        for failure in (None, "missing", "wrong architecture", "broken link"):
            with self.subTest(failure=failure), TemporaryDirectory() as temp:
                rootfs = Path(temp) / "rootfs.tar"
                output = Path(temp) / "runtime.tar.gz"
                names = set(REQUIRED_LIBRARIES) - {"libgcc_s.so.1", "libstdc++.so.6"}
                if failure == "missing":
                    names.remove("libc.so.6")
                with tarfile.open(rootfs, "w") as archive:
                    add_member(archive, "lib", link="usr/lib")
                    for name in sorted(names):
                        path = f"usr/lib/aarch64-linux-gnu/{name}"
                        if name == "ld-linux-aarch64.so.1":
                            target = "missing.so" if failure == "broken link" else "/lib/aarch64-linux-gnu/ld-2.31.so"
                            add_member(archive, path, link=target)
                        else:
                            add_member(archive, path)
                    add_member(archive, "usr/lib/aarch64-linux-gnu/ld-2.31.so")
                    libc = "\n".join(f"/lib/aarch64-linux-gnu/{name}" for name in (*sorted(names), "ld-2.31.so"))
                    add_member(archive, "var/lib/dpkg/info/libc6:arm64.list", libc.encode())
                    for package, name in (("libgcc-s1", "libgcc_s.so.1"), ("libstdc++6", "libstdc++.so.6")):
                        path = f"usr/lib/aarch64-linux-gnu/{name}"
                        data = b"not ARM64" if failure == "wrong architecture" and package == "libstdc++6" else ARM64_ELF
                        add_member(archive, path, data)
                        add_member(archive, f"var/lib/dpkg/info/{package}:arm64.list", f"/{path}\n".encode())

                if failure is not None:
                    with self.assertRaises(ValueError):
                        package_runtime(rootfs, tool.getvalue(), output)
                    continue

                package_runtime(rootfs, tool.getvalue(), output)
                with tarfile.open(output, "r:gz") as archive:
                    self.assertEqual(archive.getmember("lib/ld-linux-aarch64.so.1").linkname, "ld-2.31.so")
                    self.assertTrue(archive.getmember("lib/ld-2.31.so").isfile())
                    self.assertEqual(archive.getmember("bin/patchelf").mode, 0o755)
