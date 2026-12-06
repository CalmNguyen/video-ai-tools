"""Build the Windows release: dist/VideoAI/VideoAI.exe and dist/VideoAI-win64.zip.

    pip install pyinstaller
    python build_exe.py

The sources are copied to build/stage first so the repository's copy.py (a script, not the
stdlib module) can never be bundled in place of Python's `copy`.
"""

from __future__ import annotations

import shutil
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BUILD = ROOT / "build"
STAGE = BUILD / "stage"
DIST = ROOT / "dist"
NAME = "VideoAI"
TOOL_SCRIPTS = sorted(p.stem for p in ROOT.glob("gemini_*.py")) + ["silence_trimmer", "quick_render", "facebook_post"]
# Pulled in by optional imports of the Google libraries, never used by the tools.
EXCLUDES = ("numpy", "cv2", "PySide6", "PyQt5", "PyQt6", "matplotlib", "pandas", "torch", "scipy", "IPython")

README_TXT = """VideoAI - bộ tool làm video bằng Gemini (Windows)
==================================================

Chạy: mở VideoAI.exe, chọn tool trong launcher.

Cần thêm:
- FFmpeg (cắt, ghép, gắn nhạc, lấy audio): mở PowerShell, chạy
      winget install Gyan.FFmpeg
  rồi tắt/mở lại VideoAI.
- Gemini API key: https://aistudio.google.com/apikey (key free cũng chạy được).
- Tool lồng tiếng dùng API key của TTS For Free: https://ttsforfree.com

Settings, API key, token YouTube... được lưu ngay trong thư mục này (cạnh VideoAI.exe).
Khi cập nhật bản mới: giải nén đè lên thư mục cũ là giữ nguyên dữ liệu.

Windows có thể hiện "Windows protected your PC" vì file exe chưa ký số:
bấm "More info" -> "Run anyway".

Mã nguồn, hướng dẫn chi tiết: https://github.com/CalmNguyen/video-ai-tools
Ủng hộ dự án: dùng TTS For Free - https://ttsforfree.com
"""


def stage_sources() -> None:
    if STAGE.exists():
        shutil.rmtree(STAGE)
    STAGE.mkdir(parents=True)
    for name in ["main.py", *(f"{stem}.py" for stem in TOOL_SCRIPTS)]:
        shutil.copy2(ROOT / name, STAGE / name)
    shutil.copytree(
        ROOT / "gemini_full_video_editor", STAGE / "gemini_full_video_editor",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.json"),
    )


def run_pyinstaller() -> None:
    import os

    # Running build_exe.py puts the repository folder first on sys.path, and PyInstaller analyses
    # with this process's sys.path: the repository's copy.py would replace the stdlib `copy`.
    sys.path[:] = [p for p in sys.path if Path(p or os.getcwd()).resolve() != ROOT]
    os.chdir(STAGE)
    import PyInstaller.__main__

    args = [
        str(STAGE / "main.py"),
        "--name", NAME,
        "--onedir", "--windowed", "--noconfirm", "--clean",
        "--distpath", str(DIST),
        "--workpath", str(BUILD / "work"),
        "--specpath", str(BUILD),
        "--paths", str(STAGE),
        "--collect-submodules", "gemini_full_video_editor",
        "--collect-submodules", "google.genai",
        "--collect-data", "googleapiclient",  # offline discovery documents (YouTube APIs)
        "--collect-data", "tzdata",  # zoneinfo on Windows (upload schedule)
        "--collect-data", "certifi",
    ]
    for stem in TOOL_SCRIPTS:
        args += ["--hidden-import", stem]
    for module in EXCLUDES:
        args += ["--exclude-module", module]
    PyInstaller.__main__.run(args)


def package() -> Path:
    folder = DIST / NAME
    (folder / "HUONG_DAN.txt").write_text(README_TXT, encoding="utf-8-sig")
    archive = DIST / f"{NAME}-win64.zip"
    archive.unlink(missing_ok=True)
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for path in sorted(folder.rglob("*")):
            zf.write(path, Path(NAME) / path.relative_to(folder))
    return archive


def ensure_clean_venv() -> None:
    """Build inside build/venv with only requirements.txt installed: the system Python may hold
    big packages (numba, numpy...) that optional imports would drag into the bundle."""
    import os
    import subprocess

    venv = BUILD / "venv"
    python = venv / "Scripts" / "python.exe"
    if Path(sys.prefix).resolve() == venv.resolve():
        return
    if not python.is_file():
        print("Creating build/venv ...")
        subprocess.check_call([sys.executable, "-m", "venv", str(venv)])
        subprocess.check_call([str(python), "-m", "pip", "install", "-q", "--upgrade", "pip"])
        subprocess.check_call([str(python), "-m", "pip", "install", "-q", "-r", str(ROOT / "requirements.txt"), "pyinstaller"])
    code = subprocess.call([str(python), str(Path(__file__).resolve()), *sys.argv[1:]], env={**os.environ, "PYTHONNOUSERSITE": "1"})
    raise SystemExit(code)


def main() -> None:
    if sys.platform != "win32":
        raise SystemExit("Build the Windows release on Windows.")
    ensure_clean_venv()
    stage_sources()
    run_pyinstaller()
    archive = package()
    print(f"\nDone: {DIST / NAME / (NAME + '.exe')}\n      {archive} ({archive.stat().st_size / 1024 / 1024:.0f} MB)")


if __name__ == "__main__":
    main()
