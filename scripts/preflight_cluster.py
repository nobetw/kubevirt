#!/usr/bin/env python3
"""Read-only RKE2 checks for the Windows preflight. Python 3.9+, no packages.

The only API POST is a non-persisted SelfSubjectAccessReview. The optional
loopback tunnel opens the same CDI service as deploy.py and probes /healthz.
"""
import http.client
import importlib.util
import json
import os
from pathlib import Path
import re
import ssl
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
from urllib.parse import urlsplit

# The jump server launches Python with -I, so load only the adjacent trusted file.
spec = importlib.util.spec_from_file_location("deployment", Path(__file__).with_name("deploy.py"))
deploy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy)
client_command = deploy.client_command
VM, VMI, DV, GIB = deploy.VM, deploy.VMI, deploy.DV, deploy.GIB
PVC = "persistentvolumeclaims"
APIS = {
    "kubevirt.io/v1": {"virtualmachines", "virtualmachineinstances"},
    "subresources.kubevirt.io/v1": {"virtualmachines/start", "virtualmachineinstances/vnc",
                                    "virtualmachineinstances/unpause"},
    "cdi.kubevirt.io/v1beta1": {"datavolumes"},
    "upload.cdi.kubevirt.io/v1beta1": {"uploadtokenrequests"},
}


class CheckError(Exception):
    """A safe, actionable diagnostic, never the raw output of a child process."""


class VisibilityError(CheckError):
    """The selected account or endpoint cannot confirm an optional detail."""


class Forbidden(CheckError):
    """An API access denial may be expected for optional admin-level queries."""


def invoke(cmd, timeout, payload=None):
    try:
        proc = subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="replace",
                              input=json.dumps(payload) if payload else None,
                              stdin=None if payload else subprocess.DEVNULL, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise CheckError("Client timed out. Check routing, API availability and login plugins.")
    except OSError:
        raise CheckError("Cannot launch the client. Check PATH, executable permissions and architecture.")
    if proc.returncode:
        error = proc.stderr.lower()
        if "forbidden" in error:
            raise Forbidden("Forbidden.")
        if "unauthorized" in error or "logged in" in error:
            raise CheckError("The API rejected the login. Refresh the account credentials.")
        if "certificate" in error or "x509" in error:
            raise CheckError("TLS verification failed. Check the kubeconfig CA, server name and clock.")
        if "notfound" in error or "could not find the requested resource" in error:
            raise CheckError("Resource or API missing. Check the cluster context and installed operators.")
        raise CheckError("Client request failed. Check context, connectivity, permissions and client versions.")
    return proc.stdout.strip()


def health(host, port, path, timeout, local=False):
    # No redirects, ambient credentials, HTTP proxies or user-supplied TLS exceptions.
    context = ssl.create_default_context()
    if local:
        # This port is assigned by our own kubectl process over the authenticated API.
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=context)
    try:
        conn.request("GET", path)
        response = conn.getresponse()
        if response.status in (401, 403, 404) and not local:
            raise VisibilityError("HTTPS reachable but /healthz is restricted or missing. Verify the CDI route.")
        if response.status != 200 or response.read(16).strip() != b"OK":
            raise CheckError("Unexpected CDI /healthz response. Check the upload proxy and ingress route.")
    finally:
        conn.close()


