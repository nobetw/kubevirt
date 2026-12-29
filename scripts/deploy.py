#!/usr/bin/env python3
"""Create a Windows VM using KubeVirt and CDI. Requires Python 3.9+, kubectl and virtctl."""
import argparse
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from urllib.parse import urlsplit


MANAGER = "rke2-windows"
SPEC = "windows-deploy-spec"
VOLUMES = "windows-deploy-volumes"
OS_CLAIM = "windows-deploy-os-pvc-uid"
STAGE = "windows-deploy-stage"
SHA = "iso-sha256"
DISK_SHA = "disk-sha256"
GIB = 1024**3
VM = "virtualmachines.kubevirt.io"
VMI = "virtualmachineinstances.kubevirt.io"
DV = "datavolumes.cdi.kubevirt.io"


class Error(Exception):
    pass


def check(condition, message):
    if not condition:
        raise Error(message)


def log(message):
    print(message, file=sys.stderr, flush=True)


def dns_label(value, label, limit=63):
    check(len(value) <= limit and re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", value),
          f"{label} must be 1–{limit} lowercase letters, digits or internal hyphens.")
    return value


def number(value, label, minimum=1, gib=False):
    match = re.fullmatch(r"([1-9][0-9]{0,8})" + (r"(?:Gi)?" if gib else ""), value)
    check(match and int(match[1]) >= minimum,
          f"{label} must be a whole number of at least {minimum}" + (" GiB." if gib else "."))
    return int(match[1])


def ask(args, field, env, label, default=None):
    value = getattr(args, field)
    if value is None:
        value = os.environ.get(env) or None
    if value is None and args.interactive:
        suffix = f" [{default}]" if default else ""
        print(label + suffix + ": ", file=sys.stderr, end="", flush=True)
        value = input().strip() or None
    value = default if value is None else value
    check(value, f"Missing --{field.replace('_', '-')} or {env}.")
    return value


def cli_args():
    p = argparse.ArgumentParser(description=__doc__, epilog=(
        "CLI flags override environment variables. With a terminal, missing settings are "
        "prompted for. Non-interactive deploy and finalize skip confirmation. See AUTOMATION.md."))
    p.add_argument("operation", nargs="?", choices=("plan", "preflight", "deploy", "finalize"), default="deploy",
                   help="plan offline, preflight without deployment, deploy with mandatory checks, or finalize ISO")
    p.add_argument("--report-path", type=Path, help="New JSON report file for preflight or deploy")
    # Only the jump wrapper supplies extra check results. These can never replace the live checks.
    p.add_argument("--host-checks", type=Path, help=argparse.SUPPRESS)
    p.add_argument("--source", choices=("iso", "import"), help="DEPLOYMENT_SOURCE, fresh ISO or OVF/OVA import")
    p.add_argument("--jump-config", help="Windows jump server JSON path for JFrog import (JUMP_CONFIG_PATH)")
    p.add_argument("--import-profile", help="Approved JFrog OVF/OVA profile (IMPORT_PROFILE)")
    p.add_argument("--disk-image", help="Already converted local QCOW2 for import, skips JFrog")
    p.add_argument("--disk-sha256", help="Expected SHA-256 of the converted QCOW2")
    p.add_argument("--firmware", choices=("bios", "uefi", "secure-uefi"), help="Imported guest firmware")
    p.add_argument("--disk-bus", choices=("virtio", "scsi", "sata"), help="Prepared Windows boot driver bus")
    p.add_argument("--non-interactive", action="store_true", help="never prompt, authorize the selected operation")
    p.add_argument("--name", help="VM_NAME, required without prompts")
    p.add_argument("--namespace", default=None, help="VM_NAMESPACE (winlab for ISO, winimport for import)")
    p.add_argument("--context", default=os.getenv("KUBE_CONTEXT") or None, help="KUBE_CONTEXT, defaults to current context")
    p.add_argument("--create-namespace", action="store_true", help="create the target namespace if absent on deploy")
    p.add_argument("--storage-class", help="STORAGE_CLASS")
    p.add_argument("--windows-iso", help="WINDOWS_ISO path")
    p.add_argument("--virtio-iso", help="VIRTIO_ISO path")
    p.add_argument("--iso-root", help="ISO_ROOT, restrict both ISO paths to this directory")
    p.add_argument("--cpu", help="CPU, number of cores (2)")
    p.add_argument("--memory", help="MEMORY, whole GiB (8)")
    p.add_argument("--disk-size", help="DISK_SIZE, whole GiB (80)")
    p.add_argument("--timeout", default=os.getenv("WAIT_SECONDS") or None, help="WAIT_SECONDS per wait or upload")
    p.add_argument("--cdi-namespace", default=os.getenv("CDI_NAMESPACE") or "cdi", help="CDI_NAMESPACE for the upload tunnel")
    p.add_argument("--upload-proxy-url", default=os.getenv("UPLOAD_PROXY_URL") or None,
                   help="UPLOAD_PROXY_URL, trusted CDI HTTPS endpoint instead of a local tunnel")
    return p.parse_args()


