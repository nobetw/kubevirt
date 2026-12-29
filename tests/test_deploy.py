"""Offline contract tests for the same plan command used by GitHub Actions."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "deploy.py"


def write_iso(path, signature):
    # Just the optical-media signature and a small payload, never a real ISO.
    data = bytearray(65536)
    data[32769:32774] = signature
    path.write_bytes(data)


class DeploymentPlanTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.media = self.work / "Install media"
        self.media.mkdir()
        self.windows = self.media / "Server 2025.iso"
        self.virtio = self.media / "virtio.iso"
        write_iso(self.windows, b"BEA01")
        write_iso(self.virtio, b"CD001")
        # Block even optional client calls without requiring a shell or installed clients.
        (self.work / "sitecustomize.py").write_text(
            "import sys\n"
            "from pathlib import Path\n"
            "def guard(event, args):\n"
            "    if event == 'subprocess.Popen':\n"
            "        Path('called').touch()\n"
            "        raise RuntimeError('plan must be offline')\n"
            "sys.addaudithook(guard)\n"
            "Path('guard-ready').touch()\n"
        )
        self.runner = {
            "ISO_ROOT": str(self.media),
            "WINDOWS_ISO": self.windows.name,
            "VIRTIO_ISO": self.virtio.name,
            "STORAGE_CLASS": "fast-csi",
            "VM_NAME": "srv01",
            "VM_NAMESPACE": "servers",
            "CPU": "2",
            "MEMORY": "8",
            "DISK_SIZE": "80",
        }

    def plan(self, *args, inputs=None, fail=False):
        env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP")
               if k in os.environ}
        env.update(HOME=str(self.work), USERPROFILE=str(self.work), PATH=str(self.work),
                   PYTHONPATH=str(self.work), PYTHONIOENCODING="utf-8", KUBECONFIG=str(self.work / "unused"))
        env.update(self.runner if inputs is None else inputs)
        ready = self.work / "guard-ready"
        ready.unlink(missing_ok=True)
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "plan", "--non-interactive", *args],
            env=env, cwd=self.work, stdin=subprocess.DEVNULL, capture_output=True,
            encoding="utf-8", timeout=10,
        )
        self.assertTrue(ready.exists(), "offline guard did not load")
        self.assertFalse((self.work / "called").exists(), "plan called a cluster client")
        self.assertNotIn("Traceback", result.stderr)
        if fail:
            self.assertNotEqual(result.returncode, 0)
            self.assertTrue(result.stderr.strip())
            return
        self.assertEqual(result.returncode, 0, result.stderr)
        obj = json.loads(result.stdout)
        self.assertEqual(obj["kind"], "List")
        self.assertEqual(len(obj["items"]), 4)
        return {item["metadata"]["name"]: item for item in obj["items"]}

    def test_cli_sets_resources_and_disk_mapping(self):
        items = self.plan(
            "--windows-iso", str(self.windows), "--virtio-iso", str(self.virtio),
            "--storage-class", "fast.volumes", "--name", "dc-02", "--namespace", "lab",
            "--cpu", "4", "--memory", "12Gi", "--disk-size", "100", inputs={},
        )
        for item in items.values():
            self.assertEqual(item["metadata"]["namespace"], "lab")
        vm = items.pop("dc-02")
        self.assertEqual(vm["kind"], "VirtualMachine")
        self.assertEqual(vm["spec"]["runStrategy"], "Manual")
        spec = vm["spec"]["template"]["spec"]
        domain = spec["domain"]
        self.assertEqual(domain["cpu"]["cores"], 4)
        self.assertEqual(domain["memory"]["guest"], "12Gi")
        self.assertEqual(domain["resources"]["requests"]["memory"], "12Gi")
        self.assertEqual(str(domain["resources"]["requests"]["cpu"]), "4")
        self.assertEqual(set(items), {"dc-02-windows-iso", "dc-02-virtio-iso", "dc-02-os"})
        for name, item in items.items():
            self.assertEqual(item["kind"], "DataVolume")
            self.assertEqual(item["spec"]["storage"]["storageClassName"], "fast.volumes")
            source = "blank" if name == "dc-02-os" else "upload"
            self.assertEqual(item["spec"]["source"], {source: {}})
        os_storage = items["dc-02-os"]["spec"]["storage"]
        self.assertEqual(os_storage["resources"]["requests"]["storage"], "100Gi")
        refs = {v["name"]: v["dataVolume"]["name"] for v in spec["volumes"]}
        disks = {refs[d["name"]]: d for d in domain["devices"]["disks"]}
        self.assertEqual(set(disks), set(items))
        self.assertEqual(disks["dc-02-os"]["disk"]["bus"], "virtio")
        self.assertEqual(disks["dc-02-os"]["bootOrder"], 2)
        self.assertEqual(disks["dc-02-windows-iso"]["bootOrder"], 1)
        for iso in ("dc-02-windows-iso", "dc-02-virtio-iso"):
            self.assertTrue(disks[iso]["cdrom"]["readonly"])

    def test_runner_inputs_and_cli_override(self):
        items = self.plan("--cpu", "6", "--disk-size", "120Gi")
        vm = items["srv01"]
        self.assertEqual(vm["metadata"]["namespace"], "servers")
        domain = vm["spec"]["template"]["spec"]["domain"]
        self.assertEqual(domain["cpu"]["cores"], 6)
        self.assertEqual(domain["memory"]["guest"], "8Gi")
        disk = items["srv01-os"]["spec"]["storage"]
        self.assertEqual(disk["storageClassName"], "fast-csi")
        self.assertEqual(disk["resources"]["requests"]["storage"], "120Gi")

    def test_invalid_resource_values(self):
        for flag, value in [
            ("--cpu", "0"), ("--cpu", "1.5"), ("--memory", "-1"),
            ("--disk-size", "0Gi"), ("--name", "not/a/name"),
            ("--namespace", "Bad Name"), ("--storage-class", "fast;delete"),
        ]:
            with self.subTest(flag=flag, value=value):
                self.plan(flag, value, fail=True)

    def test_reject_missing_input_and_invalid_media(self):
        self.plan(inputs={}, fail=True)
        self.plan("--windows-iso", "missing.iso", fail=True)
        self.plan("--windows-iso", self.virtio.name, fail=True)
        self.windows.write_bytes(self.virtio.read_bytes())
        self.plan(fail=True)
        self.windows.write_bytes(b"<html>download error</html>")
        self.plan(fail=True)

    def test_cannot_escape_runner_media_directory(self):
        outside = self.work / "outside.iso"
        write_iso(outside, b"BEA01")
        for value in ("../outside.iso", str(outside)):
            with self.subTest(path=value):
                self.plan("--windows-iso", value, fail=True)

    def test_symlink_cannot_escape_runner_media_directory(self):
        outside = self.work / "outside.iso"
        write_iso(outside, b"BEA01")
        try:
            (self.media / "link.iso").symlink_to(outside)
        except OSError as exc:
            if os.name != "nt" or getattr(exc, "winerror", None) not in (5, 1314):
                raise
            self.skipTest("Creating symlinks requires Windows Developer Mode or permission.")
        self.plan("--windows-iso", "link.iso", fail=True)


if __name__ == "__main__":
    unittest.main()