def probe_route(kubectl, config):
    timeout, endpoint = config["timeout"], config["uploadProxyUrl"]
    try:
        if endpoint:
            url = urlsplit(endpoint)
            if (url.scheme != "https" or not url.hostname or url.username is not None or
                    url.password is not None or url.query or url.fragment or url.port == 0):
                raise CheckError("Use a trusted HTTPS upload URL without credentials, query or fragment.")
            return health(url.hostname, url.port or 443, url.path.rstrip("/") + "/healthz", timeout)
        cmd = [*kubectl, "-n", config["cdiNamespace"], "port-forward",
               "--address=127.0.0.1", "svc/cdi-uploadproxy", ":443"]
        # Do not expose kubectl stderr or trust an already-running local listener.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "port.log"
            with path.open("wb") as output:
                proc = subprocess.Popen(cmd, stdout=output, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
            try:
                deadline = time.monotonic() + timeout
                while proc.poll() is None and time.monotonic() < deadline:
                    with path.open("rb") as log:
                        match = re.search(rb"Forwarding from 127\.0\.0\.1:(\d+) ->", log.read(4096))
                    if match and proc.poll() is None:
                        return health("127.0.0.1", int(match[1]), "/healthz", timeout, local=True)
                    time.sleep(0.2)
                raise CheckError("CDI tunnel failed. Check the service, ready pods and port-forward permissions.")
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=3)
    except ssl.SSLCertVerificationError:
        raise CheckError("CDI TLS verification failed. Check the endpoint hostname, certificate and trusted CA.")
    except (http.client.HTTPException, OSError, ValueError, subprocess.TimeoutExpired):
        raise CheckError("Cannot reach CDI /healthz. Check the proxy route, TLS trust and timeout.")


def quantity(value):
    """Read common Kubernetes quantity formats, including millicores and binary storage."""
    match = re.fullmatch(r"(\d+(?:\.\d+)?)([KMGTPE]i|[numkKMGTPE]|[eE][+-]?\d+)?", str(value))
    if not match:
        raise VisibilityError("Unrecognized quantity. Review capacity and quota manually.")
    unit = match[2] or ""
    if unit.startswith(("e", "E")) and len(unit) > 1 and unit != "Ei":
        return float(value)
    if unit.endswith("i"):
        return float(match[1]) * 1024 ** ("KMGTPE".index(unit[0]) + 1)
    powers = {"n": -3, "u": -2, "m": -1, "": 0, "k": 1, "K": 1,
              "M": 2, "G": 3, "T": 4, "P": 5, "E": 6}
    return float(match[1]) * 1000 ** powers[unit]


def operator(items):
    if not items:
        raise CheckError("No operator installation found. Check the operator and its custom resource.")
    for item in items:
        status = item.get("status", {})
        conditions = {c["type"]: c["status"] for c in status.get("conditions", [])}
        if (item.get("metadata", {}).get("deletionTimestamp") or status.get("phase") != "Deployed"
                or conditions.get("Available") != "True" or conditions.get("Degraded") == "True"):
            raise CheckError("Operator is not deployed and available. Inspect status and controller pods.")
        if conditions.get("Progressing") == "True":
            raise VisibilityError("Operator rollout in progress. Recheck after it settles.")
    version = status.get("observedKubeVirtVersion") or status.get("observedVersion")
    if version and re.fullmatch(r"[\w.+-]{1,64}", version):
        return f"Deployed and available ({version})."
    return "Deployed and available."


def workers(items, cfg):
    suitable, tainted, network = 0, 0, 0
    for node in items:
        labels = node["metadata"].get("labels", {})
        status, node_spec = node.get("status", {}), node.get("spec", {})
        cap = status.get("allocatable", {})
        if (node_spec.get("unschedulable") or node["metadata"].get("deletionTimestamp")
                or not any(c["type"] == "Ready" and c["status"] == "True" for c in status.get("conditions", []))
                or labels.get("kubernetes.io/os") != "linux" or labels.get("kubernetes.io/arch") != "amd64"
                or labels.get("kubevirt.io/schedulable") != "true" or quantity(cap.get("devices.kubevirt.io/kvm", 0)) < 1
                or quantity(cap.get("cpu", 0)) < cfg["cpu"] or quantity(cap.get("memory", 0)) <= cfg["memory"] * GIB):
            continue
        suitable += 1
        if any(t["effect"] in ("NoSchedule", "NoExecute") for t in node_spec.get("taints", [])):
            tainted += 1
        if all(quantity(cap.get("devices.kubevirt.io/" + d, 0)) > 0 for d in ("tun", "vhost-net")):
            network += 1
    if not suitable:
        raise CheckError("No Ready, schedulable Linux amd64 KVM node fits guest CPU and memory. Check virt-handler and node labels.")
    if suitable == tainted:
        raise VisibilityError("All matching workers have scheduling taints. Confirm tolerations and placement.")
    if cfg["source"] != "import" and not network:
        raise VisibilityError("KVM available. Verify tun and vhost-net device availability for the ISO network.")
    return f"{suitable} candidate(s) by allocatable CPU, memory and KVM. Confirm free resources and launcher overhead."


