from __future__ import annotations

import itertools
import json
import os
import queue
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import tkinter as tk
from tkinter import filedialog, messagebox, scrolledtext, ttk

from .api_keys import KeyPicker
from .voices import VoicePicker, ensure_voices
from .ui_fit import scroll_body
from .gemini_audio import transcribe_media
from .gemini_client import GeminiJsonClient
from .long_video import (
    FIT_BLUR,
    FIT_CROP,
    FITS,
    FRAME_LANDSCAPE,
    FRAMES,
    ORDER_AUTO,
    ORDERS,
    LongScript,
    RenderOptions,
    SourceVideo,
    build_timeline,
    clean_stale_parts,
    concat_parts,
    estimate_speech,
    generate_script,
    group_videos,
    narration_cues,
    parse_script,
    protected_ranges,
    remap_cues,
    render_part,
)
from .media_utils import ensure_ffmpeg, probe_media
from .models import Cue
from .settings import DEFAULT_MODELS, FLASH_MODELS, SettingsStore
from .silence_trim import (
    DEFAULT_KEEP_GAP_MS,
    DEFAULT_MIN_SILENCE_MS,
    DEFAULT_NOISE_DB,
    LAYOUT_ORIGINAL,
    MusicOptions,
    TrimOptions,
    analyze,
    no_cut_plan,
    render_trimmed,
)
from .srt_utils import read_srt, write_srt
from .ttsforfree_srt import (
    DEFAULT_BLOCK_SPEED,
    DEFAULT_ENDPOINT,
    DEFAULT_MAX_SPEECH_RATE,
    DEFAULT_MIN_SPEECH_RATE,
    MAX_SPEECH_RATE,
    MIN_SPEECH_RATE,
    TtsForFreeSrtClient,
    clamp_speech_rates,
)
from .upload_dialog import items_from_meta, open_upload_dialog, read_meta_json
from .video_metadata import LANGUAGE_AUTO, LANGUAGES, generate_video_metadata
from .voiceover import MixOptions, mix_voiceover, srt_fingerprint


PACKAGE_ROOT = Path(__file__).resolve().parents[1]
SETTINGS_PATH = PACKAGE_ROOT / "gemini_long_video.settings.json"
META_SETTINGS_PATH = PACKAGE_ROOT / "gemini_video_meta.settings.json"
EDITOR_SETTINGS_PATH = PACKAGE_ROOT / "gemini_ai_full_video_editor.settings.json"
VOICEOVER_SETTINGS_PATH = PACKAGE_ROOT / "gemini_srt_voiceover.settings.json"
TTS_TOOL_SETTINGS_PATH = PACKAGE_ROOT / "gemini_ttsforfree_video_tool.settings.json"
MODELS = FLASH_MODELS + tuple(model for model in DEFAULT_MODELS if model not in FLASH_MODELS)
VIDEO_TYPES = (
    ("Video", "*.mp4 *.mov *.mkv *.avi *.webm *.m4v *.flv"),
    ("All files", "*.*"),
)
MUSIC_TYPES = (
    ("Audio", "*.mp3 *.wav *.m4a *.aac *.flac *.ogg"),
    ("All files", "*.*"),
)
MAX_VOICE_HISTORY = 20
PARALLEL_PARTS = 3
# Shorts / videos made side by side: script, TTS For Free voice and title run in parallel;
# at most RENDER_SLOTS ffmpeg renders at once so the machine stays usable.
DEFAULT_PARALLEL_JOBS = 3
MAX_PARALLEL_JOBS = 6
RENDER_SLOTS = 2
SCRIPT_FILE = "script.json"
STEP_GROUP = "group"
STEP_SCRIPT = "script"
STEP_RENDER = "render"


def clock(seconds: float) -> str:
    minutes, secs = divmod(int(round(seconds)), 60)
    return f"{minutes}:{secs:02d}"


def safe_name(text: str, limit: int = 60) -> str:
    cleaned = "".join("_" if ch in '<>:"/\\|?*' else ch for ch in text)
    return " ".join(cleaned.split())[:limit].strip(" .") or "video"


@dataclass
class VideoItem:
    path: Path
    duration: float
    has_audio: bool
    srt_path: Path | None = None
    srt_status: str = "-"


