from __future__ import annotations

import queue
import tempfile
import threading
import time
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import tkinter as tk
from tkinter import colorchooser, filedialog, font as tkfont, messagebox, ttk

from PIL import Image, ImageTk

from .media_utils import ensure_ffmpeg, probe_media
from .models import Cue
from .paths import APP_DIR
from .quick_render import (
    COVER_BLACK,
    COVER_BLUR,
    COVER_PIXEL,
    ENCODER_AUTO,
    ENCODER_X264,
    LENGTH_AUDIO,
    LENGTH_VIDEO,
    Box,
    Layout,
    RenderJob,
    available_encoders,
    grab_frame,
    render,
    render_preview,
    resolve_encoder,
)
from .settings import SettingsStore
from .srt_utils import read_srt
from .ui_fit import scroll_body


SETTINGS_PATH = APP_DIR / "quick_render.settings.json"
VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v", ".flv"}
AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"}
SRT_EXTS = {".srt"}
IMAGE_TYPES = (("Ảnh", "*.png *.jpg *.jpeg *.webp"), ("All files", "*.*"))
ALL_TYPES = (
    ("Video + audio + SRT", " ".join(f"*{ext}" for ext in sorted(VIDEO_EXTS | AUDIO_EXTS | SRT_EXTS))),
    ("Video", " ".join(f"*{ext}" for ext in sorted(VIDEO_EXTS))),
    ("Audio", " ".join(f"*{ext}" for ext in sorted(AUDIO_EXTS))),
    ("SRT", "*.srt"),
    ("All files", "*.*"),
)
COVER_LABELS = {COVER_BLUR: "Làm mờ", COVER_PIXEL: "Khảm (pixel)", COVER_BLACK: "Màu đen"}
LENGTH_LABELS = {LENGTH_VIDEO: "Theo video gốc", LENGTH_AUDIO: "Theo audio mới (dài hơn thì giữ khung cuối)"}
ENCODER_LABELS = {
    ENCODER_AUTO: "Tự động (GPU nếu có)",
    "h264_nvenc": "NVIDIA (NVENC)",
    "h264_qsv": "Intel (Quick Sync)",
    "h264_amf": "AMD (AMF)",
    ENCODER_X264: "CPU (x264)",
}
OUTPUT_SUFFIX = "_render"
HANDLE = 9  # px, resize corner on the canvas
SAMPLE_SUB = "Phụ đề sẽ hiện ở đây (kéo lên / xuống)"


def _key(path: Path) -> str:
    return path.stem.strip().lower()


def _label_value(labels: dict[str, str], label: str, default: str) -> str:
    return next((key for key, text in labels.items() if text == label), default)


@dataclass
class Row:
    video: Path
    audio: Path | None = None
    srt: Path | None = None
    status: str = "-"