def parse_args(args=None):
    args = args or cli_args()
    args.interactive = not args.non_interactive and sys.stdin.isatty()
    if args.operation in ("deploy", "finalize") and not args.interactive and not args.non_interactive:
        raise Error("Pass --non-interactive explicitly for changes without a terminal.")
    check(not args.report_path or args.operation in ("preflight", "deploy"),
          "--report-path applies to preflight and deploy.")
    check(not args.host_checks or args.operation == "deploy", "Unexpected host checks.")
    if args.operation == "finalize":
        args.source = args.source or os.getenv("DEPLOYMENT_SOURCE") or "iso"
    else:
        source = ask(args, "source", "DEPLOYMENT_SOURCE",
                     "Choose source (1 = fresh ISO installation, 2 = import OVF/OVA from JFrog)", "iso").lower()
        args.source = {"1": "iso", "2": "import"}.get(source, source)
    check(args.source in ("iso", "import"), "Choose iso or import.")
    importing = args.source == "import"
    if importing:
        check(args.operation != "finalize", "Finalize is for ISO installs only. Verify the imported guest over VNC.")
        check(not (args.windows_iso or args.virtio_iso or args.iso_root), "ISO arguments cannot be used with import.")
        if args.disk_image:
            check(not (args.jump_config or args.import_profile), "Use either a JFrog profile or a converted disk.")
        else:
            check(not (args.disk_sha256 or args.firmware or args.disk_bus), "Set boot details in the JFrog profile.")
    else:
        args.iso_root = args.iso_root or os.getenv("ISO_ROOT") or None
        check(not any((args.disk_image, args.disk_sha256, args.firmware, args.disk_bus,
                       args.jump_config, args.import_profile, os.getenv("IMPORT_PROFILE"))),
              "Import options require --source import.")
    default_name = "ws-import" if importing else "ws01"
    args.name = dns_label(ask(args, "name", "VM_NAME", "VM name", default_name if args.interactive else None),
                          "VM name", 45)
    args.namespace = dns_label(ask(args, "namespace", "VM_NAMESPACE", "Namespace",
                                  "winimport" if importing else "winlab"), "Namespace")
    args.timeout = number(args.timeout or ("7200" if importing else "1800"), "Timeout")
    dns_label(args.cdi_namespace, "CDI namespace")
    if args.upload_proxy_url:
        url = urlsplit(args.upload_proxy_url)
        check(url.scheme == "https" and url.hostname and not (url.username or url.password or url.query or url.fragment),
              "Use an HTTPS upload URL without embedded credentials, query or fragment.")
    return args


def jump_import(args):
    """Reuse the jump host's credential handling. It calls back with a verified local disk."""
    config = Path(ask(args, "jump_config", "JUMP_CONFIG_PATH", "Jump server JSON path")).expanduser().resolve(strict=True)
    check(config.is_file(), "A trusted jump server JSON file is required.")
    script = Path(__file__).resolve().with_name(
        "Test-WindowsPreflight.ps1" if args.operation == "preflight" else "Deploy-Windows.ps1")
    check(script.is_file(), f"Keep {script.name} beside deploy.py.")
    if os.name == "nt":
        shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    else:
        shell = shutil.which("pwsh")
        check(shell, "Run on the Windows jump server or supply an already converted --disk-image.")
    cmd = [str(shell), "-NoProfile", "-File", str(script), "-Source", "import",
           "-ConfigPath", str(config), "-PythonExe", sys.executable]
    if args.operation != "preflight":
        cmd.extend(["-Operation", args.operation])
    if args.report_path:
        cmd.extend(["-ReportPath", str(args.report_path.expanduser().absolute())])
    if not args.interactive:
        cmd.append("-NonInteractive")
    if args.create_namespace:
        cmd.append("-CreateNamespace")
    env = os.environ.copy()
    for key, value in {"VM_NAME": args.name, "VM_NAMESPACE": args.namespace, "KUBE_CONTEXT": args.context,
                       "STORAGE_CLASS": args.storage_class, "CPU": args.cpu, "MEMORY": args.memory,
                       "DISK_SIZE": args.disk_size, "CDI_NAMESPACE": args.cdi_namespace,
                       "UPLOAD_PROXY_URL": args.upload_proxy_url, "WAIT_SECONDS": args.timeout,
                       "IMPORT_PROFILE": args.import_profile}.items():
        if value is not None:
            env[key] = str(value)
    check(subprocess.run(cmd, env=env).returncode == 0, "Jump server import failed. Review the output above.")


def media(path, root):
    # Resolve symlinks before accepting an operator-supplied runner path.
    path = Path(path).expanduser()
    if root:
        root = Path(root).expanduser().resolve(strict=True)
        check(root.is_dir(), "ISO_ROOT must be a directory.")
        path = (root / path).resolve(strict=True)
        check(path.is_relative_to(root), "ISO path escapes ISO_ROOT.")
    else:
        path = path.resolve(strict=True)
    check(path.suffix.lower() == ".iso" and path.is_file(), f"Expected an ISO file: {path}")
    log(f"Checking {path.name}…")
    with path.open("rb") as source:
        source.seek(16 * 2048)
        descriptors = source.read(16 * 2048)
        check(any(descriptors[i + 1:i + 6] in (b"CD001", b"BEA01", b"NSR02", b"NSR03")
                  for i in range(0, len(descriptors), 2048)), f"No ISO/UDF signature in {path.name}.")
        source.seek(0)
        digest = hashlib.sha256()
        for chunk in iter(lambda: source.read(4 * 1024**2), b""):
            digest.update(chunk)
        size = source.tell()
    return path, digest.hexdigest(), (size + GIB - 1) // GIB


def binary_bytes(quantity):
    """Kubernetes may canonicalize 1024Gi to 1Ti on the wire."""
    match = re.fullmatch(r"(\d+)([KMGTPE]i)?", str(quantity))
    check(match, f"Unexpected size {quantity}.")
    return int(match[1]) * 1024**(None, "Ki", "Mi", "Gi", "Ti", "Pi", "Ei").index(match[2])