@dataclass
class Project:
    """One group of source videos -> one script -> one long video."""

    name: str
    topic: str
    videos: list[Path]
    file_name: str
    script_text: str = ""
    status: str = "Chưa có kịch bản"
    output: Path | None = None
    meta_text: str = ""
    # Shorts only: (video, start, end) ranges the script may use; empty = whole videos.
    focus: list[tuple[Path, float, float]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "topic": self.topic,
            "videos": [str(path) for path in self.videos],
            "file_name": self.file_name,
            "script_text": self.script_text,
            "status": self.status,
            "output": str(self.output) if self.output else "",
            "meta_text": self.meta_text,
            "focus": [[str(path), start, end] for path, start, end in self.focus],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Project":
        return cls(
            name=str(data.get("name", "")),
            topic=str(data.get("topic", "")),
            videos=[Path(str(path)) for path in data.get("videos", [])],
            file_name=str(data.get("file_name", "")) or "video_dai",
            script_text=str(data.get("script_text", "")),
            status=str(data.get("status", "")) or "Chưa có kịch bản",
            output=Path(str(data["output"])) if data.get("output") else None,
            meta_text=str(data.get("meta_text", "")),
            focus=[
                (Path(str(item[0])), float(item[1]), float(item[2]))
                for item in data.get("focus", []) or []
                if isinstance(item, list) and len(item) == 3
            ],
        )


class _JobCancel:
    """Stop flag of one job run in parallel: set by Stop (the whole run) or by the job's own
    failure (e.g. a failed encode stops its other encodes, not the other jobs)."""

    def __init__(self, parent: threading.Event):
        self.parent = parent
        self.own = threading.Event()

    def is_set(self) -> bool:
        return self.parent.is_set() or self.own.is_set()

    def set(self) -> None:
        self.own.set()

    def wait(self, timeout: float | None = None) -> bool:
        end = None if timeout is None else time.monotonic() + timeout
        while not self.is_set():
            left = 0.2 if end is None else min(0.2, end - time.monotonic())
            if left <= 0:
                return False
            self.parent.wait(left)
        return True


@dataclass
class Job:
    """Snapshot of a project handed to the worker thread."""

    pid: str
    name: str
    topic: str
    videos: list[Path]
    file_name: str
    script_text: str = ""
    sources: list[SourceVideo] = field(default_factory=list)
    focus: list[tuple[Path, float, float]] = field(default_factory=list)


class LongVideoWindow:
    """Shorts + SRTs -> Gemini groups them by topic -> one script per group -> TTS -> long videos.

    The class attributes below are the mode: ShortVideoWindow reuses the whole window for
    long video -> rewritten shorts and only overrides them plus step 1 and the script call.
    """

    SETTINGS_FILE = SETTINGS_PATH
    TITLE = "Ghép nhiều video thành video dài (chia nhóm → kịch bản → TTS)"
    DEFAULT_NAME = "video_dai"
    DEFAULT_FRAME = FRAME_LANDSCAPE
    # The length spinbox value times this = minutes.
    LENGTH_TO_MINUTES = 1.0
    LENGTH_SPIN = {"from_": 1, "to": 120, "increment": 1}
    DEFAULT_LENGTH = "8"
    SHOW_ORDER = True
    T = {
        "item": "nhóm",
        "step1": "1. Gemini chia nhóm",
        "length": "Mỗi video dài (phút)",
        "count": "Số nhóm (0 = Gemini tự quyết)",
        "step1_prompt": "Prompt chia nhóm (cách gom: theo chủ đề, sản phẩm, series, cảm xúc...)",
        "script_prompt": "Prompt viết kịch bản (giọng văn, mở bài, CTA... dùng cho mọi nhóm)",
        "projects": "Nhóm → mỗi nhóm 1 video dài",
        "project_col": "Video dài",
        "videos_label": "Video (V1, V4...)",
        "new_project": "Nhóm mới từ video đang chọn",
        "hint": "Thêm video → 1. Chia nhóm → xem/sửa nhóm → 2. Viết kịch bản → 3. Tạo giọng + dựng video.",
        "step1_done": "Đã chia {count} nhóm. Xem/sửa nhóm rồi bấm 2. Viết kịch bản.",
    }

    def __init__(self, window: tk.Tk | tk.Toplevel):
        self.window = window
        self.window.title(self.TITLE)
        self.window.geometry("1320x1000")
        self.window.minsize(1080, 840)
        self.events: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.cancel_event = threading.Event()
        self.worker: threading.Thread | None = None
        self.closed = False
        self.items: dict[str, VideoItem] = {}
        self.projects: dict[str, Project] = {}
        self.current_pid: str | None = None
        self._pid_counter = itertools.count(1)
        self.settings = SettingsStore(self.SETTINGS_FILE)
        self._summary_job: str | None = None

        # Gemini
        self.gemini_key_var = tk.StringVar()
        self.remember_gemini_var = tk.BooleanVar(value=False)
        self.script_model_var = tk.StringVar(value=MODELS[0])
        self.srt_model_var = tk.StringVar(value=MODELS[0])
        self.language_var = tk.StringVar(value=LANGUAGE_AUTO)
        self.minutes_var = tk.StringVar(value=self.DEFAULT_LENGTH)
        self.groups_var = tk.StringVar(value="0")
        self.order_var = tk.StringVar(value=ORDER_AUTO)
        self.auto_srt_var = tk.BooleanVar(value=True)
        self.srt_dir_var = tk.StringVar()
        self.meta_var = tk.BooleanVar(value=True)
        self.parallel_var = tk.StringVar(value=str(DEFAULT_PARALLEL_JOBS))
        # Per worker thread: the job's stop flag and id (progress of parallel jobs).
        self._local = threading.local()
        self._progress_lock = threading.Lock()
        self._progress_parts: dict[str, float] = {}
        self._progress_total = 1
        self._render_slots = threading.Semaphore(RENDER_SLOTS)
        # TTS For Free
        self.tts_key_var = tk.StringVar()
        self.remember_tts_var = tk.BooleanVar(value=False)
        self.endpoint_var = tk.StringVar(value=DEFAULT_ENDPOINT)
        self.voice_var = tk.StringVar()
        self.voice_history: list[str] = []
        self.min_rate_var = tk.StringVar(value=f"{DEFAULT_MIN_SPEECH_RATE:.2f}")
        self.max_rate_var = tk.StringVar(value=f"{DEFAULT_MAX_SPEECH_RATE:.2f}")
        self.reuse_var = tk.BooleanVar(value=True)
        # Render
        self.name_var = tk.StringVar(value=self.DEFAULT_NAME)
        self.output_dir_var = tk.StringVar()
        self.frame_var = tk.StringVar(value=FRAMES[self.DEFAULT_FRAME][0])
        self.fit_var = tk.StringVar(value=FITS[FIT_BLUR])
        self.bed_volume_var = tk.StringVar(value="0")
        self.voice_volume_var = tk.StringVar(value="100")
        self.duck_var = tk.BooleanVar(value=True)
        self.trim_var = tk.BooleanVar(value=True)
        self.keep_gap_var = tk.StringVar(value=str(DEFAULT_KEEP_GAP_MS + 100))
        self.min_silence_var = tk.StringVar(value=str(DEFAULT_MIN_SILENCE_MS))
        self.noise_var = tk.StringVar(value=f"{DEFAULT_NOISE_DB:g}")
        self.music_var = tk.BooleanVar(value=False)
        self.music_path_var = tk.StringVar()
        self.music_volume_var = tk.StringVar(value="12")
        self.music_duck_var = tk.BooleanVar(value=True)
        # Selected group
        self.group_name_var = tk.StringVar()
        self.group_topic_var = tk.StringVar()
        self.group_videos_var = tk.StringVar()

        self.summary_var = tk.StringVar(value="Chưa có kịch bản.")
        self.status_var = tk.StringVar(
            value=self.T["hint"]
        )

        self._build_ui()
        self._load_settings()
        self.window.protocol("WM_DELETE_WINDOW", self._on_close)
        self.window.after(120, self._flush_events)

    # ---------- UI ----------
    def _build_ui(self) -> None:
        main = ttk.Frame(scroll_body(self.window), padding=10)
        main.pack(fill="both", expand=True)
        main.columnconfigure(0, weight=1)
        main.rowconfigure(3, weight=1)

        self._build_gemini(main)
        self._build_tts(main)
        self._build_render(main)

        panes = ttk.PanedWindow(main, orient="horizontal")
        panes.grid(row=3, column=0, sticky="nsew")
        panes.add(self._build_sources(panes), weight=2)
        panes.add(self._build_projects(panes), weight=3)

        actions = ttk.Frame(main)
        actions.grid(row=4, column=0, sticky="ew", pady=(6, 0))
        self.group_button = ttk.Button(
            actions, text=self.T["step1"], command=lambda: self._launch((STEP_GROUP,))
        )
        self.group_button.pack(side="left")
        self.script_button = ttk.Button(
            actions, text="2. Viết kịch bản", command=lambda: self._launch((STEP_SCRIPT,))
        )
        self.script_button.pack(side="left", padx=(6, 0))
        self.render_button = ttk.Button(
            actions, text="3. Tạo giọng + dựng video", command=lambda: self._launch((STEP_RENDER,))
        )
        self.render_button.pack(side="left", padx=(6, 0))
        self.all_button = ttk.Button(
            actions, text="Chạy hết 3 bước", command=lambda: self._launch((STEP_GROUP, STEP_SCRIPT, STEP_RENDER))
        )
        self.all_button.pack(side="left", padx=(6, 0))
        self.stop_button = ttk.Button(actions, text="Dừng", command=self._stop, state="disabled")
        self.stop_button.pack(side="left", padx=(6, 0))
        ttk.Label(actions, text="(bước 2, 3: không chọn nhóm nào = chạy tất cả nhóm)").pack(side="left", padx=(10, 0))
        self.progress = ttk.Progressbar(actions, mode="determinate", maximum=100, length=200)
        self.progress.pack(side="right")
        ttk.Label(main, textvariable=self.status_var).grid(row=5, column=0, sticky="w", pady=(6, 0))

    def _build_gemini(self, main: ttk.Frame) -> None:
        box = ttk.LabelFrame(main, text="Gemini (chia nhóm + viết kịch bản)", padding=6)
        box.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        box.columnconfigure(1, weight=1)
        ttk.Label(box, text="API key").grid(row=0, column=0, sticky="w", padx=(0, 8))
        KeyPicker(box, self.gemini_key_var).grid(row=0, column=1, sticky="ew")
        ttk.Checkbutton(box, text="Nhớ", variable=self.remember_gemini_var).grid(row=0, column=2, padx=(8, 0))
        row = ttk.Frame(box)
        row.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(6, 0))
        ttk.Label(row, text="Model").pack(side="left")
        ttk.Combobox(row, textvariable=self.script_model_var, values=MODELS, width=22).pack(side="left", padx=(4, 12))
        ttk.Label(row, text="Ngôn ngữ").pack(side="left")
        ttk.Combobox(row, textvariable=self.language_var, values=LANGUAGES, width=24).pack(side="left", padx=(4, 12))
        ttk.Label(row, text=self.T["length"]).pack(side="left")
        ttk.Spinbox(row, textvariable=self.minutes_var, width=5, **self.LENGTH_SPIN).pack(
            side="left", padx=(4, 12)
        )
        ttk.Label(row, text=self.T["count"]).pack(side="left")
        ttk.Spinbox(row, textvariable=self.groups_var, from_=0, to=50, increment=1, width=4).pack(
            side="left", padx=(4, 12)
        )
        if self.SHOW_ORDER:
            ttk.Label(row, text="Thứ tự trong nhóm").pack(side="left")
            ttk.Combobox(row, textvariable=self.order_var, values=ORDERS, state="readonly", width=34).pack(
                side="left", padx=(4, 0)
            )
        row2 = ttk.Frame(box)
        row2.grid(row=2, column=0, columnspan=3, sticky="ew", pady=(6, 0))
        ttk.Checkbutton(row2, text="Video thiếu SRT thì Gemini lấy SRT, model", variable=self.auto_srt_var).pack(
            side="left"
        )
        ttk.Combobox(row2, textvariable=self.srt_model_var, values=MODELS, width=22).pack(side="left", padx=(4, 12))
        ttk.Label(row2, text="Thư mục SRT (nếu không nằm cạnh video)").pack(side="left")
        ttk.Entry(row2, textvariable=self.srt_dir_var).pack(side="left", fill="x", expand=True, padx=(4, 0))
        ttk.Button(row2, text="Chọn...", command=self._choose_srt_dir).pack(side="left", padx=(6, 0))
        ttk.Checkbutton(row2, text="Tạo title/desc/thumbnail", variable=self.meta_var).pack(
            side="left", padx=(12, 0)
        )
        ttk.Label(row2, text="Chạy song song").pack(side="left", padx=(12, 4))
        ttk.Spinbox(row2, from_=1, to=MAX_PARALLEL_JOBS, textvariable=self.parallel_var, width=3).pack(side="left")

    def _build_tts(self, main: ttk.Frame) -> None:
        box = ttk.LabelFrame(main, text="TTS For Free (giọng đọc mới)", padding=6)
        box.grid(row=1, column=0, sticky="ew", pady=(0, 6))
        box.columnconfigure(1, weight=1)
        box.columnconfigure(4, weight=1)
        ttk.Label(box, text="API key").grid(row=0, column=0, sticky="w", padx=(0, 8))
        ttk.Entry(box, textvariable=self.tts_key_var, show="*").grid(row=0, column=1, sticky="ew")
        ttk.Checkbutton(box, text="Nhớ", variable=self.remember_tts_var).grid(row=0, column=2, padx=(8, 16))
        ttk.Label(box, text="Endpoint").grid(row=0, column=3, sticky="e", padx=(0, 8))
        ttk.Entry(box, textvariable=self.endpoint_var).grid(row=0, column=4, sticky="ew")
        ttk.Label(box, text="Giọng (voice)").grid(row=1, column=0, sticky="w", pady=(6, 0))
        self.voice_picker = VoicePicker(box, self.voice_var)
        self.voice_picker.grid(row=1, column=1, columnspan=2, sticky="ew", pady=(6, 0))
        rates = ttk.Frame(box)
        rates.grid(row=1, column=3, columnspan=2, sticky="w", padx=(8, 0), pady=(6, 0))
        ttk.Label(rates, text="Tốc độ tự khớp").pack(side="left")
        spin = dict(from_=MIN_SPEECH_RATE, to=MAX_SPEECH_RATE, increment=0.05, width=5, format="%.2f")
        ttk.Spinbox(rates, textvariable=self.min_rate_var, **spin).pack(side="left", padx=4)
        ttk.Label(rates, text="đến").pack(side="left")
        ttk.Spinbox(rates, textvariable=self.max_rate_var, **spin).pack(side="left", padx=4)
        ttk.Checkbutton(
            rates, text="Dùng lại giọng đã tạo nếu kịch bản không đổi", variable=self.reuse_var
        ).pack(side="left", padx=(12, 0))
        ttk.Label(
            box,
            text="Chọn giọng theo ngôn ngữ/ghi chú; thêm giọng mới hoặc ghi chú cho giọng cũ trong 'Quản lý giọng...' (dùng chung mọi tool).",
        ).grid(row=2, column=0, columnspan=5, sticky="w", pady=(4, 0))

    def _build_render(self, main: ttk.Frame) -> None:
        box = ttk.LabelFrame(main, text="Dựng video", padding=6)
        box.grid(row=2, column=0, sticky="ew", pady=(0, 6))
        out = ttk.Frame(box)
        out.pack(fill="x")
        ttk.Label(out, text="Tên file (tiền tố)").pack(side="left")
        ttk.Entry(out, textvariable=self.name_var, width=24).pack(side="left", padx=(4, 12))
        ttk.Label(out, text="Thư mục xuất").pack(side="left")
        ttk.Entry(out, textvariable=self.output_dir_var).pack(side="left", fill="x", expand=True, padx=(4, 0))
        ttk.Button(out, text="Chọn...", command=self._choose_output_dir).pack(side="left", padx=(6, 0))

        frame = ttk.Frame(box)
        frame.pack(fill="x", pady=(4, 0))
        ttk.Label(frame, text="Khung").pack(side="left")
        ttk.Combobox(
            frame, textvariable=self.frame_var, values=[label for label, _ in FRAMES.values()],
            state="readonly", width=36,
        ).pack(side="left", padx=(4, 12))
        ttk.Label(frame, text="Video khác khung").pack(side="left")
        ttk.Combobox(frame, textvariable=self.fit_var, values=list(FITS.values()), state="readonly", width=26).pack(
            side="left", padx=(4, 12)
        )
        ttk.Label(frame, text="Âm gốc dưới lời dẫn %").pack(side="left")
        ttk.Spinbox(frame, textvariable=self.bed_volume_var, from_=0, to=100, increment=5, width=5).pack(
            side="left", padx=(4, 12)
        )
        ttk.Label(frame, text="Giọng mới %").pack(side="left")
        ttk.Spinbox(frame, textvariable=self.voice_volume_var, from_=0, to=300, increment=10, width=5).pack(
            side="left", padx=(4, 12)
        )
        ttk.Checkbutton(frame, text="Hạ âm gốc khi có lời dẫn", variable=self.duck_var).pack(side="left")

        trim = ttk.Frame(box)
        trim.pack(fill="x", pady=(4, 0))
        ttk.Checkbutton(trim, text="Cắt khoảng lặng thừa", variable=self.trim_var).pack(side="left")
        ttk.Label(trim, text="Giữ lại (ms)").pack(side="left", padx=(12, 4))
        ttk.Spinbox(trim, textvariable=self.keep_gap_var, from_=0, to=2000, increment=50, width=6).pack(side="left")
        ttk.Label(trim, text="Chỉ cắt khi lặng dài hơn (ms)").pack(side="left", padx=(12, 4))
        ttk.Spinbox(trim, textvariable=self.min_silence_var, from_=100, to=10000, increment=50, width=6).pack(
            side="left"
        )
        ttk.Label(trim, text="Ngưỡng (dB)").pack(side="left", padx=(12, 4))
        ttk.Spinbox(trim, textvariable=self.noise_var, from_=-80, to=-10, increment=5, width=5).pack(side="left")
        ttk.Separator(trim, orient="vertical").pack(side="left", fill="y", padx=12)
        ttk.Checkbutton(trim, text="Nhạc nền", variable=self.music_var).pack(side="left")
        ttk.Entry(trim, textvariable=self.music_path_var, width=30).pack(side="left", fill="x", expand=True, padx=(4, 0))
        ttk.Button(trim, text="Chọn...", command=self._choose_music).pack(side="left", padx=(6, 0))
        ttk.Label(trim, text="%").pack(side="left", padx=(8, 4))
        ttk.Spinbox(trim, textvariable=self.music_volume_var, from_=0, to=200, increment=5, width=5).pack(side="left")
        ttk.Checkbutton(trim, text="Hạ khi có tiếng", variable=self.music_duck_var).pack(side="left", padx=(8, 0))

    def _build_sources(self, parent: ttk.PanedWindow) -> ttk.Frame:
        frame = ttk.LabelFrame(parent, text="Video nguồn (SRT cùng tên tự nạp)", padding=6)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)
        self.tree = ttk.Treeview(
            frame, columns=("key", "video", "duration", "srt"), show="headings", selectmode="extended"
        )
        for column, title, width in (
            ("key", "#", 40),
            ("video", "Video", 250),
            ("duration", "Dài", 55),
            ("srt", "SRT", 130),
        ):
            self.tree.heading(column, text=title)
            self.tree.column(column, width=width, stretch=column == "video")
        self.tree.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(frame, orient="vertical", command=self.tree.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=scroll.set)
        bar = ttk.Frame(frame)
        bar.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        ttk.Button(bar, text="Thêm video...", command=self._add_videos).pack(side="left")
        ttk.Button(bar, text="Lên", width=5, command=lambda: self._move(-1)).pack(side="left", padx=(6, 0))
        ttk.Button(bar, text="Xuống", width=6, command=lambda: self._move(1)).pack(side="left", padx=(4, 0))
        ttk.Button(bar, text="Xóa đã chọn", command=self._remove_selected).pack(side="left", padx=(6, 0))
        ttk.Button(bar, text="Xóa hết", command=self._clear).pack(side="left", padx=(6, 0))
        ttk.Button(bar, text="Nạp lại SRT", command=self._reload_srts).pack(side="left", padx=(6, 0))
        self.fetch_srt_button = ttk.Button(bar, text="Gemini lấy SRT thiếu", command=self._fetch_srts)
        self.fetch_srt_button.pack(side="left", padx=(6, 0))
        group_box = ttk.LabelFrame(
            frame, text=self.T["step1_prompt"], padding=4
        )
        group_box.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        self.group_prompt_text = scrolledtext.ScrolledText(group_box, wrap="word", height=3)
        self.group_prompt_text.pack(fill="x")
        script_box = ttk.LabelFrame(
            frame, text=self.T["script_prompt"], padding=4
        )
        script_box.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        self.extra_text = scrolledtext.ScrolledText(script_box, wrap="word", height=4)
        self.extra_text.pack(fill="x")
        return frame

    def _build_projects(self, parent: ttk.PanedWindow) -> ttk.Frame:
        frame = ttk.Frame(parent)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(3, weight=1)

        groups = ttk.LabelFrame(frame, text=self.T["projects"], padding=6)
        groups.grid(row=0, column=0, sticky="nsew")
        groups.columnconfigure(0, weight=1)
        self.project_tree = ttk.Treeview(
            groups, columns=("name", "videos", "length", "status"), show="headings", selectmode="extended", height=6
        )
        for column, title, width in (
            ("name", self.T["project_col"], 230),
            ("videos", "Video nguồn", 130),
            ("length", "Ước tính", 70),
            ("status", "Trạng thái", 230),
        ):
            self.project_tree.heading(column, text=title)
            self.project_tree.column(column, width=width, stretch=column in {"name", "status"})
        self.project_tree.grid(row=0, column=0, sticky="nsew")
        pscroll = ttk.Scrollbar(groups, orient="vertical", command=self.project_tree.yview)
        pscroll.grid(row=0, column=1, sticky="ns")
        self.project_tree.configure(yscrollcommand=pscroll.set)
        self.project_tree.bind("<<TreeviewSelect>>", self._on_project_select)
        self.project_tree.bind("<Double-1>", self._open_output)
        bar = ttk.Frame(groups)
        bar.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        ttk.Button(bar, text=self.T["new_project"], command=self._new_group_from_selection).pack(side="left")
        ttk.Button(bar, text="Xóa nhóm", command=self._remove_projects).pack(side="left", padx=(6, 0))
        ttk.Button(bar, text="Mở kịch bản...", command=self._open_script).pack(side="left", padx=(6, 0))
        ttk.Button(bar, text="Mở video đã xuất", command=self._open_output).pack(side="left", padx=(6, 0))
        ttk.Button(bar, text="Upload YouTube...", command=self._upload).pack(side="left", padx=(12, 0))

        detail = ttk.Frame(frame, padding=(0, 6, 0, 0))
        detail.grid(row=1, column=0, sticky="ew")
        detail.columnconfigure(1, weight=1)
        ttk.Label(detail, text="Tên nhóm").grid(row=0, column=0, sticky="w", padx=(0, 6))
        ttk.Entry(detail, textvariable=self.group_name_var).grid(row=0, column=1, sticky="ew")
        ttk.Label(detail, text="Chủ đề").grid(row=1, column=0, sticky="w", padx=(0, 6), pady=(4, 0))
        ttk.Entry(detail, textvariable=self.group_topic_var).grid(row=1, column=1, sticky="ew", pady=(4, 0))
        ttk.Label(detail, text=self.T["videos_label"]).grid(row=2, column=0, sticky="w", padx=(0, 6), pady=(4, 0))
        ttk.Entry(detail, textvariable=self.group_videos_var).grid(row=2, column=1, sticky="ew", pady=(4, 0))
        ttk.Button(detail, text="Lưu nhóm", command=self._apply_group).grid(
            row=0, column=2, rowspan=3, sticky="ns", padx=(6, 0)
        )

        bar2 = ttk.Frame(frame)
        bar2.grid(row=2, column=0, sticky="ew", pady=(6, 0))
        ttk.Button(bar2, text="Lưu kịch bản ra file...", command=self._save_script_as).pack(side="left")
        ttk.Button(bar2, text="Copy lời dẫn", command=self._copy_narration).pack(side="left", padx=(6, 0))
        ttk.Label(bar2, textvariable=self.summary_var).pack(side="left", padx=(12, 0))

        tabs = ttk.Notebook(frame)
        tabs.grid(row=3, column=0, sticky="nsew", pady=(4, 0))
        script_tab = ttk.Frame(tabs, padding=4)
        script_tab.columnconfigure(0, weight=1)
        script_tab.rowconfigure(0, weight=1)
        self.script_text = scrolledtext.ScrolledText(script_tab, wrap="word", undo=True)
        self.script_text.grid(row=0, column=0, sticky="nsew")
        self.script_text.bind("<KeyRelease>", lambda _e: self._on_script_edit())
        self.script_text.bind("<FocusOut>", lambda _e: self._commit_script())
        ttk.Label(
            script_tab,
            text="Sửa trực tiếp: file/video, start/end (giây), narration; keep_original=true = giữ tiếng gốc.",
        ).grid(row=1, column=0, sticky="w", pady=(4, 0))
        tabs.add(script_tab, text="Kịch bản (JSON)")
        meta_tab = ttk.Frame(tabs, padding=4)
        meta_tab.columnconfigure(0, weight=1)
        meta_tab.rowconfigure(0, weight=1)
        self.meta_text = scrolledtext.ScrolledText(meta_tab, wrap="word")
        self.meta_text.grid(row=0, column=0, sticky="nsew")
        ttk.Button(meta_tab, text="Copy", command=lambda: self._copy(self._text(self.meta_text))).grid(
            row=1, column=0, sticky="w", pady=(4, 0)
        )
        tabs.add(meta_tab, text="Title / Description / Thumbnail")
        return frame

    @staticmethod
    def _text(widget: scrolledtext.ScrolledText) -> str:
        return widget.get("1.0", "end-1c").strip()

    @staticmethod
    def _set_text(widget: scrolledtext.ScrolledText, value: str) -> None:
        widget.delete("1.0", "end")
        widget.insert("1.0", value)

    def _copy(self, value: str) -> None:
        if not value.strip():
            return
        self.window.clipboard_clear()
        self.window.clipboard_append(value.strip())
        self.window.update()
        self.status_var.set("Đã copy.")

    # ---------- settings ----------
    def _load_settings(self) -> None:
        data = self.settings.load()
        meta = SettingsStore(META_SETTINGS_PATH).load()
        editor = SettingsStore(EDITOR_SETTINGS_PATH).load()
        voiceover = SettingsStore(VOICEOVER_SETTINGS_PATH).load()
        tts_tool = SettingsStore(TTS_TOOL_SETTINGS_PATH).load()

        self.remember_gemini_var.set(bool(data.get("remember_gemini_key", False)))
        self.gemini_key_var.set(
            (str(data.get("gemini_key", "")) if self.remember_gemini_var.get() else "")
            or str(meta.get("api_key", "")).strip()
            or os.environ.get("GEMINI_API_KEY", "").strip()
            or str(editor.get("api_key", "")).strip()
        )
        self.remember_tts_var.set(bool(data.get("remember_tts_key", False)))
        self.tts_key_var.set(
            (str(data.get("tts_key", "")) if self.remember_tts_var.get() else "")
            or str(voiceover.get("api_key", "")).strip()
            or str(tts_tool.get("tts_api_key", "")).strip()
            or os.environ.get("TTSFORFREE_API_KEY", "").strip()
        )
        self.endpoint_var.set(
            str(data.get("endpoint", ""))
            or str(voiceover.get("endpoint", ""))
            or str(tts_tool.get("tts_endpoint", ""))
            or DEFAULT_ENDPOINT
        )
        # Every voice used in any tool, most recent of this tool first.
        voices: list[str] = [str(v) for v in data.get("voice_history", []) if isinstance(v, str)]
        voices += [str(voiceover.get("voice", "")), str(tts_tool.get("voice", ""))]
        for job in tts_tool.get("video_jobs", []) or []:
            if isinstance(job, dict):
                voices.append(str(job.get("voice", "")))
        self.voice_history = list(dict.fromkeys(v.strip() for v in voices if v.strip()))[:MAX_VOICE_HISTORY]
        # Voices used before the shared list existed join it (without a note yet).
        ensure_voices(self.voice_history)
        self.voice_picker.reload()
        self.voice_var.set(str(data.get("voice", "")) or (self.voice_history[0] if self.voice_history else ""))

        for key, var in (
            ("script_model", self.script_model_var),
            ("srt_model", self.srt_model_var),
            ("language", self.language_var),
            ("minutes", self.minutes_var),
            ("groups", self.groups_var),
            ("order", self.order_var),
            ("srt_dir", self.srt_dir_var),
            ("min_rate", self.min_rate_var),
            ("max_rate", self.max_rate_var),
            ("name", self.name_var),
            ("output_dir", self.output_dir_var),
            ("bed_volume", self.bed_volume_var),
            ("voice_volume", self.voice_volume_var),
            ("keep_gap_ms", self.keep_gap_var),
            ("min_silence_ms", self.min_silence_var),
            ("noise_db", self.noise_var),
            ("music_path", self.music_path_var),
            ("music_volume", self.music_volume_var),
            ("parallel_jobs", self.parallel_var),
        ):
            value = data.get(key)
            if value not in (None, ""):
                var.set(str(value))
        for key, var in (
            ("auto_srt", self.auto_srt_var),
            ("meta", self.meta_var),
            ("reuse", self.reuse_var),
            ("duck", self.duck_var),
            ("trim", self.trim_var),
            ("music", self.music_var),
            ("music_duck", self.music_duck_var),
        ):
            if key in data:
                var.set(bool(data[key]))
        self.frame_var.set(FRAMES.get(str(data.get("frame", "")), FRAMES[self.DEFAULT_FRAME])[0])
        self.fit_var.set(FITS.get(str(data.get("fit", "")), FITS[FIT_BLUR]))
        self.group_prompt_text.insert("1.0", str(data.get("group_prompt", "")))
        self.extra_text.insert("1.0", str(data.get("extra", "")))

        # Restore the last session: videos, groups and scripts.
        for raw in data.get("videos", []) or []:
            if isinstance(raw, dict) and raw.get("path"):
                known = (float(raw.get("duration") or 0), bool(raw.get("has_audio", True)))
                self._add_video(Path(str(raw["path"])), known)
        self._renumber()
        for raw in data.get("projects", []) or []:
            if isinstance(raw, dict):
                self._insert_project(Project.from_dict(raw))

    def _save_settings(self) -> None:
        self._commit_script()
        voice = self.voice_var.get().strip()
        if voice:
            self.voice_history = [voice] + [v for v in self.voice_history if v != voice]
            self.voice_history = self.voice_history[:MAX_VOICE_HISTORY]
        remember_gemini = self.remember_gemini_var.get()
        remember_tts = self.remember_tts_var.get()
        self.settings.save(
            {
                "script_model": self.script_model_var.get().strip(),
                "srt_model": self.srt_model_var.get().strip(),
                "language": self.language_var.get().strip(),
                "minutes": self.minutes_var.get().strip(),
                "groups": self.groups_var.get().strip(),
                "order": self.order_var.get(),
                "auto_srt": self.auto_srt_var.get(),
                "srt_dir": self.srt_dir_var.get().strip(),
                "meta": self.meta_var.get(),
                "parallel_jobs": self._parallel_jobs(),
                "endpoint": self.endpoint_var.get().strip(),
                "voice": voice,
                "voice_history": self.voice_history,
                "min_rate": self.min_rate_var.get().strip(),
                "max_rate": self.max_rate_var.get().strip(),
                "reuse": self.reuse_var.get(),
                "name": self.name_var.get().strip(),
                "output_dir": self.output_dir_var.get().strip(),
                "frame": self._frame_key(),
                "fit": self._fit_key(),
                "bed_volume": self.bed_volume_var.get().strip(),
                "voice_volume": self.voice_volume_var.get().strip(),
                "duck": self.duck_var.get(),
                "trim": self.trim_var.get(),
                "keep_gap_ms": self.keep_gap_var.get().strip(),
                "min_silence_ms": self.min_silence_var.get().strip(),
                "noise_db": self.noise_var.get().strip(),
                "music": self.music_var.get(),
                "music_path": self.music_path_var.get().strip(),
                "music_volume": self.music_volume_var.get().strip(),
                "music_duck": self.music_duck_var.get(),
                "group_prompt": self._text(self.group_prompt_text),
                "extra": self._text(self.extra_text),
                "videos": [
                    {"path": str(item.path), "duration": item.duration, "has_audio": item.has_audio}
                    for item in (self.items[iid] for iid in self.tree.get_children())
                ],
                "projects": [self.projects[pid].to_dict() for pid in self.project_tree.get_children()],
                "remember_gemini_key": remember_gemini,
                "gemini_key": self.gemini_key_var.get().strip() if remember_gemini else "",
                "remember_tts_key": remember_tts,
                "tts_key": self.tts_key_var.get().strip() if remember_tts else "",
            }
        )

    def _frame_key(self) -> str:
        return next((key for key, (label, _) in FRAMES.items() if label == self.frame_var.get()), self.DEFAULT_FRAME)

    def _fit_key(self) -> str:
        return next((key for key, label in FITS.items() if label == self.fit_var.get()), FIT_BLUR)

    # ---------- pickers ----------
    def _choose_srt_dir(self) -> None:
        path = filedialog.askdirectory(parent=self.window, title="Thư mục chứa file SRT")
        if path:
            self.srt_dir_var.set(path)
            self._reload_srts()

    def _choose_output_dir(self) -> None:
        path = filedialog.askdirectory(parent=self.window, title="Thư mục lưu video dài")
        if path:
            self.output_dir_var.set(path)

    def _choose_music(self) -> None:
        path = filedialog.askopenfilename(parent=self.window, title="Chọn nhạc nền", filetypes=MUSIC_TYPES)
        if path:
            self.music_path_var.set(path)
            self.music_var.set(True)

    # ---------- source list ----------
    def _srt_candidates(self, video: Path) -> list[Path]:
        folders = [video.parent]
        srt_dir = self.srt_dir_var.get().strip()
        if srt_dir:
            folders.insert(0, Path(srt_dir))
        # Where the "Video → SRT + Title/Desc" tool saves its SRTs.
        meta_dir = str(SettingsStore(META_SETTINGS_PATH).load().get("output_dir", "")).strip()
        if meta_dir:
            folders.append(Path(meta_dir))
        return [folder / f"{video.stem}.srt" for folder in folders]

    def _find_srt(self, item: VideoItem) -> None:
        item.srt_path = next((path for path in self._srt_candidates(item.path) if path.is_file()), None)
        if item.srt_path is None:
            item.srt_status = "Thiếu SRT"
            return
        try:
            cues, _, _ = read_srt(item.srt_path)
        except OSError:
            cues = []
        item.srt_status = f"{len(cues)} cue" if cues else "SRT lỗi/rỗng"

    def _add_video(self, path: Path, known: tuple[float, bool] | None = None) -> str | None:
        """Returns an error message, or None when added (or already in the list).
        `known` = (duration, has_audio) saved last session, so no ffprobe is needed."""
        path = path.resolve()
        iid = str(path)
        if iid in self.items:
            return None
        if not path.is_file():
            return f"{path.name}: không tìm thấy file"
        if known and known[0] > 0:
            duration, has_audio = known
        else:
            try:
                info = probe_media(path)
            except Exception as exc:
                return f"{path.name}: {exc}"
            if info.duration <= 0 or not info.width:
                return f"{path.name}: không đọc được hình/độ dài"
            duration, has_audio = info.duration, info.has_audio
        item = VideoItem(path=path, duration=duration, has_audio=has_audio)
        self._find_srt(item)
        self.items[iid] = item
        self.tree.insert("", "end", iid=iid)
        return None

    def _add_videos(self) -> None:
        paths = filedialog.askopenfilenames(parent=self.window, title="Chọn video ngắn", filetypes=VIDEO_TYPES)
        errors = [error for raw in paths if (error := self._add_video(Path(raw)))]
        self._renumber()
        if errors:
            messagebox.showwarning("Bỏ qua một số file", "\n".join(errors), parent=self.window)

    def _keys(self) -> dict[Path, str]:
        return {self.items[iid].path: f"V{n}" for n, iid in enumerate(self.tree.get_children(), start=1)}

    def _renumber(self) -> None:
        for position, iid in enumerate(self.tree.get_children(), start=1):
            item = self.items[iid]
            self.tree.item(iid, values=(f"V{position}", item.path.name, clock(item.duration), item.srt_status))
        self._commit_script()
        # Group rows show the keys, which follow the list order.
        for pid in self.project_tree.get_children():
            self._refresh_project(pid)
        if self.current_pid:
            self._load_project(self.current_pid)

    def _busy(self) -> bool:
        if self.worker and self.worker.is_alive():
            messagebox.showinfo("Đang chạy", "Dừng trước khi sửa danh sách.", parent=self.window)
            return True
        return False

    def _move(self, delta: int) -> None:
        if self._busy():
            return
        children = list(self.tree.get_children())
        for iid in sorted(self.tree.selection(), key=children.index, reverse=delta > 0):
            target = self.tree.index(iid) + delta
            if 0 <= target < len(children):
                self.tree.move(iid, "", target)
        self._renumber()

    def _remove_selected(self) -> None:
        if self._busy():
            return
        for iid in self.tree.selection():
            self.items.pop(iid, None)
            self.tree.delete(iid)
        self._renumber()

    def _clear(self) -> None:
        if self._busy():
            return
        self.items.clear()
        self.tree.delete(*self.tree.get_children())
        self._renumber()

    def _reload_srts(self) -> None:
        """Only looks for .srt files on disk again (instant); Gemini is not called here."""
        for item in self.items.values():
            self._find_srt(item)
        self._renumber()
        missing = sum(1 for item in self.items.values() if item.srt_path is None)
        found = len(self.items) - missing
        self.status_var.set(
            f"Đã nạp lại SRT: {found}/{len(self.items)} video có SRT"
            + (f", {missing} thiếu → bấm 'Gemini lấy SRT thiếu'." if missing else ".")
        )

    def _fetch_srts(self) -> None:
        """Transcribe every video still without an SRT now, without running the other steps."""
        if self._busy():
            return
        self._reload_srts()
        paths = [self.items[iid].path for iid in self.tree.get_children() if self.items[iid].srt_path is None]
        if not paths:
            messagebox.showinfo("Đủ SRT", "Video nào cũng đã có SRT.", parent=self.window)
            return
        try:
            config: dict[str, Any] = {"out_dir": self._out_dir(), **self._gemini_config()}
        except ValueError as exc:
            messagebox.showerror("Chưa chạy được", str(exc), parent=self.window)
            return
        items = {str(self.items[iid].path): self.items[iid] for iid in self.tree.get_children()}
        self.status_var.set(f"Bắt đầu lấy SRT cho {len(paths)} video...")
        self.cancel_event.clear()
        self._set_busy(True)

        def run() -> None:
            try:
                self._ensure_srts(paths, items, config)
                self.events.put(("done", f"Đã lấy SRT xong {len(paths)} video."))
            except InterruptedError:
                self.events.put(("stopped", None))
            except Exception as exc:
                traceback.print_exc()
                self.events.put(("error", str(exc)))

        self.worker = threading.Thread(target=run, daemon=True)
        self.worker.start()

    def _sources(self, paths: list[Path] | None = None, *, with_cues: bool = False) -> list[SourceVideo]:
        """Sources keyed V1, V2... by list position; `paths` picks a group (in its own order)."""
        by_path = {self.items[iid].path: self.items[iid] for iid in self.tree.get_children()}
        keys = self._keys()
        chosen = [path for path in (paths if paths is not None else list(by_path)) if path in by_path]
        sources = []
        for path in chosen:
            item = by_path[path]
            cues = read_srt(item.srt_path)[0] if with_cues and item.srt_path else []
            sources.append(SourceVideo(keys[path], item.path, item.duration, item.has_audio, cues))
        return sources

    # ---------- groups / projects ----------
    def _new_pid(self) -> str:
        return f"p{next(self._pid_counter)}"

    def _insert_project(self, project: Project, pid: str | None = None) -> str:
        pid = pid or self._new_pid()
        self.projects[pid] = project
        self.project_tree.insert("", "end", iid=pid)
        self._refresh_project(pid)
        return pid

    def _project_estimate(self, project: Project) -> str:
        if not project.script_text.strip():
            return "-"
        try:
            script = parse_script(json.loads(project.script_text), self._sources())
        except Exception:
            return "lỗi"
        speech = sum(estimate_speech(seg.narration) for seg in script.segments if not seg.keep_original)
        original = sum(seg.clip_length for seg in script.segments if seg.keep_original)
        return f"~{clock(speech + original)}"

    def _refresh_project(self, pid: str) -> None:
        if not self.project_tree.exists(pid):
            return
        project = self.projects[pid]
        keys = self._keys()
        videos = ", ".join(keys.get(path, "?") for path in project.videos)
        self.project_tree.item(
            pid, values=(project.name, videos, self._project_estimate(project), project.status)
        )

    def _commit_script(self) -> None:
        """Store the editor text into the group it belongs to."""
        if self.current_pid and self.current_pid in self.projects:
            text = self._text(self.script_text)
            project = self.projects[self.current_pid]
            if text != project.script_text.strip():
                project.script_text = text
                self._refresh_project(self.current_pid)

    def _load_project(self, pid: str | None) -> None:
        self.current_pid = pid
        project = self.projects.get(pid) if pid else None
        keys = self._keys()
        self.group_name_var.set(project.name if project else "")
        self.group_topic_var.set(project.topic if project else "")
        self.group_videos_var.set(self._detail_text(project, keys) if project else "")
        self._set_text(self.script_text, project.script_text if project else "")
        self._set_text(self.meta_text, project.meta_text if project else "")
        self._update_summary()

    def _on_project_select(self, _event: object = None) -> None:
        self._commit_script()
        selection = self.project_tree.selection()
        target = selection[0] if selection else None
        if target != self.current_pid:
            self._load_project(target)

    def _on_script_edit(self) -> None:
        if self._summary_job:
            self.window.after_cancel(self._summary_job)
        self._summary_job = self.window.after(400, self._after_edit)

    def _after_edit(self) -> None:
        self._summary_job = None
        self._commit_script()
        self._update_summary()

    def _update_summary(self) -> None:
        raw = self._text(self.script_text)
        if not self.current_pid:
            self.summary_var.set("Chọn một nhóm để xem kịch bản.")
            return
        if not raw:
            self.summary_var.set("Nhóm này chưa có kịch bản (bấm 2. Viết kịch bản).")
            return
        try:
            script = parse_script(json.loads(raw), self._sources())
        except Exception as exc:
            self.summary_var.set(f"Kịch bản lỗi: {exc}")
            return
        estimate = self._project_estimate(self.projects[self.current_pid])
        self.summary_var.set(f"{len(script.segments)} đoạn, {estimate} sau khi cắt lặng")

    def _apply_group(self) -> None:
        if not self.current_pid or self._busy():
            return
        try:
            videos, focus = self._parse_detail(self.group_videos_var.get())
        except ValueError as exc:
            messagebox.showerror("Sai danh sách video", str(exc), parent=self.window)
            return
        project = self.projects[self.current_pid]
        project.name = self.group_name_var.get().strip() or project.name
        project.topic = self.group_topic_var.get().strip()
        if (videos != project.videos or focus != project.focus) and project.script_text:
            project.status = "Đổi nguồn: nên viết lại kịch bản"
        project.videos = videos
        project.focus = focus
        self._refresh_project(self.current_pid)
        self.status_var.set(f"Đã lưu nhóm '{project.name}'.")

    def _detail_text(self, project: Project, keys: dict[Path, str]) -> str:
        return ", ".join(keys.get(path, "?") for path in project.videos)

    def _parse_detail(self, text: str) -> tuple[list[Path], list[tuple[Path, float, float]]]:
        """'V1, V3' -> (videos, no ranges)."""
        by_key = {key.upper(): path for path, key in self._keys().items()}
        tokens = [token.strip().upper() for token in text.replace(";", ",").split(",") if token.strip()]
        unknown = [token for token in tokens if token not in by_key]
        if unknown:
            raise ValueError("Không có video: " + ", ".join(unknown))
        videos = list(dict.fromkeys(by_key[token] for token in tokens))
        if not videos:
            raise ValueError("Nhập ít nhất một video, ví dụ: V1, V3")
        return videos, []

    def _new_group_from_selection(self) -> None:
        if self._busy():
            return
        paths = [self.items[iid].path for iid in self.tree.get_children() if iid in self.tree.selection()]
        if not paths:
            messagebox.showinfo("Chưa chọn video", "Chọn các video bên trái trước.", parent=self.window)
            return
        number = len(self.projects) + 1
        name = f"{self.T['item'].capitalize()} {number}"
        pid = self._insert_project(Project(name, "", paths, self._file_name(number, name)))
        self.project_tree.selection_set(pid)

    def _remove_projects(self) -> None:
        if self._busy():
            return
        selection = self.project_tree.selection()
        if not selection:
            return
        if not messagebox.askyesno("Xóa nhóm", f"Xóa {len(selection)} nhóm (cả kịch bản)?", parent=self.window):
            return
        for pid in selection:
            self.projects.pop(pid, None)
            self.project_tree.delete(pid)
        self.current_pid = None
        self._load_project(None)

    def _file_name(self, number: int, name: str) -> str:
        base = safe_name(self.name_var.get().strip() or self.DEFAULT_NAME, 40)
        return f"{base}_{number:02d}_{safe_name(name, 40)}"

    def _open_script(self) -> None:
        raw = filedialog.askopenfilename(
            parent=self.window, title="Mở kịch bản", filetypes=(("JSON", "*.json"), ("All files", "*.*"))
        )
        if not raw:
            return
        path = Path(raw)
        try:
            text = path.read_text(encoding="utf-8")
            payload = json.loads(text)
        except (OSError, ValueError) as exc:
            messagebox.showerror("Không đọc được", str(exc), parent=self.window)
            return
        # Scripts are saved in <name>_work/script.json.
        file_name = path.parent.name[:-5] if path.parent.name.endswith("_work") else path.stem
        names = {s.get("file") for s in payload.get("segments", []) if isinstance(s, dict)} if isinstance(payload, dict) else set()
        videos = [self.items[iid].path for iid in self.tree.get_children() if self.items[iid].path.name in names]
        title = str(payload.get("title", "")) if isinstance(payload, dict) else ""
        pid = self._insert_project(
            Project(title or file_name, "", videos, file_name, script_text=text.strip(), status="Đã mở kịch bản")
        )
        self.project_tree.selection_set(pid)

    def _save_script_as(self) -> None:
        self._commit_script()
        text = self._text(self.script_text)
        if not text:
            return
        raw = filedialog.asksaveasfilename(
            parent=self.window, title="Lưu kịch bản", defaultextension=".json", filetypes=(("JSON", "*.json"),)
        )
        if raw:
            Path(raw).write_text(text + "\n", encoding="utf-8")
            self.status_var.set(f"Đã lưu {raw}")

    def _copy_narration(self) -> None:
        try:
            script = parse_script(json.loads(self._text(self.script_text)), self._sources())
        except Exception as exc:
            messagebox.showerror("Kịch bản lỗi", str(exc), parent=self.window)
            return
        self._copy(script.narration_text())

    # ---------- config ----------
    def _out_dir(self) -> Path:
        raw = self.output_dir_var.get().strip()
        if raw:
            return Path(raw)
        children = self.tree.get_children()
        if not children:
            raise ValueError("Chọn thư mục xuất hoặc thêm video.")
        return self.items[children[0]].path.parent

    def _gemini_config(self) -> dict[str, Any]:
        key = self.gemini_key_var.get().strip()
        if not key:
            raise ValueError("Nhập Gemini API key.")
        try:
            minutes = float(self.minutes_var.get()) * self.LENGTH_TO_MINUTES
            group_count = int(self.groups_var.get() or 0)
        except ValueError:
            raise ValueError("Số phút và số nhóm phải là số.") from None
        return {
            "gemini_key": key,
            "script_model": self.script_model_var.get().strip() or MODELS[0],
            "srt_model": self.srt_model_var.get().strip() or MODELS[0],
            "language": self.language_var.get().strip() or LANGUAGE_AUTO,
            "minutes": max(0.25, minutes),
            "group_count": max(0, group_count),
            "order": self.order_var.get(),
            "group_prompt": self._text(self.group_prompt_text),
            "extra": self._text(self.extra_text),
            "srt_dir": self.srt_dir_var.get().strip(),
            "auto_srt": self.auto_srt_var.get(),
            "base_name": safe_name(self.name_var.get().strip() or self.DEFAULT_NAME, 40),
        }

    def _render_config(self) -> dict[str, Any]:
        tts_key = self.tts_key_var.get().strip()
        if not tts_key:
            raise ValueError("Nhập TTS For Free API key.")
        voice = self.voice_var.get().strip()
        if not voice:
            raise ValueError("Chọn hoặc dán giọng (voice) của TTS For Free.")
        try:
            min_rate, max_rate = clamp_speech_rates(float(self.min_rate_var.get()), float(self.max_rate_var.get()))
            bed = float(self.bed_volume_var.get()) / 100
            voice_volume = float(self.voice_volume_var.get()) / 100
            keep_gap = float(self.keep_gap_var.get()) / 1000
            min_silence = float(self.min_silence_var.get()) / 1000
            noise_db = float(self.noise_var.get())
            music_volume = float(self.music_volume_var.get()) / 100
        except ValueError:
            raise ValueError("Tốc độ, âm lượng và thông số cắt lặng phải là số.") from None
        if self.trim_var.get() and (keep_gap < 0 or min_silence <= keep_gap):
            raise ValueError("'Chỉ cắt khi lặng dài hơn' phải lớn hơn 'Giữ lại'.")
        music = None
        if self.music_var.get():
            music_path = Path(self.music_path_var.get().strip().strip('"'))
            if not music_path.is_file():
                raise ValueError("Đã tick Nhạc nền nhưng chưa chọn file nhạc (hoặc file không tồn tại).")
            music = MusicOptions(path=music_path, volume=max(0.0, music_volume), duck=self.music_duck_var.get())
        if self.meta_var.get() and not self.gemini_key_var.get().strip():
            raise ValueError("Tạo title/desc cần Gemini API key (hoặc bỏ tick).")
        width, height = FRAMES[self._frame_key()][1]
        return {
            "tts_key": tts_key,
            "endpoint": self.endpoint_var.get().strip(),
            "voice": voice,
            "min_rate": min_rate,
            "max_rate": max_rate,
            "reuse": self.reuse_var.get(),
            "render": RenderOptions(
                width=width, height=height, crop=self._fit_key() == FIT_CROP,
                narration_bed_volume=max(0.0, bed),
            ),
            "mix": MixOptions(original_volume=1.0, voice_volume=max(0.0, voice_volume), duck_original=self.duck_var.get()),
            "trim": (
                # Edges too: nothing but silence before the first / after the last sentence.
                TrimOptions(
                    noise_db=min(-1.0, noise_db), min_silence=min_silence, keep_gap=keep_gap, trim_edges=True
                )
                if self.trim_var.get()
                else None
            ),
            "music": music,
            "meta": self.meta_var.get(),
            "gemini_key": self.gemini_key_var.get().strip(),
            "script_model": self.script_model_var.get().strip() or MODELS[0],
            "language": self.language_var.get().strip() or LANGUAGE_AUTO,
            "extra": self._text(self.extra_text),
        }

    # ---------- running ----------
    def _launch(self, steps: tuple[str, ...]) -> None:
        if self.worker and self.worker.is_alive():
            return
        self._commit_script()
        try:
            if not self.tree.get_children():
                raise ValueError("Thêm video nguồn trước.")
            config: dict[str, Any] = {"out_dir": self._out_dir(), "parallel": self._parallel_jobs()}
            if STEP_GROUP in steps or STEP_SCRIPT in steps:
                config.update(self._gemini_config())
            if STEP_RENDER in steps:
                config.update(self._render_config())
            jobs = self._jobs(steps)
            if STEP_SCRIPT in steps or STEP_GROUP in steps:
                paths = (
                    [self.items[iid].path for iid in self.tree.get_children()]
                    if STEP_GROUP in steps
                    else [path for job in jobs for path in job.videos]
                )
                missing = [p.name for p in dict.fromkeys(paths) if self.items[str(p)].srt_path is None]
                if missing and not self.auto_srt_var.get():
                    raise ValueError("Các video sau chưa có SRT:\n" + "\n".join(missing))
            ensure_ffmpeg()
            self._save_settings()
        except Exception as exc:
            messagebox.showerror("Chưa chạy được", str(exc), parent=self.window)
            return
        items = {str(self.items[iid].path): self.items[iid] for iid in self.tree.get_children()}
        for job in jobs:
            job.sources = self._sources(job.videos)
        all_sources = self._sources()
        self.cancel_event.clear()
        self._set_busy(True)
        self.worker = threading.Thread(
            target=self._run, args=(steps, jobs, items, all_sources, config), daemon=True
        )
        self.worker.start()

    def _jobs(self, steps: tuple[str, ...]) -> list[Job]:
        """Groups to work on: the selected ones, or all (none yet = one group of every video)."""
        if STEP_GROUP in steps:
            return []
        pids = list(self.project_tree.selection()) or list(self.project_tree.get_children())
        if not pids:
            if STEP_RENDER in steps and STEP_SCRIPT not in steps:
                raise ValueError("Chưa có kịch bản. Chạy bước 1 hoặc 2 trước.")
            pids = [self._insert_project(self._default_project())]
        jobs = []
        for pid in pids:
            project = self.projects[pid]
            videos = [path for path in project.videos if str(path) in self.items]
            if not videos:
                raise ValueError(f"Nhóm '{project.name}' không có video nào còn trong danh sách bên trái.")
            if STEP_RENDER in steps and STEP_SCRIPT not in steps and not project.script_text.strip():
                raise ValueError(f"Nhóm '{project.name}' chưa có kịch bản.")
            jobs.append(
                Job(
                    pid, project.name, project.topic, videos, project.file_name, project.script_text,
                    focus=[item for item in project.focus if str(item[0]) in self.items],
                )
            )
        return jobs

    def _default_project(self) -> Project:
        """Step 2 without step 1: every video becomes one long video."""
        paths = [self.items[iid].path for iid in self.tree.get_children()]
        name = self.name_var.get().strip() or self.DEFAULT_NAME
        return Project(name, "", paths, safe_name(name, 60))

    def _run(
        self,
        steps: tuple[str, ...],
        jobs: list[Job],
        items: dict[str, VideoItem],
        all_sources: list[SourceVideo],
        config: dict[str, Any],
    ) -> None:
        failed = 0
        try:
            if STEP_GROUP in steps:
                jobs = self._group(items, all_sources, config)
                if STEP_SCRIPT not in steps:
                    self.events.put(("done", self.T["step1_done"].format(count=len(jobs))))
                    return
            if STEP_SCRIPT in steps:
                # Missing SRTs first, once: parallel jobs must not transcribe the same video twice.
                self._ensure_srts([path for job in jobs for path in job.videos], items, config)
            workers = max(1, min(int(config.get("parallel", 1)), len(jobs)))
            self._progress_parts = {}
            self._progress_total = max(1, len(jobs))
            if workers > 1:
                self._log(f"Chạy song song {workers} {self.T['item']} một lúc ({len(jobs)} {self.T['item']})...")
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [
                    pool.submit(self._run_job, position, len(jobs), job, steps, items, all_sources, config)
                    for position, job in enumerate(jobs, start=1)
                ]
                # Stop: the first InterruptedError comes out here after every job has ended.
                results = [future.result() for future in futures]
            failed = results.count(False)
            item = self.T["item"]
            note = f" {failed} {item} lỗi (xem cột Trạng thái)." if failed else ""
            self.events.put(("done", f"Xong {len(jobs)} {item}.{note}"))
        except InterruptedError:
            self.events.put(("stopped", None))
        except Exception as exc:
            traceback.print_exc()
            self.events.put(("error", str(exc)))

    def _run_job(
        self,
        position: int,
        total: int,
        job: Job,
        steps: tuple[str, ...],
        items: dict[str, VideoItem],
        all_sources: list[SourceVideo],
        config: dict[str, Any],
    ) -> bool:
        """One job in a worker thread. False = failed (the others go on)."""
        if self.cancel_event.is_set():
            raise InterruptedError("Stopped by user.")
        prefix = f"[{position}/{total}] {job.name}: "
        cancel = _JobCancel(self.cancel_event)
        self._local.cancel, self._local.pid = cancel, job.pid
        try:
            if STEP_SCRIPT in steps:
                self._write_script(job, items, config, prefix)
            if STEP_RENDER in steps:
                self._render(job, all_sources, config, prefix)
            return True
        except InterruptedError:
            if self.cancel_event.is_set():
                raise
            # Stopped by its own failure (cancel.own): reported as an error of this job only.
            self.events.put(("project", (job.pid, {"status": "Lỗi: dừng vì một đoạn video lỗi"})))
            return False
        except Exception as exc:
            traceback.print_exc()
            self.events.put(("project", (job.pid, {"status": f"Lỗi: {exc}"})))
            return False
        finally:
            self._job_progress(100)
            self._local.cancel = self._local.pid = None

    def _job_cancel(self) -> Any:
        """Stop flag of the job running in this thread (the window's one outside jobs)."""
        return getattr(self._local, "cancel", None) or self.cancel_event

    def _job_progress(self, value: float) -> None:
        """value 0-100 for the job of this thread; the bar shows the average of all jobs."""
        pid = getattr(self._local, "pid", None)
        if pid is None:
            self.events.put(("progress", value))
            return
        with self._progress_lock:
            self._progress_parts[pid] = value
            overall = sum(self._progress_parts.values()) / self._progress_total
        self.events.put(("progress", overall))

    def _parallel_jobs(self) -> int:
        try:
            return max(1, min(MAX_PARALLEL_JOBS, int(self.parallel_var.get())))
        except (TypeError, ValueError):
            return DEFAULT_PARALLEL_JOBS

    def _log(self, message: str) -> None:
        self.events.put(("status", message))

    def _ensure_srts(self, paths: list[Path], items: dict[str, VideoItem], config: dict[str, Any]) -> None:
        """Transcribe the videos that still have no SRT (only when allowed)."""
        missing = [items[str(path)] for path in dict.fromkeys(paths) if items[str(path)].srt_path is None]
        if not missing:
            return
        client = GeminiJsonClient(config["gemini_key"], config["srt_model"], self._log, self.cancel_event)
        work_dir = config["out_dir"] / "_srt_work"
        for position, item in enumerate(missing, start=1):
            if not item.has_audio:
                raise RuntimeError(f"{item.path.name} không có SRT và không có tiếng để lấy SRT.")
            self._log(f"Gemini lấy SRT {position}/{len(missing)}: {item.path.name}")
            self.events.put(("progress", (position - 1) / len(missing) * 100))
            self.events.put(("srt", (str(item.path), None, "Đang lấy SRT...")))
            cues = transcribe_media(client, item.path, item.duration, work_dir, self._log, self.cancel_event)
            folder = Path(config["srt_dir"]) if config["srt_dir"] else item.path.parent
            folder.mkdir(parents=True, exist_ok=True)
            srt_path = folder / f"{item.path.stem}.srt"
            write_srt(cues, srt_path)
            item.srt_path = srt_path
            self.events.put(("srt", (str(item.path), srt_path, f"{len(cues)} cue (mới lấy)")))
            self.events.put(("progress", position / len(missing) * 100))

    @staticmethod
    def _with_cues(sources: list[SourceVideo], items: dict[str, VideoItem]) -> list[SourceVideo]:
        result = []
        for source in sources:
            srt = items[str(source.path)].srt_path
            cues = read_srt(srt)[0] if srt else []
            result.append(SourceVideo(source.key, source.path, source.duration, source.has_audio, cues))
        return result

    def _group(
        self, items: dict[str, VideoItem], all_sources: list[SourceVideo], config: dict[str, Any]
    ) -> list[Job]:
        self._ensure_srts([source.path for source in all_sources], items, config)
        sources = [source for source in self._with_cues(all_sources, items) if source.cues]
        if not sources:
            raise RuntimeError("Tất cả SRT đều rỗng.")
        self._log(f"Gemini đang chia {len(sources)} video thành nhóm...")
        client = GeminiJsonClient(config["gemini_key"], config["script_model"], self._log, self.cancel_event)
        groups = group_videos(
            client, sources, config["minutes"], config["group_count"], config["language"], config["group_prompt"]
        )
        by_key = {source.key: source for source in sources}
        created: list[tuple[str, Project]] = []
        jobs: list[Job] = []
        for number, group in enumerate(groups, start=1):
            group_sources = [by_key[key] for key in group.keys]
            footage = sum(source.duration for source in group_sources)
            project = Project(
                group.name,
                group.topic,
                [source.path for source in group_sources],
                f"{config['base_name']}_{number:02d}_{safe_name(group.name, 40)}",
                status=f"Chưa có kịch bản ({clock(footage)} footage)",
            )
            pid = self._new_pid()
            created.append((pid, project))
            jobs.append(
                Job(pid, project.name, project.topic, list(project.videos), project.file_name, "", group_sources)
            )
        self.events.put(("projects", created))
        return jobs

    def _write_script(self, job: Job, items: dict[str, VideoItem], config: dict[str, Any], prefix: str) -> None:
        def status(text: str) -> None:
            self.events.put(("project", (job.pid, {"status": text})))
            self._log(prefix + text)

        self._ensure_srts(job.videos, items, config)
        sources = [source for source in self._with_cues(job.sources, items) if source.cues]
        if not sources:
            raise RuntimeError("Các video trong nhóm đều không có SRT.")
        status("Gemini đang viết kịch bản...")
        client = GeminiJsonClient(config["gemini_key"], config["script_model"], self._log, self._job_cancel())
        script = self._generate_script(client, job, sources, config)
        job.script_text = json.dumps(script.to_dict(sources), ensure_ascii=False, indent=2)
        work_dir = config["out_dir"] / f"{job.file_name}_work"
        work_dir.mkdir(parents=True, exist_ok=True)
        (work_dir / SCRIPT_FILE).write_text(job.script_text, encoding="utf-8")
        self.events.put(("project", (job.pid, {"script_text": job.script_text, "status": "Có kịch bản"})))

    def _generate_script(
        self, client: GeminiJsonClient, job: Job, sources: list[SourceVideo], config: dict[str, Any]
    ) -> LongScript:
        extra = config["extra"]
        if job.topic:
            extra = f"This long video is about: {job.topic}\n{extra}".strip()
        return generate_script(
            client, sources, config["language"], config["minutes"], config["order"], extra,
            label=f"script {job.name}",
        )

    def _render(self, job: Job, all_sources: list[SourceVideo], config: dict[str, Any], prefix: str) -> Path:
        def status(text: str) -> None:
            self.events.put(("project", (job.pid, {"status": text})))
            self._log(prefix + text)

        out_dir: Path = config["out_dir"]
        work_dir = out_dir / f"{job.file_name}_work"
        work_dir.mkdir(parents=True, exist_ok=True)
        script: LongScript = parse_script(json.loads(job.script_text), all_sources)
        slots = build_timeline(script, all_sources)
        cues = narration_cues(slots)
        (work_dir / SCRIPT_FILE).write_text(job.script_text, encoding="utf-8")
        write_srt(cues, work_dir / "narration_timeline.srt")

        # 1. Voice
        voice_audio = self._voice(cues, config, work_dir, status)

        status("Chờ lượt dựng video...")
        # Voice (above) and title (below) run in parallel; ffmpeg only RENDER_SLOTS at a time.
        with self._render_slots:
            # 2. Picture: every segment cut and fitted into the frame, then joined.
            options: RenderOptions = config["render"]
            clean_stale_parts(work_dir, slots, options)
            parts: list[Path | None] = [None] * len(slots)
            done = 0
            with ThreadPoolExecutor(max_workers=PARALLEL_PARTS) as pool:
                futures = {pool.submit(render_part, slot, options, work_dir, self._job_cancel()): slot for slot in slots}
                try:
                    for future, slot in futures.items():
                        parts[slot.index] = future.result()
                        done += 1
                        self._job_progress(done / len(slots) * 60)
                        status(f"Cắt đoạn video {done}/{len(slots)}")
                except BaseException:
                    # Stop the other encodes; a real failure is reported, Stop stays a stop.
                    self._job_cancel().set()
                    raise
            assembled = concat_parts([part for part in parts if part], work_dir / "assembled.mkv", self._job_cancel())

            # 3. Voice over the joined clips.
            status("Ghép giọng đọc...")
            mixed = mix_voiceover(
                assembled, voice_audio, work_dir / "mixed.mp4", probe_media(assembled), config["mix"], self._job_cancel()
            )
            mixed_duration = probe_media(mixed).duration

            # 4. Cut the leftover pauses, add music, final encode.
            if config["trim"] is not None:
                status("Tìm khoảng lặng thừa...")
                plan = analyze(
                    voice_audio,
                    config["trim"],
                    min(probe_media(voice_audio).duration, mixed_duration),
                    mixed_duration,
                    options.fps,
                    protected=protected_ranges(slots),
                )
            else:
                plan = no_cut_plan(mixed_duration)
            final = out_dir / f"{job.file_name}.mp4"
            if not plan.cuts and config["music"] is None:
                final.unlink(missing_ok=True)
                mixed.replace(final)
            else:
                status(f"Cắt {len(plan.cuts)} khoảng lặng ({clock(plan.duration)} → {clock(plan.new_duration)}), xuất...")
                render_trimmed(
                    plan,
                    None,
                    final,
                    video=mixed,
                    video_duration=mixed_duration,
                    fps=options.fps,
                    layout=LAYOUT_ORIGINAL,
                    music=config["music"],
                    on_progress=lambda value: self._job_progress(60 + value * 40),
                    cancel_event=self._job_cancel(),
                )
                mixed.unlink(missing_ok=True)
        final_cues = remap_cues(cues, plan.keeps)
        write_srt(final_cues, final.with_suffix(".srt"))
        self.events.put(("project", (job.pid, {"output": final, "status": f"Xong: {final.name} ({clock(plan.new_duration)})"})))

        # 5. Title / description / thumbnail prompt for the long video.
        if config["meta"]:
            status("Gemini viết title/description/thumbnail...")
            client = GeminiJsonClient(config["gemini_key"], config["script_model"], self._log, self._job_cancel())
            meta = generate_video_metadata(
                client, script.title or job.name, final_cues, config["language"], config["extra"],
                vertical=options.height > options.width,
            )
            base = out_dir / f"{job.file_name}_meta"
            base.with_suffix(".json").write_text(json.dumps(meta.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
            base.with_suffix(".txt").write_text(meta.to_text(), encoding="utf-8")
            self.events.put(
                ("project", (job.pid, {"meta_text": meta.to_text(), "status": f"Xong: {final.name} ({clock(plan.new_duration)})"}))
            )
        return final

    def _voice(self, cues: list[Cue], config: dict[str, Any], work_dir: Path, status: Any) -> Path:
        fingerprint = srt_fingerprint(
            cues,
            config["voice"],
            {"min": config["min_rate"], "max": config["max_rate"], "speed": DEFAULT_BLOCK_SPEED},
        )
        meta_path = work_dir / "voice.json"
        if config["reuse"]:
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                audio = work_dir / str(meta.get("audio", ""))
                if meta.get("fingerprint") == fingerprint and audio.is_file() and audio.stat().st_size > 0:
                    status("Dùng lại giọng đã tạo (không tốn credit)")
                    return audio
            except (OSError, ValueError, AttributeError):
                pass
        status(f"Tạo giọng {len(cues)} câu (TTS For Free)...")
        client = TtsForFreeSrtClient(config["endpoint"], config["tts_key"], self._log, self._job_cancel())
        for stale in work_dir.glob("voice.*"):
            if stale.suffix != ".json":
                stale.unlink(missing_ok=True)
        audio = client.synthesize(
            cues,
            config["voice"],
            work_dir / "voice",
            speed=DEFAULT_BLOCK_SPEED,
            min_rate=config["min_rate"],
            max_rate=config["max_rate"],
        )
        meta_path.write_text(json.dumps({"fingerprint": fingerprint, "audio": audio.name}, indent=2), encoding="utf-8")
        return audio

    # ---------- events ----------
    def _flush_events(self) -> None:
        if self.closed:
            return
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "status":
                    self.status_var.set(str(payload))
                elif kind == "progress":
                    self.progress["value"] = float(payload)
                elif kind == "srt":
                    iid, path, text = payload
                    if iid in self.items:
                        self.items[iid].srt_path = path
                        self.items[iid].srt_status = text
                        self._renumber()
                elif kind == "projects":
                    # New grouping replaces the old groups.
                    self.projects.clear()
                    self.project_tree.delete(*self.project_tree.get_children())
                    self.current_pid = None
                    for pid, project in payload:
                        self._insert_project(project, pid)
                    self._load_project(None)
                elif kind == "project":
                    pid, changes = payload
                    project = self.projects.get(pid)
                    if project is None:
                        continue
                    for key, value in changes.items():
                        setattr(project, key, value)
                    self._refresh_project(pid)
                    if pid == self.current_pid and ("script_text" in changes or "meta_text" in changes):
                        self._load_project(pid)
                elif kind == "done":
                    self._set_busy(False)
                    self.progress["value"] = 0
                    self.status_var.set(str(payload))
                    self._save_settings()
                elif kind == "stopped":
                    self._set_busy(False)
                    self.status_var.set("Đã dừng.")
                elif kind == "error":
                    self._set_busy(False)
                    self.status_var.set("Lỗi.")
                    messagebox.showerror("Lỗi", str(payload), parent=self.window)
        except queue.Empty:
            pass
        self.window.after(120, self._flush_events)

    def _set_busy(self, busy: bool) -> None:
        state = "disabled" if busy else "normal"
        for button in (self.group_button, self.script_button, self.render_button, self.all_button, self.fetch_srt_button):
            button.configure(state=state)
        self.stop_button.configure(state="normal" if busy else "disabled")
        if busy:
            self.progress["value"] = 0

    def _open_output(self, _event: object = None) -> None:
        selection = self.project_tree.selection()
        project = self.projects.get(selection[0]) if selection else None
        if project and project.output and project.output.is_file():
            try:
                os.startfile(str(project.output))  # type: ignore[attr-defined]
            except (AttributeError, OSError) as exc:
                self.status_var.set(f"Video đã xuất: {project.output} ({exc})")
        elif project:
            self.status_var.set("Nhóm này chưa có video xuất.")

    def _upload(self) -> None:
        """Selected (or all) finished videos, with the title/description Gemini wrote for them."""
        pids = list(self.project_tree.selection()) or list(self.project_tree.get_children())
        items = []
        for pid in pids:
            project = self.projects[pid]
            if not project.output or not project.output.is_file():
                continue
            meta = read_meta_json(project.output.with_name(project.output.stem + "_meta.json"))
            items.append(items_from_meta(project.output, meta, project.name))
        open_upload_dialog(self.window, items, self.TITLE.split("(")[0].strip())

    def _stop(self) -> None:
        self.cancel_event.set()
        self.stop_button.configure(state="disabled")
        self.status_var.set("Đang dừng...")

    def _on_close(self) -> None:
        self.cancel_event.set()
        try:
            self._save_settings()
        except Exception:
            pass
        self.closed = True
        self.window.destroy()


def main() -> None:
    root = tk.Tk()
    LongVideoWindow(root)
    root.mainloop()
