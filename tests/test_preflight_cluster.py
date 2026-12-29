"""Offline cluster checks. No kubeconfig, live API, proxy or installed clients needed."""
from copy import deepcopy
import json
from pathlib import Path
import ssl
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import preflight_cluster as app


CONFIG = {
    "source": "both", "context": "lab west", "storageClass": "fast", "cdiNamespace": "media",
    "uploadProxyUrl": "", "isoNamespace": "winlab", "importNamespace": "winimport",
    "vmName": "ws01", "cpu": 2, "memory": 8, "diskSize": 80, "windowsBytes": 7 * 2**30,
    "virtioBytes": 700 * 2**20, "createNamespace": False, "timeout": 15,
}
APIS = {
    "kubevirt.io/v1": ["virtualmachines", "virtualmachineinstances"],
    "subresources.kubevirt.io/v1": ["virtualmachines/start", "virtualmachineinstances/unpause",
                                    "virtualmachineinstances/vnc"],
    "cdi.kubevirt.io/v1beta1": ["datavolumes"],
    "upload.cdi.kubevirt.io/v1beta1": ["uploadtokenrequests"],
}
VM = "virtualmachines.kubevirt.io"
VMI = "virtualmachineinstances.kubevirt.io"
DV = "datavolumes.cdi.kubevirt.io"


