"""Build Cuvero as one self-contained executable file with Nuitka.

    python build.py                    dist/Cuvero.exe (dist/Cuvero on Linux)
    python build.py --clean            remove the old build first
    python build.py --test             test build marked "<version>-тест"
    python build.py --manifest [notes] write dist/latest.json and list release assets

Needs Nuitka (pip install nuitka) and a C compiler. On Windows Nuitka downloads one
itself (zig) on the first run; on Linux it uses gcc. The result runs without Python.
"""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

from core.update import EXE_NAME, MANIFEST_NAME, manifest_json
from version import VERSION

ROOT = Path(__file__).resolve().parent
DIST = ROOT / "dist"
NAME = "Cuvero"
FLAVOR_MODULE = "_build_flavor"
TEST_FLAVOR = "тест"
SMOKE_TIMEOUT_S = 120


def windows_version(ver: str) -> str:
    """Convert a version like '<x.x>' to Windows PE '<x.x.0.0>' format."""
    parts = ver.strip().split(".")
    if not parts or not all(p.isdigit() for p in parts) or len(parts) > 4:
        raise ValueError(f"некорректный формат версии: {ver!r}")
    return ".".join(parts + ["0"] * (4 - len(parts)))


def version() -> str:
    """The program version from version.py, padded to four numbers for Windows."""
    return windows_version(VERSION)


def qt_translation() -> str:
    """Russian texts of Qt's standard dialogs, copied next to the program."""
    from PySide6.QtCore import QLibraryInfo

    folder = Path(QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath))
    return f"--include-data-files={folder / 'qtbase_ru.qm'}=translations/qtbase_ru.qm"


def command(*, test: bool = False) -> list[str]:
    extra = [f"--include-module={FLAVOR_MODULE}"] if test else []
    args = [
        sys.executable,
        "-m",
        "nuitka",
        "--onefile",
        "--enable-plugin=pyside6",
        "--assume-yes-for-downloads",
        # Clean ccache to prevent stale payload reuse between projects with main.py.
        "--clean-cache=ccache",
        f"--output-dir={DIST}",
        f"--output-filename={NAME}",
        "--include-data-files=icon.ico=icon.ico",
        # Root certificates for checking/downloading updates from GitHub.
        "--include-package-data=certifi",
        qt_translation(),
        # Only the program: tests, the format probes and the checkers stay out.
        "--nofollow-import-to=tests",
        "--nofollow-import-to=pytest,unittest,mypy,ruff",
        f"--product-name={NAME}",
        f"--product-version={version()}",
        f"--file-version={version()}",
        "--file-description=Cuvero — редактор печатных плат .lay6",
        "--company-name=The Cuvero authors",
        "--copyright=MIT License, The Cuvero authors",
        *extra,
    ]
    if sys.platform == "win32":
        args += ["--windows-console-mode=disable", "--windows-icon-from-ico=icon.ico"]
    elif sys.platform == "darwin":
        args += ["--macos-create-app-bundle", f"--macos-app-name={NAME}"]
    else:
        args += ["--linux-icon=icon.ico"]
    return [*args, "main.py"]


def release_assets(output: Path | None = None) -> list[Path]:
    """List of files to publish in a GitHub Release."""
    out = DIST if output is None else output
    return [out / EXE_NAME, out / MANIFEST_NAME]


def write_manifest(notes: str, output: Path | None = None) -> Path:
    """Write `latest.json` (version, SHA256 of exe, release notes)."""
    out = DIST if output is None else output
    exe = out / EXE_NAME
    digest = hashlib.sha256(exe.read_bytes()).hexdigest()
    path = out / MANIFEST_NAME
    path.write_text(manifest_json(VERSION, digest, notes), encoding="utf-8")
    return path


def manifest(argv: Sequence[str], output: Path | None = None) -> int:
    """`--manifest [notes]`: write `latest.json` and print release asset paths."""
    out = DIST if output is None else output
    exe = out / EXE_NAME
    if not exe.is_file():
        print(f"ОШИБКА: нет {exe} — сначала выполните python build.py")
        return 1
    notes = argv[1].strip() if len(argv) > 1 else ""
    write_manifest(notes, output=out)
    assets = release_assets(output=out)
    missing = [path for path in assets if not path.is_file()]
    if missing:
        print("ОШИБКА: нет файлов релиза: " + ", ".join(str(path) for path in missing))
        return 1
    for path in assets:
        print(path)
    return 0


def smoke(exe: Path) -> bool:
    """Run the built executable with --smoke and verify exit code 0."""
    if not exe.exists():
        print(f"ОШИБКА: не найден exe: {exe}")
        return False
    try:
        completed = subprocess.run(
            [str(exe), "--smoke"],
            timeout=SMOKE_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired:
        print(f"ОШИБКА: превышено время ожидания --smoke ({SMOKE_TIMEOUT_S} с)")
        return False
    if completed.returncode != 0:
        print(f"ОШИБКА: --smoke завершился с кодом {completed.returncode}")
        return False
    return True


def build(argv: Sequence[str] = ()) -> int:
    """Build Cuvero with Nuitka and run the smoke check.

    Flags:
      --clean             remove the old build first
      --test              test build marked "<version>-тест"
      --manifest [notes]  write latest.json and list release asset paths
    """
    if argv and argv[0] == "--manifest":
        return manifest(argv)
    unknown = [arg for arg in argv if arg not in {"--clean", "--test"}]
    if unknown:
        print(f"Ключи не распознаны: {' '.join(unknown)}; доступны --clean, --test и --manifest")
        return 2

    if "--clean" in argv and DIST.exists():
        shutil.rmtree(DIST)

    test = "--test" in argv
    args = command(test=test)
    print(" ".join(args), flush=True)
    flavor = ROOT / f"{FLAVOR_MODULE}.py"
    if test:
        flavor.write_text(f'FLAVOR = "{TEST_FLAVOR}"\n', encoding="utf-8")
    try:
        result = subprocess.run(args, cwd=ROOT, check=False)
    finally:
        if test:
            flavor.unlink(missing_ok=True)
    if result.returncode:
        return result.returncode

    suffix = ".exe" if sys.platform == "win32" else ""
    exe = DIST / (NAME + suffix)
    if not smoke(exe):
        return 1
    if test:
        print(f"\nПРОБНАЯ сборка {VERSION}-{TEST_FLAVOR}: {exe} (не для публикации)")
    else:
        print(f"\nГотово: {exe}")
    return 0


def main() -> int:
    return build(sys.argv[1:])


if __name__ == "__main__":
    sys.exit(main())
