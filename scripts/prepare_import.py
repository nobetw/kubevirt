#!/usr/bin/env python3
"""Stage one verified VMware export as a standalone QCOW2 (Python 3.9+).

This is format conversion, not Windows driver injection. Only run on approved
exports, in a private cache, with an up-to-date, trusted qemu-img executable.
"""
import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
from urllib.parse import unquote
import xml.etree.ElementTree as ET


MAX_METADATA = 4 * 1024 * 1024
CHUNK = 4 * 1024 * 1024
DISK_TYPES = ("streamOptimized", "monolithicSparse")


def require(condition, detail):
    if not condition:
        raise ValueError(detail)


def safe_name(name):
    # This name may become both an Artifactory path component and a Windows filename.
    require(len(name) <= 170 and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_. ()-]*", name)
            and not name.endswith((" ", "."))
            and not re.fullmatch(r"(?i:con|prn|aux|nul|com[0-9]|lpt[0-9])", name.split(".")[0].strip()),
            "Use flat, safe filenames without directories, URLs or Windows device names.")
    return name


def parse_ovf(data):
    """Return the single disk's safe sibling filename and optional byte length."""
    text = data.decode("utf-8-sig")
    require("\0" not in text and "<!DOCTYPE" not in text and "<!ENTITY" not in text,
            "Only UTF-8 OVF without XML entities or document types is supported.")
    root = ET.fromstring(text)

    def one(node, tag):
        items = node.findall("{*}" + tag)
        require(len(items) == 1, f"Expected one OVF {tag}. Use the manual procedure for multi-disk exports.")
        return items[0]

    def attr(node, name):
        values = [v for k, v in node.attrib.items() if k.split("}")[-1] == name]
        require(len(values) <= 1, "Duplicate OVF attribute.")
        return values[0] if values else ""

    require(root.tag.split("}")[-1] == "Envelope", "Expected an OVF Envelope.")
    one(root, "VirtualSystem")
    file = one(one(root, "References"), "File")
    disk = one(one(root, "DiskSection"), "Disk")
    require(attr(file, "id") and attr(file, "id") == attr(disk, "fileRef"), "Broken OVF disk mapping.")
    require(not attr(file, "compression") and not attr(file, "chunkSize"), "Use an uncompressed, unsplit VMDK.")
    name = safe_name(unquote(attr(file, "href"), errors="strict"))
    require(name.lower().endswith(".vmdk"), "Expected one VMDK file in the OVF.")
    size = attr(file, "size")
    require(not size or re.fullmatch("[0-9]{1,20}", size), "Invalid OVF file size.")
    return name, int(size or 0)


def read_metadata(handle):
    data = handle.read(MAX_METADATA + 1)
    require(0 < len(data) <= MAX_METADATA, "OVF or manifest is empty or larger than 4 MiB.")
    return data


def digest(handle, algorithm="sha256"):
    hasher = hashlib.new(algorithm)
    handle.seek(0)
    for chunk in iter(lambda: handle.read(CHUNK), b""):
        hasher.update(chunk)
    return hasher.hexdigest()


def verify_manifest(data, files, disk_hash):
    checked = set()
    for line in data.decode("utf-8-sig").splitlines():
        if not line.strip():
            continue
        match = re.fullmatch(r"(?i)(sha1|sha256|sha512)\s*\((.+)\)\s*=\s*([a-f0-9]+)", line.strip())
        require(match, "Invalid or unsupported VMware manifest entry.")
        algorithm, name, expected = match.groups()
        name = safe_name(unquote(name))
        require(name in files and name not in checked, "Unexpected or duplicate VMware manifest entry.")
        actual = (disk_hash if algorithm.lower() == "sha256" and name.lower().endswith(".vmdk")
                  else digest(files[name], algorithm.lower()))
        require(actual == expected.lower(), "VMware manifest checksum mismatch.")
        checked.add(name)
    require(checked == set(files), "VMware manifest must cover both the OVF and VMDK.")