class ClusterPreflightTests(unittest.TestCase):
    def setUp(self):
        self.context = CONFIG["context"]
        self.commands = []
        self.reviews = set()
        self.report = []
        self.missing_namespaces = set()
        self.denied = set()
        self.forbidden = set()
        self.resources = {}
        self.quotas = {"winlab": [], "winimport": []}
        self.worker = {
            "metadata": {"name": "worker-1", "labels": {
                "kubernetes.io/os": "linux", "kubernetes.io/arch": "amd64",
                "kubevirt.io/schedulable": "true"}},
            "spec": {},
            "status": {"conditions": [{"type": "Ready", "status": "True"}],
                       "allocatable": {"cpu": "8000m", "memory": "32768Mi",
                                       "devices.kubevirt.io/kvm": "4",
                                       "devices.kubevirt.io/tun": "4",
                                       "devices.kubevirt.io/vhost-net": "4"}},
        }
        self.get = {
            "limitranges": {"items": []},
            "nodes": {"items": [self.worker]},
            "storageclass": {"metadata": {"name": "fast"}, "provisioner": "example.org/csi",
                             "volumeBindingMode": "WaitForFirstConsumer"},
            "storageprofiles.cdi.kubevirt.io": {"status": {"claimPropertySets": [
                {"accessModes": ["ReadWriteOnce"], "volumeMode": "Filesystem"}]}},
            "cdiconfigs.cdi.kubevirt.io": {"status": {"scratchSpaceStorageClass": "fast"}},
            "services": {"metadata": {"name": "cdi-uploadproxy"},
                         "spec": {"ports": [{"port": 443}], "selector": {"app": "proxy"}}},
        }
        for kind, key, version in [("kubevirts.kubevirt.io", "observedKubeVirtVersion", "v1.10.0"),
                                   ("cdis.cdi.kubevirt.io", "observedVersion", "v1.67.0")]:
            self.get[kind] = {"items": [{"metadata": {"name": kind.split(".")[0]},
                                         "status": {"phase": "Deployed", key: version,
                                                    "conditions": [{"type": "Available", "status": "True"}]}}]}
        for mock in [patch.object(app, "client_command", side_effect=lambda name: "/bin/" + name),
                     patch.object(app.subprocess, "run", side_effect=self.command),
                     patch.object(app.subprocess, "Popen", side_effect=AssertionError("Unexpected process")),
                     patch("socket.create_connection", side_effect=AssertionError("Unexpected network"))]:
            mock.start()
            self.addCleanup(mock.stop)
        route = patch.object(app, "probe_route", return_value=None)
        self.route = route.start()
        self.addCleanup(route.stop)

    def command(self, command, **kwargs):
        """Allow only specific read operations and local permission reviews."""
        self.assertFalse(kwargs.get("shell"))
        self.assertGreater(kwargs["timeout"], 0)
        self.assertIsInstance(command, (tuple, list))
        tool, *args = command

        def reply(value, code=0, error=""):
            body = value if isinstance(value, str) else json.dumps(value)
            return subprocess.CompletedProcess(command, code, body, error)

        if args == ["config", "current-context"]:
            return reply("lab west")
        self.assertIn("--context=" + self.context, args)
        args = [arg for arg in args if not arg.startswith(("--context=", "--request-timeout="))]
        ns = None
        if args[0] == "-n":
            _, ns, *args = args
        self.commands.append((ns, *args))
        if tool == "/bin/virtctl":
            self.assertEqual(args, ["version"])
            return reply('Client Version: version.Info{GitVersion:"v1.10.0"}\n'
                         'Server Version: version.Info{GitVersion:"v1.10.0"}')
        self.assertEqual(tool, "/bin/kubectl")
        if args[0] == "version":
            return reply({"clientVersion": {"gitVersion": "v1.36.1"},
                          "serverVersion": {"gitVersion": "v1.36.1+rke2r1"}})
        if args[0] == "create":
            self.assertEqual(args, ["create", "--raw", "/apis/authorization.k8s.io/v1/selfsubjectaccessreviews",
                                    "-f", "-"])
            body = json.loads(kwargs["input"])
            self.assertEqual(body["kind"], "SelfSubjectAccessReview")
            attrs = body["spec"]["resourceAttributes"]
            key = (attrs.get("namespace"), attrs["verb"], attrs.get("group", ""),
                   attrs["resource"], attrs.get("subresource"))
            self.reviews.add(key)
            return reply({"status": {"allowed": key not in self.denied}})
        self.assertEqual(args[0], "get")
        kind = args[1]
        if kind == "--raw":
            group = args[2].removeprefix("/apis/")
            return reply({"groupVersion": group, "resources": [{"name": name} for name in APIS[group]]})
        if kind in self.forbidden:
            return reply("", 1, "Error from server (Forbidden): sensitive-user-data")
        if kind == "namespaces":
            if args[2] in self.missing_namespaces:
                return reply("")
            return reply({"metadata": {"name": args[2]}, "status": {"phase": "Active"}})
        if kind == "resourcequotas":
            return reply({"items": self.quotas[ns]})
        if kind in (VM, VMI, DV, "persistentvolumeclaims"):
            return reply(self.resources.get((ns, kind, args[2]), ""))
        return reply(self.get[kind])

    def checks(self, plan=None, **changes):
        report = app.run_checks(dict(CONFIG, **changes), plan=plan)
        self.report = report
        self.assertTrue(report)
        for row in report:
            self.assertIn(row["status"], {"PASS", "WARN", "FAIL"})
            self.assertTrue(row["scope"] and row["check"] and row["message"])
        self.assertNotIn("sensitive-user-data", json.dumps(report))
        return [row for row in report if row["status"] == "FAIL"]

    def assert_failure(self, check, **changes):
        failures = self.checks(**changes)
        self.assertIn(check, {row["check"] for row in failures}, failures)

    def test_both_routes_use_scoped_read_only_clients(self):
        self.assertEqual(self.checks(context=""), [])
        self.assertEqual({row["status"] for row in self.report}, {"PASS"})
        self.route.assert_called_once()
        for ns in ("winlab", "winimport"):
            self.assertTrue(any(cmd[:4] == (ns, "get", VM, "ws01") for cmd in self.commands))
            self.assertIn((ns, "create", "upload.cdi.kubevirt.io", "uploadtokenrequests", None), self.reviews)
            self.assertIn((ns, "update", "subresources.kubevirt.io", "virtualmachines", "start"), self.reviews)
        self.assertIn(("media", "create", "", "pods", "portforward"), self.reviews)
        self.assertIn(("winlab", "patch", "kubevirt.io", "virtualmachines", None), self.reviews)
        self.assertNotIn(("winimport", "patch", "kubevirt.io", "virtualmachines", None), self.reviews)
        self.assertTrue(any(c[:4] == ("winlab", "get", DV, "ws01-windows-iso") for c in self.commands))
        self.assertFalse(any(c[:4] == ("winimport", "get", DV, "ws01-windows-iso") for c in self.commands))

    def test_import_external_proxy_skips_tunnel_and_iso(self):
        self.assertEqual(self.checks(source="import", uploadProxyUrl="https://upload.example.invalid"), [])
        self.route.assert_called_once()
        self.assertFalse(any(c[0] in ("winlab", "media") for c in self.commands))
        self.assertFalse(any(review[0] in ("winlab", "media") for review in self.reviews))

    def test_upload_denial_is_not_mistaken_for_unknown_visibility(self):
        self.denied.add(("winimport", "create", "upload.cdi.kubevirt.io", "uploadtokenrequests", None))
        self.assert_failure("Deployment RBAC", source="import")
        self.assertFalse(self.checks(source="iso"))

    def test_missing_api_resource_is_reported(self):
        with patch.dict(APIS, {"subresources.kubevirt.io/v1": ["virtualmachines/start"]}):
            self.assert_failure("subresources.kubevirt.io/v1")

    def test_invalid_names_and_sizes_stop_before_cluster_access(self):
        for changes in [{"vmName": "bad/name"}, {"storageClass": "-bad"}, {"isoNamespace": "Bad name"},
                        {"cpu": "0"}, {"memory": 1}, {"source": "iso", "diskSize": 31}]:
            with self.subTest(changes=changes):
                self.assert_failure("Inputs", **changes)
                self.assertFalse(self.commands)

    def test_existing_import_disk_is_not_silently_adopted(self):
        self.resources["winimport", "persistentvolumeclaims", "ws01-os"] = {"metadata": {"name": "ws01-os"}}
        self.assert_failure("Name availability", source="import")
        self.assertFalse(self.checks(source="iso"))

    def plan(self, source):
        args = SimpleNamespace(source=source, name="ws01", namespace="winlab" if source == "iso" else "winimport",
                               cpu="2", memory="8", disk_size="80", storage_class="fast", interactive=False,
                               windows_iso="win.iso", virtio_iso="drivers.iso", iso_root=None,
                               firmware="uefi", disk_bus="virtio")
        with patch.object(app.deploy, "media", side_effect=[("w", "1"*64, 7), ("v", "2"*64, 1)]), \
             patch.object(app.deploy, "import_image", return_value=("disk", "3"*64, 80)), \
             patch.object(app.deploy, "log"):
            dvs, vm, _ = app.deploy.make_plan(args)
        return dvs, vm

    def add_existing(self, plan):
        """Build a matching VM and OS claim with an interrupted upload."""
        dvs, vm = deepcopy(plan)
        ns = vm["metadata"]["namespace"]
        ids = {}
        for dv in dvs:
            key = dv["metadata"]["name"]
            ids[key] = dv["metadata"]["uid"] = key + "-dv"
            dv["status"] = {"phase": "UploadReady" if "upload" in dv["spec"]["source"] else "Succeeded"}
            self.resources[ns, DV, key] = dv
            self.resources[ns, app.PVC, key] = {
                "metadata": {"uid": key + "-claim", "ownerReferences": [{"uid": ids[key], "controller": True}]},
                "status": {"phase": "Bound"}}
        vm["metadata"]["uid"] = "vm-uid"
        app.deploy.annotations(vm)[app.deploy.OS_CLAIM] = "ws01-os-claim"
        app.deploy.annotations(vm)[app.deploy.VOLUMES] = json.dumps(ids)
        self.resources[ns, VM, "ws01"] = vm
        self.resources[ns, VMI, "ws01"] = {
            "metadata": {"ownerReferences": [{"uid": "vm-uid", "controller": True}]},
            "spec": deepcopy(vm["spec"]["template"]["spec"]), "status": {"phase": "Running"}}

    def test_retry_checks_only_incremental_requirements_for_verified_resources(self):
        for source, ns, total in [("import", "winimport", "80Gi"), ("iso", "winlab", "94Gi")]:
            plan = self.plan(source)
            self.add_existing(plan)
            limits = {"requests.storage": total, "count/" + VM: "1", "count/" + DV: str(len(plan[0])),
                      "requests.cpu": "2", "requests.memory": "8Gi", app.PVC: str(len(plan[0]))}
            self.quotas[ns] = [{"status": {"hard": limits, "used": limits}}]
            self.assertEqual(self.checks(source=source, plan=plan), [])
            self.assertTrue(any(x["check"] == "Quota" and "0 new PVC" in x["message"] for x in self.report))
            self.assert_failure("Name availability", source=source)  # Standalone check has no trusted plan.

    def test_retry_uses_only_verified_claims_for_reducing_quota(self):
        plan = self.plan("iso")
        self.add_existing(plan)
        for kind in (VM, VMI):
            del self.resources["winlab", kind, "ws01"]
        del self.resources["winlab", app.PVC, "ws01-windows-iso"]
        self.quotas["winlab"] = [{"status": {"hard": {"requests.storage": "93Gi"},
                                            "used": {"requests.storage": "82Gi"}}}]
        self.assert_failure("Quota", source="iso", plan=plan)
        self.quotas["winlab"][0]["status"]["hard"]["requests.storage"] = "94Gi"
        self.assertFalse(self.checks(source="iso", plan=plan))

    def test_retry_rejects_unsafe_resources_even_with_same_name(self):
        plan = self.plan("import")
        for scenario in ("hash", "owner", "uid", "controller", "orphan", "lost", "terminating", "failed", "network"):
            with self.subTest(scenario=scenario):
                self.add_existing(plan)
                dv = self.resources["winimport", DV, "ws01-os"]
                claim = self.resources["winimport", app.PVC, "ws01-os"]
                if scenario == "hash":
                    app.deploy.annotations(dv)[app.deploy.SPEC] = "other"
                elif scenario == "owner":
                    dv["metadata"]["labels"].clear()
                elif scenario == "uid":
                    claim["metadata"]["uid"] = "replacement"
                elif scenario == "controller":
                    claim["metadata"]["ownerReferences"].clear()
                elif scenario == "orphan":
                    del self.resources["winimport", VM, "ws01"], self.resources["winimport", VMI, "ws01"]
                    dv["status"]["phase"] = "Succeeded"
                elif scenario == "lost":
                    claim["status"]["phase"] = "Lost"
                elif scenario == "terminating":
                    claim["metadata"]["deletionTimestamp"] = "today"
                elif scenario == "failed":
                    dv["status"]["phase"] = "Failed"
                else:
                    self.resources["winimport", VMI, "ws01"]["spec"]["networks"] = [{"name": "unexpected"}]
                self.assert_failure("Name availability", source="import", plan=plan)

    def test_only_the_matching_plan_can_authorize_a_retry(self):
        plan = self.plan("iso")
        for changes in ({"source": "import"}, {"source": "iso", "storageClass": "other"},
                        {"source": "iso", "isoNamespace": "other"}, {"source": "iso", "diskSize": 81}):
            self.assert_failure("Inputs", plan=plan, **changes)
        self.assertFalse(self.commands)

    def test_no_eligible_kvm_worker(self):
        self.worker["status"]["allocatable"]["devices.kubevirt.io/kvm"] = "0"
        self.assert_failure("KVM workers")

    def test_cordoned_worker_is_ignored(self):
        self.worker["spec"]["unschedulable"] = True
        self.assert_failure("KVM workers")

    def test_unavailable_operator(self):
        self.get["cdis.cdi.kubevirt.io"]["items"][0]["status"]["conditions"][0]["status"] = "False"
        self.assert_failure("CDI operator")

    def test_unreachable_upload_route(self):
        self.route.side_effect = app.CheckError("CDI upload route failed")
        self.assert_failure("CDI upload route")

    def test_quota_counts_usage_and_iso_volume_sizes(self):
        # The default request is 94 GiB. 100 GiB hard minus 7 GiB used is insufficient.
        self.quotas["winlab"] = [{"metadata": {"name": "budget"}, "status": {
            "hard": {"requests.storage": "100Gi"}, "used": {"requests.storage": "7Gi"}}}]
        self.assert_failure("Quota", source="iso")
        self.assertFalse(self.checks(source="import"))

    def test_larger_windows_image_raises_storage_request(self):
        # A 16 GiB image needs 17 GiB for the installer instead of the default 12 GiB.
        self.quotas["winlab"] = [{"metadata": {"name": "budget"}, "status": {
            "hard": {"requests.storage": "98Gi"}, "used": {"requests.storage": "0"}}}]
        self.assert_failure("Quota", source="iso", windowsBytes=16 * 2**30)

    def test_limits_apply_to_individual_claims_for_each_source(self):
        pvc = {"type": "PersistentVolumeClaim", "min": {"storage": "5Gi"}}
        self.get["limitranges"]["items"] = [{"spec": {"limits": [pvc]}}]
        self.assert_failure("PVC limits", source="iso")
        self.assertFalse(self.checks(source="import"))
        pvc["max"] = {"storage": "70Gi"}
        self.assert_failure("PVC limits", source="import")

    def test_missing_namespace_checks_create_permission_without_creating_it(self):
        self.missing_namespaces.add("winimport")
        self.assert_failure("Namespace winimport", source="import")
        self.assertFalse(self.checks(source="import", createNamespace=True, plan=self.plan("import")))
        self.assertTrue(any(review[1:4] == ("create", "", "namespaces") for review in self.reviews))
        self.assertTrue(any(x["check"] == "Quota" and x["status"] == "WARN" for x in self.report))
        self.denied.add((None, "create", "", "namespaces", None))
        self.assert_failure("Namespace winimport", source="import", createNamespace=True, plan=self.plan("import"))

    def test_missing_optional_visibility_is_not_a_false_failure(self):
        self.forbidden.update(("nodes", "resourcequotas"))
        self.assertFalse(self.checks())
        warnings = {row["check"] for row in self.report if row["status"] == "WARN"}
        self.assertTrue({"KVM workers", "Quota"}.issubset(warnings))

    def test_required_storage_class_access_is_blocking(self):
        self.forbidden.add("storageclass")
        self.assert_failure("StorageClass")

    def test_timed_out_client_does_not_expose_its_arguments(self):
        with patch.object(app.subprocess, "run", side_effect=subprocess.TimeoutExpired("sensitive-user-data", 1)):
            self.assert_failure("RKE2 API")