def import_image(args):
    """Check the converted artifact and size by guest capacity even on sparse files.

    This header check does not replace qemu-img check during conversion.
    See https://www.qemu.org/docs/master/interop/qcow2.html#header
    """
    path = Path(args.disk_image).expanduser().resolve(strict=True)
    check(path.is_file() and path.suffix.lower() == ".qcow2", "Import requires a converted .qcow2 file.")
    expected = ask(args, "disk_sha256", "DISK_SHA256", "Approved converted disk SHA-256").lower()
    check(re.fullmatch("[0-9a-f]{64}", expected), "Expected a 64-character converted disk SHA-256.")
    with path.open("rb") as source:
        header = source.read(104)
        check(len(header) == 104 and header[:4] == b"QFI\xfb", "Invalid QCOW2 header.")
        version, backing, _, bits, size, encryption = struct.unpack_from(">IQIIQI", header, 4)
        check(version in (2, 3) and 9 <= bits <= 21 and size > 0 and path.stat().st_size >= 1 << bits,
              "Invalid QCOW2 version, cluster or virtual size.")
        flags = struct.unpack_from(">Q", header, 72)[0] if version == 3 else 0
        check(not (backing or encryption or flags & 7),
              "Expected a clean, self-contained QCOW2 without encryption, backing or external data files.")
        source.seek(0)
        digest = hashlib.sha256()
        for chunk in iter(lambda: source.read(4 * 1024**2), b""):
            digest.update(chunk)
    check(digest.hexdigest() == expected, "Converted disk SHA-256 mismatch.")
    return path, expected, (size + GIB - 1) // GIB


def make_plan(args):
    name = args.name
    sc = ask(args, "storage_class", "STORAGE_CLASS", "StorageClass")
    check(len(sc) <= 253, "StorageClass name too long.")
    for part in sc.split("."):
        dns_label(part, "StorageClass component")
    cores = number(ask(args, "cpu", "CPU", "CPU cores", "2"), "CPU")
    ram = str(number(ask(args, "memory", "MEMORY", "Memory in GiB", "8"), "Memory", 2, True)) + "Gi"
    importing = args.source == "import"
    if importing:
        firmware = ask(args, "firmware", "IMPORT_FIRMWARE", "Firmware (bios, uefi or secure-uefi)").lower()
        bus = ask(args, "disk_bus", "IMPORT_DISK_BUS", "Prepared boot bus (virtio, scsi or sata)").lower()
        check(firmware in ("bios", "uefi", "secure-uefi") and bus in ("virtio", "scsi", "sata"),
              "Invalid imported firmware or boot bus.")
        path, digest, minimum = import_image(args)
        disk = number(ask(args, "disk_size", "DISK_SIZE", f"OS disk in GiB (minimum {minimum})",
                          str(max(minimum, 80))), "Disk size", minimum, True)
        log(f"Import · {firmware} · {bus} · {minimum} GiB minimum · no guest network")
    else:
        disk = number(ask(args, "disk_size", "DISK_SIZE", "OS disk in GiB", "80"), "Disk size", 32, True)
        inputs = [ask(args, "windows_iso", "WINDOWS_ISO", "Windows Server ISO path"),
                  ask(args, "virtio_iso", "VIRTIO_ISO", "VirtIO driver ISO path")]
        win, drivers = (media(value, args.iso_root) for value in inputs)
        check(win[1] != drivers[1], "Windows and VirtIO media are identical.")
    labels = {"app.kubernetes.io/managed-by": MANAGER, "app.kubernetes.io/instance": name}

    def metadata(key):
        return {"name": key, "namespace": args.namespace, "labels": labels, "annotations": {}}

    def volume(suffix, capacity, image=None, disk_digest=None):
        meta = metadata(f"{name}-{suffix}")
        if image:
            meta["annotations"][SHA] = image[1]
            capacity = max(capacity, image[2] + 1)
        if disk_digest:
            meta["annotations"][DISK_SHA] = disk_digest
        return {"apiVersion": "cdi.kubevirt.io/v1beta1", "kind": "DataVolume", "metadata": meta,
                "spec": {"source": {"upload" if image or disk_digest else "blank": {}},
                         "storage": {"storageClassName": sc, "volumeMode": "Filesystem",
                                     "accessModes": ["ReadWriteOnce"],
                                     "resources": {"requests": {"storage": f"{capacity}Gi"}}}}}

    bootloader = {"bios": {}}
    features = {"acpi": {}, "hyperv": {"relaxed": {}, "vapic": {}, "spinlocks": {"spinlocks": 8191}}}
    if importing:
        dvs = [volume("os", disk, disk_digest=digest)]
        attachments = [("os", dvs[0])]
        images = [path]
        devices = {"autoattachPodInterface": False,
                   "disks": [{"name": "os", "bootOrder": 1, "disk": {"bus": bus}}]}
        if firmware != "bios":
            bootloader = {"efi": {"secureBoot": firmware == "secure-uefi"}}
        if firmware == "secure-uefi":
            features["smm"] = {"enabled": True}
    else:
        dvs = [volume("windows-iso", 12, win), volume("virtio-iso", 2, drivers), volume("os", disk)]
        attachments = [("os", dvs[2]), ("windows", dvs[0]), ("drivers", dvs[1])]
        images = [win[0], drivers[0]]
        cd = {"bus": "sata", "readonly": True}
        devices = {
            "interfaces": [{"name": "default", "model": "virtio", "masquerade": {},
                            "ports": [{"name": "rdp", "port": 3389, "protocol": "TCP"}]}],
            "disks": [{"name": "os", "bootOrder": 2, "disk": {"bus": "virtio"}},
                      {"name": "windows", "bootOrder": 1, "cdrom": cd},
                      {"name": "drivers", "cdrom": cd}]}
    domain = {
        "machine": {"type": "q35"}, "firmware": {"bootloader": bootloader},
        "cpu": {"cores": cores}, "memory": {"guest": ram},
        "resources": {"requests": {"cpu": str(cores), "memory": ram}},
        "features": features,
        "devices": devices}
    template = {
        "nodeSelector": {"kubernetes.io/arch": "amd64", "kubernetes.io/os": "linux"},
        "terminationGracePeriodSeconds": 180, "domain": domain,
        "volumes": [{"name": key, "dataVolume": {"name": dv["metadata"]["name"]}}
                    for key, dv in attachments]}
    if not importing:
        template["networks"] = [{"name": "default", "pod": {}}]
    vm = {"apiVersion": "kubevirt.io/v1", "kind": "VirtualMachine", "metadata": metadata(name),
          "spec": {"runStrategy": "Manual", "template": {
              "metadata": {"labels": {"app.kubernetes.io/name": name}}, "spec": template}}}
    vm["metadata"]["annotations"][STAGE] = "import" if importing else "install"
    # This fingerprint covers the requested configuration and all image digests.
    fingerprint = hashlib.sha256(json.dumps([*dvs, vm], sort_keys=True).encode()).hexdigest()
    for obj in [*dvs, vm]:
        obj["metadata"]["annotations"][SPEC] = fingerprint
    log(f"{args.namespace}/{name} · {cores} vCPUs · {ram} RAM · {disk}Gi OS · storage {sc}")
    return dvs, vm, images


