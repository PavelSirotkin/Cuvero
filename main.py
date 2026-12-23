"""Запуск редактора плат: python main.py [файл.lay6]"""

import argparse
import sys
from pathlib import Path

from PySide6.QtWidgets import QApplication

from ui.app_update import AppUpdater, built_exe
from ui.application import setup_application
from ui.main_window import MainWindow
from version import VERSION


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Редактор печатных плат .lay6")
    parser.add_argument(
        "--smoke",
        action="store_true",
        help="Проверить создание главного окна и сразу завершиться",
    )
    parser.add_argument("file", nargs="?", help="Файл платы для открытия")
    args = parser.parse_args(argv)

    app = QApplication([sys.argv[0]])
    setup_application(app)
    window = MainWindow()
    if args.smoke:
        if VERSION not in window.windowTitle():
            return 2
        if window.windowIcon().isNull():
            return 3
        window.close()
        return 0

    window.show()
    if args.file:
        window.open_path(Path(args.file))
    else:
        window.offer_recovery(None)

    exe = built_exe()
    _updater: AppUpdater | None = None
    if exe is not None:
        _updater = AppUpdater(
            window,
            VERSION,
            exe,
            busy=lambda: QApplication.activeModalWidget() is not None,
            prepare_close=window.can_discard,
        )
        _updater.start()
    return int(app.exec())


if __name__ == "__main__":
    sys.exit(main())
