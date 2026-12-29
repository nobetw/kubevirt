#!/usr/bin/env python3
"""Build a reviewed set of deployment files without running the deployment. Python 3.9+."""
import argparse
import hashlib
import io
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import zipfile

ROOT = Path(__file__).absolute().parents[1]
PREFIX = "rke2-windows/"
MANIFEST = "MANIFEST.sha256"
SOURCE = "SOURCE.txt"
EXAMPLE = "examples/jump-server.example.json"
MAX_FILE = 1024 * 1024
MAX_ZIP = 8 * MAX_FILE

# Never discover inputs by glob, directory traversal or .gitignore.
FILES = frozenset("""
.gitignore .github/actionlint.yaml
.github/workflows/deploy-windows-jump.yml .github/workflows/deploy-windows.yml
.github/workflows/package-transfer.yml
README.md QUICKSTART.md AUTOMATION.md IMPORT.md WINDOWS-JUMP.md TRANSFER.md
examples/jump-server.example.json
manifests/volumes.yaml manifests/vm-install.yaml manifests/vm-installed.yaml
manifests/vm-import.yaml manifests/import-network-patch.yaml
scripts/Deploy-Windows.ps1 scripts/JumpServer.Common.ps1 scripts/Preflight-Media.ps1
scripts/Test-WindowsPreflight.ps1 scripts/deploy.py scripts/preflight_cluster.py
scripts/prepare_import.py scripts/fetch-tools.sh
scripts/package_transfer.py scripts/Test-Transfer.ps1
tests/test_lifecycle.py tests/test_preflight_cluster.py tests/test_deploy.py
tests/test_prepare_import.py tests/test_workflow_gate.py tests/test_package_transfer.py
tests/Test-Preflight.ps1 tests/Test-JumpServer.ps1 tests/Test-Transfer.ps1
""".split())
EXECUTABLE = {"scripts/deploy.py", "scripts/prepare_import.py", "scripts/fetch-tools.sh"}
# Review new visual assets and the public example before changing these pins.
BRIEFING = {
    "diagrams/windows-server-rke2.png": "de6563a097de3b2267b9e02f8190cff8b1943b19cd1cb8a3f2533fa5870b7c8b",
    "diagrams/windows-server-rke2.svg": "1393c3212e889e849ee5afe843c69ec3f4cce447e1f35c732c465044651240ad",
    "diagrams/windows-server-rke2-topology.png": "2161fe284e1b3b6a1cb4cc7204e528cdf782184ebc1c67b2387fd5f48573f522",
    "diagrams/windows-server-rke2-topology.svg": "f14215babdb69cfd809016fdbd0dd0bf973cb8d9776ab22bbdab39699a764ef1",
    "output/pdf/windows-server-rke2.pdf": "f10ccbe64ee07ce8060ad10ec480c1aff35d3287540a9e42be85b56983bdec21",
    "output/pdf/windows-server-rke2-topology.pdf": "37377cf5d33db7f28879ce4b9247d95562007bff4f8364ea5daffa985d7a7056",
    "output/windows-server-rke2-executive.pptx": "f86e559371d31d691b5ff03f6dd52b25f7175a2816dce3ea4dce2d165d387c6e",
}
PINS = {**BRIEFING, EXAMPLE: "8dc362f1b1d2f3d692669567fe61760cc5ef97dc32e85bee1185906ef3727eb7"}

# Defense in depth for text accidentally pasted into a reviewed file. Never log matched data.
SENSITIVE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"
    r"|(?:gh[pousr]_|github_pat_|AKCp|AKC[a-z])[\w-]{16,}"
    r"|(?:AKIA|ASIA)[A-Z0-9]{16}\b"
    r"|eyJ[a-zA-Z0-9_-]{8,}\.[a-zA-Z0-9_-]{8,}\.[a-zA-Z0-9_-]{8,}"
    r"|https?://[^\s/@]+:[^\s/@]+@"
    r"|(?:client-key-data|client-certificate-data|certificate-authority-data)['\" ]*:\s*['\"]?[\w+/=]{12,}"
    r"|(?:authorization\s*:\s*(?:bearer|basic)\s+)[\w+./=-]{8,}"
    r"""|(?:password|passwd|api[_-]?key|access[_-]?token|token|secret|kubeconfig_b64)["']?[ \t]*[:=][ \t]*"""
    r"""["']?(?!offline-(?:test-token|secret|preflight-token)["'])[a-z0-9_+./=-]{8,}""",
    re.IGNORECASE,
)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def check(condition, reason):
    if not condition:
        raise ValueError(reason)