class QuickRenderWindow:
    """Cover burned-in text, burn a new subtitle, add a logo and swap the audio, for many videos."""

    def __init__(self, window: tk.Tk | tk.Toplevel):
        self.window = window
        self.window.title("Render nhanh: che chữ, phụ đề, logo, thay âm thanh")
        self.window.geometry("1400x880")
        self.window.minsize(1000, 680)
        self.settings = SettingsStore(SETTINGS_PATH)
        self.events: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.cancel_event = threading.Event()
        self.worker: threading.Thread | None = None
        self.closed = False
        self.rows: dict[str, Row] = {}
        self.next_id = 0
        self.tmp = Path(tempfile.mkdtemp(prefix="quick_render_ui_"))

        self.layout = Layout()
        self.frame_image: Image.Image | None = None
        self.frame_photo: ImageTk.PhotoImage | None = None
        self.logo_photo: ImageTk.PhotoImage | None = None
        self.logo_cache: tuple[str, Image.Image] | None = None
        self.video_size = (1280, 720)
        self.duration = 0.0
        self.cues: list[Cue] = []
        self.current_video: Path | None = None
        self.view = (0.0, 0.0, 1.0)  # offset x, offset y, scale
        self.drag: dict[str, Any] | None = None
        self.selected: int | None = None
        self.preview_token = 0
        self.showing_real = False
        self.sub_bbox = (0.0, 0.0, 0.0, 0.0)
        self.sub_grip = (0.0, 0.0, 0.0, 0.0)

        self.cover_var = tk.StringVar(value=COVER_LABELS[COVER_BLUR])
        self.strength_var = tk.IntVar(value=20)
        self.sub_enabled_var = tk.BooleanVar(value=True)
        self.font_var = tk.StringVar(value="Arial")
        self.size_var = tk.DoubleVar(value=5.5)
        self.width_var = tk.IntVar(value=90)
        self.outline_var = tk.IntVar(value=12)
        self.bold_var = tk.BooleanVar(value=True)
        self.box_var = tk.BooleanVar(value=False)
        self.box_opacity_var = tk.IntVar(value=70)
        self.logo_opacity_var = tk.IntVar(value=100)
        self.logo_path_var = tk.StringVar()
        self.mute_var = tk.BooleanVar(value=True)
        self.orig_volume_var = tk.IntVar(value=100)
        self.new_volume_var = tk.IntVar(value=100)
        self.length_var = tk.StringVar(value=LENGTH_LABELS[LENGTH_VIDEO])
        self.output_dir_var = tk.StringVar()
        self.encoder_var = tk.StringVar(value=ENCODER_LABELS[ENCODER_AUTO])
        self.quality_var = tk.IntVar(value=20)
        self.time_var = tk.DoubleVar(value=0.0)
        self.time_label_var = tk.StringVar(value="0:00")
        self.status_var = tk.StringVar(
            value="Thêm video (chọn luôn audio mới + SRT cùng lúc, tự ghép theo tên). Kéo trên khung hình để vẽ vùng che."
        )

        self._build_ui()
        self._load_settings()
        self.window.protocol("WM_DELETE_WINDOW", self._on_close)
        self.window.bind("<Delete>", self._on_delete_key)
        self.window.after(100, self._flush_events)
        self._redraw()

    # ---------- UI ----------
    def _build_ui(self) -> None:
        main = ttk.Frame(scroll_body(self.window), padding=8)
        main.pack(fill="both", expand=True)
        main.columnconfigure(0, weight=1)
        main.rowconfigure(0, weight=1)

        # Left: preview canvas.
        left = ttk.Frame(main)
        left.grid(row=0, column=0, sticky="nsew")
        left.columnconfigure(0, weight=1)
        left.rowconfigure(1, weight=1)
        tools = ttk.Frame(left)
        tools.grid(row=0, column=0, sticky="ew", pady=(0, 4))
        ttk.Button(tools, text="+ Vùng che", command=self._add_box).pack(side="left")
        ttk.Button(tools, text="Xoá vùng đang chọn", command=self._delete_selected).pack(side="left", padx=4)
        ttk.Button(tools, text="Xoá hết vùng che", command=self._clear_boxes).pack(side="left")
        ttk.Label(
            tools,
            text="Kéo chỗ trống để vẽ vùng che · kéo để di chuyển · kéo góc phải-dưới để đổi cỡ · chuột phải để xoá · phụ đề kéo bằng nhãn xanh",
            foreground="#555",
        ).pack(side="left", padx=10)

        self.canvas = tk.Canvas(left, background="#1e1e1e", highlightthickness=0, width=560, height=340, cursor="crosshair")
        self.canvas.grid(row=1, column=0, sticky="nsew")
        self.canvas.bind("<Configure>", lambda _e: self._redraw())
        self.canvas.bind("<ButtonPress-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_motion)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)
        self.canvas.bind("<Button-3>", self._on_right_click)

        seek = ttk.Frame(left)
        seek.grid(row=2, column=0, sticky="ew", pady=(4, 0))
        seek.columnconfigure(0, weight=1)
        self.time_scale = ttk.Scale(seek, from_=0, to=1, variable=self.time_var, command=self._on_seek_move)
        self.time_scale.grid(row=0, column=0, sticky="ew")
        self.time_scale.bind("<ButtonRelease-1>", lambda _e: self._load_frame())
        ttk.Label(seek, textvariable=self.time_label_var, width=8).grid(row=0, column=1, padx=6)
        ttk.Button(seek, text="Xem trước thật (render 1 khung)", command=self._real_preview).grid(row=0, column=2)
        ttk.Button(seek, text="Về khung gốc", command=self._load_frame).grid(row=0, column=3, padx=(4, 0))

        # Right: options.
        right = ttk.Frame(main, width=460)
        right.grid(row=0, column=1, sticky="nsew", padx=(10, 0))
        right.columnconfigure(0, weight=1)

        files = ttk.LabelFrame(right, text="Video (dùng chung một bố cục)", padding=6)
        files.grid(row=0, column=0, sticky="ew")
        files.columnconfigure(0, weight=1)
        bar = ttk.Frame(files)
        bar.grid(row=0, column=0, sticky="ew")
        ttk.Button(bar, text="Thêm file...", command=self._add_files).pack(side="left")
        ttk.Button(bar, text="Gán audio...", command=lambda: self._assign("audio")).pack(side="left", padx=4)
        ttk.Button(bar, text="Gán SRT...", command=lambda: self._assign("srt")).pack(side="left")
        ttk.Button(bar, text="Xoá dòng", command=self._remove_rows).pack(side="left", padx=4)
        self.tree = ttk.Treeview(files, columns=("video", "audio", "srt", "status"), show="headings", height=4)
        for column, title, width in (("video", "Video", 150), ("audio", "Audio mới", 100), ("srt", "SRT", 90), ("status", "Trạng thái", 90)):
            self.tree.heading(column, text=title)
            self.tree.column(column, width=width, anchor="w")
        self.tree.grid(row=1, column=0, sticky="ew", pady=(4, 0))
        self.tree.bind("<<TreeviewSelect>>", lambda _e: self._on_row_select())

        cover = ttk.LabelFrame(right, text="Che chữ cũ", padding=6)
        cover.grid(row=1, column=0, sticky="ew", pady=(6, 0))
        ttk.Label(cover, text="Kiểu").grid(row=0, column=0, sticky="w")
        ttk.Combobox(cover, textvariable=self.cover_var, values=list(COVER_LABELS.values()), state="readonly", width=14).grid(row=0, column=1, sticky="w")
        ttk.Label(cover, text="Độ mạnh").grid(row=0, column=2, sticky="w", padx=(10, 0))
        ttk.Spinbox(cover, from_=2, to=80, textvariable=self.strength_var, width=5).grid(row=0, column=3, sticky="w")

        sub = ttk.LabelFrame(right, text="Phụ đề mới (từ SRT)", padding=6)
        sub.grid(row=2, column=0, sticky="ew", pady=(6, 0))
        ttk.Checkbutton(sub, text="Gắn phụ đề", variable=self.sub_enabled_var, command=self._redraw).grid(row=0, column=0, columnspan=2, sticky="w")
        ttk.Checkbutton(sub, text="Chữ đậm", variable=self.bold_var, command=self._redraw).grid(row=0, column=2, columnspan=2, sticky="w")
        ttk.Label(sub, text="Font").grid(row=1, column=0, sticky="w")
        fonts = sorted({name for name in tkfont.families() if not name.startswith("@")})
        ttk.Combobox(sub, textvariable=self.font_var, values=fonts, width=18).grid(row=1, column=1, columnspan=3, sticky="w")
        ttk.Label(sub, text="Cỡ (% chiều cao)").grid(row=2, column=0, sticky="w")
        ttk.Spinbox(sub, from_=2, to=15, increment=0.5, textvariable=self.size_var, width=6, command=self._redraw).grid(row=2, column=1, sticky="w")
        ttk.Label(sub, text="Rộng tối đa %").grid(row=2, column=2, sticky="w", padx=(10, 0))
        ttk.Spinbox(sub, from_=40, to=100, increment=5, textvariable=self.width_var, width=5, command=self._redraw).grid(row=2, column=3, sticky="w")
        ttk.Label(sub, text="Viền (% cỡ chữ)").grid(row=3, column=0, sticky="w")
        ttk.Spinbox(sub, from_=0, to=40, textvariable=self.outline_var, width=6).grid(row=3, column=1, sticky="w")
        colors = ttk.Frame(sub)
        colors.grid(row=3, column=2, columnspan=2, sticky="w", padx=(10, 0))
        self.color_button = tk.Button(colors, text="Màu chữ", width=8, command=lambda: self._pick_color("color"))
        self.color_button.pack(side="left")
        self.outline_button = tk.Button(colors, text="Màu viền", width=8, command=lambda: self._pick_color("outline_color"))
        self.outline_button.pack(side="left", padx=(4, 0))
        ttk.Checkbutton(sub, text="Nền hộp tối sau chữ (che luôn chữ cũ)", variable=self.box_var, command=self._redraw).grid(row=4, column=0, columnspan=3, sticky="w")
        ttk.Spinbox(sub, from_=10, to=100, increment=10, textvariable=self.box_opacity_var, width=5).grid(row=4, column=3, sticky="w")
        for widget in (self.font_var, self.size_var, self.width_var):
            widget.trace_add("write", lambda *_: self.window.after_idle(self._redraw))

        logo = ttk.LabelFrame(right, text="Logo", padding=6)
        logo.grid(row=3, column=0, sticky="ew", pady=(6, 0))
        logo.columnconfigure(1, weight=1)
        ttk.Button(logo, text="Chọn ảnh...", command=self._pick_logo).grid(row=0, column=0, sticky="w")
        ttk.Label(logo, textvariable=self.logo_path_var, foreground="#555").grid(row=0, column=1, sticky="w", padx=6)
        ttk.Button(logo, text="Bỏ logo", command=self._clear_logo).grid(row=0, column=2)
        ttk.Label(logo, text="Độ đậm %").grid(row=1, column=0, sticky="w", pady=(4, 0))
        ttk.Spinbox(logo, from_=10, to=100, increment=10, textvariable=self.logo_opacity_var, width=5).grid(row=1, column=1, sticky="w", pady=(4, 0))

        audio = ttk.LabelFrame(right, text="Âm thanh", padding=6)
        audio.grid(row=4, column=0, sticky="ew", pady=(6, 0))
        ttk.Checkbutton(audio, text="Tắt âm thanh video gốc", variable=self.mute_var).grid(row=0, column=0, columnspan=2, sticky="w")
        ttk.Label(audio, text="Âm lượng gốc %").grid(row=1, column=0, sticky="w")
        ttk.Spinbox(audio, from_=0, to=200, increment=10, textvariable=self.orig_volume_var, width=5).grid(row=1, column=1, sticky="w")
        ttk.Label(audio, text="Âm lượng mới %").grid(row=1, column=2, sticky="w", padx=(10, 0))
        ttk.Spinbox(audio, from_=0, to=300, increment=10, textvariable=self.new_volume_var, width=5).grid(row=1, column=3, sticky="w")
        ttk.Label(audio, text="Độ dài").grid(row=2, column=0, sticky="w", pady=(4, 0))
        ttk.Combobox(audio, textvariable=self.length_var, values=list(LENGTH_LABELS.values()), state="readonly", width=38).grid(row=2, column=1, columnspan=3, sticky="w", pady=(4, 0))

        out = ttk.LabelFrame(right, text="Xuất", padding=6)
        out.grid(row=5, column=0, sticky="ew", pady=(6, 0))
        out.columnconfigure(1, weight=1)
        ttk.Label(out, text="Thư mục").grid(row=0, column=0, sticky="w")
        ttk.Entry(out, textvariable=self.output_dir_var).grid(row=0, column=1, sticky="ew", padx=4)
        ttk.Button(out, text="Chọn...", command=self._pick_output_dir).grid(row=0, column=2)
        ttk.Label(out, text="(trống = thư mục 'rendered' cạnh video)", foreground="#555").grid(row=1, column=1, columnspan=2, sticky="w", padx=4)
        ttk.Label(out, text="Bộ mã hoá").grid(row=2, column=0, sticky="w", pady=(4, 0))
        ttk.Combobox(out, textvariable=self.encoder_var, values=list(ENCODER_LABELS.values()), state="readonly", width=22).grid(row=2, column=1, sticky="w", padx=4, pady=(4, 0))
        quality = ttk.Frame(out)
        quality.grid(row=3, column=0, columnspan=3, sticky="w", pady=(4, 0))
        ttk.Label(quality, text="Chất lượng (CRF, nhỏ = nét hơn)").pack(side="left")
        ttk.Spinbox(quality, from_=14, to=32, textvariable=self.quality_var, width=5).pack(side="left", padx=4)

        # Under the preview, where it is always on screen.
        run = ttk.Frame(left)
        run.grid(row=3, column=0, sticky="ew", pady=(8, 0))
        self.render_button = ttk.Button(run, text="Render tất cả", command=self._start_render)
        self.render_button.pack(side="left")
        self.render_one_button = ttk.Button(run, text="Render video đang chọn", command=lambda: self._start_render(only_selected=True))
        self.render_one_button.pack(side="left", padx=4)
        self.stop_button = ttk.Button(run, text="Dừng", command=self._stop, state="disabled")
        self.stop_button.pack(side="left")
        ttk.Button(run, text="Mở thư mục", command=self._open_output).pack(side="left", padx=4)
        self.progress = ttk.Progressbar(left, mode="determinate", maximum=100)
        self.progress.grid(row=4, column=0, sticky="ew", pady=(6, 0))
        ttk.Label(left, textvariable=self.status_var, wraplength=780, justify="left").grid(row=5, column=0, sticky="w", pady=(4, 0))
        self._paint_color_buttons()

    # ---------- settings ----------
    def _load_settings(self) -> None:
        data = self.settings.load()
        self.layout = Layout.from_dict(data.get("layout"))
        self._layout_to_vars()
        self.output_dir_var.set(data.get("output_dir", ""))
        self.encoder_var.set(ENCODER_LABELS.get(data.get("encoder", ENCODER_AUTO), ENCODER_LABELS[ENCODER_AUTO]))
        self.quality_var.set(int(data.get("quality", 20)))

    def _save_settings(self) -> None:
        self._vars_to_layout()
        self.settings.save({
            "layout": self.layout.to_dict(),
            "output_dir": self.output_dir_var.get().strip(),
            "encoder": _label_value(ENCODER_LABELS, self.encoder_var.get(), ENCODER_AUTO),
            "quality": self._int(self.quality_var, 20),
        })

    def _layout_to_vars(self) -> None:
        layout, sub = self.layout, self.layout.subtitle
        self.cover_var.set(COVER_LABELS.get(layout.cover, COVER_LABELS[COVER_BLUR]))
        self.strength_var.set(int(layout.strength))
        self.sub_enabled_var.set(sub.enabled)
        self.font_var.set(sub.font)
        self.size_var.set(round(sub.size * 100, 1))
        self.width_var.set(int(round(sub.max_width * 100)))
        self.outline_var.set(int(round(sub.outline * 100)))
        self.bold_var.set(sub.bold)
        self.box_var.set(sub.box)
        self.box_opacity_var.set(int(sub.box_opacity))
        self.logo_opacity_var.set(int(layout.logo.opacity))
        self.logo_path_var.set(Path(layout.logo.path).name if layout.logo.path else "(chưa có)")
        self.mute_var.set(layout.mute_original)
        self.orig_volume_var.set(int(layout.original_volume))
        self.new_volume_var.set(int(layout.new_volume))
        self.length_var.set(LENGTH_LABELS.get(layout.length, LENGTH_LABELS[LENGTH_VIDEO]))

    @staticmethod
    def _int(var: tk.Variable, default: int) -> int:
        try:
            return int(float(var.get()))
        except (tk.TclError, ValueError):
            return default

    @staticmethod
    def _float(var: tk.Variable, default: float) -> float:
        try:
            return float(var.get())
        except (tk.TclError, ValueError):
            return default

    def _vars_to_layout(self) -> None:
        layout, sub = self.layout, self.layout.subtitle
        layout.cover = _label_value(COVER_LABELS, self.cover_var.get(), COVER_BLUR)
        layout.strength = max(2, self._int(self.strength_var, 20))
        sub.enabled = self.sub_enabled_var.get()
        sub.font = self.font_var.get().strip() or "Arial"
        sub.size = min(0.2, max(0.01, self._float(self.size_var, 5.5) / 100))
        sub.max_width = min(1.0, max(0.3, self._int(self.width_var, 90) / 100))
        sub.outline = max(0.0, self._int(self.outline_var, 12) / 100)
        sub.bold = self.bold_var.get()
        sub.box = self.box_var.get()
        sub.box_opacity = min(100, max(0, self._int(self.box_opacity_var, 70)))
        layout.logo.opacity = min(100, max(0, self._int(self.logo_opacity_var, 100)))
        layout.mute_original = self.mute_var.get()
        layout.original_volume = max(0, self._int(self.orig_volume_var, 100))
        layout.new_volume = max(0, self._int(self.new_volume_var, 100))
        layout.length = _label_value(LENGTH_LABELS, self.length_var.get(), LENGTH_VIDEO)

    # ---------- files ----------
    def _add_files(self) -> None:
        paths = filedialog.askopenfilenames(title="Chọn video, audio mới, SRT", filetypes=ALL_TYPES)
        if not paths:
            return
        files = [Path(p) for p in paths]
        videos = [p for p in files if p.suffix.lower() in VIDEO_EXTS]
        others = [p for p in files if p.suffix.lower() in AUDIO_EXTS | SRT_EXTS]
        known = {row.video for row in self.rows.values()}
        first_new = None
        for video in sorted(videos):
            if video in known:
                continue
            iid = f"r{self.next_id}"
            self.next_id += 1
            self.rows[iid] = Row(video)
            self.tree.insert("", "end", iid=iid)
            first_new = first_new or iid
        unmatched: list[Path] = []
        for path in others:
            iid = self._match(path)
            if iid is None:
                unmatched.append(path)
                continue
            setattr(self.rows[iid], "audio" if path.suffix.lower() in AUDIO_EXTS else "srt", path)
        # One video and loose files: they belong to it whatever their names.
        target = self._selected_ids()[:1] or ([next(iter(self.rows))] if len(self.rows) == 1 else [])
        for path in list(unmatched):
            if target:
                setattr(self.rows[target[0]], "audio" if path.suffix.lower() in AUDIO_EXTS else "srt", path)
                unmatched.remove(path)
        for iid in self.rows:
            self._refresh_row(iid)
        if first_new and not self.tree.selection():
            self.tree.selection_set(first_new)
        elif self.tree.selection():
            self._on_row_select()
        if unmatched:
            self.status_var.set("Không ghép được theo tên: " + ", ".join(p.name for p in unmatched) + ". Chọn dòng rồi bấm Gán audio / Gán SRT.")

    def _match(self, path: Path) -> str | None:
        """Row whose video name is the longest prefix of this file's name (ep01 ↔ ep01.vi.srt)."""
        key = _key(path)
        best, best_len = None, -1
        for iid, row in self.rows.items():
            video_key = _key(row.video)
            if key == video_key or (key.startswith(video_key) and key[len(video_key):len(video_key) + 1] in "._- "):
                if len(video_key) > best_len:
                    best, best_len = iid, len(video_key)
        return best

    def _assign(self, kind: str) -> None:
        ids = self._selected_ids()
        if not ids:
            messagebox.showinfo("Chưa chọn video", "Chọn một dòng video trong danh sách trước.")
            return
        types = (("Audio", " ".join(f"*{e}" for e in sorted(AUDIO_EXTS))), ("All files", "*.*")) if kind == "audio" else (("SRT", "*.srt"), ("All files", "*.*"))
        path = filedialog.askopenfilename(title="Chọn audio mới" if kind == "audio" else "Chọn SRT", filetypes=types)
        if not path:
            return
        for iid in ids:
            setattr(self.rows[iid], kind, Path(path))
            self._refresh_row(iid)
        self._on_row_select()

    def _remove_rows(self) -> None:
        if self.worker and self.worker.is_alive():
            return
        for iid in self._selected_ids():
            self.rows.pop(iid, None)
            self.tree.delete(iid)

    def _selected_ids(self) -> list[str]:
        return [iid for iid in self.tree.selection() if iid in self.rows]

    def _refresh_row(self, iid: str) -> None:
        row = self.rows[iid]
        self.tree.item(iid, values=(row.video.name, row.audio.name if row.audio else "—", row.srt.name if row.srt else "—", row.status))

    def _on_row_select(self) -> None:
        ids = self._selected_ids()
        if not ids:
            return
        row = self.rows[ids[0]]
        if row.video != self.current_video:
            try:
                info = probe_media(row.video)
            except Exception as exc:  # noqa: BLE001
                self.status_var.set(f"Không đọc được video: {exc}")
                return
            self.current_video = row.video
            self.video_size = (info.width or 1280, info.height or 720)
            self.duration = info.duration
            self.time_scale.configure(to=max(1.0, info.duration))
            if self.time_var.get() > info.duration:
                self.time_var.set(min(5.0, info.duration / 2))
            elif self.time_var.get() == 0:
                self.time_var.set(min(5.0, info.duration / 2))
            self._on_seek_move("")
            self._load_frame()
        self.cues = []
        if row.srt and row.srt.is_file():
            try:
                self.cues = read_srt(row.srt)[0]
            except Exception:  # noqa: BLE001
                self.cues = []
        self._redraw()

    def _pick_logo(self) -> None:
        path = filedialog.askopenfilename(title="Chọn logo (PNG nền trong suốt là đẹp nhất)", filetypes=IMAGE_TYPES)
        if path:
            self.layout.logo.path = path
            self.logo_path_var.set(Path(path).name)
            self._redraw()

    def _clear_logo(self) -> None:
        self.layout.logo.path = ""
        self.logo_path_var.set("(chưa có)")
        self._redraw()

    def _pick_output_dir(self) -> None:
        path = filedialog.askdirectory(title="Thư mục lưu video")
        if path:
            self.output_dir_var.set(path)

    def _pick_color(self, attr: str) -> None:
        current = getattr(self.layout.subtitle, attr)
        _rgb, value = colorchooser.askcolor(color=current, title="Chọn màu")
        if value:
            setattr(self.layout.subtitle, attr, value.upper())
            self._paint_color_buttons()
            self._redraw()

    def _paint_color_buttons(self) -> None:
        sub = self.layout.subtitle
        for button, value in ((self.color_button, sub.color), (self.outline_button, sub.outline_color)):
            dark = sum(int(value.lstrip("#")[i:i + 2], 16) for i in (0, 2, 4)) < 380
            button.configure(background=value, foreground="white" if dark else "black", activebackground=value)

    def _open_output(self) -> None:
        import os

        folder = self.output_dir_var.get().strip()
        if not folder and self.current_video:
            folder = str(self.current_video.parent / "rendered")
        if folder and Path(folder).is_dir():
            os.startfile(folder)  # type: ignore[attr-defined]

    # ---------- preview frame ----------
    def _on_seek_move(self, _value: str) -> None:
        seconds = self.time_var.get()
        self.time_label_var.set(f"{int(seconds // 60)}:{int(seconds % 60):02d}")
        self._redraw()

    def _load_frame(self) -> None:
        if self.current_video is None:
            return
        self.preview_token += 1
        token, video, seconds = self.preview_token, self.current_video, self.time_var.get()
        target = self.tmp / f"frame_{token}.png"

        def work() -> None:
            try:
                grab_frame(video, seconds, target)
                self.events.put(("frame", (token, target, False)))
            except Exception as exc:  # noqa: BLE001
                self.events.put(("status", f"Không lấy được khung hình: {exc}"))

        threading.Thread(target=work, daemon=True).start()

    def _real_preview(self) -> None:
        ids = self._selected_ids()
        if not ids:
            messagebox.showinfo("Chưa chọn video", "Chọn một dòng video trong danh sách trước.")
            return
        self._vars_to_layout()
        row = self.rows[ids[0]]
        self.preview_token += 1
        token, seconds = self.preview_token, self.time_var.get()
        target = self.tmp / f"real_{token}.png"
        layout = Layout.from_dict(self.layout.to_dict())
        self.status_var.set("Đang render 1 khung hình...")

        def work() -> None:
            try:
                render_preview(RenderJob(row.video, target, None, row.srt), layout, seconds, target)
                self.events.put(("frame", (token, target, True)))
                self.events.put(("status", "Đây là khung hình thật sau khi render. Kéo thanh thời gian hoặc bấm 'Về khung gốc' để chỉnh tiếp."))
            except Exception as exc:  # noqa: BLE001
                self.events.put(("status", f"Lỗi xem trước: {exc}"))

        threading.Thread(target=work, daemon=True).start()

    # ---------- canvas ----------
    def _fit(self) -> tuple[float, float, float]:
        cw, ch = max(10, self.canvas.winfo_width()), max(10, self.canvas.winfo_height())
        # The options column can make the canvas taller than the window: fit the visible part
        # and keep the frame at the top so it never ends up below the screen.
        visible = max(120, self.window.winfo_height() - 230)
        vw, vh = self.video_size
        scale = min(cw / vw, min(ch, visible) / vh)
        return (cw - vw * scale) / 2, 0.0, scale

    def _to_canvas(self, fx: float, fy: float) -> tuple[float, float]:
        ox, oy, scale = self.view
        return ox + fx * self.video_size[0] * scale, oy + fy * self.video_size[1] * scale

    def _to_frac(self, cx: float, cy: float) -> tuple[float, float]:
        ox, oy, scale = self.view
        return (cx - ox) / (self.video_size[0] * scale), (cy - oy) / (self.video_size[1] * scale)

    def _logo_image(self) -> Image.Image | None:
        path = self.layout.logo.path
        if not path or not Path(path).is_file():
            return None
        if self.logo_cache is None or self.logo_cache[0] != path:
            try:
                with Image.open(path) as image:
                    self.logo_cache = (path, image.convert("RGBA"))
            except Exception:  # noqa: BLE001
                return None
        return self.logo_cache[1]

    def _logo_rect(self) -> tuple[float, float, float, float] | None:
        """Logo rectangle as fractions (x, y, w, h)."""
        image = self._logo_image()
        if image is None:
            return None
        logo = self.layout.logo
        vw, vh = self.video_size
        h = logo.w * vw * image.height / max(1, image.width) / vh
        return logo.x, logo.y, logo.w, h

    def _redraw(self) -> None:
        canvas = self.canvas
        canvas.delete("all")
        self.view = self._fit()
        ox, oy, scale = self.view
        vw, vh = self.video_size
        if self.frame_image is not None:
            size = (max(1, int(vw * scale)), max(1, int(vh * scale)))
            self.frame_photo = ImageTk.PhotoImage(self.frame_image.resize(size, Image.BILINEAR))
            canvas.create_image(ox, oy, image=self.frame_photo, anchor="nw")
        else:
            canvas.create_rectangle(ox, oy, ox + vw * scale, oy + vh * scale, fill="#333", outline="")
            canvas.create_text(ox + vw * scale / 2, oy + vh * scale / 2, fill="#bbb", text="Thêm video rồi chọn một dòng để xem khung hình")
        if self.showing_real:
            return

        # Cover boxes.
        for index, box in enumerate(self.layout.boxes):
            x1, y1 = self._to_canvas(box.x, box.y)
            x2, y2 = self._to_canvas(box.x + box.w, box.y + box.h)
            selected = index == self.selected
            color = "#ff4d4d" if selected else "#ffb020"
            canvas.create_rectangle(x1, y1, x2, y2, outline=color, width=2, fill="#888", stipple="gray25")
            canvas.create_rectangle(x2 - HANDLE, y2 - HANDLE, x2, y2, fill=color, outline="")
            canvas.create_text(x1 + 4, y1 + 2, anchor="nw", text=f"che {index + 1}", fill=color, font=("Segoe UI", 8, "bold"))

        # Subtitle sample.
        self._vars_to_layout()
        sub = self.layout.subtitle
        text = SAMPLE_SUB
        now = self.time_var.get()
        for cue in self.cues:
            if cue.start <= now <= cue.end:
                text = cue.text.replace("\r", "")
                break
        else:
            if self.cues:
                text = self.cues[0].text
        cx, bottom = self._to_canvas(0.5, sub.bottom)
        pixel = max(6, int(round(sub.size * vh * scale / 1.15)))
        try:
            fnt = tkfont.Font(family=sub.font, size=-pixel, weight="bold" if sub.bold else "normal")
        except tk.TclError:
            fnt = tkfont.Font(size=-pixel)
        wrap = sub.max_width * vw * scale
        if sub.enabled:
            item = canvas.create_text(cx, bottom, anchor="s", text=text, fill=sub.color, font=fnt, width=wrap, justify="center")
            x1, y1, x2, y2 = canvas.bbox(item)
            if sub.box:
                rect = canvas.create_rectangle(x1 - 4, y1 - 2, x2 + 4, y2 + 2, fill="#000", outline="", stipple="gray75")
                canvas.tag_lower(rect, item)
            else:
                shadow = canvas.create_text(cx + 1, bottom + 1, anchor="s", text=text, fill=sub.outline_color, font=fnt, width=wrap, justify="center")
                canvas.tag_lower(shadow, item)
        else:
            x1, y1, x2, y2 = cx - 60, bottom - 20, cx + 60, bottom
        left = cx - wrap / 2
        self.sub_bbox = (left, min(y1, bottom - 16) - 2, left + wrap, bottom + 2)
        canvas.create_rectangle(*self.sub_bbox, outline="#4da3ff", dash=(4, 3))
        # Grip above the band: always drags the subtitle, even when a cover box lies on it.
        grip = canvas.create_text(left + 6, self.sub_bbox[1] - 3, anchor="sw", fill="white", font=("Segoe UI", 9, "bold"),
                                  text="⇕ kéo phụ đề" if sub.enabled else "⇕ phụ đề (đang tắt)")
        gx1, gy1, gx2, gy2 = canvas.bbox(grip)
        self.sub_grip = (gx1 - 5, gy1 - 2, gx2 + 5, gy2 + 1)
        canvas.tag_lower(canvas.create_rectangle(*self.sub_grip, fill="#2b7de9", outline=""), grip)

        # Logo.
        rect = self._logo_rect()
        image = self._logo_image()
        if rect and image is not None:
            x1, y1 = self._to_canvas(rect[0], rect[1])
            x2, y2 = self._to_canvas(rect[0] + rect[2], rect[1] + rect[3])
            size = (max(1, int(x2 - x1)), max(1, int(y2 - y1)))
            logo = image.resize(size, Image.LANCZOS)
            if self.layout.logo.opacity < 100:
                alpha = logo.getchannel("A").point(lambda a: a * self.layout.logo.opacity // 100)
                logo.putalpha(alpha)
            self.logo_photo = ImageTk.PhotoImage(logo)
            canvas.create_image(x1, y1, image=self.logo_photo, anchor="nw")
            canvas.create_rectangle(x1, y1, x2, y2, outline="#3ddc84", dash=(3, 2))
            canvas.create_rectangle(x2 - HANDLE, y2 - HANDLE, x2, y2, fill="#3ddc84", outline="")

    def _hit(self, x: float, y: float) -> tuple[str, int | None, bool]:
        """What is under the mouse: (kind, index, on_resize_corner)."""
        gx1, gy1, gx2, gy2 = self.sub_grip
        if gx1 <= x <= gx2 and gy1 <= y <= gy2:
            return "sub", None, False
        rect = self._logo_rect()
        if rect:
            x1, y1 = self._to_canvas(rect[0], rect[1])
            x2, y2 = self._to_canvas(rect[0] + rect[2], rect[1] + rect[3])
            if x2 - HANDLE - 3 <= x <= x2 + 3 and y2 - HANDLE - 3 <= y <= y2 + 3:
                return "logo", None, True
            if x1 <= x <= x2 and y1 <= y <= y2:
                return "logo", None, False
        for index in range(len(self.layout.boxes) - 1, -1, -1):
            box = self.layout.boxes[index]
            x1, y1 = self._to_canvas(box.x, box.y)
            x2, y2 = self._to_canvas(box.x + box.w, box.y + box.h)
            if x2 - HANDLE - 3 <= x <= x2 + 3 and y2 - HANDLE - 3 <= y <= y2 + 3:
                return "box", index, True
            if x1 <= x <= x2 and y1 <= y <= y2:
                return "box", index, False
        sx1, sy1, sx2, sy2 = self.sub_bbox
        if sx1 <= x <= sx2 and sy1 <= y <= sy2:
            return "sub", None, False
        return "none", None, False

    def _on_press(self, event: tk.Event) -> None:
        if self.showing_real:
            self.showing_real = False
            self._load_frame()
        kind, index, corner = self._hit(event.x, event.y)
        fx, fy = self._to_frac(event.x, event.y)
        if kind == "none":
            if not (0 <= fx <= 1 and 0 <= fy <= 1):
                return
            self.layout.boxes.append(Box(fx, fy, 0.005, 0.005))
            self.selected = len(self.layout.boxes) - 1
            self.drag = {"kind": "new", "index": self.selected, "start": (fx, fy)}
        else:
            if kind == "box":
                self.selected = index
            self.drag = {"kind": kind, "index": index, "corner": corner, "last": (fx, fy)}
        self._redraw()

    def _on_motion(self, event: tk.Event) -> None:
        if not self.drag:
            return
        fx, fy = self._to_frac(event.x, event.y)
        fx, fy = min(1.0, max(0.0, fx)), min(1.0, max(0.0, fy))
        kind = self.drag["kind"]
        if kind == "new":
            sx, sy = self.drag["start"]
            self.layout.boxes[self.drag["index"]] = Box(min(sx, fx), min(sy, fy), abs(fx - sx), abs(fy - sy)).clamp()
        else:
            lx, ly = self.drag["last"]
            dx, dy = fx - lx, fy - ly
            self.drag["last"] = (fx, fy)
            if kind == "box":
                box = self.layout.boxes[self.drag["index"]]
                if self.drag["corner"]:
                    box = Box(box.x, box.y, box.w + dx, box.h + dy)
                else:
                    box = Box(box.x + dx, box.y + dy, box.w, box.h)
                self.layout.boxes[self.drag["index"]] = box.clamp()
            elif kind == "logo":
                logo = self.layout.logo
                if self.drag["corner"]:
                    logo.w = min(1.0, max(0.02, logo.w + dx))
                else:
                    logo.x = min(1.0 - logo.w, max(0.0, logo.x + dx))
                    logo.y = min(0.98, max(0.0, logo.y + dy))
            elif kind == "sub":
                self.layout.subtitle.bottom = min(1.0, max(0.05, self.layout.subtitle.bottom + dy))
        self._redraw()

    def _on_release(self, _event: tk.Event) -> None:
        if self.drag and self.drag["kind"] == "new":
            box = self.layout.boxes[self.drag["index"]]
            if box.w * self.video_size[0] < 8 or box.h * self.video_size[1] < 8:
                # A click, not a drag: no box.
                self.layout.boxes.pop(self.drag["index"])
                self.selected = None
        self.drag = None
        self._redraw()

    def _on_right_click(self, event: tk.Event) -> None:
        kind, index, _corner = self._hit(event.x, event.y)
        if kind == "box" and index is not None:
            self.layout.boxes.pop(index)
            self.selected = None
            self._redraw()

    def _on_delete_key(self, event: tk.Event) -> None:
        if isinstance(event.widget, (tk.Entry, ttk.Entry, ttk.Spinbox, ttk.Combobox)):
            return
        self._delete_selected()

    def _add_box(self) -> None:
        self.layout.boxes.append(Box(0.3, 0.8, 0.4, 0.1))
        self.selected = len(self.layout.boxes) - 1
        self._redraw()

    def _delete_selected(self) -> None:
        if self.selected is not None and self.selected < len(self.layout.boxes):
            self.layout.boxes.pop(self.selected)
        self.selected = None
        self._redraw()

    def _clear_boxes(self) -> None:
        self.layout.boxes.clear()
        self.selected = None
        self._redraw()

    # ---------- render ----------
    def _output_for(self, row: Row) -> Path:
        folder = self.output_dir_var.get().strip()
        base = Path(folder) if folder else row.video.parent / "rendered"
        return base / f"{row.video.stem}{OUTPUT_SUFFIX}.mp4"

    def _start_render(self, only_selected: bool = False) -> None:
        if self.worker and self.worker.is_alive():
            return
        try:
            ensure_ffmpeg()
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("Thiếu FFmpeg", str(exc))
            return
        ids = self._selected_ids() if only_selected else list(self.rows)
        if not ids:
            messagebox.showinfo("Chưa có video", "Thêm video (và chọn dòng nếu render video đang chọn).")
            return
        self._vars_to_layout()
        self._save_settings()
        layout = Layout.from_dict(self.layout.to_dict())
        missing_audio = [self.rows[i].video.name for i in ids if self.rows[i].audio is None]
        if layout.mute_original and missing_audio and not messagebox.askyesno(
            "Chưa có audio mới",
            "Các video sau chưa gán audio mới, sẽ ra video không có tiếng:\n" + "\n".join(missing_audio[:10]) + "\n\nVẫn render?",
        ):
            return
        jobs = [(iid, RenderJob(self.rows[iid].video, self._output_for(self.rows[iid]), self.rows[iid].audio, self.rows[iid].srt)) for iid in ids]
        choice = _label_value(ENCODER_LABELS, self.encoder_var.get(), ENCODER_AUTO)
        quality = min(35, max(12, self._int(self.quality_var, 20)))
        self.cancel_event.clear()
        self.render_button.configure(state="disabled")
        self.render_one_button.configure(state="disabled")
        self.stop_button.configure(state="normal")
        self.progress.configure(value=0)
        self.worker = threading.Thread(target=self._render_worker, args=(jobs, layout, choice, quality), daemon=True)
        self.worker.start()

    def _render_worker(self, jobs: list[tuple[str, RenderJob]], layout: Layout, choice: str, quality: int) -> None:
        if choice == ENCODER_AUTO:
            self.events.put(("status", "Đang dò bộ mã hoá GPU..."))
        encoder = resolve_encoder(choice)
        done = failed = 0
        for position, (iid, job) in enumerate(jobs):
            if self.cancel_event.is_set():
                break
            self.events.put(("row", (iid, "Đang render 0%")))
            started = time.monotonic()

            def progress(value: float, iid: str = iid, position: int = position) -> None:
                self.events.put(("row", (iid, f"Đang render {int(value * 100)}%")))
                self.events.put(("progress", (position + value) / len(jobs) * 100))

            try:
                try:
                    render(job, layout, encoder=encoder, quality=quality, on_progress=progress, cancel=self.cancel_event)
                except RuntimeError:
                    if encoder == ENCODER_X264 or self.cancel_event.is_set():
                        raise
                    # GPU encoder refused this video (size, driver...): CPU always works.
                    self.events.put(("status", f"{encoder} lỗi với {job.video.name}, chuyển sang CPU (x264)..."))
                    encoder = ENCODER_X264
                    render(job, layout, encoder=encoder, quality=quality, on_progress=progress, cancel=self.cancel_event)
                done += 1
                self.events.put(("row", (iid, f"Xong ({int(time.monotonic() - started)}s)")))
                self.events.put(("status", f"Xong {job.output.name} → {job.output.parent}"))
            except Exception as exc:  # noqa: BLE001
                if self.cancel_event.is_set():
                    self.events.put(("row", (iid, "Đã dừng")))
                    break
                failed += 1
                self.events.put(("row", (iid, "Lỗi")))
                self.events.put(("status", f"Lỗi {job.video.name}: {exc}"))
                traceback.print_exc()
        summary = f"Xong {done}/{len(jobs)} video (bộ mã hoá: {encoder})."
        if failed:
            summary += f" {failed} video lỗi (xem trạng thái)."
        if self.cancel_event.is_set():
            summary = f"Đã dừng. Xong {done}/{len(jobs)} video."
        self.events.put(("done", summary))

    def _stop(self) -> None:
        self.cancel_event.set()
        self.status_var.set("Đang dừng...")

    # ---------- events ----------
    def _flush_events(self) -> None:
        if self.closed:
            return
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "frame":
                    token, path, real = payload
                    if token == self.preview_token:
                        with Image.open(path) as image:
                            self.frame_image = image.convert("RGB")
                        self.video_size = self.frame_image.size
                        self.showing_real = real
                        self._redraw()
                elif kind == "status":
                    self.status_var.set(payload)
                elif kind == "row":
                    iid, status = payload
                    if iid in self.rows:
                        self.rows[iid].status = status
                        self._refresh_row(iid)
                elif kind == "progress":
                    self.progress.configure(value=payload)
                elif kind == "done":
                    self.status_var.set(payload)
                    self.progress.configure(value=100)
                    self.render_button.configure(state="normal")
                    self.render_one_button.configure(state="normal")
                    self.stop_button.configure(state="disabled")
        except queue.Empty:
            pass
        self.window.after(100, self._flush_events)

    def _on_close(self) -> None:
        if self.worker and self.worker.is_alive():
            if not messagebox.askyesno("Đang render", "Đang render. Dừng và đóng?"):
                return
            self.cancel_event.set()
        try:
            self._save_settings()
        except Exception:  # noqa: BLE001
            pass
        self.closed = True
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)
        self.window.destroy()


def main() -> None:
    root = tk.Tk()
    QuickRenderWindow(root)
    # Warm the GPU check while the user sets things up, so the first render starts at once.
    threading.Thread(target=available_encoders, daemon=True).start()
    root.mainloop()
