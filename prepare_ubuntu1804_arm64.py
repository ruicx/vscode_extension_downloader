"""Package the Ubuntu 20.04 ARM64 runtime for an offline VS Code installation."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import posixpath
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from urllib.request import urlopen

IMAGE = "ubuntu@sha256:722ea796ac2d57eeb3627c58a582fc1acc58be51faf815e1bce1682ae5c092f7"
PATCHELF_VERSION = "0.18.0"
PATCHELF_URL = (
    f"https://github.com/NixOS/patchelf/releases/download/{PATCHELF_VERSION}/"
    f"patchelf-{PATCHELF_VERSION}-aarch64.tar.gz"
)
PATCHELF_SHA256 = "ae13e2effe077e829be759182396b931d8f85cfb9cfe9d49385516ea367ef7b2"
REQUIRED_LIBRARIES = (
    "ld-linux-aarch64.so.1", "libc.so.6", "libdl.so.2", "libgcc_s.so.1",
    "libm.so.6", "libpthread.so.0", "librt.so.1", "libstdc++.so.6",
)


def export_image(rootfs: Path) -> None:
    """Export the pinned ARM64 image without starting a container.

    Parameters
    ----------
    rootfs : Path
        Destination for the uncompressed Docker export.

    Raises
    ------
    subprocess.CalledProcessError
        Docker could not create, export, or remove the temporary container.
    """
    container = subprocess.check_output(
        ["docker", "create", "--platform", "linux/arm64", IMAGE, "/bin/true"], text=True,
    ).strip()
    try:
        subprocess.run(["docker", "export", "--output", str(rootfs), container], check=True)
    finally:
        subprocess.run(["docker", "rm", container], check=True, stdout=subprocess.DEVNULL)


def package_runtime(rootfs: Path, patchelf: bytes, destination: Path) -> None:
    """Write the selected library files and PatchELF as an ARM64 tarball.

    Parameters
    ----------
    rootfs : Path
        Docker export of the pinned Ubuntu image.
    patchelf : bytes
        Upstream PatchELF release archive.
    destination : Path
        Temporary output path for the compatibility archive.

    Raises
    ------
    ValueError
        Required files, ARM64 ELF headers, or in-archive link targets are invalid.
    """
    with tarfile.open(rootfs) as image, \
            tarfile.open(fileobj=io.BytesIO(patchelf), mode="r:gz") as tools, \
            tarfile.open(destination, "w:gz") as output:
        members = {posixpath.normpath(member.name).lstrip("/"): member for member in image}
        lib = members.get("lib")
        lib_root = posixpath.normpath(lib.linkname).lstrip("/") if lib and lib.issym() else "lib"
        libraries: dict[str, str] = {}
        for package in ("libc6", "libgcc-s1", "libstdc++6"):
            manifest = image.extractfile(members[f"var/lib/dpkg/info/{package}:arm64.list"])
            if manifest is None:
                raise ValueError(f"Missing file list for {package}:arm64.")
            with manifest:
                for entry in manifest.read().decode().splitlines():
                    source = posixpath.normpath(entry).lstrip("/")
                    directory, name = posixpath.split(source)
                    if directory in ("lib/aarch64-linux-gnu", "usr/lib/aarch64-linux-gnu") and ".so" in name:
                        if source.startswith("lib/"):
                            source = f"{lib_root}/{source[4:]}"
                        libraries[source] = f"lib/{name}"

        missing = {f"lib/{name}" for name in REQUIRED_LIBRARIES} - set(libraries.values())
        if missing or len(set(libraries.values())) != len(libraries):
            raise ValueError(f"Missing or duplicate runtime libraries. Missing: {', '.join(sorted(missing))}")

        for source, name in sorted(libraries.items()):
            member = members[source]
            if member.issym():
                target = posixpath.normpath(posixpath.join(posixpath.dirname(source), member.linkname)).lstrip("/")
                if target.startswith("lib/"):
                    target = f"{lib_root}/{target[4:]}"
                if target not in libraries:
                    raise ValueError(f"Library link {source} points outside the selected libraries: {target}")
                link = tarfile.TarInfo(name)
                link.type = tarfile.SYMTYPE
                link.linkname = posixpath.basename(libraries[target])
                output.addfile(link)
            else:
                add_elf(image, member, output, name)

        tool = next((member for member in tools if posixpath.normpath(member.name) == "bin/patchelf"), None)
        if tool is None:
            raise ValueError("The PatchELF release archive does not contain bin/patchelf.")
        add_elf(tools, tool, output, "bin/patchelf")
        metadata = json.dumps({"image": IMAGE, "patchelf": PATCHELF_VERSION}, indent=2).encode() + b"\n"
        info = tarfile.TarInfo("runtime.json")
        info.size = len(metadata)
        output.addfile(info, io.BytesIO(metadata))


def add_elf(source: tarfile.TarFile, member: tarfile.TarInfo, output: tarfile.TarFile, name: str) -> None:
    """Copy a regular file after checking its little-endian AArch64 ELF header.

    Parameters
    ----------
    source : tarfile.TarFile
        Archive containing the binary.
    member : tarfile.TarInfo
        Binary to read.
    output : tarfile.TarFile
        Archive receiving the validated binary.
    name : str
        Relative destination name within the output archive.

    Raises
    ------
    ValueError
        The member is not a regular AArch64 ELF file.
    """
    if not member.isfile():
        raise ValueError(f"Expected a regular file for {member.name}.")
    stream = source.extractfile(member)
    if stream is None:
        raise ValueError(f"Cannot read {member.name}.")
    with stream:
        header = stream.read(20)
        if header[:6] != b"\x7fELF\x02\x01" or header[18:20] != b"\xb7\x00":
            raise ValueError(f"Expected an AArch64 ELF file for {member.name}.")
        stream.seek(0)
        info = tarfile.TarInfo(name)
        info.size = member.size
        info.mode = member.mode & 0o777
        output.addfile(info, stream)


def main() -> int:
    """Build and publish the archive only after its contents are validated.

    Returns
    -------
    int
        Zero on success, or one if a required input or tool fails.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("-o", "--output", type=Path, default=Path("vsix_downloads"), help="Bundle output directory.")
    args = parser.parse_args()
    destination = args.output.resolve() / "server" / "linux-arm64" / "ubuntu-18.04-arm64.tar.gz"
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=destination.parent) as temp:
            rootfs = Path(temp) / "rootfs.tar"
            staged = Path(temp) / destination.name
            export_image(rootfs)
            with urlopen(PATCHELF_URL, timeout=60) as response:
                patchelf = response.read()
            if hashlib.sha256(patchelf).hexdigest() != PATCHELF_SHA256:
                raise ValueError("The PatchELF release archive does not match the pinned SHA-256.")
            package_runtime(rootfs, patchelf, staged)
            staged.replace(destination)
    except (OSError, subprocess.CalledProcessError, tarfile.TarError, ValueError, KeyError) as error:
        print(f"Failed to prepare the Ubuntu 18.04 ARM64 runtime: {error}", file=sys.stderr)
        return 1
    print(destination)
    return 0


if __name__ == "__main__":
    sys.exit(main())
