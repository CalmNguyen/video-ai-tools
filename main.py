"""
VideoAI launcher: one entry point that opens any of the tools in this folder.

Run:
    python main.py
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import tkinter as tk
from tkinter import messagebox, ttk

from gemini_full_video_editor import i18n
from gemini_full_video_editor.paths import APP_DIR, FROZEN, TOOL_FLAG, tool_command
from gemini_full_video_editor.ui_fit import scroll_body


ROOT = Path(__file__).resolve().parent

TOOLS = (
    (
        "Thư viện video (short, ngôn ngữ, đã đăng)",
        "Chọn thư mục: xem mọi video theo thư mục hoặc danh sách; video dài nào chưa có short, chưa có bản ES/EN, chưa up.",
        ROOT / "gemini_video_library.py",
    ),
    (
        "Cắt Short từ video dài",
        "Gemini đọc SRT của video dài, chọn các đoạn hay và xuất nhiều video short.",
        ROOT / "gemini_video_short_cutter.py",
    ),
    (
        "Full Video Editor (giọng mới)",
        "Dựng lại video gốc theo timeline giọng đọc mới, Gemini lên edit plan.",
        ROOT / "gemini_ai_full_video_editor.py",
    ),
    (
        "Tự lên kịch bản + TTS + dựng video",
        "Từ ý tưởng: Gemini viết kịch bản, tạo ảnh, TTS và dựng video hoàn chỉnh.",
        ROOT / "gemini_ttsforfree_video_tool.py",
    ),
    (
        "Sửa SRT bằng Gemini",
        "Dán SRT bị nhận sai chữ + văn bản mẫu/ngữ cảnh; Gemini sửa chữ, giữ nguyên timestamp.",
        ROOT / "gemini_srt_fixer.py",
    ),
    (
        "Dịch nhiều file SRT bằng Gemini",
        "Chọn ngôn ngữ, dịch batch song song, luân phiên Flash/Flash-Lite và rà xưng hô sau dịch.",
        ROOT / "gemini_srt_translation.py",
    ),
    (
        "Video → SRT + Title/Desc/Thumbnail",
        "Tải nhiều video, Gemini lấy SRT rồi viết title, description, prompt thumbnail; gắn nhạc nền hàng loạt.",
        ROOT / "gemini_video_meta.py",
    ),
    (
        "YouTube → Phân tích video bằng Gemini",
        "Tải title, description, thumbnail và số liệu kênh YouTube; nhờ Gemini phân tích và đề xuất cải thiện.",
        ROOT / "gemini_youtube_analysis.py",
    ),
    (
        "Ghép nhiều video thành video dài",
        "Từ SRT của nhiều short: Gemini viết kịch bản dài, TTS For Free đọc giọng mới, dựng 1 video và cắt khoảng lặng.",
        ROOT / "gemini_long_video.py",
    ),
    (
        "Video dài → Short viết lại kịch bản",
        "Gemini tìm ý tưởng short trong video dài, viết lại lời, TTS For Free đọc, dựng dọc 9:16 và cắt khoảng lặng.",
        ROOT / "gemini_long_to_short.py",
    ),
    (
        "Thêm giọng từ SRT vào video",
        "Tải nhiều video, dán SRT cho từng video; TTS For Free đọc SRT rồi ghép giọng vào video gốc.",
        ROOT / "gemini_srt_voiceover.py",
    ),
    (
        "Cắt khoảng lặng MP3 + MP4",
        "Nhiều cặp MP3+MP4 song song: rút ngắn chỗ ngừng dài giữa 2 câu, cắt MP4 y chang; xuất ngang hoặc dọc 9:16.",
        ROOT / "silence_trimmer.py",
    ),
    (
        "Render nhanh: che chữ, phụ đề, logo, thay âm thanh",
        "Kéo vùng làm mờ che chữ cũ, kéo vị trí phụ đề SRT, gắn logo, tắt tiếng gốc + ghép audio mới; nhiều video cùng bố cục.",
        ROOT / "quick_render.py",
    ),
    (
        "Đăng Facebook Fanpage (qua Zernio)",
        "Đăng Reel, video, ảnh, bài viết lên fanpage; đăng ngay hoặc lên lịch, Zernio tự đăng đúng giờ (tắt máy cũng được).",
        ROOT / "facebook_post.py",
    ),
    (
        "Tải video (Bilibili, YouTube...)",
        "Tải video/audio bằng yt-dlp. Cần: pip install PySide6 yt-dlp.",
        ROOT / "download_bilibili" / "main.py",
    ),
)


class LauncherApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        # Scrolls instead of cutting off tools on a small screen.
        self.body = scroll_body(root)
        self.status_var = tk.StringVar(value="Chọn một tool để mở.")
        self.language_var = tk.StringVar(value=i18n.LANGUAGES[i18n.current_language()])
        self.main: ttk.Frame | None = None
        self._build()

    def _build(self) -> None:
        """(Re)build the window, so switching language applies right away."""
        if self.main is not None:
            self.main.destroy()
        self.root.title("VideoAI Tools")
        root = self.root
        main = self.main = ttk.Frame(self.body, padding=16)
        main.pack(fill="both", expand=True)
        header = ttk.Frame(main)
        header.pack(fill="x")
        ttk.Label(header, text="VideoAI", font=("Segoe UI", 16, "bold")).pack(side="left")
        language = ttk.Combobox(
            header, textvariable=self.language_var, values=list(i18n.LANGUAGES.values()), state="readonly", width=12
        )
        language.pack(side="right")
        language.bind("<<ComboboxSelected>>", lambda _e: self._change_language())
        ttk.Label(header, text="Ngôn ngữ / Language").pack(side="right", padx=(0, 6))
        ttk.Label(
            main, text="Mỗi tool mở trong một cửa sổ riêng; có thể mở nhiều tool cùng lúc."
        ).pack(anchor="w", pady=(0, 12))

        for title, description, script in TOOLS:
            card = ttk.Frame(main, padding=(0, 6))
            card.pack(fill="x")
            ttk.Button(
                card,
                text=title,
                width=36,
                command=lambda path=script, name=title: self._launch(path, name),
            ).pack(side="left")
            ttk.Label(card, text=description, wraplength=380, justify="left").pack(
                side="left", padx=(12, 0)
            )

        ttk.Separator(main).pack(fill="x", pady=(12, 8))
        ttk.Label(main, textvariable=self.status_var).pack(anchor="w")

    def _change_language(self) -> None:
        label = self.language_var.get()
        code = next((key for key, text in i18n.LANGUAGES.items() if text == label), i18n.LANG_VI)
        if code != i18n.current_language():
            # Saved for every tool; tools already open keep their language until reopened.
            i18n.set_language(code)
            self._build()
            self.status_var.set("Chọn một tool để mở.")

    def _launch(self, script: Path, title: str) -> None:
        if FROZEN:
            if script.parent != ROOT:
                # Needs PySide6 + yt-dlp, which the .exe does not bundle.
                messagebox.showinfo(
                    "Chưa có trong bản .exe",
                    "Tool này chỉ chạy được từ mã nguồn (python main.py), cần: pip install PySide6 yt-dlp.",
                )
                return
            command, cwd = tool_command(script.stem), APP_DIR
        else:
            if not script.is_file():
                messagebox.showerror("Không tìm thấy tool", f"Thiếu file:\n{script}")
                return
            command, cwd = [sys.executable, str(script)], script.parent
        try:
            subprocess.Popen(command, cwd=str(cwd))
        except OSError as exc:
            messagebox.showerror("Không mở được tool", str(exc))
            return
        self.status_var.set(f"Đã mở: {title}")


def run_tool(module: str, args: list[str]) -> None:
    """Packaged .exe: `VideoAI.exe --tool gemini_video_meta [args]` runs that tool's script."""
    import runpy

    if module not in {script.stem for _title, _description, script in TOOLS if script.parent == ROOT}:
        raise SystemExit(f"Unknown tool: {module}")
    sys.argv = [module, *args]
    runpy.run_module(module, run_name="__main__", alter_sys=True)


def hide_child_consoles() -> None:
    """Packaged .exe has no console, so every ffmpeg/ffprobe call would flash a black window."""
    if not FROZEN or sys.platform != "win32":
        return
    original = subprocess.Popen.__init__

    def init(self: subprocess.Popen, *args: object, **kwargs: object) -> None:
        kwargs.setdefault("creationflags", subprocess.CREATE_NO_WINDOW)
        original(self, *args, **kwargs)  # type: ignore[arg-type]

    subprocess.Popen.__init__ = init  # type: ignore[method-assign]


def main() -> None:
    hide_child_consoles()
    if len(sys.argv) >= 3 and sys.argv[1] == TOOL_FLAG:
        run_tool(sys.argv[2], sys.argv[3:])
        return
    root = tk.Tk()
    LauncherApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