def run(cmd, payload=None, timeout=90, capture=True):
    result = subprocess.run(cmd, input=json.dumps(payload) if payload is not None else None,
                            stdout=subprocess.PIPE if capture else None, encoding="utf-8", timeout=timeout)
    check(result.returncode == 0, f"{Path(cmd[0]).name} failed (exit {result.returncode}). See output above.")
    return (result.stdout or "").strip()


def client_command(name):
    if os.name == "nt":
        # Avoid Windows' implicit search of the working directory and batch-file wrappers.
        for entry in os.get_exec_path():
            directory = Path(entry.strip('"'))
            if directory.is_absolute():
                candidate = directory / (name + ".exe")
                if candidate.is_file():
                    return str(candidate)
    elif shutil.which(name):
        return name
    raise Error(f"Add {name} to PATH first.")


def powershell_command(cmd):
    # PowerShell also treats curly single quotes as string delimiters.
    def quote(value):
        escaped = re.sub(r"['\u2018-\u201b]", lambda m: m[0] * 2, value)
        return "'" + escaped + "'"

    return "& " + " ".join(quote(arg) for arg in cmd)


def display_command(cmd):
    return powershell_command(cmd) if os.name == "nt" else shlex.join(cmd)


class Cluster:
    def __init__(self, args):
        self.args = args
        self.name = args.name
        self.ns = args.namespace
        kubectl = client_command("kubectl")
        virtctl = client_command("virtctl")
        context = args.context or run([kubectl, "config", "current-context"])
        check(context and context.strip() and context.isprintable(), "Invalid kubeconfig context.")
        self.k = [kubectl, f"--context={context}"]
        self.v = [virtctl, f"--context={context}", "-n", self.ns]
        log(f"Target context {context} · {self.ns}/{self.name} · {args.operation}")

    def get(self, kind, name, cluster=False, ignore_terminating=False):
        flags = [] if cluster else ["-n", self.ns]
        raw = run([*self.k, *flags, "get", kind, name, "--ignore-not-found", "-o", "json"])
        if not raw:
            return None
        obj = json.loads(raw)
        if ignore_terminating and obj["metadata"].get("deletionTimestamp"):
            return None
        check(not obj["metadata"].get("deletionTimestamp"), f"{kind}/{name} is being deleted.")
        return obj

    def create(self, resource, dry=False):
        options = ["--dry-run=server"] if dry else []
        if not dry:
            log(f"Creating {resource['kind']}/{resource['metadata']['name']}")
        return json.loads(run([*self.k, "-n", self.ns, "create", *options, "-f", "-", "-o", "json"], resource))

    def wait(self, label, probe):
        log(f"Waiting for {label}…")
        deadline = time.monotonic() + self.args.timeout
        while True:
            result = probe()
            if result:
                return result
            if time.monotonic() >= deadline:
                raise Error(f"Timed out waiting for {label}. Inspect VM, DV, PVC and pod events in {self.ns}.")
            time.sleep(3)

    @contextmanager
    def proxy(self):
        if self.args.upload_proxy_url:
            yield [f"--uploadproxy-url={self.args.upload_proxy_url}"]
            return
        cmd = [*self.k, "-n", self.args.cdi_namespace, "port-forward", "--address=127.0.0.1",
               "svc/cdi-uploadproxy", ":443"]
        # Let kubectl bind a free port. Only trust a listener reported by our own child process.
        with tempfile.TemporaryDirectory() as directory:
            # Separate handles keep the child's write position independent of our reads on Windows.
            log_path = Path(directory) / "port-forward.log"
            with log_path.open("wb") as output:
                proc = subprocess.Popen(cmd, stdout=output)
            try:
                deadline = time.monotonic() + min(90, self.args.timeout)
                while proc.poll() is None and time.monotonic() < deadline:
                    with log_path.open("rb") as reader:
                        line = reader.read(4096)
                    match = re.search(rb"Forwarding from 127\.0\.0\.1:(\d+) ->", line)
                    if match:
                        port = int(match[1])
                        yield [f"--uploadproxy-url=https://127.0.0.1:{port}", "--insecure"]
                        return
                    time.sleep(0.2)
                raise Error("CDI port-forward did not open. Check the proxy namespace, service and RBAC.")
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()


def annotations(obj):
    return obj["metadata"].get("annotations", {})


