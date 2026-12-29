"""Offline tests for OVF/OVA staging. Real conversions run when qemu-img is on PATH."""
import hashlib
import io
import json
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "prepare_import.py"
QEMU = shutil.which("qemu-img")
OVF = b'''<?xml version="1.0" encoding="UTF-8"?>
<Envelope xmlns="http://schemas.dmtf.org/ovf/envelope/1" xmlns:ovf="http://schemas.dmtf.org/ovf/envelope/1">
  <References><File ovf:id="file1" ovf:href="Main%20Disk.vmdk"/></References>
  <DiskSection><Disk ovf:fileRef="file1"/></DiskSection>
  <VirtualSystem ovf:id="example"/>
</Envelope>'''


def disk_stub():
    # Only used to test preflight rejection before any external tools can run.
    header = bytearray(512)
    header[:4] = b"KDMV"
    struct.pack_into("<4Q", header, 12, 2048, 128, 1, 20)
    return header + b'parentCID=ffffffff\ncreateType="streamOptimized"\nRW 2048 SPARSE "Main Disk.vmdk"\n\0'


class PrepareImportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.ovf = self.root / "windows.ovf"
        self.ova = self.root / "windows.ova"
        self.disk = self.root / "Main Disk.vmdk"
        self.ovf.write_bytes(OVF)

    def invoke(self, source, listing=False, fail=False, exe=None):
        flags = ["--list-files"] if listing else [
            "--cache-dir", str(self.root / "private cache"), "--qemu-img", exe or sys.executable]
        result = subprocess.run([sys.executable, "-I", "-X", "utf8", str(SCRIPT), "--source",
                                 str(source), *flags], stdin=subprocess.DEVNULL, capture_output=True,
                                text=True, encoding="utf-8", cwd=self.root, timeout=60)
        self.assertNotIn("Traceback", result.stderr)
        if fail:
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, "")
            return result.stderr
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def archive(self, payloads):
        with tarfile.open(self.ova, "w") as archive:
            for name, data in payloads:
                member = tarfile.TarInfo(name)
                if data is None:
                    member.type = tarfile.SYMTYPE
                    member.linkname = "../bad"
                else:
                    member.size = len(data)
                archive.addfile(member, io.BytesIO(data or b""))

    def test_discovery_before_sibling_is_downloaded(self):
        self.assertEqual(self.invoke(self.ovf, listing=True), [self.disk.name])
        self.assertIn("missing", self.invoke(self.ovf, fail=True))

    def test_rejects_untrusted_and_ambiguous_descriptors(self):
        cases = [OVF.replace(b"Main%20Disk.vmdk", path) for path in
                 (b"../disk.vmdk", b"%2e%2e%2fdisk.vmdk", b"https://host/file.vmdk",
                  b"file%5cX.vmdk", b"NUL.vmdk", b"C:second.vmdk", b"a.iso")]
        cases.extend([OVF.replace(b"<Envelope ", b'<!DOCTYPE Envelope [<!ENTITY bad "e">]><Envelope '),
                      OVF.replace(b'ovf:fileRef="file1"', b'ovf:fileRef="file2"'),
                      OVF.replace(b"</DiskSection>", b'<Disk ovf:fileRef="file1"/></DiskSection>'),
                      OVF.replace(b"<File ", b'<File ovf:compression="gzip" '),
                      OVF.replace(b"</References>", b'<File ovf:href="other.vmdk"/></References>')])
        for data in cases:
            with self.subTest(data=data):
                self.ovf.write_bytes(data)
                self.invoke(self.ovf, listing=True, fail=True)

    def test_rejects_links_traversal_duplicate_or_unexpected_archive_members(self):
        files = [(self.ovf.name, OVF), (self.disk.name, disk_stub())]
        for item in (("../bad", b"content"), ("link.cert", None), ("other.vmdk", b"data"),
                     ("other.ovf", OVF), ("extras.exe", b"content")):
            with self.subTest(item=item):
                self.archive(files + [item])
                self.assertNotIn("qemu-img info failed", self.invoke(self.ova, fail=True))
        self.assertFalse((self.root / "bad").exists())

    def test_rejects_backing_files_external_extents_and_text_descriptors(self):
        sample = disk_stub()
        cases = [sample[512:], sample[:-1], sample[:-1] + b'parentFileNameHint="parent.vmdk"\n\0',
                 sample.replace(b"ffffffff", b"01234567"), sample.replace(b"SPARSE", b"FLAT"),
                 sample.replace(b"Main Disk", b"../foreign"), sample[:-1] + b'RW 500 SPARSE "other.vmdk"\n\0']
        for disk in cases:
            with self.subTest(length=len(disk)):
                self.disk.write_bytes(disk)
                self.assertNotIn("qemu-img info failed", self.invoke(self.ovf, fail=True))

    def test_rejects_wrong_manifest_digest_before_conversion(self):
        self.archive([(self.ovf.name, OVF), (self.disk.name, disk_stub()),
                      ("windows.mf", b"SHA256(windows.ovf)= " + b"0" * 64)])
        self.assertIn("checksum mismatch", self.invoke(self.ova, fail=True))

    def test_converter_failure_does_not_publish_image(self):
        self.disk.write_bytes(disk_stub())
        # Python is a real executable but cannot run qemu-img's info command.
        self.assertIn("qemu-img info failed", self.invoke(self.ovf, fail=True))
        self.assertFalse(list(self.root.rglob("*.qcow2")))

    @unittest.skipUnless(QEMU, "optional integration test requires qemu-img")
    def test_real_ova_and_ovf_conversions_cache_and_corruption(self):
        raw = self.root / "test.raw"
        raw.write_bytes(b"test guest data\0" * 65536 + bytes(3 * 1024**2))
        for fmt in ("streamOptimized", "monolithicSparse"):
            with self.subTest(fmt=fmt):
                subprocess.run([QEMU, "convert", "-f", "raw", "-O", "vmdk", "-o",
                                "subformat=" + fmt, str(raw), str(self.disk)], check=True, timeout=60)
                files = [(self.ovf.name, OVF), (self.disk.name, self.disk.read_bytes())]
                mf = "".join(f"SHA256({n})= {hashlib.sha256(b).hexdigest()}\r\n" for n, b in files)
                self.archive(files + [("windows.mf", mf.encode()), ("windows.cert", b"test")])
                source = self.ova if fmt == "streamOptimized" else self.ovf
                info = self.invoke(source, exe=QEMU)
                image = Path(info["path"])
                self.assertEqual(info["virtual_size"], raw.stat().st_size)
                self.assertEqual(info["sha256"], hashlib.sha256(image.read_bytes()).hexdigest())
                subprocess.run([QEMU, "compare", "-q", "-f", "raw", "-F", "qcow2",
                                str(raw), str(image)], check=True, timeout=60)
                timestamp = image.stat().st_mtime_ns
                self.assertEqual(info, self.invoke(source, exe=QEMU))
                self.assertEqual(timestamp, image.stat().st_mtime_ns)
                image.write_bytes(b"tampered")
                self.assertIn("checksum mismatch", self.invoke(source, fail=True, exe=QEMU))


if __name__ == "__main__":
    unittest.main()
