"""Window "Localize bằng TTS For Free": dub a list of videos from the library into one or more
languages through the TTS For Free API, save video + SRT (+ voice MP3) into an output folder,
then hand the new videos to "Video → SRT + Title/Desc/Thumbnail" to write the YouTube
title / description / thumbnail prompt and upload them."""

from __future__ import annotations

import os
import queue
import subprocess
import sys
import threading
import traceback
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import tkinter as tk
from tkinter import filedialog, messagebox, scrolledtext, ttk

from .media_utils import probe_media
from .settings import SettingsStore
from .ttsforfree_localize import (
    LANGUAGES,
    MAX_TARGETS,
    LocalizeItem,
    LocalizeState,
    Target,
    TtsForFreeLocalizeClient,
    default_endpoint,
    expected_outputs,
    localize_item,
)
from .ui_fit import scroll_body
from .voices import VoicePicker


PACKAGE_ROOT = Path(__file__).resolve().parents[1]
SETTINGS_PATH = PACKAGE_ROOT / "ttsforfree_localize.settings.json"
# Key / endpoint already typed in the other TTS For Free tools.
SHARED_KEY_SETTINGS = (
    (PACKAGE_ROOT / "gemini_srt_voiceover.settings.json", "api_key", "endpoint"),
    (PACKAGE_ROOT / "gemini_ttsforfree_video_tool.settings.json", "tts_api_key", "tts_endpoint"),
)
META_TOOL = PACKAGE_ROOT / "gemini_video_meta.py"
MAX_PARALLEL = 5
# Windows command lines stop at ~32k characters: pass folders instead of files above this.
MAX_COMMAND_CHARS = 24_000


def language_choice(code: str) -> str:
    return f"{code} - {LANGUAGES[code]}" if code in LANGUAGES else code


def language_code(text: str) -> str:
    return text.split(" - ")[0].strip().lower()


@dataclass
class SourceVideo:
    """A video handed in by the library."""

    path: Path
    language: str = ""
    duration: float = 0.0
    # Only these target languages for this video (from the "Chờ localize" list); None = every target.
    only: set[str] | None = None
    rel: str = ""


def open_meta_tool(videos: list[Path]) -> None:
    """Open "Video → SRT + Title/Desc/Thumbnail" with these videos already in its list."""
    paths = [str(p) for p in videos]
    if sum(len(p) + 3 for p in paths) > MAX_COMMAND_CHARS:
        paths = list(dict.fromkeys(str(Path(p).parent) for p in paths))
    subprocess.Popen([sys.executable, str(META_TOOL), *paths], cwd=str(PACKAGE_ROOT))


