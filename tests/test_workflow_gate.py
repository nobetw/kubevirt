"""Exercise the checked-in workflow report steps offline. Never run an action or use real credentials."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = Path(__file__).resolve().parents[1]
LINUX = ROOT / ".github/workflows/deploy-windows.yml"
WINDOWS = ROOT / ".github/workflows/deploy-windows-jump.yml"


def run_block(workflow, step):
    section = workflow.read_text(encoding="utf-8").split(f"id: {step}\n", 1)[1]
    return textwrap.dedent(section.split("run: |\n", 1)[1].split("\n      - ", 1)[0])


class WorkflowGateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="test runner ")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.output = self.root / "out"
        keys = ("PATH", "SYSTEMROOT", "WINDIR", "PATHEXT", "COMSPEC", "TMP", "TEMP")
        self.env = {k: os.environ[k] for k in keys if k in os.environ}
        self.env.update(RUNNER_TEMP=tmp.name, GITHUB_OUTPUT=str(self.output), HOME=tmp.name,
                        KUBE_CONTEXT="offline", DEPLOYMENT_SOURCE="iso", OPERATION="deploy",
                        VM_NAME="example", STORAGE_CLASS="example", IMPORT_PROFILE="",
                        WINDOWS_ISO="server.iso", VIRTIO_ISO="drivers.iso", ISO_ROOT=tmp.name,
                        KUBECONFIG_B64="", JFROG_ACCESS_TOKEN="offline-secret")

    def launch(self, workflow, step):
        self.output.write_bytes(b"")
        script = self.root / ("task.ps1" if workflow == WINDOWS else "task.sh")
        script.write_text(run_block(workflow, step), encoding="utf-8")
        cmd = ["pwsh", "-NoProfile", "-NonInteractive", "-File"] if workflow == WINDOWS else ["bash"]
        result = subprocess.run([*cmd, str(script)], cwd=self.root, env=self.env,
                                capture_output=True, text=True, timeout=15)
        outputs = dict(line.split("=", 1) for line in self.output.read_text(encoding="utf-8-sig").splitlines())
        self.assertIn("path", outputs, result.stderr)
        self.assertNotIn("offline-secret", result.stdout + result.stderr)
        path = Path(outputs["path"])
        self.assertEqual(path.name, "preflight.json")
        self.assertTrue(path.resolve().is_relative_to(self.root.resolve()))
        self.assertNotIn("offline-secret", path.read_text(encoding="utf-8-sig"))
        return result.returncode, path

    def test_publish_conditions(self):
        for path, label in [(LINUX, "linux"), (WINDOWS, "windows")]:
            workflow = path.read_text(encoding="utf-8")
            self.assertIn("options: [preflight, plan, deploy, finalize]", workflow)
            self.assertIn("always() && (inputs.operation == 'preflight' || inputs.operation == 'deploy')", workflow)
            self.assertIn("always() && steps.report.outputs.path != ''", workflow)
            self.assertRegex(workflow, r"uses: actions/upload-artifact@[0-9a-f]{40}\b")
            self.assertIn("path: $" + "{{ steps.report.outputs.path }}", workflow)
            self.assertIn("name: kubevirt-preflight-" + label + "-", workflow)
            self.assertIn("if-no-files-found: error", workflow)
            self.assertNotIn("continue-on-error: true", workflow)
        self.assertIn("uses: ./.github/workflows/deploy-windows-jump.yml", LINUX.read_text(encoding="utf-8"))
        self.assertIn("--report-path", run_block(LINUX, "phase"))
        self.assertIn("$reportOptions.ReportPath", run_block(WINDOWS, "phase"))
        self.assertIn("@reportOptions", run_block(WINDOWS, "phase"))

    @unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "Linux workflow needs bash")
    def test_linux_blocked_run_publishes_validation_failure(self):
        # Ordinary invalid ISO data must stop the real entry point before any client can run.
        (self.root / "scripts").mkdir()
        shutil.copyfile(ROOT / "scripts/deploy.py", self.root / "scripts/deploy.py")
        (self.root / "server.iso").write_bytes(b"bad optical media")
        self.env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + self.env["PATH"]
        self.env["KUBECONFIG_B64"] = "b2ZmbGluZQ=="  # "offline", never an actual kubeconfig
        for phase in ("deploy", "preflight"):
            self.env["OPERATION"] = phase
            status, report = self.launch(LINUX, "phase")
            self.assertNotEqual(status, 0)
            self.assertEqual(json.loads(report.read_bytes())["failed"], 1)
            self.assertFalse(list(self.root.glob("kubevirt-config.*")))
            self.env["REPORT"] = str(report)
            self.assertEqual(self.launch(LINUX, "report"), (0, report))

    def collect(self, workflow):
        report = self.root / "preflight.json"
        self.env.update(REPORT=str(report))
        for payload in (None, '{"incomplete":"offline-secret"'):
            if payload:
                report.write_text(payload)
            status, fallback = self.launch(workflow, "report")
            self.assertNotEqual(status, 0)
            self.assertNotEqual(report, fallback)
            self.assertEqual(json.loads(fallback.read_bytes())["checks"][0]["status"], "FAIL")
        for code in (0, 1):
            data = {"checks": [{"status": "FAIL" if code else "PASS"}], "failed": code, "exitCode": code}
            report.write_text(json.dumps(data))
            self.assertEqual(self.launch(workflow, "report"), (0, report))

    @unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "Linux workflow needs bash")
    def test_linux_collection(self):
        self.collect(LINUX)

    @unittest.skipUnless(shutil.which("pwsh"), "PowerShell workflow collection needs pwsh")
    def test_windows_collection(self):
        self.collect(WINDOWS)