def owned(obj, name, spec_hash):
    meta = obj["metadata"]
    labels = meta.get("labels", {})
    check(labels.get("app.kubernetes.io/managed-by") == MANAGER
          and labels.get("app.kubernetes.io/instance") == name
          and spec_hash and annotations(obj).get(SPEC) == spec_hash,
          f"{meta['name']} is unmanaged or its configuration or media differs. Refusing to overwrite it.")


def child_of(obj, parent):
    return any(x["uid"] == parent["metadata"]["uid"] and x.get("controller")
               for x in obj["metadata"].get("ownerReferences", []))


def check_volume(cluster, dv, desired, uid=None):
    key = desired["metadata"]["name"]
    pvc = cluster.get("pvc", key)
    if not dv:
        check(not uid and not pvc, f"Missing managed DV or conflicting PVC {key}. Inspect storage before retrying.")
        return
    owned(dv, cluster.name, annotations(desired)[SPEC])
    check(not uid or dv["metadata"]["uid"] == uid, f"DataVolume {key} has been replaced.")
    actual, expected = dv["spec"], desired["spec"]
    check(actual.get("source") == expected["source"] and
          all(annotations(dv).get(k) == annotations(desired).get(k) for k in (SHA, DISK_SHA)),
          f"{key} source or image changed.")
    for field in ("storageClassName", "volumeMode", "accessModes"):
        check(actual.get("storage", {}).get(field) == expected["storage"][field], f"{key} changed {field}.")
    check(binary_bytes(actual["storage"]["resources"]["requests"]["storage"]) ==
          binary_bytes(expected["storage"]["resources"]["requests"]["storage"]), f"{key} changed size.")
    if pvc:
        check(child_of(pvc, dv), f"PVC {key} does not belong to its DataVolume.")
    if dv.get("status", {}).get("phase") == "Succeeded":
        check(pvc and pvc.get("status", {}).get("phase") == "Bound", f"Expected a bound PVC for {key}.")


def check_layout(name, template, stage):
    expected = {"os": name + "-os"}
    if stage == "install":
        expected.update(windows=name + "-windows-iso", drivers=name + "-virtio-iso")
    volumes = template["volumes"]
    disks = template["domain"]["devices"]["disks"]
    check(len(volumes) == len(disks) == len(expected)
          and {x["name"]: x.get("dataVolume", {}).get("name") for x in volumes} == expected
          and {d["name"] for d in disks} == set(expected), "Unexpected disk or volume mapping.")
    os_disk = next(x for x in disks if x["name"] == "os")
    check((stage == "import" or os_disk.get("disk", {}).get("bus") == "virtio")
          and os_disk.get("bootOrder") == (2 if stage == "install" else 1),
          "Unexpected OS disk bus or boot order.")
    return os_disk


def check_import(name, template, desired):
    disk = check_layout(name, template, "import")
    domain = template["domain"]
    devices = domain["devices"]
    check(devices.get("autoattachPodInterface") is False and not devices.get("interfaces")
          and not template.get("networks"), "Import has a guest network. Inspect the VM before continuing.")
    expected = desired["spec"]["template"]["spec"]["domain"]
    check(disk.get("disk", {}).get("bus") == expected["devices"]["disks"][0]["disk"]["bus"],
          "Imported disk controller changed.")
    boot = domain.get("firmware", {}).get("bootloader", {})
    wanted = expected["firmware"]["bootloader"]
    if "bios" in wanted:
        check("bios" in boot and "efi" not in boot, "Imported BIOS configuration changed.")
    else:
        secure = wanted["efi"]["secureBoot"]
        check(boot.get("efi", {}).get("secureBoot") is secure, "Imported UEFI configuration changed.")
        if secure:
            check(domain.get("features", {}).get("smm", {}).get("enabled") is True,
                  "Secure Boot import requires SMM.")


def inspect_vm(c, vm, vmi, spec_hash):
    owned(vm, c.name, spec_hash)
    stage = annotations(vm).get(STAGE)
    if stage == "import":
        check(c.args.operation != "finalize", "Finalize is for ISO installs only. This is an imported VM.")
    check(stage in ("install", "installed", "import") and vm["spec"].get("runStrategy") == "Manual",
          "Unexpected VM stage or run strategy.")
    check_layout(c.name, vm["spec"]["template"]["spec"], stage)
    if vmi:
        check(child_of(vmi, vm), "A conflicting VMI already exists.")
    ids = json.loads(annotations(vm).get(VOLUMES, "{}"))
    keys = ("-os",) if stage == "import" else ("-windows-iso", "-virtio-iso", "-os")
    check(isinstance(ids, dict) and all(ids.get(c.name + suffix) for suffix in keys),
          "Missing VM storage identity.")
    return stage, ids


def dv_ready(c, key, uid, phases):
    dv = c.get(DV, key)
    check(dv and dv["metadata"]["uid"] == uid, f"{key} is missing or has been replaced.")
    phase = dv.get("status", {}).get("phase")
    check(phase != "Failed", f"{key} failed. Inspect kubectl describe dv {key} in {c.ns}.")
    return dv if phase in phases else None


