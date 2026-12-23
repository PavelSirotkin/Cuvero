"""UI tests for background auto-update in ui.app_update."""

from __future__ import annotations

import os
import tempfile
import time
import types
import unittest
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

from core.update import NEW_EXE_NAME, UpdateError, UpdateInfo  # noqa: E402
from ui import app_update  # noqa: E402
from ui.app_update import AppUpdater, built_exe, question  # noqa: E402


def _sample_info() -> UpdateInfo:
    return UpdateInfo(
        version="0.5",
        sha256="c" * 64,
        notes="Новый импорт",
        exe_url="https://example.invalid/Cuvero.exe",
    )


def _wait_until(predicate: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("timed out waiting for condition")


def _wait_ms(ms: int) -> None:
    deadline = time.monotonic() + ms / 1000.0
    while time.monotonic() < deadline:
        QApplication.processEvents()
        time.sleep(0.01)


class AppUpdateTests(unittest.TestCase):
    app: QApplication

    @classmethod
    def setUpClass(cls) -> None:
        instance = QApplication.instance()
        cls.app = instance if isinstance(instance, QApplication) else QApplication([])

    def setUp(self) -> None:
        self.parent = QWidget()

    def tearDown(self) -> None:
        self.parent.close()
        self.parent.deleteLater()
        QApplication.processEvents()

    def test_built_exe_source_nuitka_and_non_windows(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            tmp_path = Path(folder)
            fake = types.SimpleNamespace(
                containing_dir=str(tmp_path),
                original_argv0=str(tmp_path / "CustomName.exe"),
            )
            with patch.object(app_update.sys, "platform", "win32"):
                self.assertIsNone(built_exe())
                app_update.__dict__["__compiled__"] = fake
                try:
                    self.assertEqual(built_exe(), tmp_path.resolve() / "CustomName.exe")
                finally:
                    app_update.__dict__.pop("__compiled__", None)

            with patch.object(app_update.sys, "platform", "linux"):
                app_update.__dict__["__compiled__"] = fake
                try:
                    self.assertIsNone(built_exe())
                finally:
                    app_update.__dict__.pop("__compiled__", None)

    def test_question_contains_versions_and_notes(self) -> None:
        text = question(_sample_info(), "0.4")
        self.assertIn("0.5", text)
        self.assertIn("0.4", text)
        self.assertIn("Новый импорт", text)

    def test_updater_accept_downloads_replaces_and_quits(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            tmp_path = Path(folder)
            exe = tmp_path / "Cuvero.exe"
            exe.write_bytes(b"old")

            events: list[str] = []
            replaced: list[tuple[Path, str]] = []
            fetched: list[Path] = []
            informs: list[tuple[str, bool]] = []

            def fake_fetch(_info: UpdateInfo, target: Path, progress: object) -> None:
                fetched.append(target)
                assert callable(progress)
                progress(50, 100)
                progress(100, 100)
                target.write_bytes(b"new")

            updater = AppUpdater(
                self.parent,
                "0.4",
                exe,
                busy=lambda: False,
                prepare_close=lambda: True,
                ask=lambda _p, _t, _m: True,
                inform=lambda _p, _t, msg, ok: informs.append((msg, ok)),
                check_update=lambda _cur: _sample_info(),
                fetch=fake_fetch,
                replace=lambda d, name: replaced.append((d, name)),
                quit_app=lambda: events.append("quit"),
            )
            updater.start()
            _wait_until(lambda: "quit" in events)

            self.assertEqual(fetched, [tmp_path / NEW_EXE_NAME])
            self.assertEqual(replaced, [(tmp_path, "Cuvero.exe")])
            self.assertTrue(informs)
            self.assertTrue(informs[-1][1])

    def test_updater_skips_when_busy_declined_or_close_cancelled(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            tmp_path = Path(folder)
            asked: list[str] = []
            fetched: list[Path] = []

            def record_ask(answer: bool) -> Callable[[QWidget, str, str], bool]:
                def _ask(_p: QWidget, _t: str, message: str) -> bool:
                    asked.append(message)
                    return answer

                return _ask

            def cancel_close() -> bool:
                close_checks.append("checked")
                return False

            busy_updater = AppUpdater(
                self.parent,
                "0.4",
                tmp_path / "Cuvero.exe",
                busy=lambda: True,
                ask=record_ask(True),
                inform=lambda *_args: None,
                check_update=lambda _cur: _sample_info(),
                fetch=lambda _i, target, _p: fetched.append(target),
                replace=lambda _d, _n: None,
                quit_app=lambda: None,
            )
            worker = busy_updater.start()
            worker.join(timeout=3.0)
            _wait_ms(50)
            self.assertEqual(asked, [])
            self.assertEqual(fetched, [])

            decline_updater = AppUpdater(
                self.parent,
                "0.4",
                tmp_path / "Cuvero.exe",
                busy=lambda: False,
                ask=record_ask(False),
                inform=lambda *_args: None,
                check_update=lambda _cur: _sample_info(),
                fetch=lambda _i, target, _p: fetched.append(target),
                replace=lambda _d, _n: None,
                quit_app=lambda: None,
            )
            worker2 = decline_updater.start()
            worker2.join(timeout=3.0)
            _wait_until(lambda: len(asked) == 1)
            self.assertEqual(fetched, [])

            close_checks: list[str] = []
            cancel_updater = AppUpdater(
                self.parent,
                "0.4",
                tmp_path / "Cuvero.exe",
                busy=lambda: False,
                prepare_close=cancel_close,
                ask=record_ask(True),
                inform=lambda *_args: None,
                check_update=lambda _cur: _sample_info(),
                fetch=lambda _i, target, _p: fetched.append(target),
                replace=lambda _d, _n: None,
                quit_app=lambda: None,
            )
            worker3 = cancel_updater.start()
            worker3.join(timeout=3.0)
            _wait_until(lambda: len(close_checks) == 1)
            self.assertEqual(len(asked), 2)
            self.assertEqual(fetched, [])

    def test_updater_reports_download_error_without_quitting(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            tmp_path = Path(folder)
            informs: list[tuple[str, bool]] = []
            events: list[str] = []

            def fail_fetch(_info: UpdateInfo, _target: Path, _progress: object) -> None:
                raise UpdateError("SHA256 mismatch")

            updater = AppUpdater(
                self.parent,
                "0.4",
                tmp_path / "Cuvero.exe",
                busy=lambda: False,
                ask=lambda _p, _t, _m: True,
                inform=lambda _p, _t, msg, ok: informs.append((msg, ok)),
                check_update=lambda _cur: _sample_info(),
                fetch=fail_fetch,
                replace=lambda _d, _n: events.append("replace"),
                quit_app=lambda: events.append("quit"),
            )
            updater.start()
            _wait_until(lambda: len(informs) == 1)
            self.assertFalse(informs[0][1])
            self.assertIn("SHA256 mismatch", informs[0][0])
            self.assertEqual(events, [])


if __name__ == "__main__":
    unittest.main()
