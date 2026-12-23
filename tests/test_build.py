"""Tests for build.py (without running Nuitka)."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path

import build
from core.update import EXE_NAME, MANIFEST_NAME
from version import VERSION


class BuildTests(unittest.TestCase):
    def test_windows_version_padding_and_validation(self) -> None:
        self.assertEqual(build.windows_version("0.4"), "0.4.0.0")
        self.assertEqual(build.windows_version("1.2.3"), "1.2.3.0")
        with self.assertRaises(ValueError):
            build.windows_version("v0.4")
        with self.assertRaises(ValueError):
            build.windows_version("1.2.3.4.5")

    def test_command_includes_certifi_and_test_flavor(self) -> None:
        prod_cmd = build.command(test=False)
        self.assertIn("--include-package-data=certifi", prod_cmd)
        self.assertIn("--clean-cache=ccache", prod_cmd)
        self.assertNotIn(f"--include-module={build.FLAVOR_MODULE}", prod_cmd)

        test_cmd = build.command(test=True)
        self.assertIn("--include-package-data=certifi", test_cmd)
        self.assertIn("--clean-cache=ccache", test_cmd)
        self.assertIn(f"--include-module={build.FLAVOR_MODULE}", test_cmd)

    def test_write_manifest_and_manifest_cli(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            tmp_path = Path(folder)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.assertEqual(build.manifest(["--manifest"], output=tmp_path), 1)

            exe = tmp_path / EXE_NAME
            payload = b"MZfake-exe-content"
            exe.write_bytes(payload)

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = build.manifest(["--manifest", "Релиз 0.4"], output=tmp_path)
            self.assertEqual(rc, 0)
            lines = [line.strip() for line in buf.getvalue().splitlines() if line.strip()]
            self.assertEqual(lines, [str(exe), str(tmp_path / MANIFEST_NAME)])

            data = json.loads((tmp_path / MANIFEST_NAME).read_text(encoding="utf-8"))
            self.assertEqual(data["version"], VERSION)
            self.assertEqual(data["sha256"], hashlib.sha256(payload).hexdigest())
            self.assertEqual(data["notes"], "Релиз 0.4")

    def test_build_rejects_unknown_flags(self) -> None:
        self.assertEqual(build.build(["--unknown"]), 2)


if __name__ == "__main__":
    unittest.main()