def handoff(c, created, desired):
    vm_uid = created["metadata"]["uid"]
    importing = c.args.source == "import"
    def booted():
        vm = c.get(VM, c.name)
        check(vm and vm["metadata"]["uid"] == vm_uid, "VM was replaced while waiting for boot.")
        status = vm.get("status", {}).get("printableStatus")
        return status if status in ("Paused", "Running") else None

    state = c.wait("the VM to start", booted)
    vmi = c.get(VMI, c.name)
    check(vmi and any(x["uid"] == vm_uid and x.get("controller") for x in vmi["metadata"].get("ownerReferences", [])),
          "Unexpected VMI owner during startup.")
    if importing:
        check_import(c.name, vmi["spec"], desired)
        claim = c.get("pvc", c.name + "-os")
        check(claim and claim["metadata"]["uid"] == annotations(created).get(OS_CLAIM),
              "Original OS claim missing or replaced during import.")
    for condition in vmi.get("status", {}).get("conditions", []):
        if condition["type"] == "Paused" and condition["status"] == "True":
            check(condition.get("reason") == "PausedByUser",
                  f"Unexpected pause ({condition.get('reason')}). Inspect the VMI before unpausing.")
            state = "Paused"
    print(f"{c.ns}/{c.name} is {state}. From your workstation, open VNC in one terminal:")
    print(display_command(c.v + ["vnc", c.name, "--proxy-only", "--port=5901"]))
    print("Connect your viewer to 127.0.0.1 port 5901.")
    if state == "Paused":
        print("Once connected, run in another terminal:" if importing else
              "Once connected, run in another terminal and press Space in VNC at the DVD prompt:")
        print(display_command(c.v + ["unpause", "vm", c.name]))
    if importing:
        print("Imported OS disk only. The guest has no NIC. Verify local sign-in and a second boot over VNC.")
        print("Do not run finalize. Keep the source isolated before network cutover. See IMPORT.md.")
        return
    print("Complete Windows Setup, install VirtIO drivers, then shut down Windows.")
    print("Run finalize with the same VM name, namespace and cluster context.")


def inspect_existing(c, dvs, requested):
    """Validate any previous attempt without changing resources. Repeat at deploy time."""
    importing = c.args.source == "import"
    config_hash = annotations(requested)[SPEC]
    vm = c.get(VM, c.name)
    vmi = c.get(VMI, c.name)
    ids = {}
    if vm:
        stage, ids = inspect_vm(c, vm, vmi, config_hash)
        check(stage == annotations(requested)[STAGE],
              "This VM is finalized or uses a different deployment source. Refusing to overwrite it.")
        if importing and vmi:
            check_import(c.name, vmi["spec"], requested)
        domain = vm["spec"]["template"]["spec"]["domain"]
        wanted = requested["spec"]["template"]["spec"]["domain"]
        check(domain["cpu"]["cores"] == wanted["cpu"]["cores"]
              and binary_bytes(domain["memory"]["guest"]) == binary_bytes(wanted["memory"]["guest"]),
              "VM CPU or memory drifted.")
    else:
        check(not vmi, f"A standalone VMI already uses {c.name}.")

    # Inspect every name before making any VM or disk changes. Never adopt an existing claim.
    existing = {}
    for desired in dvs:
        key = desired["metadata"]["name"]
        existing[key] = c.get(DV, key)
        check_volume(c, existing[key], desired, ids.get(key))
    os_key = c.name + "-os"
    if vm:
        claim = c.get("pvc", os_key)
        check(claim and claim["metadata"]["uid"] == annotations(vm).get(OS_CLAIM),
              "Original OS claim missing or replaced.")
        if importing:
            check_import(c.name, vm["spec"]["template"]["spec"], requested)
    elif importing and existing[os_key]:
        check(existing[os_key].get("status", {}).get("phase") != "Succeeded",
              "A populated import disk exists without its recorded VM. Inspect it before creating another guest.")
    return vm, vmi, ids, existing


def deploy(c, dvs, requested, images):
    importing = c.args.source == "import"
    uploads = [dv for dv in dvs if "upload" in dv["spec"]["source"]]
    check(len(uploads) == len(images), "Unexpected upload count.")
    sc = dvs[0]["spec"]["storage"]["storageClassName"]
    check(c.get("storageclass", sc, cluster=True), f"StorageClass {sc} not found.")
    if c.args.create_namespace and not c.get("namespace", c.ns, cluster=True):
        run([*c.k, "create", "namespace", c.ns])
    vm, vmi, ids, existing = inspect_existing(c, dvs, requested)
    os_key = c.name + "-os"
    pending = [obj for obj in dvs if not existing[obj["metadata"]["name"]]]
    for obj in pending + ([] if vm else [requested]):
        c.create(obj, dry=True)
    for obj in dvs:
        key = obj["metadata"]["name"]
        current = existing[key] or c.create(obj)
        ids[key] = current["metadata"]["uid"]
    if not vm:
        # Record the claim before first boot. Delayed binding creates a Pending PVC here.
        claim = c.wait("the OS claim to exist", lambda: c.get("pvc", os_key))
        check(child_of(claim, c.get(DV, os_key)), "Unexpected OS claim owner.")
        annotations(requested)[OS_CLAIM] = claim["metadata"]["uid"]
        annotations(requested)[VOLUMES] = json.dumps(ids, sort_keys=True)
        vm = c.create(requested)
        if importing:
            check_import(c.name, vm["spec"]["template"]["spec"], requested)
    elif not vmi and all(d.get("status", {}).get("phase") == "Succeeded" for d in existing.values()):
        if importing:
            raise Error("Imported VM already provisioned and stopped. Inspect its disks and start manually.")
        raise Error("Installation VM already provisioned and stopped. Use finalize after Windows Setup, "
                    "or start manually with virtctl start --paused to resume Setup.")
    if vmi:
        check(vmi.get("status", {}).get("phase") not in ("Failed", "Succeeded"),
              "Previous VM session ended. Inspect the VM before starting again.")
    elif not vm.get("status", {}).get("stateChangeRequests"):
        # Delayed binding needs the VM as a consumer before upload DVs become UploadReady.
        log("Starting VM paused for first boot.")
        run([*c.v, "start", c.name, "--paused"])

    for desired, path in zip(uploads, images):
        key = desired["metadata"]["name"]
        dv = c.wait(f"{key} upload readiness", lambda: dv_ready(c, key, ids[key], ("UploadReady", "Succeeded")))
        check_volume(c, dv, desired, ids[key])
        if dv["status"]["phase"] == "Succeeded":
            log(f"Reusing {key}.")
            continue
        if importing:
            claim = c.get("pvc", key)
            check(claim and claim["metadata"]["uid"] == annotations(vm).get(OS_CLAIM)
                  and child_of(claim, dv), "Original import claim missing or replaced before upload.")
        log(f"Uploading {path.name} to {key}.")
        with c.proxy() as proxy:
            run([*c.v, "image-upload", "dv", key, "--no-create", f"--image-path={path}", *proxy],
                timeout=c.args.timeout, capture=False)
    for desired in dvs:
        key = desired["metadata"]["name"]
        dv = c.wait(f"{key} population", lambda: dv_ready(c, key, ids[key], ("Succeeded",)))
        check_volume(c, dv, desired, ids[key])
    handoff(c, vm, requested)


