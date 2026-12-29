"""Exercise the deployment state transitions against fake clients, never a cluster."""
import copy
import hashlib
import io
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import deploy as app


def owner(obj):
    return [{"uid": obj["metadata"]["uid"], "controller": True}]


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for i, path in enumerate(("windows.iso", "virtio.iso")):
            (self.root / path).write_bytes(bytes(32769) + b"CD001" + bytes([i]))
        env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP")
               if k in os.environ}
        env.update(VM_NAME="dc01", WINDOWS_ISO="windows.iso", VIRTIO_ISO="virtio.iso",
                   STORAGE_CLASS="fast", ISO_ROOT=str(self.root), KUBE_CONTEXT="lab",
                   UPLOAD_PROXY_URL="https://upload.test", WAIT_SECONDS="5")
        for mock in [patch.dict(os.environ, env, clear=True),
                     patch.object(app, "client_command", side_effect=lambda name: name),
                     patch.object(app, "run", self.command), patch("sys.stdout", new_callable=io.StringIO),
                     patch("sys.stderr", new_callable=io.StringIO)]:
            mock.start()
            self.addCleanup(mock.stop)
        self.db = {("storageclass", "fast"): {"metadata": {"name": "fast"}}}
        self.changes = []
        self.simulate_failure = False
        # Cluster API probes have a dedicated fake-client suite. Isolate the
        # lifecycle simulator from every real preflight client too.
        self.ready = [dict(scope="Cluster", check=name, status="PASS", message="Simulated.")
                      for name in ("RKE2 API", "StorageClass", "KVM workers", "Quota", "CDI operator",
                                   "KubeVirt operator", "CDI upload route", "Deployment RBAC")]
        checks = patch.object(app, "cluster_checks", return_value=self.ready)
        self.preflight = checks.start()
        self.addCleanup(checks.stop)

    def invoke(self, action="deploy", *flags):
        with patch.object(sys, "argv", ["deploy.py", action, "--non-interactive", *flags]):
            app.main()

    def command(self, cmd, payload=None, **kwargs):
        client, context, *args = cmd
        self.assertEqual(context, "--context=lab")
        if args[0] == "-n":
            self.assertEqual(args[1], "winlab")
            args = args[2:]
        op = args[0]
        if client == "kubectl":
            if op == "get":
                obj = self.db.get((args[1], args[2]))
                return json.dumps(obj) if obj else ""
            if op == "create":
                obj = copy.deepcopy(payload)
                name = obj["metadata"]["name"]
                kind = app.VM if obj["kind"] == "VirtualMachine" else app.DV
                self.assertNotIn((kind, name), self.db)
                if "--dry-run=server" in args:
                    return json.dumps(obj)
                self.changes.append((op, name))
                obj["metadata"].update(uid=name + "-uid", resourceVersion="1")
                self.db[kind, name] = obj
                if kind == app.DV:
                    obj["status"] = {"phase": "WaitForFirstConsumer"}
                    self.db["pvc", name] = {"metadata": {"uid": name + "-claim", "ownerReferences": owner(obj)},
                                             "status": {"phase": "Pending"}}
                else:
                    obj["status"] = {"printableStatus": "Stopped"}
                return json.dumps(obj)
            if op == "patch":
                self.changes.append((op, args[2]))
                vm = self.db[app.VM, "dc01"]
                for change in json.loads(args[args.index("-p") + 1]):
                    *parents, field = change["path"].strip("/").split("/")
                    obj = vm
                    for key in parents:
                        obj = obj[key]
                    if change["op"] == "test":
                        self.assertEqual(obj[field], change["value"])
                    else:
                        self.assertEqual(change["op"], "replace")
                        self.assertIn(field, obj)
                        obj[field] = change["value"]
                return ""
        if client == "virtctl":
            vm = self.db[app.VM, "dc01"]
            if op == "start":
                paused = "--paused" in args
                self.changes.append(("start", paused))
                vm["status"]["printableStatus"] = "Paused" if paused else "Running"
                self.db[app.VMI, "dc01"] = {"metadata": {"ownerReferences": owner(vm)},
                                             "spec": copy.deepcopy(vm["spec"]["template"]["spec"]),
                                             "status": {"phase": "Running"}}
                if paused:
                    for (kind, key), obj in self.db.items():
                        if kind == app.DV:
                            blank = "blank" in obj["spec"]["source"]
                            obj["status"]["phase"] = "Succeeded" if blank else "UploadReady"
                            self.db["pvc", key]["status"]["phase"] = "Bound"
                return ""
            if op == "image-upload":
                key = args[2]
                self.assertIn("--no-create", args)
                self.assertNotIn("--insecure", args)
                self.assertIn("--uploadproxy-url=https://upload.test", args)
                self.assertEqual(self.db[app.DV, key]["status"]["phase"], "UploadReady")
                if self.simulate_failure and ("virtio" in key or key.endswith("-os")):
                    raise app.Error("transfer interrupted")
                self.changes.append(("upload", key))
                self.db[app.DV, key]["status"]["phase"] = "Succeeded"
                return ""
        self.fail(f"Unexpected client invocation {cmd}")

    def import_flags(self, size=64 * app.GIB, backing=0, flags=0):
        # Compact test header for the upload client. QEMU conversion is tested separately.
        image = self.root / "Server OS.qcow2"
        data = bytearray(65536)
        struct.pack_into(">4sIQIIQI", data, 0, b"QFI\xfb", 3, backing, 0, 16, size, 0)
        struct.pack_into(">Q", data, 72, flags)
        image.write_bytes(data)
        return ["--source", "import", "--namespace", "winlab", "--disk-image", str(image),
                "--firmware", "secure-uefi", "--disk-bus", "scsi", "--disk-sha256",
                hashlib.sha256(data).hexdigest()]

    def test_failed_preflight_blocks_before_any_mutation_for_each_source(self):
        self.preflight.return_value = self.ready + [
            dict(scope="Cluster", check="CDI upload route", status="FAIL", message="Probe failed.")]
        for kind, flags in [("iso", []), ("import", self.import_flags())]:
            report = self.root / (kind + ".json")
            with self.subTest(kind=kind), self.assertRaisesRegex(app.Error, "Preflight failed"):
                self.invoke("deploy", "--create-namespace", "--report-path", str(report), *flags)
            config, plan = self.preflight.call_args.args
            self.assertEqual(config["source"], kind)
            self.assertEqual(config["context"], "lab")
            self.assertTrue(config["createNamespace"])
            self.assertEqual(len(plan[0]), 3 if kind == "iso" else 1)
            output = json.loads(report.read_bytes())
            self.assertEqual((output["failed"], output["exitCode"]), (1, 1))
            self.assertEqual(output["checks"][-1]["check"], "CDI upload route")
        self.assertFalse(self.changes)

    def test_standalone_does_not_authorize_subsequent_deployment(self):
        self.invoke("preflight")
        self.assertIsNone(self.preflight.call_args.args[1])
        self.assertFalse(self.changes)
        self.preflight.return_value = []
        with self.assertRaisesRegex(app.Error, "Missing preflight"):
            self.invoke()
        self.assertEqual(self.preflight.call_count, 2)
        self.assertFalse(self.changes)

    def test_failed_or_incomplete_checks_never_authorize_deployment(self):
        for results in (None, [dict(status="OK")], self.ready[:1]):
            self.preflight.return_value = results
            with self.assertRaises(app.Error):
                self.invoke()
        self.preflight.side_effect = RuntimeError("private client details")
        report = self.root / "failure.json"
        with self.assertRaises(RuntimeError):
            self.invoke("deploy", "--report-path", str(report))
        self.assertNotIn("private", report.read_text())
        self.assertEqual(json.loads(report.read_bytes())["exitCode"], 1)
        self.assertFalse(self.changes)

    def test_host_checks_are_additive_and_fail_closed(self):
        host = self.root / "windows-checks.json"
        report = self.root / "report.json"
        entry = dict(scope="JFrog", check="Export", status="FAIL", message="Access denied.")
        host.write_text(json.dumps([entry]), encoding="utf-8-sig")
        with self.assertRaisesRegex(app.Error, "Jump server"):
            self.invoke("deploy", "--host-checks", str(host), "--report-path", str(report))
        self.assertEqual(json.loads(report.read_bytes())["checks"][0], entry)
        self.preflight.assert_not_called()
        self.assertFalse(self.changes)
        report.unlink()
        entry.update(status="WARN", message="Check capacity.")
        host.write_text(json.dumps([entry]), encoding="utf-8-sig")
        self.invoke("deploy", "--host-checks", str(host), "--report-path", str(report),
                    "--disk-size=98Gi", "--memory=12Gi", "--cpu=3")
        summary = json.loads(report.read_bytes())
        self.assertEqual((summary["warnings"], summary["exitCode"]), (1, 0))
        self.assertIn(entry, summary["checks"])
        config, _ = self.preflight.call_args.args
        self.assertEqual((config["diskSize"], config["memory"], config["cpu"]), (98, 12, 3))
        self.assertEqual(config["windowsBytes"], (self.root / "windows.iso").stat().st_size)
        self.assertTrue(self.changes)

    def test_report_is_required_before_deployment_and_never_reused(self):
        path = self.root / "prior.json"
        path.write_text("do not replace")
        with self.assertRaisesRegex(app.Error, "new file"):
            self.invoke("deploy", "--report-path", str(path))
        self.assertEqual(path.read_text(), "do not replace")
        with self.assertRaises(OSError):
            self.invoke("deploy", "--report-path", str(self.root / "missing" / "result.json"))
        self.assertFalse(self.changes)
        report = self.root / "gate.json"
        self.simulate_failure = True
        with self.assertRaisesRegex(app.Error, "interrupted"):
            self.invoke("deploy", "--report-path", str(report))
        self.assertEqual(json.loads(report.read_bytes())["exitCode"], 0)
        changes = self.changes.copy()
        self.preflight.return_value = [
            dict(scope="Cluster", check="RBAC", status="FAIL", message="Denied.")]
        with self.assertRaisesRegex(app.Error, "Preflight failed"):
            self.invoke()
        self.assertEqual(self.changes, changes)

    def test_local_validation_failure_reports_without_sensitive_input(self):
        report = self.root / "bad-media.json"
        with self.assertRaises(FileNotFoundError):
            self.invoke("deploy", "--report-path", str(report), "--windows-iso=private-name.iso")
        self.assertEqual(json.loads(report.read_bytes())["failed"], 1)
        self.assertNotIn("private-name", report.read_text())
        self.preflight.assert_not_called()
        self.assertFalse(self.changes)

    def test_import_retries_uploads_only_the_original_disk_and_stays_isolated(self):
        args = self.import_flags()
        for iso in self.root.glob("*.iso"):
            iso.unlink()
        self.simulate_failure = True
        with self.assertRaisesRegex(app.Error, "interrupted"):
            self.invoke("deploy", *args)
        self.simulate_failure = False
        self.invoke("deploy", *args)
        self.invoke("deploy", *args)
        self.assertEqual(self.changes, [("create", "dc01-os"), ("create", "dc01"),
                                        ("start", True), ("upload", "dc01-os")])
        self.assertEqual(self.db[app.DV, "dc01-os"]["spec"]["source"], {"upload": {}})
        vm = self.db[app.VM, "dc01"]
        spec = vm["spec"]["template"]["spec"]
        self.assertNotIn("networks", spec)
        self.assertEqual(spec["domain"]["devices"], {"autoattachPodInterface": False, "disks": [
            {"name": "os", "bootOrder": 1, "disk": {"bus": "scsi"}}]})
        self.assertTrue(spec["domain"]["features"]["smm"]["enabled"])
        self.assertTrue(spec["domain"]["firmware"]["bootloader"]["efi"]["secureBoot"])
        self.assertIn("no NIC", sys.stdout.getvalue())
        self.assertNotIn("DVD prompt", sys.stdout.getvalue())
        self.changes.clear()
        with self.assertRaisesRegex(app.Error, "ISO installs only"):
            self.invoke("finalize")
        self.db[app.VMI, "dc01"]["spec"]["networks"] = [{"name": "unexpected"}]
        with self.assertRaisesRegex(app.Error, "guest network"):
            self.invoke("deploy", *args)
        del self.db[app.VMI, "dc01"]
        vm["status"]["printableStatus"] = "Stopped"
        with self.assertRaisesRegex(app.Error, "already provisioned"):
            self.invoke("deploy", *args)
        self.db["pvc", "dc01-os"]["metadata"]["uid"] = "replaced"
        with self.assertRaisesRegex(app.Error, "Original OS claim"):
            self.invoke("deploy", *args)
        self.assertFalse(self.changes)

    def test_import_rejects_wrong_image_or_request_before_changes(self):
        for overrides in ({"size": 0}, {"backing": 104}, {"flags": 4}, {"flags": 2}, {"flags": 1}):
            with self.subTest(overrides=overrides), self.assertRaises(app.Error):
                self.invoke("deploy", *self.import_flags(**overrides))
        args = self.import_flags(80 * app.GIB + 1)
        with self.assertRaisesRegex(app.Error, "at least 81"):
            self.invoke("deploy", *args, "--disk-size", "80")
        with self.assertRaisesRegex(app.Error, "SHA-256 mismatch"):
            self.invoke("deploy", *args[:-1], "f" * 64)
        with self.assertRaisesRegex(app.Error, "ISO arguments"):
            self.invoke("deploy", *args, "--windows-iso", "windows.iso")
        with self.assertRaisesRegex(app.Error, "ISO installs only"):
            self.invoke("finalize", "--source", "import")
        self.assertFalse(self.changes)

    def test_import_rejects_cross_source_and_changed_media(self):
        self.invoke("deploy", *self.import_flags())
        self.changes.clear()
        for args in (["--source", "iso"], self.import_flags(60 * app.GIB)):
            with self.assertRaisesRegex(app.Error, "configuration or media"):
                self.invoke("deploy", *args)
        self.assertFalse(self.changes)

    def test_import_cannot_boot_an_orphaned_populated_volume(self):
        args = self.import_flags()
        self.invoke("deploy", *args)
        del self.db[app.VM, "dc01"], self.db[app.VMI, "dc01"]
        self.changes.clear()
        with self.assertRaisesRegex(app.Error, "populated import disk"):
            self.invoke("deploy", *args)
        self.assertFalse(self.changes)

    def test_python_menu_and_jump_server_handoff(self):
        config = self.root / "jump config.json"
        config.write_text("{}")
        argv = ["deploy.py", "plan", "--jump-config", str(config), "--import-profile", "ws01-ova",
                "--storage-class", "fast", "--cpu", "6"]
        with patch.object(sys, "argv", argv), patch.object(sys.stdin, "isatty", return_value=True), \
                patch("builtins.input", side_effect=["2", ""]), \
                patch.object(app.shutil, "which", return_value="pwsh"), patch.object(app.subprocess, "run") as runner:
            runner.return_value.returncode = 0
            app.main()
        cmd = runner.call_args.args[0]
        env = runner.call_args.kwargs["env"]
        self.assertEqual(cmd[cmd.index("-Source") + 1], "import")
        self.assertEqual(cmd[cmd.index("-ConfigPath") + 1], str(config.resolve()))
        self.assertNotIn("-NonInteractive", cmd)
        self.assertEqual(env["IMPORT_PROFILE"], "ws01-ova")
        self.assertEqual(env["VM_NAMESPACE"], "winimport")
        self.assertEqual(env["CPU"], "6")

    def test_install_retry_and_disk_only_boot(self):
        self.simulate_failure = True
        with self.assertRaisesRegex(app.Error, "interrupted"):
            self.invoke()
        self.simulate_failure = False
        self.invoke()
        self.invoke()
        self.assertEqual(self.changes[4:], [("start", True), ("upload", "dc01-windows-iso"),
                                          ("upload", "dc01-virtio-iso")])
        with self.assertRaisesRegex(app.Error, "shut down"):
            self.invoke("finalize")
        vm = self.db[app.VM, "dc01"]
        vm["status"]["printableStatus"] = "Stopped"
        self.db[app.VMI, "dc01"]["status"]["phase"] = "Succeeded"
        os_dv = copy.deepcopy(self.db[app.DV, "dc01-os"])
        for file in self.root.glob("*.iso"):
            file.unlink()
        self.invoke("finalize")
        self.invoke("finalize")
        self.assertEqual(self.changes[7:], [("patch", "dc01"), ("start", False)])
        self.assertEqual(os_dv, self.db[app.DV, "dc01-os"])
        self.assertEqual(vm["spec"]["template"]["spec"]["volumes"],
                         [{"name": "os", "dataVolume": {"name": "dc01-os"}}])

    def test_reject_ownership_collision_or_drift(self):
        self.db["pvc", "dc01-os"] = {"metadata": {}}
        with self.assertRaisesRegex(app.Error, "conflicting PVC"):
            self.invoke()
        self.assertFalse(self.changes)
        del self.db["pvc", "dc01-os"]
        self.invoke()
        self.changes.clear()
        with self.assertRaisesRegex(app.Error, "configuration"):
            self.invoke("deploy", "--cpu", "4")
        claim = self.db["pvc", "dc01-os"]["metadata"]
        claim["uid"] = "recreated"
        for action in ("deploy", "finalize"):
            with self.assertRaisesRegex(app.Error, "OS claim"):
                self.invoke(action)
        claim["uid"] = "dc01-os-claim"
        self.db[app.DV, "dc01-os"]["metadata"]["uid"] = "replacement"
        for action in ("deploy", "finalize"):
            with self.assertRaisesRegex(app.Error, "replaced"):
                self.invoke(action)
        del self.db[app.DV, "dc01-os"]
        with self.assertRaisesRegex(app.Error, "Missing"):
            self.invoke()
        self.assertFalse(self.changes)

    def test_local_tunnel_termination_on_failure(self):
        fake = self.root / "fake kubectl.py"
        fake.write_text('import time\n'
                        'print("Forwarding from 127.0.0.1:39111 -> 8443", flush=True)\n'
                        'time.sleep(30)\n')
        del os.environ["UPLOAD_PROXY_URL"]
        with patch.object(sys, "argv", ["deploy.py", "--non-interactive"]):
            client = app.Cluster(app.parse_args())
        client.k[:1] = [sys.executable, str(fake)]
        popen = app.subprocess.Popen
        children = []

        def launch(cmd, **kwargs):
            self.assertEqual(cmd[:2], [sys.executable, str(fake)])
            proc = popen(cmd, **kwargs)
            children.append(proc)
            self.addCleanup(proc.wait, timeout=5)
            self.addCleanup(proc.kill)
            return proc

        with patch.object(app.subprocess, "Popen", side_effect=launch):
            with self.assertRaisesRegex(app.Error, "interrupted"):
                with client.proxy() as flags:
                    self.assertEqual(flags, ["--uploadproxy-url=https://127.0.0.1:39111", "--insecure"])
                    raise app.Error("interrupted")
        self.assertEqual(len(children), 1)
        self.assertIsNotNone(children[0].poll(), "tunnel still running after interruption")

    def test_powershell_quoting(self):
        args = [r"C:\Program Files\tools\virtctl.exe", "--context=Bob's lab & ‘$demo’", "-n", "winlab"]
        self.assertEqual(app.powershell_command(args),
                         r"& 'C:\Program Files\tools\virtctl.exe' '--context=Bob''s lab & ‘‘$demo’’' '-n' 'winlab'")


if __name__ == "__main__":
    unittest.main()