def read_export(source, stack):
    """Open only explicitly selected regular files. Never extract an archive tree."""
    if source.suffix.lower() == ".ova":
        archive = stack.enter_context(tarfile.open(source, mode="r:"))
        members = {}
        for entry in archive:
            name = safe_name(entry.name)
            ext = Path(name).suffix.lower()
            require(entry.type in (tarfile.REGTYPE, tarfile.AREGTYPE) and not entry.sparse
                    and ext in (".ovf", ".vmdk", ".mf", ".cert") and ext not in members,
                    "Expected a flat OVA with one OVF and one VMDK, plus optional .mf and .cert.")
            require(0 < entry.size <= (source.stat().st_size if ext == ".vmdk" else MAX_METADATA),
                    "Unsupported OVA member size.")
            members[ext] = entry
        require(".ovf" in members and ".vmdk" in members, "OVA is missing its OVF or VMDK.")
        ovf_name = members[".ovf"].name
        ovf = stack.enter_context(archive.extractfile(members[".ovf"]))
        name, size = parse_ovf(read_metadata(ovf))
        require(name == members[".vmdk"].name, "OVF refers to a different VMDK.")
        disk = stack.enter_context(archive.extractfile(members[".vmdk"]))
        mf = stack.enter_context(archive.extractfile(members[".mf"])) if ".mf" in members else None
        local = None
        actual_size = members[".vmdk"].size
    else:
        ovf_name = source.name
        ovf = stack.enter_context(source.open("rb"))
        name, size = parse_ovf(read_metadata(ovf))
        local = source.with_name(name)
        require(not local.is_symlink() and local.is_file() and local.resolve().parent == source.parent,
                "The OVF references a missing or unsafe sibling VMDK.")
        disk = stack.enter_context(local.open("rb"))
        actual_size = local.stat().st_size
        sidecar = source.with_suffix(".mf")
        mf = stack.enter_context(sidecar.open("rb")) if sidecar.is_file() else None
    require(not size or size == actual_size, "OVF file size differs from the VMDK byte length.")
    virtual = check_vmdk(disk, name)
    disk_hash = digest(disk)
    if mf:
        verify_manifest(read_metadata(mf), {ovf_name: ovf, name: disk}, disk_hash)
    return local, disk, name, disk_hash, virtual


def check_vmdk(handle, name):
    # A text VMDK descriptor can point qemu-img at other host files. Accept only
    # the sparse binary header with nonzero capacity and an inline descriptor.
    header = handle.read(512)
    require(len(header) == 512 and header[:4] == b"KDMV", "Expected a standalone VMware sparse VMDK.")
    capacity, _, offset, sectors = struct.unpack_from("<4Q", header, 12)
    require(0 < capacity < 2**54 and offset == 1 and 0 < sectors <= 2048,
            "Unsupported VMDK sparse header or external descriptor.")
    # The QEMU parent-name reader can look beyond a short descriptor. Do not
    # let it interpret bytes we did not inspect as additional parent metadata.
    raw, terminator, _ = handle.read(sectors * 512).partition(b"\0")
    require(terminator, "VMDK descriptor must be NUL-terminated inside its declared span.")
    descriptor = raw.decode("utf-8")
    kind = re.findall(r'(?im)^\s*createType\s*=\s*"([^"]+)"\s*$', descriptor)
    parents = re.findall(r"(?im)^\s*parentCID\s*=\s*(\S+)\s*$", descriptor)
    require(len(kind) == 1 and kind[0] in DISK_TYPES and [v.lower() for v in parents] == ["ffffffff"]
            and not re.search(r"parentFileNameHint|encrypt", descriptor, re.I),
            "Use a consolidated, unencrypted streamOptimized or monolithicSparse VMDK without parents.")
    extents = [line.strip() for line in descriptor.splitlines() if re.match(r"\s*(RW|RDONLY|NOACCESS)\s", line, re.I)]
    entry = re.fullmatch(r'RW\s+(\d+)\s+SPARSE\s+"([^"]+)"', extents[0]) if len(extents) == 1 else None
    require(entry and int(entry[1]) == capacity and entry[2].lower() == name.lower(),
            "VMDK must have one inline sparse extent matching its filename and capacity.")
    return capacity * 512


