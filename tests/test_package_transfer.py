"""Offline packaging regressions. No deployment credentials, runners or media required."""
import contextlib
import importlib.util
import io
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("transfer", ROOT / "scripts/package_transfer.py")
kit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(kit)


class TransferTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="transfer source ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for name in kit.FILES:
            self.copy(name)

    def copy(self, name):
        file = self.root / name
        file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, file)

    def build(self, briefing=False):
        with contextlib.redirect_stdout(io.StringIO()):
            return kit.build(self.root, briefing)

    def test_allowlist_and_reproducibility(self):
        first = self.build().read_bytes()
        marker = os.urandom(32)
        for name in ("jump-server.json", ".env", "scripts/kubeconfig", "reports/preflight.json",
                     "private.iso", "tools/kubectl.exe", "test.ova", "archive.zip",
                     "scripts/local.py", "index.html", ".github/workflows/unknown.yml"):
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(marker)
        target = self.build()
        self.assertEqual(kit.sha(first), kit.sha(target.read_bytes()))
        self.assertFalse(marker in first)
        self.assertEqual(Path(str(target) + ".sha256").read_text(),
                         f"{kit.sha(first)}  {target.name}\n")
        files = kit.verify(first, kit.sha(first).upper())
        self.assertEqual(set(files), kit.FILES | {"SOURCE.txt"})
        self.assertIn(b"local-snapshot", files[kit.SOURCE])
        for name in kit.FILES:
            self.assertEqual(files[name], (self.root / name).read_bytes())

    def test_missing_input_or_modified_example(self):
        path = self.root / kit.EXAMPLE
        path.write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "pinned file"):
            self.build()
        path.unlink()
        with self.assertRaises(FileNotFoundError):
            self.build()
        self.assertFalse((self.root / "dist").exists())

    def test_reject_credentials_without_echoing(self):
        markers = ["token" + ": " + "x" * 20, "-----BEGIN " + "PRIVATE KEY-----",
                   "ghp_" + "x" * 32, "client-key-" + "data: " + "b" * 32,
                   "JFROG_ACCESS_" + "TOKEN=" + "s" * 32,
                   "https://" + "name:secret" + "@example.invalid/"]
        for marker in markers:
            (self.root / "QUICKSTART.md").write_text(marker, encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Possible credential") as caught:
                self.build()
            self.assertNotIn(marker, str(caught.exception))

    @unittest.skipIf(os.name == "nt", "Creating links can require additional Windows permissions")
    def test_linked_input_and_output(self):
        file = self.root / "README.md"
        file.unlink()
        file.symlink_to("TRANSFER.md")
        with self.assertRaises(ValueError):
            self.build()
        file.unlink()
        self.copy("README.md")
        (self.root / "dist").symlink_to("scripts", target_is_directory=True)
        with self.assertRaises(ValueError):
            self.build()
        (self.root / "dist").unlink()
        (self.root / "scripts").rename(self.root / "other")
        (self.root / "scripts").symlink_to("other", target_is_directory=True)
        with self.assertRaises(ValueError):
            self.build()

    @unittest.skipUnless(all((ROOT / n).is_file() for n in kit.BRIEFING), "Deployment-only kit")
    def test_briefing_opt_in_and_pinned(self):
        for name in kit.BRIEFING:
            self.copy(name)
        target = self.build(True)
        self.assertEqual(target.name, "rke2-windows-transfer-briefing.zip")
        data = target.read_bytes()
        self.assertTrue(set(kit.BRIEFING) <= kit.verify(data, kit.sha(data)).keys())
        (self.root / "output/windows-server-rke2-executive.pptx").write_bytes(b"replaced")
        with self.assertRaisesRegex(ValueError, "pinned file"):
            self.build(True)
        self.assertEqual(kit.sha(target.read_bytes()), kit.sha(data))
        self.assertNotIn(b".pptx\n", kit.manifest(kit.collect(self.root, False)))

    def test_wrong_digest_extra_path_or_stale_manifest(self):
        data = self.build().read_bytes()
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            kit.verify(data, "0" * 64)
        for extra in ("../extra", "rke2-windows/another.ps1", None):
            stream = io.BytesIO()
            with zipfile.ZipFile(io.BytesIO(data)) as source, zipfile.ZipFile(stream, "w") as altered:
                for item in source.infolist():
                    content = source.read(item)
                    if extra is None and item.filename == kit.PREFIX + "README.md":
                        content += b"changed"
                    altered.writestr(item, content)
                if extra:
                    altered.writestr(extra, b"other")
            damaged = stream.getvalue()
            with self.assertRaisesRegex(ValueError, "entries|manifest"):
                kit.verify(damaged, kit.sha(damaged))

    @unittest.skipUnless(shutil.which("git"), "Needs local Git")
    def test_git_uses_exact_commit_even_with_dirty_files(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)

        def git(*args):
            return subprocess.run(["git", "-c", "user.name=Offline Test", "-c",
                                   "user.email=test@example.invalid", *args], env=env, cwd=self.root,
                                  capture_output=True, check=True, timeout=20).stdout.strip()
        git("init", "-q", "--template=")
        git("add", "--", *sorted(kit.FILES - {"IMPORT.md"}))
        git("commit", "-qm", "Partial fixture")
        with self.assertRaisesRegex(ValueError, "Missing at HEAD"):
            self.build()
        git("add", "--", "IMPORT.md")
        git("commit", "-qm", "Complete fixture")
        target = self.build()
        data = target.read_bytes()
        (self.root / "README.md").write_bytes(b"local edit")
        git("add", "--", "README.md")
        (self.root / "IMPORT.md").unlink()
        self.assertEqual(kit.sha(self.build().read_bytes()), kit.sha(data))
        self.assertIn(git("rev-parse", "HEAD"), kit.verify(data, kit.sha(data))[kit.SOURCE])


if __name__ == "__main__":
    unittest.main()