def claim_sizes(cfg, iso):
    """Match the OS and installer claims in deploy.make_plan, in GiB."""
    name = cfg["vmName"]
    claims = {name + "-os": cfg["diskSize"]}
    if iso:
        for medium, minimum in (("windows", 12), ("virtio", 2)):
            length = cfg[medium + "Bytes"]
            claims[f"{name}-{medium}-iso"] = max(minimum, (length + GIB - 1) // GIB + 1)
    return claims


def claim_limits(items, claims, existing):
    sizes = [size for key, size in claims.items() if (PVC, key) not in existing]
    if not sizes:
        return "Verified existing claims. No additional base PVCs are needed."
    for item in items:
        for limit in item["spec"].get("limits", []):
            if limit["type"] != "PersistentVolumeClaim":
                continue
            for bound, size in [("min", min(sizes)), ("max", max(sizes))]:
                value = limit.get(bound, {}).get("storage")
                if value and (size * GIB < quantity(value) if bound == "min" else size * GIB > quantity(value)):
                    raise CheckError(f"A {size} GiB claim conflicts with the namespace PVC {bound} of {value}. "
                                     "Review the LimitRange and CDI sizing before deployment.")
    return "No visible LimitRange conflicts with the base PVC sizes. Allow for CDI overhead."


def quota(items, cfg, iso, scratch_class, claims, existing):
    """Compare incremental requests with hard minus used, including per-class limits."""
    sc, vm = cfg["storageClass"], cfg["vmName"]
    pending = [size for key, size in claims.items() if (PVC, key) not in existing]
    uploads = [size for key, size in claims.items() if (not iso or key != vm + "-os")
               and existing.get((DV, key), {}).get("status", {}).get("phase") != "Succeeded"]
    total, scratch = sum(pending), sum(uploads)
    count, extra = len(pending), len(uploads)
    new_dvs = sum((DV, key) not in existing for key in claims)
    scheduled = existing.get((VMI, vm), {}).get("status", {}).get("phase") in ("Scheduled", "Running")
    sizes = {"requests.storage": (total * GIB, scratch * GIB), PVC: (count, extra),
             "count/" + PVC: (count, extra), "count/" + DV: (new_dvs, 0), "count/" + VM: (int((VM, vm) not in existing), 0),
             "requests.cpu": (0 if scheduled else cfg["cpu"], 0),
             "requests.memory": (0 if scheduled else cfg["memory"] * GIB, 0)}
    for name in {sc, scratch_class} - {None, ""}:
        prefix = name + ".storageclass.storage.k8s.io/"
        for key in ("requests.storage", PVC):
            need, reserve = sizes[key]
            sizes[prefix + key] = (need if sc == name else 0, reserve if scratch_class == name else 0)
    issues, caution = set(), set()
    for q in items:
        status, qs = q.get("status", {}), q.get("spec", {})
        if qs.get("scopes") or qs.get("scopeSelector"):
            caution.add("scoped quota")
            continue
        hard, used = status.get("hard", qs.get("hard", {})), status.get("used", {})
        for key in sizes.keys() & hard.keys():
            need, reserve = sizes[key]
            if not (need or reserve):
                continue
            remaining = quantity(hard[key]) - quantity(used.get(key, 0))
            if need and remaining < need:
                issues.add(key)
            elif key not in used or remaining < need + reserve:
                caution.add(key)
    summary = f"{count} new PVC(s), {total} GiB base plus up to {scratch} GiB scratch before overhead."
    if issues:
        raise CheckError(summary + " Insufficient quota for " + ", ".join(sorted(issues)) + ".")
    if caution:
        raise VisibilityError(summary + " Review scratch headroom and quota usage for " + ", ".join(sorted(caution)) + ".")
    return summary + " No visible base quota deficit."


class Preflight:
    def __init__(self, cfg, plan=None):
        self.cfg, self.report = cfg, []
        self.plan = plan
        self.timeout = cfg["timeout"]
        self.scratch = None
        self.absent_namespaces = set()

    def check(self, name, probe, scope="Cluster", optional=False):
        result = "PASS"
        try:
            message = probe()
        except VisibilityError as exc:
            result, message = "WARN", str(exc)
        except Forbidden as exc:
            result = "WARN" if optional else "FAIL"
            message = str(exc) + (" Have an authorized operator confirm this check." if optional else
                                  " Check the deployment identity and required permissions.")
        except (CheckError, deploy.Error) as exc:
            result, message = "FAIL", str(exc)
        except (ValueError, TypeError, KeyError, AttributeError, OSError, OverflowError):
            result, message = "FAIL", "Invalid input or unexpected API response. Check the settings and client versions."
        self.report.append(dict(scope=scope, check=name, status=result, message=message))
        return result != "FAIL"

    def kubectl(self, *args, payload=None):
        raw = invoke([*self.k, *args], self.timeout, payload)
        return json.loads(raw) if raw else None

    def get(self, kind, name=None, ns=None, all_ns=False):
        flags = ["-n", ns] if ns else []
        args = [name, "--ignore-not-found"] if name else []
        if all_ns:
            args.append("-A")
        try:
            return self.kubectl(*flags, "get", kind, *args, "-o", "json")
        except Forbidden:
            location = f" in {ns}" if ns else ""
            raise Forbidden(f"Cannot {'get' if name else 'list'} {kind}{location}.")

    def connect(self):
        exe = client_command("kubectl")
        context = self.cfg["context"] or invoke([exe, "config", "current-context"], self.timeout)
        if not context.strip() or not context.isprintable():
            raise CheckError("Set a valid kubeconfig context for the jump server account.")
        self.context = "--context=" + context
        self.k = [exe, self.context, f"--request-timeout={self.timeout}s"]
        versions = self.kubectl("version", "-o", "json")
        client, server = [versions[k]["gitVersion"] for k in ("clientVersion", "serverVersion")]
        # Keep credentials out of reports even if someone used a URL as a context name.
        label = context if re.fullmatch(r"[a-zA-Z0-9_. @-]{1,120}", context) else "(configured)"
        versions = [re.match(r"^v?(\d+)\.(\d+)(?:\.\d+)?(?:[+.-][A-Za-z0-9.-]+)?$", v) for v in (client, server)]
        if not all(versions):
            raise VisibilityError("API reachable. Confirm client and server versions manually.")
        message = f"Context {label}, Kubernetes {server}, kubectl {client}."
        a, b = versions
        if a[1] != b[1] or abs(int(a[2]) - int(b[2])) > 1:
            raise VisibilityError(message + " Use kubectl within one minor release of the server.")
        if "rke2" not in server.lower():
            raise VisibilityError(message + " No RKE2 version marker. Confirm the intended cluster context.")
        return message

    def virtctl(self):
        output = invoke([client_command("virtctl"), self.context, "version"], self.timeout)
        versions = re.findall(r'(?:Client|Server) Version:.*?GitVersion:"([\w.+-]+)"', output)
        if len(versions) != 2:
            raise VisibilityError("Confirm matching virtctl and KubeVirt versions manually.")
        if versions[0] != versions[1]:
            raise VisibilityError(f"virtctl {versions[0]} differs from KubeVirt {versions[1]}. Use a matching client.")
        return "Client and KubeVirt server match " + versions[0] + "."

    def discover(self, group):
        api = self.kubectl("get", "--raw", "/apis/" + group)
        missing = APIS[group] - {item["name"] for item in api["resources"]}
        if missing:
            raise CheckError("Missing API resources: " + ", ".join(sorted(missing)) + ". Check operator health.")
        return "Required API resources are served."

    def permissions(self, namespace, rules, optional=False):
        denied = []
        for verb, kind, *name in rules:
            # auth can-i can lose the group when discovery exposes only subresources.
            # Explicitly request the same non-persisted review with the correct group.
            resource, _, sub = kind.partition("/")
            resource, _, group = resource.partition(".")
            attrs = dict(verb=verb, resource=resource, group=group)
            if namespace:
                attrs["namespace"] = namespace
            if sub:
                attrs["subresource"] = sub
            if name:
                attrs["name"] = name[0]
            review = {"apiVersion": "authorization.k8s.io/v1", "kind": "SelfSubjectAccessReview",
                      "spec": {"resourceAttributes": attrs}}
            status = self.kubectl("create", "--raw", "/apis/authorization.k8s.io/v1/selfsubjectaccessreviews",
                                  "-f", "-", payload=review)["status"]
            if status.get("allowed") is not True:
                denied.append(verb + " " + kind)
        if denied:
            error = "Missing permission(s) in " + (namespace or "cluster") + ": " + ", ".join(denied) + "."
            if optional:
                raise VisibilityError(error + " Confirm with the operator or platform team.")
            raise CheckError(error)
        return f"{len(rules)} permission checks allowed in {namespace or 'cluster'}."

    def storage(self, name):
        sc = self.get("storageclass", name)
        if not sc or sc["metadata"].get("deletionTimestamp"):
            raise CheckError("StorageClass missing or terminating. Select an available class.")
        provisioner, binding = sc["provisioner"], sc.get("volumeBindingMode", "Immediate")
        if not provisioner or provisioner == "kubernetes.io/no-provisioner":
            raise CheckError("Select a dynamic provisioner for the RWO Filesystem claims.")
        if binding not in ("Immediate", "WaitForFirstConsumer"):
            raise CheckError("Unrecognized volume binding mode.")
        summary = f"{name} uses {provisioner}, {binding}, reclaim {sc.get('reclaimPolicy', 'Delete')}."
        if "local" in provisioner and binding == "Immediate":
            raise VisibilityError(summary + " Verify local disk placement across nodes.")
        return summary

    def profile(self):
        profile = self.get("storageprofiles.cdi.kubevirt.io", self.cfg["storageClass"])
        sets = (profile or {}).get("status", {}).get("claimPropertySets") or []
        if not any("ReadWriteOnce" in item.get("accessModes", []) and item.get("volumeMode") == "Filesystem"
                   for item in sets):
            raise VisibilityError("CDI does not advertise RWO Filesystem. Confirm support before deploying.")
        return "CDI advertises ReadWriteOnce Filesystem. Confirm provider health and free capacity."

    def scratch_class(self):
        cdi = self.get("cdiconfigs.cdi.kubevirt.io", "config")
        if not cdi:
            raise VisibilityError("CDI config unavailable. Check scratch class selection.")
        self.scratch = cdi.get("status", {}).get("scratchSpaceStorageClass") or self.cfg["storageClass"]
        if self.scratch != self.cfg["storageClass"]:
            return self.storage(self.scratch) + " Confirm scratch filesystem support."
        return "Budget for upload scratch space on " + self.scratch + "."

    def proxy_service(self):
        service = self.get("services", "cdi-uploadproxy", self.cfg["cdiNamespace"])
        if not service or not any(p["port"] == 443 for p in service["spec"].get("ports", [])):
            raise CheckError("Check CDI namespace and cdi-uploadproxy service port 443.")
        return "cdi-uploadproxy exposes port 443."

    def route(self):
        probe_route(self.k, self.cfg)
        return "CDI /healthz returned OK via " + ("verified HTTPS." if self.cfg["uploadProxyUrl"] else "a temporary local tunnel.")

    def namespace(self, ns):
        obj = self.get("namespaces", ns)
        if not obj:
            if not self.cfg["createNamespace"]:
                raise CheckError("Namespace missing. Provision it first or request namespace creation for deployment.")
            self.permissions(None, [("create", "namespaces")])
            self.absent_namespaces.add(ns)
            raise VisibilityError("Absent. Creation is allowed. Recheck namespace policies, access and quotas after creation.")
        if obj["metadata"].get("deletionTimestamp") or obj["status"].get("phase") != "Active":
            raise CheckError("Select an active namespace.")
        policy = obj["metadata"].get("labels", {}).get("pod-security.kubernetes.io/enforce")
        if policy in ("baseline", "restricted"):
            raise VisibilityError("Pod security policy is " + policy + ". Check admission of KubeVirt launcher pods.")
        return "Active."

    def conflicts(self, ns, claims, existing):
        name = self.cfg["vmName"]
        if self.plan is not None:
            # Only the caller holding the actual deployment plan can establish
            # ownership. Supply the deployer with a read-only cluster adapter.
            def get(kind, key):
                kind = PVC if kind == "pvc" else kind
                obj = self.get(kind, key, ns)
                if obj is not None:
                    if obj["metadata"].get("deletionTimestamp"):
                        raise CheckError(f"{kind}/{key} is being deleted. Recheck before retrying.")
                    if obj.get("status", {}).get("phase") in ("Lost", "Failed"):
                        raise CheckError(f"Inspect failed or lost {kind}/{key} before retrying.")
                    existing[kind, key] = obj
                return obj

            args = SimpleNamespace(source=self.cfg["source"], operation="deploy")
            cluster = SimpleNamespace(name=name, ns=ns, args=args, get=get)
            vm, vmi, _, volumes = deploy.inspect_existing(cluster, *self.plan)
            if vmi and vmi.get("status", {}).get("phase") == "Succeeded":
                raise CheckError("The previous VM session ended. Inspect the VM before restarting.")
            if vm and not vmi and all(dv.get("status", {}).get("phase") == "Succeeded" for dv in volumes.values()):
                raise CheckError("VM already provisioned and stopped. Check the installation before restarting.")
            if existing:
                return f"Verified existing resources for {ns}/{name} against this deployment plan."
            return f"No VM, VMI, DataVolume or PVC name conflicts for {ns}/{name}."

        # An advisory preflight has no fully verified image fingerprints.
        objects = [(VM, name), (VMI, name)]
        for key in claims:
            objects.extend((kind, key) for kind in (DV, PVC))
        taken = [kind + "/" + key for kind, key in objects if self.get(kind, key, ns)]
        if taken:
            raise CheckError("Existing resources: " + ", ".join(taken) + ". Inspect ownership before retrying or select a new name.")
        return f"No VM, VMI, DataVolume or PVC name conflicts for {ns}/{name}."

    def workload(self, iso):
        scope = "ISO" if iso else "Import"
        ns = self.cfg["isoNamespace" if iso else "importNamespace"]
        name = self.cfg["vmName"]
        if not self.check("Namespace " + ns, lambda: self.namespace(ns), scope, optional=not self.cfg["createNamespace"]):
            return
        required = [("create", VM), ("create", DV), ("create", "uploadtokenrequests.upload.cdi.kubevirt.io"),
                    ("update", "virtualmachines.subresources.kubevirt.io/start", name), ("list", "events")]
        if iso:
            required.append(("patch", VM, name))
        self.check("Deployment RBAC", lambda: self.permissions(ns, required), scope)
        console = [("get", "virtualmachineinstances.subresources.kubevirt.io/vnc", name),
                   ("update", "virtualmachineinstances.subresources.kubevirt.io/unpause", name)]
        self.check("VNC and unpause", lambda: self.permissions(ns, console, True), scope, optional=True)
        self.check("CDI version-dependent RBAC", lambda: self.permissions(ns, [("update", PVC)], True), scope, optional=True)
        if ns in self.absent_namespaces:
            self.report.append(dict(scope=scope, check="Quota", status="WARN",
                                    message="Namespace absent. Confirm quotas and PVC limits after creation."))
            return
        # Charge only for claims that have not already been provisioned.
        existing, claims = {}, claim_sizes(self.cfg, iso)
        if not self.check("Name availability", lambda: self.conflicts(ns, claims, existing), scope):
            return
        self.check("Quota", lambda: quota(self.get("resourcequotas", ns=ns)["items"], self.cfg,
                                          iso, self.scratch, claims, existing), scope, optional=True)
        self.check("PVC limits", lambda: claim_limits(self.get("limitranges", ns=ns)["items"],
                                                     claims, existing), scope, optional=True)

    def run(self):
        if not self.check("RKE2 API", self.connect):
            try:
                client_command("virtctl")
            except deploy.Error as exc:
                self.report.append(dict(scope="Cluster", check="virtctl", status="FAIL", message=str(exc)))
            return
        self.check("virtctl", self.virtctl, optional=True)
        for group in APIS:
            self.check(group, lambda: self.discover(group))
        self.check("KubeVirt operator", lambda: operator(self.get("kubevirts.kubevirt.io", all_ns=True)["items"]), optional=True)
        self.check("CDI operator", lambda: operator(self.get("cdis.cdi.kubevirt.io")["items"]), optional=True)
        self.check("KVM workers", lambda: workers(self.get("nodes")["items"], self.cfg), optional=True)
        if self.check("StorageClass", lambda: self.storage(self.cfg["storageClass"])):
            self.check("StorageProfile", self.profile, optional=True)
            self.check("CDI scratch", self.scratch_class, optional=True)
        if not self.cfg["uploadProxyUrl"]:
            self.check("Upload service", self.proxy_service)
            self.check("Tunnel RBAC", lambda: self.permissions(self.cfg["cdiNamespace"],
                       [("list", "pods"), ("create", "pods/portforward")]))
            self.check("Tunnel pod access", lambda: self.permissions(self.cfg["cdiNamespace"],
                       [("get", "pods"), ("watch", "pods")], True), optional=True)
        self.check("CDI upload route", self.route)
        if self.cfg["source"] != "import":
            self.workload(True)
        if self.cfg["source"] != "iso":
            self.workload(False)


def run_checks(config, plan=None):
    cfg = dict(config)
    try:
        if cfg["source"] not in ("iso", "import", "both") or not 1 <= cfg["timeout"] <= 300:
            raise ValueError
        deploy.dns_label(cfg["vmName"], "VM name", 45)
        deploy.dns_label(cfg["cdiNamespace"], "CDI namespace")
        for key, source in [("isoNamespace", "iso"), ("importNamespace", "import")]:
            if cfg["source"] in (source, "both"):
                deploy.dns_label(cfg[key], "Namespace")
        if len(cfg["storageClass"]) > 253:
            raise ValueError
        for part in cfg["storageClass"].split("."):
            deploy.dns_label(part, "StorageClass component")
        for field, minimum in [("cpu", 1), ("memory", 2), ("diskSize", 1 if cfg["source"] == "import" else 32)]:
            cfg[field] = deploy.number(str(cfg[field]), field, minimum, field != "cpu")
        for key in ("windowsBytes", "virtioBytes"):
            cfg[key] = int(cfg.get(key) or 0)
        if plan is not None:
            dvs, vm = plan
            iso = cfg["source"] == "iso"
            ns = cfg["isoNamespace" if iso else "importNamespace"]
            claims = claim_sizes(cfg, iso)
            if (cfg["source"] == "both" or vm["metadata"]["name"] != cfg["vmName"]
                    or deploy.annotations(vm)[deploy.STAGE] != ("install" if iso else "import")
                    or any(obj["metadata"]["namespace"] != ns for obj in [*dvs, vm])
                    or len(dvs) != len(claims) or {dv["metadata"]["name"] for dv in dvs} != claims.keys()):
                raise ValueError
            for dv in dvs:
                storage = dv["spec"]["storage"]
                if (storage["storageClassName"] != cfg["storageClass"] or
                        deploy.binary_bytes(storage["resources"]["requests"]["storage"]) != claims[dv["metadata"]["name"]] * GIB):
                    raise ValueError
        runner = Preflight(cfg, plan)
        runner.run()
        return runner.report
    except (KeyError, ValueError, TypeError, AttributeError, deploy.Error):
        return [dict(scope="Cluster", check="Inputs", status="FAIL",
                     message="Check source, names, StorageClass, timeout and requested VM sizes.")]


if __name__ == "__main__":
    os.environ.pop("JFROG_ACCESS_TOKEN", None)
    try:
        data = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8-sig"))
        print(json.dumps(run_checks(data)))
    except (OSError, IndexError, ValueError, TypeError):
        sys.exit("Cannot read the preflight input file.")