def run(exe, *args):
    result = subprocess.run([str(exe), *map(str, args)], stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    require(result.returncode == 0, f"qemu-img {args[0]} failed (exit {result.returncode}). "
            "Check the disk format, available space and tool version.")
    return result.stdout


def inspect(exe, path, fmt, virtual):
    info = json.loads(run(exe, "info", "-f", fmt, "--output=json", path))
    data = info.get("format-specific", {}).get("data", {})
    require(info.get("format") == fmt and info.get("virtual-size") == virtual
            and not any(info.get(k) for k in ("encrypted", "backing-filename", "full-backing-filename"))
            and not data.get("data-file"), f"Unexpected {fmt} format, dependency or virtual size.")


def prepare(source, cache, exe):
    require(exe.is_absolute() and exe.is_file() and (os.name != "nt" or exe.suffix.lower() == ".exe"),
            "Specify the absolute path of a trusted qemu-img executable.")
    root = cache.resolve() / "converted"
    root.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        vmdk, handle, name, identity, virtual = read_export(source, stack)
        folder = root / identity
        image = folder / "disk.qcow2"
        if not folder.exists():
            # Publish the verified image and digest together. Competing runs can
            # use the first completed conversion, never a partial output file.
            work = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=root)))
            if not vmdk:
                vmdk = work / name
                handle.seek(0)
                with vmdk.open("xb") as output:
                    shutil.copyfileobj(handle, output, CHUNK)
            inspect(exe, vmdk, "vmdk", virtual)
            staging = work / "result"
            staging.mkdir()
            converted = staging / "disk.qcow2"
            print("Converting the verified VMDK and comparing disk contents...", file=sys.stderr)
            run(exe, "convert", "-f", "vmdk", "-O", "qcow2", vmdk, converted)
            inspect(exe, converted, "qcow2", virtual)
            run(exe, "check", "-f", "qcow2", converted)
            run(exe, "compare", "-f", "vmdk", "-F", "qcow2", vmdk, converted)
            with converted.open("rb") as f:
                checksum = digest(f)
            (staging / "sha256").write_text(checksum, encoding="ascii")
            try:
                staging.rename(folder)
                return {"path": str(image), "sha256": checksum, "virtual_size": virtual}
            except OSError:
                if not folder.is_dir():
                    raise
        require(not folder.is_symlink() and not image.is_symlink() and image.is_file()
                and image.resolve().parent == folder, "Unsafe or incomplete conversion cache.")
        with image.open("rb") as f:
            checksum = digest(f)
        require(checksum == (folder / "sha256").read_text(encoding="ascii"), "Cached QCOW2 checksum mismatch.")
        inspect(exe, image, "qcow2", virtual)
        return {"path": str(image), "sha256": checksum, "virtual_size": virtual}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--source", required=True, type=Path)
    p.add_argument("--list-files", action="store_true", help="List the referenced sibling VMDK in an OVF")
    p.add_argument("--cache-dir", type=Path)
    p.add_argument("--qemu-img", type=Path)
    args = p.parse_args()
    source = args.source.resolve(strict=True)
    require(source.is_file() and source.suffix.lower() in (".ovf", ".ova"), "Expected an OVF or OVA file.")
    if args.list_files:
        require(source.suffix.lower() == ".ovf", "--list-files expects an OVF descriptor.")
        with source.open("rb") as f:
            result = [parse_ovf(read_metadata(f))[0]]
    else:
        require(args.cache_dir and args.qemu_img, "Supply --cache-dir and --qemu-img.")
        result = prepare(source, args.cache_dir, args.qemu_img)
    print(json.dumps(result))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, ET.ParseError, tarfile.TarError, EOFError, AttributeError, TypeError) as exc:
        sys.exit(f"Import preparation failed: {exc} See IMPORT.md for the manual conversion procedure.")