class ProxyTests(unittest.TestCase):
    @patch("preflight_cluster.health", side_effect=app.CheckError("Proxy unavailable"))
    @patch("subprocess.Popen")
    def test_local_tunnel_is_loopback_only_and_stopped_even_on_failure(self, popen, health):
        process = Mock()
        process.poll.return_value = None

        def launch(cmd, **kwargs):
            self.assertEqual(cmd, ["kubectl", "--context=lab", "-n", "media", "port-forward",
                                   "--address=127.0.0.1", "svc/cdi-uploadproxy", ":443"])
            kwargs["stdout"].write(b"Forwarding from 127.0.0.1:52543 -> 8443\n")
            return process

        popen.side_effect = launch
        with self.assertRaises(app.CheckError):
            app.probe_route(["kubectl", "--context=lab"], CONFIG)
        health.assert_called_once_with("127.0.0.1", 52543, "/healthz", CONFIG["timeout"], local=True)
        process.terminate.assert_called_once()
        process.wait.assert_called_once()

    @patch("socket.create_connection", side_effect=AssertionError("Unexpected network"))
    @patch("http.client.HTTPSConnection")
    def test_external_endpoint_uses_tls_and_never_follows_redirects(self, connection, _socket):
        config = dict(CONFIG, uploadProxyUrl="https://upload.example.invalid")
        response = connection.return_value.getresponse.return_value
        response.status = 200
        response.read.return_value = b"OK"
        app.probe_route([], config)
        context = connection.call_args.kwargs.get("context")
        if context is not None:
            self.assertTrue(context.check_hostname)
            self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        response.status = 302
        response.getheader.return_value = "https://another.example.invalid"
        with self.assertRaises(app.CheckError):
            app.probe_route([], config)
        self.assertEqual(connection.call_count, 2)


if __name__ == "__main__":
    unittest.main()