def inspect_file(name, data):
    check(0 < len(data) <= MAX_FILE, f"Invalid file size for {name}")
    if name in PINS:
        content = data.replace(b"\r\n", b"\n") if name.endswith((".svg", ".json")) else data
        check(sha(content) == PINS[name], f"Unexpected content in pinned file {name}")
        return
    try:
        text = data.decode("utf-8")
    except UnicodeError:
        raise ValueError(f"Expected UTF-8 source in {name}") from None
    check("\x00" not in text, f"Unexpected binary data in {name}")
    check(not SENSITIVE.search(text), f"Possible credential in {name}. Review the file before packaging.")


def git(root, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1")
    result = subprocess.run(["git", "-C", str(root), *args], env=env, capture_output=True,
                            stdin=subprocess.DEVNULL, timeout=30)
    check(result.returncode == 0, "Cannot read the local Git commit. Check the checkout and required blobs.")
    return result.stdout


def committed_files(root, names):
    # Use the same immutable commit throughout. No clean/smudge filters or working tree content.
    revision = git(root, "rev-parse", "--verify", "HEAD^{commit}").decode("ascii").strip()
    check(re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", revision), "Invalid Git commit")
    entries = git(root, "ls-tree", "-rlz", revision, "--", *sorted(names))
    objects = {}
    for raw in entries.split(b"\0"):
        if not raw:
            continue
        header, path = raw.split(b"\t", 1)
        mode, kind, oid, size = header.split()
        name = path.decode("utf-8")
        check(name in names and kind == b"blob" and mode in (b"100644", b"100755"),
              "Every selected Git path must be a regular file.")
        check(0 < int(size) <= MAX_FILE, f"Invalid Git file size for {name}")
        objects[name] = oid.decode("ascii")
    missing = names - objects.keys()
    check(not missing, "Missing at HEAD. Review and commit required files first. " + ", ".join(sorted(missing)))
    return revision, {n: git(root, "cat-file", "blob", objects[n]) for n in sorted(names)}


def check_path(path, directory):
    info = path.lstat()
    check(not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT,
          f"Reparse point rejected at {path.name}")
    check((stat.S_ISDIR if directory else stat.S_ISREG)(info.st_mode),
          f"Expected a regular {'directory' if directory else 'file'} at {path.name}")
    if not directory:
        check(info.st_nlink == 1 and info.st_size <= MAX_FILE, f"Linked or oversized input at {path.name}")


def snapshot_file(root, name):
    parent = root
    for part in Path(name).parts[:-1]:
        parent /= part
        check_path(parent, True)
    path = root / name
    check_path(path, False)
    with path.open("rb") as stream:
        return stream.read(MAX_FILE + 1)


def collect(root, briefing):
    names = FILES | (BRIEFING.keys() if briefing else set())
    check_path(root, True)
    if os.path.lexists(root / ".git"):
        origin, files = committed_files(root, names)
    else:
        origin = "local-snapshot"
        files = {n: snapshot_file(root, n) for n in sorted(names)}
    for name, data in files.items():
        inspect_file(name, data)
    variant = "briefing" if briefing else "deployment"
    files[SOURCE] = f"Source: {origin}\nPackage: {variant}\nInstructions: TRANSFER.md\n".encode("ascii")
    return files


def manifest(files):
    return "".join(f"{sha(files[n])}  {n}\n" for n in sorted(files)).encode("ascii")


def make_zip(files):
    stream = io.BytesIO()
    # Stable path order, timestamps and modes. No compression, hidden metadata or encryption.
    with zipfile.ZipFile(stream, "w") as archive:
        for name, data in sorted({**files, MANIFEST: manifest(files)}.items()):
            entry = zipfile.ZipInfo(PREFIX + name, (1980, 1, 1, 0, 0, 0))
            entry.create_system = 3
            entry.external_attr = (stat.S_IFREG | (0o755 if name in EXECUTABLE else 0o644)) << 16
            archive.writestr(entry, data)
    return stream.getvalue()


def verify(data, expected):
    check(len(data) <= MAX_ZIP, "Oversized ZIP")
    check(re.fullmatch("[0-9a-fA-F]{64}", expected) and sha(data) == expected.lower(),
          "ZIP does not match the expected SHA-256.")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        entries = archive.infolist()
        names = {e.filename for e in entries}
        wanted = {PREFIX + n for n in FILES | {MANIFEST, SOURCE}}
        full = wanted | {PREFIX + n for n in BRIEFING}
        check(len(entries) == len(names) and names in (wanted, full), "Unexpected, missing or duplicate ZIP entries")
        for e in entries:
            check(e.orig_filename == e.filename and e.compress_type == zipfile.ZIP_STORED
                  and not e.flag_bits & 1 and stat.S_ISREG(e.external_attr >> 16)
                  and e.file_size == e.compress_size <= MAX_FILE, "Unsupported ZIP entry")
        files = {e.filename[len(PREFIX):]: archive.read(e) for e in entries}
    recorded = files.pop(MANIFEST)
    check(recorded == manifest(files), "Content differs from the manifest.")
    for name, content in files.items():
        inspect_file(name, content)
    check(make_zip(files) == data, "ZIP differs from the canonical transfer format.")
    return files


def build(root, briefing):
    files = collect(root, briefing)
    data = make_zip(files)
    digest = sha(data)
    check(verify(data, digest) == files, "Package self-check failed")
    folder = root / "dist"
    folder.mkdir(exist_ok=True)
    check_path(folder, True)
    filename = "rke2-windows-transfer" + ("-briefing" if briefing else "") + ".zip"
    target = folder / filename
    checksum = folder / (filename + ".sha256")
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        staged = Path(tmp) / filename
        staged.write_bytes(data)
        sidecar = Path(tmp) / checksum.name
        sidecar.write_bytes(f"{digest}  {filename}\n".encode("ascii"))
        check(sha(staged.read_bytes()) == digest, "Staged ZIP differs from its digest.")
        os.replace(staged, target)
        os.replace(sidecar, checksum)
    print(files[SOURCE].decode("ascii").strip())
    print(f"Verified {len(files)} files plus {MANIFEST}\n{target}\n{checksum}\nSHA-256  {digest}")
    return target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for action in ("list", "build"):
        sub = commands.add_parser(action, help=f"{action.capitalize()} the transfer package from HEAD or a local snapshot")
        sub.add_argument("--include-briefing", action="store_true", help="Include reviewed slides and diagrams")
    sub = commands.add_parser("verify", help="Check an archive without extracting it")
    sub.add_argument("archive", type=Path)
    sub.add_argument("--sha256", required=True, help="Expected digest from an independent, trusted source")
    opts = parser.parse_args()
    if opts.command == "verify":
        with opts.archive.open("rb") as stream:
            files = verify(stream.read(MAX_ZIP + 1), opts.sha256)
        print(files[SOURCE].decode("ascii").strip())
        print(f"Verified ZIP and {len(files)} manifest entries")
    elif opts.command == "list":
        files = collect(ROOT, opts.include_briefing)
        print(files[SOURCE].decode("ascii").strip())
        print(*sorted([*files, MANIFEST]), sep="\n")
    else:
        build(ROOT, opts.include_briefing)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, subprocess.SubprocessError, zipfile.BadZipFile) as exc:
        sys.exit(f"Transfer stopped. {exc}")