def finalize(c):
    vm = c.get(VM, c.name)
    check(vm, f"Missing VM {c.ns}/{c.name}.")
    vmi = c.get(VMI, c.name)
    spec_hash = annotations(vm).get(SPEC)
    stage, ids = inspect_vm(c, vm, vmi, spec_hash)
    key = c.name + "-os"
    dv = dv_ready(c, key, ids[key], ("Succeeded",))
    check(dv and "blank" in dv["spec"].get("source", {}), "Missing or unready OS disk.")
    owned(dv, c.name, spec_hash)
    pvc = c.get("pvc", key)
    check(pvc and child_of(pvc, dv) and pvc["metadata"]["uid"] == annotations(vm).get(OS_CLAIM)
          and pvc.get("status", {}).get("phase") == "Bound",
          "The original OS claim must be present and bound.")
    status = vm.get("status", {})
    phase = vmi.get("status", {}).get("phase") if vmi else None
    stopped = (status.get("printableStatus") == "Stopped" and not status.get("stateChangeRequests")
               and (not vmi or phase == "Succeeded"))
    if stage == "install":
        check(stopped, "Complete Setup and shut down Windows. Wait for VM Stopped before finalize.")
        for suffix in ("-windows-iso", "-virtio-iso"):
            media_key = c.name + suffix
            check(dv_ready(c, media_key, ids[media_key], ("Succeeded",)), "Installation media were never populated.")
        spec = vm["spec"]["template"]["spec"]
        os_disk = check_layout(c.name, spec, stage)
        os_vol = next(x for x in spec["volumes"] if x["name"] == "os")
        # Atomic compare-and-swap preserves the same disk, all other hardware and server defaults.
        patch = [
            {"op": "test", "path": "/metadata/uid", "value": vm["metadata"]["uid"]},
            {"op": "test", "path": "/metadata/resourceVersion", "value": vm["metadata"]["resourceVersion"]},
            {"op": "replace", "path": "/spec/template/spec/domain/devices/disks", "value": [dict(os_disk, bootOrder=1)]},
            {"op": "replace", "path": "/spec/template/spec/volumes", "value": [os_vol]},
            {"op": "replace", "path": "/metadata/annotations/" + STAGE, "value": "installed"}]
        log("Detaching both DVDs and keeping the original OS disk.")
        run([*c.k, "-n", c.ns, "patch", VM, c.name, "--type=json", "-p", json.dumps(patch)])
    if stopped:
        run([*c.v, "start", c.name])
    else:
        check(phase not in ("Failed", "Succeeded") and status.get("printableStatus") != "Paused",
              "The finalized VM needs attention. Inspect its state before restarting.")

    def running():
        current = c.get(VMI, c.name, ignore_terminating=True)
        if not current or current.get("status", {}).get("phase") != "Running":
            return False
        check(child_of(current, vm), "Unexpected VMI owner after startup.")
        check(not any(x["type"] == "Paused" and x["status"] == "True"
                      for x in current["status"].get("conditions", [])), "Disk-only VMI is paused. Inspect events.")
        check_layout(c.name, current["spec"], "installed")
        return current

    current = c.wait("a running disk-only VMI", running)
    agent = any(x["type"] == "AgentConnected" and x["status"] == "True"
                for x in current["status"].get("conditions", []))
    print(f"{c.ns}/{c.name} is running with {key} only. Verify Windows sign-in over VNC.")
    if not agent:
        print("Guest agent has not connected yet. After Windows boots, check with:")
        print(display_command(c.v + ["guestosinfo", c.name]))


def cluster_checks(config, plan):
    # The Windows launcher uses python -I. Always load the adjacent trusted module.
    path = Path(__file__).resolve().with_name("preflight_cluster.py")
    check(path.is_file(), "Keep preflight_cluster.py beside deploy.py.")
    spec = importlib.util.spec_from_file_location("preflight_cluster", path)
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    return helper.run_checks(config, plan=plan)


def validated_rows(rows):
    keys = ("scope", "check", "status", "message")
    check(isinstance(rows, list) and rows, "Missing preflight results.")
    clean = []
    for item in rows:
        check(isinstance(item, dict) and item.get("status") in ("PASS", "WARN", "FAIL")
              and all(isinstance(item.get(key), str) and item[key].strip() for key in keys),
              "Malformed preflight result.")
        clean.append({key: " ".join(item[key].splitlines()) for key in keys})
    return clean


