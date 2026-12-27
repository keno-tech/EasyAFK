"""Windows release checks. Only ephemeral unsigned packages are used, never a publisher key."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


SCRIPTS = Path(__file__).resolve().parent
EXE = "EasyAFKSetup.exe"
SOURCE = "EasyAFK-Pro-Source.zip"
MANIFEST = "release.json"
ORIGIN = "https://app.example.test"
DRY_RUN = ("-WhatIf", "-TimestampUrl", "https://timestamp.example.invalid/")


@unittest.skipUnless(os.name == "nt", "Windows PowerShell and .NET SDK required")
class ReleaseTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = Path(cls.enterClassContext(TemporaryDirectory(prefix="EasyAFK signing ")))
        cls.original = cls.folder / "unsigned"
        cls.package(ORIGIN, cls.original)

    @staticmethod
    def package(origin, target):
        subprocess.run([sys.executable, "-B", str(SCRIPTS / "package-pro.py"), "--origin", origin,
                        "--out", str(target)], check=True)

    def setUp(self):
        self.stage = Path(self.enterContext(TemporaryDirectory(dir=self.folder)))
        shutil.copytree(self.original, self.stage, dirs_exist_ok=True)
        self.manifest = self.stage / MANIFEST
        self.release = json.loads(self.manifest.read_bytes())

    def check(self, *args, error=None):
        def snapshot():
            return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in self.stage.iterdir()}

        shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        before = snapshot()
        result = subprocess.run([str(shell), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "RemoteSigned", "-File",
                                 str(SCRIPTS / "sign-pro.ps1"), "-ReleaseDir", str(self.stage),
                                 "-Thumbprint", "0" * 40, *args], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        output = " ".join(result.stdout.decode(errors="replace").split())
        self.assertEqual(before, snapshot(), "Dry run or rejected operation changed the release")
        if error:
            self.assertNotEqual(result.returncode, 0, output)
            self.assertIn(error, output)
        else:
            self.assertEqual(result.returncode, 0, output)

    def test_unsigned_stage(self):
        self.assertIsNone(self.release["authenticode"])
        self.check(*DRY_RUN)
        self.check("-VerifyOnly", error="Unsigned build")
        self.check("-VerifyOnly", "-WhatIf", error="requires a real check")

    def test_claimed_signature_cannot_authorize_unsigned_binary(self):
        self.release["authenticode"] = {
            "signer_thumbprint": "0" * 40, "timestamp_thumbprint": "1" * 40,
            "installer_sha256": self.release["sha256"][EXE],
        }
        self.manifest.write_text(json.dumps(self.release), encoding="utf-8")
        self.check("-VerifyOnly", error="valid embedded timestamped signature")
        self.check(*DRY_RUN, error="Already marked as signed")

    def test_handoff_matches_embedded_values(self):
        for name, value in [("origin", "https://other.example.test"), ("runtime", "a" * 40)]:
            self.manifest.write_text(json.dumps(dict(self.release, **{name: value})), encoding="utf-8")
            self.check(*DRY_RUN, error="does not match release.json")
        self.release.pop("authenticode")
        self.manifest.write_text(json.dumps(self.release), encoding="utf-8")
        self.check(*DRY_RUN, error="Signing state missing")

    def test_both_package_hashes_are_checked(self):
        for filename in [EXE, SOURCE]:
            with (self.stage / filename).open("ab") as out:
                out.write(b"changed")
            self.check(*DRY_RUN, error="Package hashes differ")
            shutil.copyfile(self.original / filename, self.stage / filename)

    def test_local_rebuild_discards_previous_claim(self):
        self.manifest.write_text('{"authenticode":{"stale":true}}', encoding="utf-8")
        self.package("http://127.0.0.1:8000", self.stage)
        self.assertIsNone(json.loads(self.manifest.read_bytes())["authenticode"])
        self.check(*DRY_RUN)
        self.check("-TimestampUrl", DRY_RUN[-1], error="public HTTPS service origin")
        self.check("-VerifyOnly", error="public HTTPS service origin")


if __name__ == "__main__":
    unittest.main()
