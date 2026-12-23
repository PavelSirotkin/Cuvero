"""Tests for core.update (offline)."""

from __future__ import annotations

import hashlib
import io
import json
import tempfile
import types
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from core.update import (
    DIR_VARIABLE,
    EXE_NAME,
    EXE_VARIABLE,
    NEW_EXE_NAME,
    OLD_EXE_NAME,
    UpdateError,
    UpdateInfo,
    check,
    download,
    is_newer,
    latest_url,
    manifest_json,
    parse_version,
    replace_script,
    start_replacement,
)


class _FakeResponse(io.BytesIO):
    def __init__(self, payload: bytes, headers: dict[str, str] | None = None) -> None:
        super().__init__(payload)
        self.headers = headers if headers is not None else {"Content-Length": str(len(payload))}

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()


class UpdateTests(unittest.TestCase):
    def test_parse_version_and_is_newer(self) -> None:
        self.assertEqual(parse_version("0.4"), (0, 4, 0))
        self.assertEqual(parse_version("0.4.0"), (0, 4, 0))
        self.assertEqual(parse_version(" 1.2.4 "), (1, 2, 4))
        self.assertIsNone(parse_version("v1.2"))
        self.assertIsNone(parse_version("1"))
        self.assertIsNone(parse_version("1.2.3.4"))
        self.assertIsNone(parse_version("1.x"))

        self.assertTrue(is_newer("0.5", "0.4"))
        self.assertTrue(is_newer("0.4.1", "0.4"))
        self.assertFalse(is_newer("0.4.0", "0.4"))
        self.assertFalse(is_newer("0.3", "0.4"))
        self.assertFalse(is_newer("bad", "0.4"))
        self.assertFalse(is_newer("1.0", "bad"))

    def test_manifest_json_validates_and_formats(self) -> None:
        digest = "a" * 64
        raw = manifest_json("0.4", digest, "Новый импорт")
        data = json.loads(raw)
        self.assertEqual(data, {"version": "0.4", "sha256": digest, "notes": "Новый импорт"})

        with self.assertRaisesRegex(ValueError, "версии"):
            manifest_json("bad", digest, "")
        with self.assertRaisesRegex(ValueError, "SHA256"):
            manifest_json("0.4", "short", "")
        with self.assertRaisesRegex(ValueError, "SHA256"):
            manifest_json("0.4", "A" * 64, "")

    def test_check_returns_info_only_when_newer_and_valid(self) -> None:
        digest = "b" * 64
        payload = manifest_json("0.5", digest, "Что нового").encode("utf-8")
        seen_urls: list[str] = []

        def ok_opener(url: str, _timeout: float) -> io.BytesIO:
            seen_urls.append(url)
            return _FakeResponse(payload)

        info = check("0.4", opener=ok_opener)
        assert info is not None
        self.assertEqual(info.version, "0.5")
        self.assertEqual(info.sha256, digest)
        self.assertEqual(info.notes, "Что нового")
        self.assertEqual(info.exe_url, latest_url(EXE_NAME))
        self.assertEqual(seen_urls, [latest_url("latest.json")])

        self.assertIsNone(check("0.5", opener=ok_opener))
        self.assertIsNone(check("0.6", opener=ok_opener))

        def fail_opener(_url: str, _timeout: float) -> io.BytesIO:
            raise OSError("offline")

        self.assertIsNone(check("0.4", opener=fail_opener))
        self.assertIsNone(check("0.4", opener=lambda _u, _t: _FakeResponse(b"[]")))
        self.assertIsNone(check("0.4", opener=lambda _u, _t: _FakeResponse(b'{"version":"bad"}')))
        self.assertIsNone(
            check(
                "0.4",
                opener=lambda _u, _t: _FakeResponse(b'{"version":"0.5","sha256":"short"}'),
            )
        )

    def test_download_verifies_sha256_and_cleans_up_on_error(self) -> None:
        body = b"MZ" + b"\x00" * 1024 + b"cuvero"
        digest = hashlib.sha256(body).hexdigest()
        info = UpdateInfo(version="0.5", sha256=digest, notes="", exe_url="https://example/c.exe")

        with tempfile.TemporaryDirectory() as folder:
            tmp_path = Path(folder)
            target = tmp_path / NEW_EXE_NAME
            ticks: list[tuple[int, int]] = []
            download(
                info,
                target,
                progress=lambda d, t: ticks.append((d, t)),
                opener=lambda _u, _t: _FakeResponse(body),
            )
            self.assertEqual(target.read_bytes(), body)
            self.assertTrue(ticks)
            self.assertEqual(ticks[-1], (len(body), len(body)))

            bad_target = tmp_path / "bad.exe"
            with self.assertRaisesRegex(UpdateError, "SHA256"):
                download(
                    info,
                    bad_target,
                    opener=lambda _u, _t: _FakeResponse(b"corrupted"),
                )
            self.assertFalse(bad_target.exists())

            err_target = tmp_path / "err.exe"

            def broken_opener(_u: str, _t: float) -> io.BytesIO:
                raise OSError("network dropped")

            with self.assertRaisesRegex(UpdateError, "не удалось"):
                download(info, err_target, opener=broken_opener)
            self.assertFalse(err_target.exists())

    def test_replace_script_and_start_replacement(self) -> None:
        script = replace_script()
        script.encode("ascii")
        self.assertIn("\r\n", script)
        self.assertIn(f"%{DIR_VARIABLE}%", script)
        self.assertIn(f"%{EXE_VARIABLE}%", script)
        self.assertIn(OLD_EXE_NAME, script)
        self.assertIn(NEW_EXE_NAME, script)
        self.assertIn('del "%~f0"', script)

        calls: list[dict[str, Any]] = []

        def fake_popen(cmd: list[str], **kwargs: Any) -> object:
            calls.append({"cmd": cmd, **kwargs})
            return types.SimpleNamespace(pid=1234)

        with (
            tempfile.TemporaryDirectory() as folder,
            patch("core.update.subprocess.Popen", side_effect=fake_popen),
        ):
            bat_dir = Path(folder) / "Папка с пробелом"
            bat_dir.mkdir()
            bat_path = start_replacement(bat_dir, "МойCuvero.exe")
            try:
                self.assertTrue(bat_path.exists())
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0]["cmd"][:2], ["cmd", "/c"])
                self.assertEqual(calls[0]["cwd"], bat_dir)
                self.assertEqual(calls[0]["env"][DIR_VARIABLE], str(bat_dir))
                self.assertEqual(calls[0]["env"][EXE_VARIABLE], "МойCuvero.exe")
            finally:
                bat_path.unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