def save_report(args, rows):
    """Persist checks only. Never include command lines, credentials or raw client errors."""
    failures = sum(row["status"] == "FAIL" for row in rows)
    warnings = sum(row["status"] == "WARN" for row in rows)
    summary = {
        "checkedAtUtc": datetime.now(timezone.utc).isoformat(),
        "source": args.source if args.source in ("iso", "import") else "unknown",
        "operation": args.operation, "passed": len(rows) - warnings - failures,
        "warnings": warnings, "failed": failures, "exitCode": int(bool(failures)),
        "checks": rows,
        "remaining": "This records validation only. Verify admission, physical capacity and Windows boot separately.",
    }
    if args.report_path:
        # Refuse all existing destinations including symlinks and previous successful reports.
        with open(args.report_path, "x", encoding="utf-8",
                  opener=lambda p, flags: os.open(p, flags, 0o600)) as stream:
            json.dump(summary, stream, indent=2)
            stream.write("\n")
    log(f"Preflight: {summary['passed']} passed, {warnings} warnings, {failures} failed.")
    return not failures


def validate_target(args, plan):
    dvs, vm, images = plan
    domain = vm["spec"]["template"]["spec"]["domain"]
    storage = dvs[-1]["spec"]["storage"]
    # Resolve the current context once. The live checks and subsequent writes must use the same one.
    if not args.context:
        args.context = run([client_command("kubectl"), "config", "current-context"], timeout=15)
        check(args.context and args.context.isprintable(), "Set a valid kubeconfig context.")
    config = {
        "source": args.source, "context": args.context, "storageClass": storage["storageClassName"],
        "vmName": args.name, "isoNamespace": args.namespace, "importNamespace": args.namespace,
        "createNamespace": args.create_namespace, "cdiNamespace": args.cdi_namespace,
        "uploadProxyUrl": args.upload_proxy_url or "", "timeout": 15,
        "cpu": domain["cpu"]["cores"], "memory": binary_bytes(domain["memory"]["guest"]) // GIB,
        "diskSize": binary_bytes(storage["resources"]["requests"]["storage"]) // GIB,
        "windowsBytes": images[0].stat().st_size if args.source == "iso" else 0,
        "virtioBytes": images[1].stat().st_size if args.source == "iso" else 0,
    }
    checks = validated_rows(cluster_checks(config, (dvs, vm) if args.operation == "deploy" else None))
    required = {"RKE2 API", "KubeVirt operator", "CDI operator", "KVM workers", "StorageClass",
                "CDI upload route", "Deployment RBAC", "Quota"}
    if not any(r["status"] == "FAIL" for r in checks) and not required.issubset({r["check"] for r in checks}):
        raise Error("Cluster preflight returned incomplete results.")
    return checks


def prepare_deployment(args):
    """Resolve the source and inputs once, then gate every deploy, including retries."""
    if args.report_path:
        args.report_path = args.report_path.expanduser().absolute()
        check(not os.path.lexists(args.report_path), "Choose a new file for the preflight report.")
    rows = []
    stage = "Deployment inputs"
    message = "Review the selected operation, source, VM settings and namespace."
    try:
        if args.host_checks:
            stage, message = "Jump server", "Could not validate Windows host and media results."
            rows.extend(validated_rows(json.loads(args.host_checks.read_text(encoding="utf-8-sig"))))
            check(all(row["status"] != "FAIL" for row in rows), "Jump server preflight failed.")
        args = parse_args(args)
        if args.source == "import" and not args.disk_image:
            # PowerShell owns this report and calls back once with the verified disk.
            stage, message = "Jump server", "Check the Windows configuration, import profile and access."
            jump_import(args)
            return None

        os.environ.pop("JFROG_ACCESS_TOKEN", None)
        stage, message = "Local media and VM plan", "Check source files, hashes, VM sizing and StorageClass."
        plan = make_plan(args)
        detail = ("Validated two distinct ISO/UDF images and calculated their SHA-256 digests."
                  if args.source == "iso" else "Verified the QCOW2 header, SHA-256 digest and virtual disk capacity.")
        target = plan[1]["metadata"]
        rows.append(dict(scope=args.source, check=stage, status="PASS",
                         message=f"{target['namespace']}/{target['name']}. {detail}"))
        stage, message = "Cluster checks", "Preflight did not complete. Check the client tools, context and helper files."
        rows.extend(validate_target(args, plan))
    except (Exception, KeyboardInterrupt):
        # A nested Windows invocation may already have produced the definitive report.
        if not args.report_path or not os.path.lexists(args.report_path):
            rows.append(dict(scope="Preflight", check=stage, status="FAIL", message=message))
            save_report(args, rows)
        raise
    for row in rows:
        log("[{status}] {scope} / {check} - {message}".format(**row))
    check(save_report(args, rows), "Preflight failed. Resolve the reported issues before deployment.")
    return plan


def main():
    args = cli_args()
    if args.operation in ("deploy", "preflight"):
        plan = prepare_deployment(args)
        if plan is None or args.operation == "preflight":
            return
    else:
        args = parse_args(args)
        if args.operation == "plan":
            if args.source == "import" and not args.disk_image:
                jump_import(args)
                return
            dvs, vm, _ = make_plan(args)
            print(json.dumps({"apiVersion": "v1", "kind": "List", "items": [*dvs, vm]}, indent=2))
            return
    c = Cluster(args)
    if args.interactive:
        if args.operation == "finalize":
            log("Confirm Windows is installed, drivers are ready and the guest is shut down.")
        elif args.create_namespace:
            log("The namespace will be created if missing.")
        check(input(f"Proceed with {args.operation} on {c.ns}/{c.name}? [y/N] ").strip().lower()
              in ("y", "yes"), "Cancelled.")
    if args.operation == "finalize":
        finalize(c)
    else:
        deploy(c, *plan)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        sys.exit("Interrupted. Existing resources have been left in place.")
    except subprocess.TimeoutExpired:
        sys.exit("Timed out. Inspect the VM and DataVolumes before retrying.")
    except (Error, OSError, ValueError, KeyError, TypeError) as exc:
        sys.exit(f"Error: {exc}")