class LocalizeDialog:
    def __init__(
        self,
        parent: tk.Misc,
        videos: list[SourceVideo],
        on_done: Callable[[list[tuple[SourceVideo, str, Path]]], None] | None = None,
        default_output: str = "",
    ):
        self.videos = videos
        self.on_done = on_done
        self.window = tk.Toplevel(parent)
        self.window.title("Localize bằng TTS For Free")
        self.window.geometry("1100x780")
        self.window.minsize(860, 600)
        self.settings = SettingsStore(SETTINGS_PATH)
        self.events: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.cancel_event = threading.Event()
        self.worker: threading.Thread | None = None
        self.closed = False
        self.results: list[tuple[SourceVideo, str, Path]] = []

        self.api_key_var = tk.StringVar()
        self.remember_key_var = tk.BooleanVar(value=True)
        self.endpoint_var = tk.StringVar(value=default_endpoint())
        self.source_var = tk.StringVar()
        self.output_var = tk.StringVar(value=default_output)
        self.per_language_var = tk.BooleanVar(value=True)
        self.save_audio_var = tk.BooleanVar(value=True)
        self.volume_var = tk.StringVar(value="")
        self.parallel_var = tk.StringVar(value="2")
        self.open_meta_var = tk.BooleanVar(value=False)
        self.status_var = tk.StringVar(value="Chọn ngôn ngữ nguồn, ngôn ngữ đích + giọng, thư mục lưu rồi bấm Bắt đầu.")
        self.target_rows: list[dict[str, Any]] = []

        self._build_ui()
        self._load_settings()
        self._fill_list()
        self._set_busy(False)
        self.window.protocol("WM_DELETE_WINDOW", self._on_close)
        self.window.after(150, self._flush_events)

    # ---------- UI ----------
    def _build_ui(self) -> None:
        main = ttk.Frame(scroll_body(self.window), padding=10)
        main.pack(fill="both", expand=True)
        main.columnconfigure(0, weight=1)
        main.rowconfigure(4, weight=1)
        main.rowconfigure(6, weight=1)

        api = ttk.LabelFrame(main, text="TTS For Free API", padding=6)
        api.grid(row=0, column=0, sticky="ew")
        api.columnconfigure(1, weight=1)
        ttk.Label(api, text="API key").grid(row=0, column=0, sticky="w")
        ttk.Entry(api, textvariable=self.api_key_var, show="*").grid(row=0, column=1, sticky="ew", padx=(6, 0))
        ttk.Checkbutton(api, text="Nhớ API key", variable=self.remember_key_var).grid(row=0, column=2, padx=(8, 0))
        ttk.Label(api, text="Endpoint").grid(row=0, column=3, padx=(12, 0))
        ttk.Entry(api, textvariable=self.endpoint_var, width=30).grid(row=0, column=4, padx=(6, 0))
        ttk.Label(
            api,
            text="Lấy API key ở ttsforfree.com (tài khoản → API key). Credit trừ theo thời lượng video + số ký tự đọc.",
            foreground="#666",
        ).grid(row=1, column=0, columnspan=5, sticky="w", pady=(2, 0))

        langs = ttk.LabelFrame(main, text="Ngôn ngữ nguồn và đích", padding=6)
        langs.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        langs.columnconfigure(1, weight=1)
        ttk.Label(langs, text="Ngôn ngữ nguồn (tiếng trong video)").grid(row=0, column=0, sticky="w")
        ttk.Combobox(
            langs, textvariable=self.source_var, values=[language_choice(c) for c in LANGUAGES], width=24
        ).grid(row=0, column=1, sticky="w", padx=(6, 0))
        self.targets_frame = ttk.Frame(langs)
        self.targets_frame.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        self.targets_frame.columnconfigure(2, weight=1)
        ttk.Button(langs, text="+ Thêm ngôn ngữ đích", command=lambda: self._add_target_row()).grid(
            row=2, column=0, sticky="w", pady=(6, 0)
        )
        ttk.Label(
            langs,
            text="Mỗi ngôn ngữ đích một giọng. Video chỉ upload + tách phụ đề 1 lần rồi dịch sang mọi ngôn ngữ.",
            foreground="#666",
        ).grid(row=2, column=1, sticky="w", padx=(8, 0), pady=(6, 0))

        out = ttk.LabelFrame(main, text="Lưu kết quả", padding=6)
        out.grid(row=2, column=0, sticky="ew", pady=(8, 0))
        out.columnconfigure(1, weight=1)
        ttk.Label(out, text="Thư mục đích").grid(row=0, column=0, sticky="w")
        ttk.Entry(out, textvariable=self.output_var).grid(row=0, column=1, sticky="ew", padx=(6, 0))
        ttk.Button(out, text="Chọn...", command=self._choose_output).grid(row=0, column=2, padx=(6, 0))
        ttk.Button(out, text="Mở", command=self._open_output).grid(row=0, column=3, padx=(6, 0))
        options = ttk.Frame(out)
        options.grid(row=1, column=0, columnspan=4, sticky="w", pady=(6, 0))
        ttk.Checkbutton(options, text="Mỗi ngôn ngữ một thư mục con (es/, en/...)", variable=self.per_language_var).pack(side="left")
        ttk.Checkbutton(options, text="Lưu cả audio giọng mới (.mp3)", variable=self.save_audio_var).pack(side="left", padx=(12, 0))
        ttk.Label(options, text="Âm lượng tiếng gốc %").pack(side="left", padx=(12, 0))
        ttk.Entry(options, textvariable=self.volume_var, width=5).pack(side="left", padx=(4, 0))
        ttk.Label(options, text="(trống = mặc định)", foreground="#666").pack(side="left", padx=(4, 0))
        ttk.Label(options, text="Chạy song song").pack(side="left", padx=(12, 0))
        ttk.Spinbox(options, from_=1, to=MAX_PARALLEL, textvariable=self.parallel_var, width=4).pack(side="left", padx=(4, 0))
        ttk.Label(
            out,
            text="File lưu: <tên video>-<mã ngôn ngữ>.mp4 + .srt (phụ đề đã dịch) + .voice.mp3; phụ đề gốc trong _srt_goc/. "
            "Chạy lại sẽ bỏ qua video đã có và tiếp tục job đang dở (không trừ credit 2 lần).",
            foreground="#666",
            wraplength=1000,
            justify="left",
        ).grid(row=2, column=0, columnspan=4, sticky="w", pady=(4, 0))

        actions = ttk.Frame(main)
        actions.grid(row=3, column=0, sticky="ew", pady=(8, 4))
        self.start_button = ttk.Button(actions, text="Bắt đầu localize", command=self._start)
        self.start_button.pack(side="left")
        self.estimate_button = ttk.Button(actions, text="Ước tính credit", command=self._estimate)
        self.estimate_button.pack(side="left", padx=(6, 0))
        self.stop_button = ttk.Button(actions, text="Dừng", command=self._stop, state="disabled")
        self.stop_button.pack(side="left", padx=(6, 0))
        ttk.Button(actions, text="Bỏ video đã chọn", command=self._remove_selected).pack(side="left", padx=(6, 0))
        self.meta_button = ttk.Button(
            actions, text="Gửi sang Video → SRT + Title...", command=self._send_to_meta, state="disabled"
        )
        self.meta_button.pack(side="right")
        ttk.Checkbutton(actions, text="Xong thì tự mở Video → SRT + Title", variable=self.open_meta_var).pack(
            side="right", padx=(0, 8)
        )

        table = ttk.Frame(main)
        table.grid(row=4, column=0, sticky="nsew")
        table.columnconfigure(0, weight=1)
        table.rowconfigure(0, weight=1)
        self.tree = ttk.Treeview(table, columns=("lang", "duration", "targets", "status"), show="tree headings")
        self.tree.heading("#0", text="Video")
        self.tree.column("#0", width=330, stretch=True)
        for column, title, width in (
            ("lang", "Nguồn", 60), ("duration", "Thời lượng", 70), ("targets", "Dịch sang", 90), ("status", "Trạng thái", 420),
        ):
            self.tree.heading(column, text=title)
            self.tree.column(column, width=width, stretch=column == "status")
        self.tree.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.tag_configure("done", foreground="#15803d")
        self.tree.tag_configure("error", foreground="#b91c1c")

        ttk.Label(main, textvariable=self.status_var).grid(row=5, column=0, sticky="w", pady=(6, 0))
        self.log = scrolledtext.ScrolledText(main, height=8, wrap="word")
        self.log.grid(row=6, column=0, sticky="nsew", pady=(4, 0))

    def _add_target_row(self, language: str = "", voice: str = "") -> None:
        if len(self.target_rows) >= MAX_TARGETS:
            return
        frame = self.targets_frame
        row = len(self.target_rows)
        language_var = tk.StringVar(value=language_choice(language) if language else "")
        voice_var = tk.StringVar(value=voice)
        label = ttk.Label(frame, text="Ngôn ngữ đích")
        label.grid(row=row, column=0, sticky="w", pady=2)
        combo = ttk.Combobox(frame, textvariable=language_var, values=[language_choice(c) for c in LANGUAGES], width=22)
        combo.grid(row=row, column=1, sticky="w", padx=(6, 0), pady=2)
        picker = VoicePicker(frame, voice_var, width=50)
        picker.grid(row=row, column=2, sticky="ew", padx=(8, 0), pady=2)
        record: dict[str, Any] = {"language": language_var, "voice": voice_var}
        remove = ttk.Button(frame, text="Xóa", width=5, command=lambda: self._remove_target_row(record))
        remove.grid(row=row, column=3, padx=(6, 0), pady=2)
        record["widgets"] = (label, combo, picker, remove)
        self.target_rows.append(record)
        language_var.trace_add("write", lambda *_: self._fill_list())
        self._fill_list()

    def _remove_target_row(self, record: dict[str, Any]) -> None:
        if self.worker and self.worker.is_alive():
            return
        rows = [(r["language"].get(), r["voice"].get()) for r in self.target_rows if r is not record]
        for r in self.target_rows:
            for widget in r["widgets"]:
                widget.destroy()
        self.target_rows = []
        for language, voice in rows:
            self._add_target_row(language_code(language), voice)
        if not self.target_rows:
            self._add_target_row()
        self._fill_list()

    def _targets(self) -> list[Target]:
        seen: set[str] = set()
        result = []
        for row in self.target_rows:
            code = language_code(row["language"].get())
            if code and code not in seen:
                seen.add(code)
                result.append(Target(code, row["voice"].get().strip()))
        return result

    def _targets_for(self, video: SourceVideo, targets: list[Target]) -> list[Target]:
        source = language_code(self.source_var.get())
        chosen = [t for t in targets if video.only is None or t.language in video.only]
        return [t for t in chosen if t.language != source]

    def _fill_list(self) -> None:
        if not hasattr(self, "tree"):
            return
        self.tree.delete(*self.tree.get_children())
        targets = self._targets()
        for index, video in enumerate(self.videos):
            langs = self._targets_for(video, targets)
            self.tree.insert(
                "", "end", iid=str(index), text=video.path.name,
                values=(
                    (video.language or "?").upper(),
                    _duration(video.duration),
                    ", ".join(t.language.upper() for t in langs) or "-",
                    "Chờ" if langs else "Không có ngôn ngữ đích (trùng ngôn ngữ nguồn?)",
                ),
            )
        self.status_var.set(f"{len(self.videos)} video, {len(targets)} ngôn ngữ đích.")

    # ---------- settings ----------
    def _load_settings(self) -> None:
        data = self.settings.load()
        key = str(data.get("api_key", "")).strip()
        endpoint = str(data.get("endpoint", "")).strip()
        for path, key_field, endpoint_field in SHARED_KEY_SETTINGS:
            other = SettingsStore(path).load()
            key = key or str(other.get(key_field, "")).strip()
            endpoint = endpoint or str(other.get(endpoint_field, "")).strip()
        self.api_key_var.set(key)
        self.endpoint_var.set(endpoint or default_endpoint())
        self.remember_key_var.set(bool(data.get("remember_api_key", True)))
        # Last folder used, else the suggestion of the caller (a folder inside the library).
        self.output_var.set(str(data.get("output_dir", "")) or self.output_var.get())
        self.per_language_var.set(bool(data.get("per_language", True)))
        self.save_audio_var.set(bool(data.get("save_audio", True)))
        self.volume_var.set(str(data.get("volume", "")))
        self.parallel_var.set(str(data.get("parallel", 2)))
        self.open_meta_var.set(bool(data.get("open_meta", False)))
        # Source language: what the library detected for most of the videos, else the last one used.
        detected = Counter(v.language for v in self.videos if v.language in LANGUAGES).most_common(1)
        source = detected[0][0] if detected else str(data.get("source", "en"))
        self.source_var.set(language_choice(source))
        saved = [t for t in data.get("targets", []) if isinstance(t, dict) and t.get("language")]
        wanted = sorted({lang for v in self.videos if v.only for lang in v.only})
        voices = {str(t["language"]): str(t.get("voice", "")) for t in saved}
        if wanted:
            for code in wanted:
                self._add_target_row(code, voices.get(code, ""))
        elif saved:
            for target in saved[:MAX_TARGETS]:
                self._add_target_row(str(target["language"]), str(target.get("voice", "")))
        else:
            self._add_target_row("es" if source != "es" else "en")

    def _save_settings(self) -> None:
        remember = self.remember_key_var.get()
        previous = self.settings.load()
        # Keep voices of languages not shown this time (e.g. opened from the queue for ES only).
        targets = {str(t.get("language")): t for t in previous.get("targets", []) if isinstance(t, dict)}
        shown = [{"language": t.language, "voice": t.voice} for t in self._targets()]
        order = [t["language"] for t in shown] + [code for code in targets if code not in {t["language"] for t in shown}]
        merged = {**targets, **{t["language"]: t for t in shown}}
        try:
            self.settings.save({
                "remember_api_key": remember,
                "api_key": self.api_key_var.get().strip() if remember else "",
                "endpoint": self.endpoint_var.get().strip(),
                "source": language_code(self.source_var.get()),
                "targets": [merged[code] for code in order],
                "output_dir": self.output_var.get().strip(),
                "per_language": self.per_language_var.get(),
                "save_audio": self.save_audio_var.get(),
                "volume": self.volume_var.get().strip(),
                "parallel": self._parallel(),
                "open_meta": self.open_meta_var.get(),
            })
        except OSError:
            pass

    # ---------- helpers ----------
    def _choose_output(self) -> None:
        path = filedialog.askdirectory(parent=self.window, title="Thư mục lưu video đã localize", initialdir=self.output_var.get() or None)
        if path:
            self.output_var.set(str(Path(path)))

    def _open_output(self) -> None:
        folder = Path(self.output_var.get().strip())
        if folder.is_dir():
            os.startfile(folder)  # type: ignore[attr-defined]

    def _parallel(self) -> int:
        try:
            return max(1, min(MAX_PARALLEL, int(self.parallel_var.get())))
        except ValueError:
            return 2

    def _remove_selected(self) -> None:
        if self.worker and self.worker.is_alive():
            return
        picked = {int(iid) for iid in self.tree.selection()}
        self.videos = [v for i, v in enumerate(self.videos) if i not in picked]
        self._fill_list()

    def _client(self) -> TtsForFreeLocalizeClient:
        return TtsForFreeLocalizeClient(
            self.endpoint_var.get(), self.api_key_var.get(), lambda m: self.events.put(("log", m)), self.cancel_event
        )

    def _validate(self, need_output: bool = True) -> tuple[str, list[Target], Path | None]:
        source = language_code(self.source_var.get())
        if not source:
            raise ValueError("Chọn ngôn ngữ nguồn.")
        targets = self._targets()
        if not targets:
            raise ValueError("Thêm ít nhất một ngôn ngữ đích.")
        missing = [t.language.upper() for t in targets if not t.voice]
        if missing:
            raise ValueError(f"Chọn giọng cho: {', '.join(missing)}.")
        if not self.videos:
            raise ValueError("Danh sách video trống.")
        if not any(self._targets_for(v, targets) for v in self.videos):
            raise ValueError("Không có video nào cần dịch (ngôn ngữ đích trùng ngôn ngữ nguồn?).")
        output: Path | None = None
        if need_output:
            raw = self.output_var.get().strip().strip('"')
            if not raw:
                raise ValueError("Chọn thư mục đích để lưu video.")
            output = Path(raw)
        if not self.api_key_var.get().strip():
            raise ValueError("Nhập TTS For Free API key.")
        return source, targets, output

    def _volume(self) -> int | None:
        raw = self.volume_var.get().strip()
        if not raw:
            return None
        try:
            return max(0, min(100, int(float(raw))))
        except ValueError:
            raise ValueError("Âm lượng tiếng gốc phải là số 0-100.") from None

    # ---------- estimate ----------
    def _estimate(self) -> None:
        if self.worker and self.worker.is_alive():
            return
        try:
            source, targets, _ = self._validate(need_output=False)
            client = self._client()
        except Exception as exc:
            messagebox.showerror("Chưa ước tính được", str(exc), parent=self.window)
            return
        self.cancel_event.clear()
        self.status_var.set("Đang ước tính credit...")

        def run() -> None:
            try:
                durations = [self._duration_of(v) for v in self.videos if self._targets_for(v, targets)]
                total = 0
                lines = []
                # The API estimates 50 videos per request.
                for start in range(0, len(durations), 50):
                    data = client.estimate(durations[start:start + 50], source, targets)
                    total += int((data.get("total") or {}).get("total", 0))
                    for item in data.get("targets") or []:
                        lines.append(f"{str(item.get('targetLanguage', '')).upper()}: {item.get('total', 0)} credit")
                self.events.put(("estimate", (total, len(durations), lines)))
            except Exception as exc:
                traceback.print_exc()
                self.events.put(("error", str(exc)))

        self.worker = threading.Thread(target=run, daemon=True)
        self.worker.start()

    @staticmethod
    def _duration_of(video: SourceVideo) -> float:
        if video.duration <= 0:
            try:
                video.duration = probe_media(video.path).duration
            except Exception:
                video.duration = 0.0
        return video.duration

    # ---------- run ----------
    def _start(self) -> None:
        if self.worker and self.worker.is_alive():
            return
        try:
            source, targets, output = self._validate()
            volume = self._volume()
            client = self._client()
            assert output is not None
            output.mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            messagebox.showerror("Chưa chạy được", str(exc), parent=self.window)
            return
        self._save_settings()
        jobs = []
        for index, video in enumerate(self.videos):
            langs = self._targets_for(video, targets)
            if langs:
                jobs.append((index, video, LocalizeItem(video.path, source, langs, video.duration)))
        self.results = []
        self.cancel_event.clear()
        self._set_busy(True)
        config = {
            "output": output,
            "per_language": self.per_language_var.get(),
            "save_audio": self.save_audio_var.get(),
            "volume": volume,
            "parallel": self._parallel(),
        }
        self.worker = threading.Thread(target=self._run, args=(client, jobs, config), daemon=True)
        self.worker.start()

    def _run(self, client: TtsForFreeLocalizeClient, jobs: list[tuple[int, SourceVideo, LocalizeItem]], config: dict[str, Any]) -> None:
        output: Path = config["output"]
        state = LocalizeState(output)
        progress: dict[int, dict[str, str]] = {}
        lock = threading.Lock()

        def report(index: int, language: str, text: str) -> None:
            with lock:
                row = progress.setdefault(index, {})
                row[language or "*"] = text
                parts = [f"{lang.upper()}: {value}" for lang, value in row.items() if lang != "*"]
                summary = " · ".join(parts) or row.get("*", "")
            self.events.put(("row", (index, summary, "")))

        def one(index: int, video: SourceVideo, item: LocalizeItem) -> tuple[int, SourceVideo, LocalizeItem, str]:
            if self.cancel_event.is_set():
                raise InterruptedError("Stopped by user.")
            if item.duration <= 0:
                item.duration = self._duration_of(video)
            if item.duration <= 0:
                return index, video, item, "Không đọc được thời lượng video (cần ffprobe)."
            try:
                localize_item(
                    client, item, output, state,
                    per_language=config["per_language"],
                    original_volume=config["volume"],
                    save_audio=config["save_audio"],
                    progress=lambda _item, lang, text: report(index, lang, text),
                )
            except InterruptedError:
                raise
            except Exception as exc:
                traceback.print_exc()
                return index, video, item, str(exc)
            failed = [t.language.upper() for t in item.targets if t.language not in item.outputs]
            return index, video, item, f"Lỗi: {', '.join(failed)}" if failed else ""

        done = failed = 0
        try:
            with ThreadPoolExecutor(max_workers=config["parallel"]) as pool:
                futures = [pool.submit(one, index, video, item) for index, video, item in jobs]
                for future in as_completed(futures):
                    try:
                        index, video, item, error = future.result()
                    except InterruptedError:
                        continue
                    for language, files in item.outputs.items():
                        if "video" in files:
                            self.results.append((video, language, files["video"]))
                    if error:
                        failed += 1
                        self.events.put(("row", (index, error if error.startswith("Lỗi") else f"Lỗi: {error}", "error")))
                    else:
                        done += 1
                        langs = ", ".join(lang.upper() for lang in item.outputs)
                        self.events.put(("row", (index, f"✓ Xong {langs}", "done")))
                    self.events.put(("progress", (done + failed, len(jobs))))
        except Exception as exc:
            traceback.print_exc()
            self.events.put(("error", str(exc)))
            return
        if self.cancel_event.is_set():
            self.events.put(("stopped", (done, failed)))
        else:
            self.events.put(("finished", (done, failed)))

    def _flush_events(self) -> None:
        if self.closed:
            return
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "log":
                    self.log.insert("end", payload + "\n")
                    self.log.see("end")
                elif kind == "row":
                    index, text, tag = payload
                    iid = str(index)
                    if self.tree.exists(iid):
                        self.tree.set(iid, "status", text)
                        self.tree.item(iid, tags=(tag,) if tag else ())
                elif kind == "progress":
                    finished, total = payload
                    self.status_var.set(f"Đã xử lý {finished}/{total} video...")
                elif kind == "estimate":
                    total, count, lines = payload
                    self.status_var.set(f"Ước tính: ~{total} credit cho {count} video.")
                    messagebox.showinfo(
                        "Ước tính credit",
                        f"Khoảng {total} credit cho {count} video.\n\n" + "\n".join(lines)
                        + "\n\nCon số chính xác tính sau khi tách phụ đề.",
                        parent=self.window,
                    )
                elif kind in ("finished", "stopped"):
                    done, failed = payload
                    self._set_busy(False)
                    stopped = kind == "stopped"
                    self.status_var.set(
                        ("Đã dừng. " if stopped else "Xong. ")
                        + f"{done} video thành công, {failed} lỗi, {len(self.results)} file video mới."
                        + (" Bấm Bắt đầu để chạy tiếp job đang dở." if stopped or failed else "")
                    )
                    if self.results and self.on_done:
                        try:
                            self.on_done(list(self.results))
                        except Exception:
                            traceback.print_exc()
                    if self.results and not stopped and self.open_meta_var.get():
                        self._send_to_meta()
                elif kind == "error":
                    self._set_busy(False)
                    self.status_var.set(f"Lỗi: {payload}")
                    messagebox.showerror("Lỗi", str(payload), parent=self.window)
        except queue.Empty:
            pass
        self.window.after(150, self._flush_events)

    def _set_busy(self, busy: bool) -> None:
        self.start_button.configure(state="disabled" if busy else "normal")
        self.estimate_button.configure(state="disabled" if busy else "normal")
        self.stop_button.configure(state="normal" if busy else "disabled")
        self.meta_button.configure(state="normal" if self._finished_videos() and not busy else "disabled")

    def _finished_videos(self) -> list[Path]:
        """New videos of this run, else what is already in the output folder for this list."""
        found = [path for _video, _lang, path in self.results if path.is_file()]
        if found:
            return list(dict.fromkeys(found))
        raw = self.output_var.get().strip()
        if not raw:
            return []
        source = language_code(self.source_var.get())
        result = []
        for video in self.videos:
            item = LocalizeItem(video.path, source, self._targets_for(video, self._targets()))
            result += [p for p in expected_outputs(item, Path(raw), self.per_language_var.get()).values() if p.is_file()]
        return result

    def _send_to_meta(self) -> None:
        videos = self._finished_videos()
        if not videos:
            messagebox.showinfo("Chưa có video", "Chưa có video localize xong trong thư mục đích.", parent=self.window)
            return
        try:
            open_meta_tool(videos)
        except OSError as exc:
            messagebox.showerror("Không mở được tool", str(exc), parent=self.window)
            return
        self.status_var.set(
            f"Đã mở Video → SRT + Title với {len(videos)} video (dùng SRT đã dịch, chỉ cần bấm Tạo title/desc/thumbnail)."
        )

    def _stop(self) -> None:
        self.cancel_event.set()
        self.status_var.set("Đang dừng... (job trên server vẫn chạy, lần sau bấm Bắt đầu sẽ tải tiếp)")

    def _on_close(self) -> None:
        if self.worker and self.worker.is_alive():
            if not messagebox.askyesno(
                "Đang localize", "Đang chạy. Dừng và đóng? Job trên server vẫn chạy, mở lại sẽ tải tiếp.", parent=self.window
            ):
                return
            self.cancel_event.set()
        self._save_settings()
        self.closed = True
        self.window.destroy()


def _duration(seconds: float) -> str:
    if seconds <= 0:
        return "?"
    total = int(round(seconds))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"
