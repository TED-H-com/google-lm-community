"""Test installer argument handling without building or installing anything."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

INSTALLER = Path(__file__).resolve().parents[2] / "deploy" / "install.sh"


class InstallerArgumentsTest(unittest.TestCase):
    def run_installer(self, *args: str) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory() as scratch:
            home = Path(scratch) / "home"
            home.mkdir()
            empty_path = Path(scratch) / "bin"
            empty_path.mkdir()
            result = subprocess.run(
                ["/bin/bash", str(INSTALLER), *args],
                cwd=scratch,
                env={"HOME": str(home), "PATH": str(empty_path), "LC_ALL": "C.UTF-8"},
                capture_output=True,
                encoding="utf-8",
                timeout=5,
                check=False,
            )
            self.assertEqual(list(home.iterdir()), [])
            self.assertEqual(sorted(os.listdir(scratch)), ["bin", "home"])
        return result

    def test_help_succeeds_without_prerequisites(self) -> None:
        for flag in ("-h", "--help"):
            with self.subTest(flag=flag):
                result = self.run_installer(flag)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("Usage:", result.stdout)
                self.assertIn("does not start Oracle", result.stdout)
                self.assertEqual(result.stderr, "")

    def test_unknown_flag_is_rejected(self) -> None:
        result = self.run_installer("--invalid")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertIn("Unknown option / 不明選項: --invalid", result.stderr)
        self.assertIn("Usage:", result.stderr)
