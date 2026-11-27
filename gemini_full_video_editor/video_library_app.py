"""Video library window: pick a folder, see every video in it (by folder or as one list)
with language, long/short, shorts made, language versions, SRT/title and YouTube state,
filter what still needs work ("long video without shorts", "no Spanish version") and
link versions / mark states by hand."""

from __future__ import annotations

import os
import queue
import shutil
import subprocess
import threading
import traceback
import webbrowser
from pathlib import Path
from typing import Any, Callable

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from . import tiktok_upload
from .localize_dialog import LocalizeDialog, SourceVideo
from .settings import SettingsStore
from .ui_fit import scroll_body
from .upload_dialog import items_from_meta, open_upload_dialog, read_meta_json
from .video_library import (
    DEFAULT_TARGET,
    FROM_MANUAL,
    KIND_LONG,
    KIND_SHORT,
    LANGUAGE_NAMES,
    MAIN_LANGUAGES,
    QUEUE_LOCALIZE,
    QUEUE_SHORTS,
    QUEUES,
    SHORTS_DONE,
    SHORTS_SKIP,
    Library,
    VideoEntry,
    format_duration,
    language_label,
    scan,
)
from .youtube_upload import studio_url


PACKAGE_ROOT = Path(__file__).resolve().parents[1]
SETTINGS_PATH = PACKAGE_ROOT / "video_library.settings.json"
MAX_RECENT = 10

VIEW_TREE = "Theo thư mục"
QUEUE_TITLES = {QUEUE_LOCALIZE: "Chờ localize", QUEUE_SHORTS: "Chờ tạo short"}
VIEW_FLAT = "Tất cả (danh sách phẳng)"
ALL = "Tất cả"
KINDS = {ALL: "", "Video dài": KIND_LONG, "Short": KIND_SHORT}
UNKNOWN_LANGUAGE = "Chưa rõ"
POSTED = "Đã đăng"
NOT_POSTED = "Chưa đăng"
TIKTOK_DRAFT = "Draft (chưa đăng)"
POST_STATES = (ALL, POSTED, NOT_POSTED)
TIKTOK_STATES = (ALL, POSTED, TIKTOK_DRAFT, NOT_POSTED)
AUTO = "Tự nhận"
KIND_CHOICES = {AUTO: "", "Video dài": KIND_LONG, "Short": KIND_SHORT}
SHORT_CHOICES = {AUTO: "", "Đã làm short (ngoài tool)": SHORTS_DONE, "Không cần làm short": SHORTS_SKIP}

# Kept narrow so list + detail panel fit a 1280px screen.
COLUMNS = (
    ("kind", "Loại", 68),
    ("lang", "Ngôn ngữ", 62),
    ("versions", "Có bản", 80),
    ("shorts", "Short", 80),
    ("duration", "Thời lượng", 68),
    ("srt", "SRT", 36),
    ("title", "Title", 36),
    ("youtube", "YouTube", 62),
    ("x", "X", 34),
    ("tiktok", "TikTok", 62),
    ("folder", "Thư mục", 150),
    ("note", "Ghi chú", 80),
)


def language_choice(code: str) -> str:
    return f"{code} - {LANGUAGE_NAMES[code]}" if code in LANGUAGE_NAMES else code


class VideoLibraryWindow:
    def __init__(self, window: tk.Tk | tk.Toplevel):
        self.window = window
        self.window.title("Thư viện video: short, ngôn ngữ, đã đăng")
        self.window.geometry("1260x800")
        self.window.minsize(1000, 620)
        self.settings = SettingsStore(SETTINGS_PATH)
        self.events: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.cancel_event = threading.Event()
        self.worker: threading.Thread | None = None
        self.library: Library | None = None
        self.closed = False
        self.sort_column = ""
        self.sort_reverse = False
        self._filter_job: str | None = None
        # Shown after the rescan that follows "Cập nhật trạng thái TikTok".
        self._scan_note = ""
        self._drag: dict[str, Any] | None = None
        self.target_var = tk.StringVar(value=DEFAULT_TARGET)

        self.folder_var = tk.StringVar()
        self.view_var = tk.StringVar(value=VIEW_TREE)
        self.search_var = tk.StringVar()
        self.kind_var = tk.StringVar(value=ALL)
        self.language_var = tk.StringVar(value=ALL)
        self.quick_var = tk.StringVar(value=ALL)
        self.youtube_filter_var = tk.StringVar(value=ALL)
        self.x_filter_var = tk.StringVar(value=ALL)
        self.tiktok_filter_var = tk.StringVar(value=ALL)
        self.status_var = tk.StringVar(value="Chọn thư mục chứa video để quét.")
        self.summary_var = tk.StringVar()
        self.set_language_var = tk.StringVar(value=AUTO)
        self.set_kind_var = tk.StringVar(value=AUTO)
        self.set_shorts_var = tk.StringVar(value=AUTO)
        self.note_var = tk.StringVar()
        self.detail_title_var = tk.StringVar()
        self.detail_info_var = tk.StringVar()
        self.recent: list[str] = []

        self._build_ui()
        self._load_settings()
        for var in (
            self.search_var, self.kind_var, self.language_var, self.quick_var, self.view_var,
            self.youtube_filter_var, self.x_filter_var, self.tiktok_filter_var,
        ):
            var.trace_add("write", lambda *_: self._schedule_filter())
        self.window.protocol("WM_DELETE_WINDOW", self._on_close)
        self.window.after(120, self._flush_events)
        if self.folder_var.get() and Path(self.folder_var.get()).is_dir():
            self.window.after(300, self._start_scan)

    # ---------- UI ----------
    def _build_ui(self) -> None:
        main = ttk.Frame(scroll_body(self.window), padding=10)
        main.pack(fill="both", expand=True)
        main.columnconfigure(0, weight=1)
        main.rowconfigure(4, weight=1)

        top = ttk.Frame(main)
        top.grid(row=0, column=0, sticky="ew")
        top.columnconfigure(1, weight=1)
        ttk.Label(top, text="Thư mục").grid(row=0, column=0, sticky="w", padx=(0, 8))
        self.folder_combo = ttk.Combobox(top, textvariable=self.folder_var)
        self.folder_combo.grid(row=0, column=1, sticky="ew")
        self.folder_combo.bind("<<ComboboxSelected>>", lambda _e: self._start_scan())
        self.folder_combo.bind("<Return>", lambda _e: self._start_scan())
        ttk.Button(top, text="Chọn...", command=self._choose_folder).grid(row=0, column=2, padx=(6, 0))
        self.scan_button = ttk.Button(top, text="Quét lại", command=self._start_scan)
        self.scan_button.grid(row=0, column=3, padx=(6, 0))
        self.progress = ttk.Progressbar(top, mode="determinate", length=160)
        self.progress.grid(row=0, column=4, padx=(10, 0))
        ttk.Label(
            top,
            text="Quét cả thư mục con (bỏ qua thư mục *_work). Lựa chọn tay lưu trong _video_library.json của thư mục.",
            foreground="#666",
        ).grid(row=1, column=0, columnspan=5, sticky="w", pady=(2, 0))

        filters = ttk.Frame(main)
        filters.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        ttk.Label(filters, text="Tìm").pack(side="left")
        ttk.Entry(filters, textvariable=self.search_var, width=22).pack(side="left", padx=(4, 12))
        ttk.Label(filters, text="Hiển thị").pack(side="left")
        ttk.Combobox(
            filters, textvariable=self.view_var, values=(VIEW_TREE, VIEW_FLAT), state="readonly", width=20
        ).pack(side="left", padx=(4, 12))
        ttk.Label(filters, text="Loại").pack(side="left")
        ttk.Combobox(filters, textvariable=self.kind_var, values=list(KINDS), state="readonly", width=10).pack(
            side="left", padx=(4, 12)
        )
        ttk.Label(filters, text="Ngôn ngữ").pack(side="left")
        self.language_combo = ttk.Combobox(filters, textvariable=self.language_var, state="readonly", width=16)
        self.language_combo.pack(side="left", padx=(4, 12))
        quick = ttk.Frame(main)
        quick.grid(row=2, column=0, sticky="ew", pady=(6, 0))
        ttk.Label(quick, text="Lọc nhanh").pack(side="left")
        self.quick_combo = ttk.Combobox(quick, textvariable=self.quick_var, state="readonly", width=30)
        self.quick_combo.pack(side="left", padx=(4, 12))
        # Per platform, combined with each other: e.g. YouTube "Đã đăng" + TikTok "Chưa đăng".
        for label, var, values in (
            ("YouTube", self.youtube_filter_var, POST_STATES),
            ("X", self.x_filter_var, POST_STATES),
            ("TikTok", self.tiktok_filter_var, TIKTOK_STATES),
        ):
            ttk.Label(quick, text=label).pack(side="left")
            ttk.Combobox(quick, textvariable=var, values=values, state="readonly", width=16 if var is self.tiktok_filter_var else 10).pack(
                side="left", padx=(4, 10)
            )
        ttk.Button(quick, text="Bỏ lọc", command=self._clear_filters).pack(side="left", padx=(2, 0))
        self._fill_filter_values()

        summary = ttk.Frame(main)
        summary.grid(row=3, column=0, sticky="ew", pady=(6, 4))
        ttk.Button(summary, text="Thu gọn", command=lambda: self._expand(False)).pack(side="right")
        ttk.Button(summary, text="Mở hết", command=lambda: self._expand(True)).pack(side="right", padx=(0, 6))
        self.tiktok_button = ttk.Button(summary, text="Cập nhật trạng thái TikTok", command=self._refresh_tiktok)
        self.tiktok_button.pack(side="right", padx=(0, 12))
        ttk.Label(summary, textvariable=self.summary_var, font=("Segoe UI", 9, "bold"), wraplength=820).pack(side="left")

        panes = ttk.PanedWindow(main, orient="horizontal")
        panes.grid(row=4, column=0, sticky="nsew")
        left = ttk.PanedWindow(panes, orient="vertical")
        left.add(self._build_tree(left), weight=4)
        left.add(self._build_queues(left), weight=1)
        panes.add(left, weight=3)
        panes.add(self._build_detail(panes), weight=1)

        ttk.Label(main, textvariable=self.status_var).grid(row=5, column=0, sticky="w", pady=(6, 0))

    def _build_tree(self, parent: ttk.PanedWindow) -> ttk.Frame:
        frame = ttk.Frame(parent)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)
        self.tree = ttk.Treeview(
            frame, columns=[c[0] for c in COLUMNS], show="tree headings", selectmode="extended"
        )
        self.tree.heading("#0", text="Tên", command=lambda: self._sort("#0"))
        self.tree.column("#0", width=250, stretch=True)
        for column, title, width in COLUMNS:
            self.tree.heading(column, text=title, command=lambda c=column: self._sort(c))
            self.tree.column(column, width=width, stretch=column in {"folder", "note"})
        self.tree.grid(row=0, column=0, sticky="nsew")
        yscroll = ttk.Scrollbar(frame, orient="vertical", command=self.tree.yview)
        yscroll.grid(row=0, column=1, sticky="ns")
        xscroll = ttk.Scrollbar(frame, orient="horizontal", command=self.tree.xview)
        xscroll.grid(row=1, column=0, sticky="ew")
        self.tree.configure(yscrollcommand=yscroll.set, xscrollcommand=xscroll.set)
        self.tree.tag_configure("todo", foreground="#b45309")
        self.tree.tag_configure("folder", foreground="#1d4ed8")
        self.tree.bind("<<TreeviewSelect>>", lambda _e: self._show_detail())
        self.tree.bind("<Double-1>", self._on_double_click)
        self.tree.bind("<Button-3>", self._on_right_click)
        self.tree.bind("<ButtonPress-1>", self._drag_press)
        self.tree.bind("<B1-Motion>", self._drag_motion)
        self.tree.bind("<ButtonRelease-1>", self._drag_release)
        self.menu = tk.Menu(self.tree, tearoff=False)
        self.menu.add_command(label="Mở file", command=self._open_file)
        self.menu.add_command(label="Mở thư mục", command=self._open_folder)
        self.menu.add_command(label="Copy đường dẫn", command=self._copy_paths)
        self.menu.add_separator()
        self.menu.add_command(label="Ghép thành 1 nội dung nhiều ngôn ngữ", command=self._link)
        self.menu.add_command(label="Tách khỏi nhóm", command=self._unlink)
        self.menu.add_separator()
        self.menu.add_command(label="Upload video đã chọn...", command=self._upload)
        self.menu.add_separator()
        self.menu.add_command(label="Localize bằng TTS For Free...", command=self._localize_selected)
        self.menu.add_command(label="Thêm vào Chờ localize", command=lambda: self._add_to_queue(QUEUE_LOCALIZE))
        self.menu.add_command(label="Thêm vào Chờ tạo short", command=lambda: self._add_to_queue(QUEUE_SHORTS))
        ttk.Label(
            frame,
            text="Cam = video dài chưa có short. Double-click = mở video. Chuột phải = thêm thao tác. "
            "Chọn nhiều dòng bằng Ctrl/Shift.",
            foreground="#666",
        ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(4, 0))
        return frame

    def _build_detail(self, parent: ttk.PanedWindow) -> ttk.Frame:
        frame = ttk.Frame(parent, padding=(10, 0, 0, 0))
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(3, weight=1)
        ttk.Label(frame, textvariable=self.detail_title_var, font=("Segoe UI", 10, "bold"), wraplength=330).grid(
            row=0, column=0, sticky="w"
        )
        ttk.Label(frame, textvariable=self.detail_info_var, justify="left", wraplength=330).grid(
            row=1, column=0, sticky="w", pady=(4, 6)
        )
        buttons = ttk.Frame(frame)
        buttons.grid(row=2, column=0, sticky="w")
        ttk.Button(buttons, text="Mở file", command=self._open_file).pack(side="left")
        ttk.Button(buttons, text="Mở thư mục", command=self._open_folder).pack(side="left", padx=(6, 0))
        self.studio_button = ttk.Button(buttons, text="Mở YouTube Studio", command=self._open_studio)
        self.studio_button.pack(side="left", padx=(6, 0))

        related = ttk.LabelFrame(frame, text="Liên quan (double-click để chọn)", padding=4)
        related.grid(row=3, column=0, sticky="nsew", pady=(8, 0))
        related.columnconfigure(0, weight=1)
        related.rowconfigure(0, weight=1)
        self.related = tk.Listbox(related, height=8, activestyle="none")
        self.related.grid(row=0, column=0, sticky="nsew")
        self.related.bind("<Double-1>", self._go_related)
        self.related_paths: list[str] = []

        edit = ttk.LabelFrame(frame, text="Sửa cho các dòng đang chọn", padding=6)
        edit.grid(row=4, column=0, sticky="ew", pady=(8, 0))
        edit.columnconfigure(1, weight=1)
        ttk.Label(edit, text="Ngôn ngữ").grid(row=0, column=0, sticky="w")
        ttk.Combobox(
            edit,
            textvariable=self.set_language_var,
            values=[AUTO] + [language_choice(code) for code in LANGUAGE_NAMES],
            width=20,
        ).grid(row=0, column=1, sticky="ew", padx=(6, 0))
        ttk.Button(edit, text="Đặt", command=self._set_language).grid(row=0, column=2, padx=(6, 0))
        ttk.Label(edit, text="Loại").grid(row=1, column=0, sticky="w", pady=(4, 0))
        ttk.Combobox(edit, textvariable=self.set_kind_var, values=list(KIND_CHOICES), state="readonly").grid(
            row=1, column=1, sticky="ew", padx=(6, 0), pady=(4, 0)
        )
        ttk.Button(edit, text="Đặt", command=self._set_kind).grid(row=1, column=2, padx=(6, 0), pady=(4, 0))
        ttk.Label(edit, text="Short").grid(row=2, column=0, sticky="w", pady=(4, 0))
        ttk.Combobox(edit, textvariable=self.set_shorts_var, values=list(SHORT_CHOICES), state="readonly").grid(
            row=2, column=1, sticky="ew", padx=(6, 0), pady=(4, 0)
        )
        ttk.Button(edit, text="Đặt", command=self._set_shorts).grid(row=2, column=2, padx=(6, 0), pady=(4, 0))
        ttk.Label(edit, text="Ghi chú").grid(row=3, column=0, sticky="w", pady=(4, 0))
        note = ttk.Entry(edit, textvariable=self.note_var)
        note.grid(row=3, column=1, sticky="ew", padx=(6, 0), pady=(4, 0))
        note.bind("<Return>", lambda _e: self._set_note())
        ttk.Button(edit, text="Lưu", command=self._set_note).grid(row=3, column=2, padx=(6, 0), pady=(4, 0))
        group = ttk.Frame(edit)
        group.grid(row=4, column=0, columnspan=3, sticky="ew", pady=(8, 0))
        ttk.Button(group, text="Ghép thành 1 nội dung nhiều ngôn ngữ", command=self._link).pack(fill="x")
        ttk.Button(group, text="Tách khỏi nhóm", command=self._unlink).pack(fill="x", pady=(4, 0))
        ttk.Label(
            edit,
            text="Ghép: chọn các bản cùng nội dung khác ngôn ngữ (vd video EN gốc + bản ES localize), "
            "để tool biết video nào đã có bản Tây Ban Nha / đã có short.",
            foreground="#666",
            wraplength=320,
        ).grid(row=5, column=0, columnspan=3, sticky="w", pady=(6, 0))

        actions = ttk.Frame(frame)
        actions.grid(row=5, column=0, sticky="ew", pady=(8, 0))
        ttk.Button(actions, text="Upload video đã chọn...", command=self._upload).pack(side="left")
        ttk.Button(actions, text="Copy đường dẫn", command=self._copy_paths).pack(side="left", padx=(6, 0))
        ttk.Button(actions, text="Localize (API)...", command=self._localize_selected).pack(side="left", padx=(6, 0))
        return frame

    def _fill_filter_values(self) -> None:
        codes = list(MAIN_LANGUAGES)
        if self.library:
            found = {entry.language for entry in self.library.entries.values() if entry.language}
            codes += sorted(found - set(codes))
        self.language_combo.configure(values=[ALL] + [language_choice(code) for code in codes] + [UNKNOWN_LANGUAGE])
        self.quick_filters = self._quick_filters(codes)
        self.quick_combo.configure(values=list(self.quick_filters))

    def _quick_filters(self, codes: list[str]) -> dict[str, Callable[[VideoEntry], bool]]:
        library = lambda: self.library  # noqa: E731 - read at filter time
        filters: dict[str, Callable[[VideoEntry], bool]] = {
            ALL: lambda e: True,
            "Video dài chưa có short": lambda e: e.kind == KIND_LONG and not library().short_state(e),
            "Video dài đã có short": lambda e: e.kind == KIND_LONG and library().short_state(e) == SHORTS_DONE,
        }
        for code in codes:
            filters[f"Chưa có bản {language_label(code)}"] = (
                lambda e, code=code: e.language != code and library().missing_language(e, code)
            )
        filters.update({
            "Chưa rõ ngôn ngữ": lambda e: not e.language,
            "Chưa có SRT": lambda e: e.srt is None,
            "Chưa có title/description": lambda e: e.meta is None,
            "Có bản copy ở thư mục khác": lambda e: bool(library().copies(e)),
            "Đang trong Chờ localize": lambda e: library().in_queue(QUEUE_LOCALIZE, e),
            "Đang trong Chờ tạo short": lambda e: library().in_queue(QUEUE_SHORTS, e),
        })
        return filters

    # ---------- settings ----------
    def _load_settings(self) -> None:
        data = self.settings.load()
        self.recent = [str(p) for p in data.get("recent", []) if isinstance(p, str)][:MAX_RECENT]
        self.folder_combo.configure(values=self.recent)
        self.folder_var.set(str(data.get("folder", "")) or (self.recent[0] if self.recent else ""))
        if data.get("view") in (VIEW_TREE, VIEW_FLAT):
            self.view_var.set(data["view"])

    def _save_settings(self) -> None:
        folder = self.folder_var.get().strip()
        if folder:
            self.recent = [folder] + [p for p in self.recent if p.lower() != folder.lower()]
            self.recent = self.recent[:MAX_RECENT]
            self.folder_combo.configure(values=self.recent)
        try:
            self.settings.save({"folder": folder, "recent": self.recent, "view": self.view_var.get()})
        except OSError:
            pass

    # ---------- scan ----------
    def _choose_folder(self) -> None:
        path = filedialog.askdirectory(parent=self.window, title="Chọn thư mục chứa video", initialdir=self.folder_var.get() or None)
        if path:
            self.folder_var.set(str(Path(path)))
            self._start_scan()

    def _start_scan(self) -> None:
        if self.worker and self.worker.is_alive():
            return
        folder = Path(self.folder_var.get().strip().strip('"'))
        if not folder.is_dir():
            messagebox.showerror("Không thấy thư mục", f"Thư mục không tồn tại:\n{folder}", parent=self.window)
            return
        self.folder_var.set(str(folder))
        self._save_settings()
        self.cancel_event.clear()
        self.scan_button.configure(state="disabled")
        self.progress["value"] = 0
        self.status_var.set("Đang quét...")
        self.worker = threading.Thread(target=self._scan_job, args=(folder,), daemon=True)
        self.worker.start()

    def _refresh_tiktok(self) -> None:
        """Drafts posted later in the TikTok app: ask TikTok, then rescan."""
        if self.worker and self.worker.is_alive():
            return
        self.cancel_event.clear()
        self.tiktok_button.configure(state="disabled")
        self.status_var.set("Đang hỏi TikTok trạng thái các draft...")

        def run() -> None:
            try:
                result = tiktok_upload.refresh_history(lambda _m: None, self.cancel_event)
            except InterruptedError:
                return
            except Exception as exc:
                traceback.print_exc()
                self.events.put(("error", str(exc)))
            else:
                self.events.put(("tiktok", result))

        self.worker = threading.Thread(target=run, daemon=True)
        self.worker.start()

    def _scan_job(self, folder: Path) -> None:
        try:
            library = scan(folder, lambda text, pct: self.events.put(("progress", (text, pct))), self.cancel_event)
        except InterruptedError:
            return
        except Exception as exc:
            traceback.print_exc()
            self.events.put(("error", str(exc)))
        else:
            self.events.put(("done", library))

    def _flush_events(self) -> None:
        if self.closed:
            return
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "progress":
                    text, pct = payload
                    if text:
                        self.status_var.set(text)
                    self.progress["value"] = pct
                elif kind == "done":
                    self.scan_button.configure(state="normal")
                    self.library = payload
                    self._fill_filter_values()
                    self._render()
                    self.status_var.set(f"Đã quét {len(payload.entries)} video trong {payload.root}.")
                    if self._scan_note:
                        self.status_var.set(self._scan_note)
                        self._scan_note = ""
                elif kind == "copied":
                    copied, skipped, errors, folder = payload
                    self.progress["value"] = 0
                    self.status_var.set(
                        f"Đã copy {copied} video vào {folder}" + (f", {skipped} đã có sẵn" if skipped else "") + "."
                    )
                    if errors:
                        messagebox.showwarning("Copy file", "\n".join(errors[:10]), parent=self.window)
                elif kind == "tiktok":
                    checked, posted, errors = payload
                    self.tiktok_button.configure(state="normal")
                    self._scan_note = f"TikTok: đã kiểm tra {checked} draft, {posted} draft mới được đăng."
                    self.status_var.set(self._scan_note)
                    if errors:
                        messagebox.showwarning("Cập nhật trạng thái TikTok", "\n".join(errors[:10]), parent=self.window)
                    # The refresh thread posts this right before it ends; a scan only starts once it has.
                    if self.worker:
                        self.worker.join(2)
                    self._start_scan()
                elif kind == "error":
                    self.scan_button.configure(state="normal")
                    self.tiktok_button.configure(state="normal")
                    self.status_var.set(f"Lỗi khi quét: {payload}")
                    messagebox.showerror("Lỗi khi quét", str(payload), parent=self.window)
        except queue.Empty:
            pass
        self.window.after(120, self._flush_events)

    # ---------- list ----------
    def _clear_filters(self) -> None:
        for var in (
            self.kind_var, self.language_var, self.quick_var,
            self.youtube_filter_var, self.x_filter_var, self.tiktok_filter_var,
        ):
            var.set(ALL)
        self.search_var.set("")

    def _schedule_filter(self) -> None:
        if self._filter_job:
            self.window.after_cancel(self._filter_job)
        self._filter_job = self.window.after(200, self._render)

    def _visible(self) -> list[VideoEntry]:
        if not self.library:
            return []
        kind = KINDS.get(self.kind_var.get(), "")
        language = self.language_var.get()
        code = "" if language in (ALL, UNKNOWN_LANGUAGE) else language.split(" - ")[0]
        quick = self.quick_filters.get(self.quick_var.get(), self.quick_filters[ALL])
        words = self.search_var.get().lower().split()
        result = []
        for entry in self.library.entries.values():
            if kind and entry.kind != kind:
                continue
            if language == UNKNOWN_LANGUAGE and entry.language:
                continue
            if code and entry.language != code:
                continue
            haystack = f"{entry.rel} {entry.title} {entry.note}".lower()
            if words and not all(word in haystack for word in words):
                continue
            if not self._platform_match(entry):
                continue
            if quick(entry):
                result.append(entry)
        return sorted(result, key=self._sort_key, reverse=self.sort_reverse)

    def _platform_match(self, entry: VideoEntry) -> bool:
        for var, posted in ((self.youtube_filter_var, entry.youtube_id), (self.x_filter_var, entry.x_post_id)):
            if var.get() == POSTED and not posted or var.get() == NOT_POSTED and posted:
                return False
        state = self.tiktok_filter_var.get()
        if state == POSTED:
            return entry.tiktok_status == "PUBLISH_COMPLETE"
        if state == TIKTOK_DRAFT:
            return bool(entry.tiktok_id) and entry.tiktok_status != "PUBLISH_COMPLETE"
        if state == NOT_POSTED:
            return not entry.tiktok_id
        return True

    @staticmethod
    def _tiktok_text(entry: VideoEntry) -> str:
        if not entry.tiktok_id:
            return ""
        return "✓ Đã đăng" if entry.tiktok_status == "PUBLISH_COMPLETE" else "Draft"

    def _sort(self, column: str) -> None:
        self.sort_reverse = not self.sort_reverse if self.sort_column == column else False
        self.sort_column = column
        self._render()

    def _sort_key(self, entry: VideoEntry) -> Any:
        values = self._values(entry)
        column = self.sort_column
        if column == "duration":
            return entry.duration
        if column in {c[0] for c in COLUMNS}:
            return (str(values[[c[0] for c in COLUMNS].index(column)]).lower(), entry.rel.lower())
        return entry.rel.lower()

    def _values(self, entry: VideoEntry) -> tuple[str, ...]:
        library = self.library
        assert library is not None
        versions = [code.upper() for code in library.languages(entry)]
        if entry.kind == KIND_LONG:
            state = library.short_state(entry)
            made = len(library.shorts_made(entry))
            shorts = (
                f"{made} short" if made else "Đã làm" if state == SHORTS_DONE else "Không cần" if state == SHORTS_SKIP else "Chưa có"
            )
        else:
            shorts = "từ video dài" if entry.sources else "-"
        return (
            "Short" if entry.kind == KIND_SHORT else "Video dài",
            entry.language.upper() if entry.language else "?",
            " · ".join(versions) if len(versions) > 1 else "-",
            shorts,
            format_duration(entry.duration),
            "✓" if entry.srt else "",
            "✓" if entry.meta else "",
            "✓" if entry.youtube_id else "",
            "✓" if entry.x_post_id else "",
            self._tiktok_text(entry),
            entry.folder or ".",
            entry.note,
        )

    def _render(self) -> None:
        self._filter_job = None
        if not self.library:
            return
        selected = [iid for iid in self.tree.selection() if iid.startswith("v:")]
        open_folders = {iid for iid in self._folder_nodes() if self.tree.item(iid, "open")}
        self.tree.delete(*self.tree.get_children())
        entries = self._visible()
        flat = self.view_var.get() == VIEW_FLAT
        self.tree.configure(
            displaycolumns=[c[0] for c in COLUMNS if c[0] != "folder" or flat]
        )
        filtered = self.quick_var.get() != ALL or self.search_var.get().strip() or self.kind_var.get() != ALL or self.language_var.get() != ALL
        if flat:
            for entry in entries:
                self._insert(entry, "")
        else:
            counts: dict[str, int] = {}
            for entry in entries:
                parts = entry.folder.split("/") if entry.folder else []
                for depth in range(len(parts) + 1):
                    key = "/".join(parts[:depth])
                    counts[key] = counts.get(key, 0) + 1
            for folder in sorted({entry.folder for entry in entries}, key=str.lower):
                self._ensure_folder(folder, counts, open_folders, bool(filtered))
            # Stable: keeps the chosen column order inside each folder.
            for entry in sorted(entries, key=lambda e: e.folder.lower()):
                self._insert(entry, "d:" + entry.folder if entry.folder else "")
        keep = [iid for iid in selected if self.tree.exists(iid)]
        if keep:
            self.tree.selection_set(keep)
            self.tree.see(keep[0])
        self._update_summary(entries)
        self._show_detail()
        self._refresh_queues()

    def _folder_nodes(self) -> list[str]:
        nodes: list[str] = []
        stack = list(self.tree.get_children())
        while stack:
            iid = stack.pop()
            if iid.startswith("d:"):
                nodes.append(iid)
                stack.extend(self.tree.get_children(iid))
        return nodes

    def _ensure_folder(self, folder: str, counts: dict[str, int], open_folders: set[str], open_all: bool) -> None:
        if not folder or self.tree.exists("d:" + folder):
            return
        parent = folder.rpartition("/")[0]
        self._ensure_folder(parent, counts, open_folders, open_all)
        iid = "d:" + folder
        is_open = open_all or iid in open_folders or "/" not in folder and not open_folders
        self.tree.insert(
            "d:" + parent if parent else "", "end", iid=iid,
            text=f"📁 {folder.rpartition('/')[2]}  ({counts.get(folder, 0)})", open=is_open, tags=("folder",),
        )

    def _insert(self, entry: VideoEntry, parent: str) -> None:
        assert self.library is not None
        todo = entry.kind == KIND_LONG and not self.library.short_state(entry)
        self.tree.insert(
            parent, "end", iid="v:" + entry.rel, text=entry.path.name, values=self._values(entry),
            tags=("todo",) if todo else (),
        )

    def _expand(self, value: bool) -> None:
        for iid in self._folder_nodes():
            self.tree.item(iid, open=value)

    def _update_summary(self, shown: list[VideoEntry]) -> None:
        library = self.library
        assert library is not None
        entries = list(library.entries.values())
        longs = [e for e in entries if e.kind == KIND_LONG]
        no_short = sum(1 for e in longs if not library.short_state(e))
        missing = {code: sum(1 for e in longs if e.language != code and library.missing_language(e, code)) for code in MAIN_LANGUAGES}
        self.summary_var.set(
            f"Đang hiện {len(shown)}/{len(entries)} video · {len(longs)} video dài, {len(entries) - len(longs)} short · "
            f"{no_short} video dài chưa có short · video dài chưa có bản: "
            + ", ".join(f"{code.upper()} {count}" for code, count in missing.items())
            + f" · đã lên YouTube {sum(1 for e in entries if e.youtube_id)}, X {sum(1 for e in entries if e.x_post_id)}, "
            f"TikTok {sum(1 for e in entries if e.tiktok_id)}"
        )

    # ---------- detail ----------
    def _selected(self) -> list[VideoEntry]:
        if not self.library:
            return []
        result = []
        for iid in self.tree.selection():
            if iid.startswith("v:") and iid[2:] in self.library.entries:
                result.append(self.library.entries[iid[2:]])
            elif iid.startswith("d:"):
                prefix = iid[2:] + "/"
                result.extend(e for e in self._visible() if (e.folder + "/").startswith(prefix))
        return list({entry.rel: entry for entry in result}.values())

    def _show_detail(self) -> None:
        self.related.delete(0, "end")
        self.related_paths = []
        entries = self._selected()
        library = self.library
        if not entries or library is None:
            self.detail_title_var.set("Chọn một video để xem chi tiết.")
            self.detail_info_var.set("")
            self.studio_button.configure(state="disabled")
            return
        if len(entries) > 1:
            self.detail_title_var.set(f"Đang chọn {len(entries)} video")
            self.detail_info_var.set("Phần 'Sửa cho các dòng đang chọn' áp dụng cho tất cả video này.")
            self.studio_button.configure(state="disabled")
            self.note_var.set("")
            return
        entry = entries[0]
        self.detail_title_var.set(entry.path.name)
        lines = [
            f"Thư mục: {entry.folder or '.'}",
            f"Loại: {'Short' if entry.kind == KIND_SHORT else 'Video dài'}"
            + (" (bạn đặt)" if entry.kind_manual else "")
            + f" · {format_duration(entry.duration)}"
            + (f" · {entry.width}x{entry.height}" if entry.width else ""),
            f"Ngôn ngữ: {language_label(entry.language)}" + (f" (theo {entry.language_from})" if entry.language_from else ""),
            "Có: " + (", ".join(name for name, ok in (("SRT", entry.srt), ("title/desc", entry.meta), ("thumbnail", entry.thumbnail)) if ok) or "chưa có SRT, title, thumbnail"),
        ]
        if entry.title:
            lines.append(f"Title: {entry.title}")
        lines.append(f"YouTube: {entry.youtube_id}" if entry.youtube_id else "YouTube: chưa up (theo lịch sử tool)")
        lines.append(f"X: {entry.x_post_id}" if entry.x_post_id else "X: chưa đăng")
        if entry.tiktok_id:
            state = "đã đăng" if entry.tiktok_status == "PUBLISH_COMPLETE" else "draft trong hộp thư app (chưa đăng)"
            lines.append(f"TikTok: {state}")
        else:
            lines.append("TikTok: chưa gửi")
        if entry.probe_error:
            lines.append(f"Không đọc được video: {entry.probe_error}")
        self.detail_info_var.set("\n".join(lines))
        self.studio_button.configure(state="normal" if entry.youtube_id else "disabled")
        self.note_var.set(entry.note)
        self.set_language_var.set(language_choice(entry.language) if entry.language_from == FROM_MANUAL else AUTO)

        def add(label: str, rel: str) -> None:
            self.related.insert("end", label)
            self.related_paths.append(rel)

        for member in library.members(entry):
            if member is not entry and member not in library.copies(entry):
                add(f"[{member.language.upper() or '?'}] Bản ngôn ngữ: {member.rel}", member.rel)
        for copy in library.copies(entry):
            add(f"Bản copy: {copy.rel}", copy.rel)
        for rel in library.shorts_made(entry):
            add(f"Short: {rel}", rel)
        for rel in entry.sources:
            add(f"Cắt/ghép từ: {rel}", rel)
        if not self.related_paths:
            self.related.insert("end", "(chưa có bản ngôn ngữ, short hay video gốc liên quan)")

    def _go_related(self, _event: object = None) -> None:
        index = self.related.curselection()
        if not index or index[0] >= len(self.related_paths) or not self.library:
            return
        rel = self.related_paths[index[0]]
        if rel in self.library.entries:
            self._reveal(rel)
        elif Path(rel).is_file():
            os.startfile(rel)  # type: ignore[attr-defined]

    # ---------- to-do queues (drag videos in) ----------
    def _build_queues(self, parent: ttk.PanedWindow) -> ttk.Frame:
        frame = ttk.Frame(parent, padding=(0, 6, 0, 0))
        frame.columnconfigure(0, weight=1)
        frame.columnconfigure(1, weight=1)
        frame.rowconfigure(0, weight=1)
        self.queue_boxes: dict[str, ttk.LabelFrame] = {}
        self.queue_lists: dict[str, tk.Listbox] = {}
        self.queue_rows: dict[str, list[int]] = {}
        for column, name in enumerate(QUEUES):
            box = ttk.LabelFrame(frame, text=QUEUE_TITLES[name], padding=4)
            box.grid(row=0, column=column, sticky="nsew", padx=(0, 6) if column == 0 else (0, 0))
            box.columnconfigure(0, weight=1)
            box.rowconfigure(1, weight=1)
            top = ttk.Frame(box)
            top.grid(row=0, column=0, columnspan=2, sticky="ew")
            if name == QUEUE_LOCALIZE:
                ttk.Label(top, text="Ngôn ngữ đích khi thêm").pack(side="left")
                ttk.Combobox(
                    top, textvariable=self.target_var, values=list(LANGUAGE_NAMES), width=6
                ).pack(side="left", padx=(4, 0))
            else:
                ttk.Label(top, text="Video dài cần cắt / viết lại thành short").pack(side="left")
            listbox = tk.Listbox(box, height=5, selectmode="extended", activestyle="none")
            listbox.grid(row=1, column=0, sticky="nsew", pady=(4, 0))
            scroll = ttk.Scrollbar(box, orient="vertical", command=listbox.yview)
            scroll.grid(row=1, column=1, sticky="ns", pady=(4, 0))
            listbox.configure(yscrollcommand=scroll.set)
            listbox.bind("<Double-1>", lambda _e, n=name: self._reveal_queued(n))
            listbox.bind("<Delete>", lambda _e, n=name: self._remove_queued(n))
            buttons = ttk.Frame(box)
            buttons.grid(row=2, column=0, columnspan=2, sticky="w", pady=(4, 0))
            ttk.Button(buttons, text="Bỏ khỏi danh sách", command=lambda n=name: self._remove_queued(n)).pack(side="left")
            ttk.Button(buttons, text="Bỏ mục đã xong", command=lambda n=name: self._remove_done(n)).pack(
                side="left", padx=(4, 0)
            )
            ttk.Button(buttons, text="Copy đường dẫn", command=lambda n=name: self._copy_queued(n)).pack(
                side="left", padx=(4, 0)
            )
            ttk.Button(buttons, text="Copy file ra thư mục...", command=lambda n=name: self._export_queued(n)).pack(
                side="left", padx=(4, 0)
            )
            if name == QUEUE_LOCALIZE:
                ttk.Button(buttons, text="Localize bằng API...", command=self._localize_queued).pack(
                    side="left", padx=(4, 0)
                )
            self.queue_boxes[name] = box
            self.queue_lists[name] = listbox
        ttk.Label(
            frame,
            text="Kéo video (hoặc cả thư mục) từ bảng thả vào ô bên dưới, hoặc chuột phải → Thêm vào... "
            "Mục có ✓ là đã xong (đã có bản ngôn ngữ đích / đã có short).",
            foreground="#666",
        ).grid(row=1, column=0, columnspan=2, sticky="w", pady=(4, 0))
        return frame

    def _refresh_queues(self) -> None:
        library = self.library
        for name in QUEUES:
            listbox = self.queue_lists[name]
            listbox.delete(0, "end")
            self.queue_rows[name] = []
            if library is None:
                self.queue_boxes[name].configure(text=QUEUE_TITLES[name])
                continue
            done = 0
            for index, item in enumerate(library.queue(name)):
                entry = library.entries.get(item["rel"])
                if entry is None:
                    continue
                finished = library.queue_done(name, item)
                done += finished
                target = f"  → {item.get('target', '').upper()}" if name == QUEUE_LOCALIZE else ""
                listbox.insert(
                    "end",
                    f"{'✓ ' if finished else ''}{entry.path.name}{target}   "
                    f"({entry.language.upper() or '?'} · {format_duration(entry.duration)} · {entry.folder or '.'})",
                )
                if finished:
                    listbox.itemconfigure("end", foreground="#15803d")
                self.queue_rows[name].append(index)
            waiting = len(self.queue_rows[name]) - done
            self.queue_boxes[name].configure(text=f"{QUEUE_TITLES[name]} ({waiting} chờ, {done} xong)")

    def _queued_indexes(self, name: str, all_when_empty: bool = False) -> list[int]:
        picked = list(self.queue_lists[name].curselection())
        rows = self.queue_rows.get(name, [])
        if not picked and all_when_empty:
            return list(rows)
        return [rows[i] for i in picked if i < len(rows)]

    def _add_to_queue(self, name: str, entries: list[VideoEntry] | None = None) -> None:
        if not self.library:
            return
        if self.worker and self.worker.is_alive():
            self.status_var.set("Đang quét, chờ quét xong rồi sửa.")
            return
        entries = self._selected() if entries is None else entries
        if not entries:
            self.status_var.set("Chọn video trong bảng trước.")
            return
        target = self.target_var.get().strip().lower() or DEFAULT_TARGET
        added = self.library.add_to_queue(name, [entry.rel for entry in entries], target)
        self._refresh_queues()
        where = QUEUE_TITLES[name] + (f" (→ {target.upper()})" if name == QUEUE_LOCALIZE else "")
        skipped = len(entries) - added
        self.status_var.set(
            f"Đã thêm {added} video vào {where}" + (f", {skipped} video đã có sẵn." if skipped else ".")
        )

    def _remove_queued(self, name: str) -> None:
        indexes = self._queued_indexes(name)
        if self.library and indexes:
            self.library.remove_from_queue(name, indexes)
            self._refresh_queues()

    def _remove_done(self, name: str) -> None:
        if not self.library:
            return
        items = self.library.queue(name)
        indexes = [i for i, item in enumerate(items) if self.library.queue_done(name, item)]
        if indexes:
            self.library.remove_from_queue(name, indexes)
            self._refresh_queues()
        self.status_var.set(f"Đã bỏ {len(indexes)} mục đã xong khỏi {QUEUE_TITLES[name]}.")

    def _queued_paths(self, name: str) -> list[Path]:
        """Picked rows of the list, or the whole list when none is picked."""
        if not self.library:
            return []
        items = self.library.queue(name)
        return [
            self.library.entries[items[i]["rel"]].path
            for i in self._queued_indexes(name, all_when_empty=True)
            if items[i]["rel"] in self.library.entries
        ]

    def _copy_queued(self, name: str) -> None:
        paths = self._queued_paths(name)
        if paths:
            self.window.clipboard_clear()
            self.window.clipboard_append("\n".join(str(path) for path in paths))
            self.status_var.set(f"Đã copy {len(paths)} đường dẫn.")

    def _export_queued(self, name: str) -> None:
        """Copy the waiting videos (+ their SRT) into a folder, e.g. to feed another tool."""
        paths = self._queued_paths(name)
        if not paths:
            return
        target = filedialog.askdirectory(parent=self.window, title="Copy video vào thư mục")
        if not target:
            return
        folder = Path(target)
        self.status_var.set(f"Đang copy {len(paths)} video...")

        def run() -> None:
            copied = skipped = 0
            errors: list[str] = []
            for index, path in enumerate(paths, start=1):
                for source in (path, path.with_suffix(".srt")):
                    if not source.is_file():
                        continue
                    destination = folder / source.name
                    try:
                        if destination.is_file() and destination.stat().st_size == source.stat().st_size:
                            skipped += source == path
                            continue
                        shutil.copy2(source, destination)
                        copied += source == path
                    except OSError as exc:
                        errors.append(f"{source.name}: {exc}")
                self.events.put(("progress", (f"Đang copy {index}/{len(paths)}...", index / len(paths) * 100)))
            self.events.put(("copied", (copied, skipped, errors, folder)))

        threading.Thread(target=run, daemon=True).start()

    def _reveal_queued(self, name: str) -> None:
        indexes = self._queued_indexes(name)
        if indexes and self.library:
            self._reveal(self.library.queue(name)[indexes[0]]["rel"])

    # ----- drag rows from the table into a queue -----
    def _drag_press(self, event: tk.Event) -> str | None:
        row = self.tree.identify_row(event.y)
        self._drag = {"x": event.x_root, "y": event.y_root, "active": False, "row": "", "region": self.tree.identify_region(event.x, event.y)}
        if self._drag["region"] not in ("tree", "cell"):
            return None
        # Pressing on a row of a multi-selection keeps the selection so all of it can be dragged.
        if row and row in self.tree.selection() and len(self.tree.selection()) > 1 and not event.state & 0x0005:
            self._drag["row"] = row
            return "break"
        return None

    def _drag_motion(self, event: tk.Event) -> None:
        drag = getattr(self, "_drag", None)
        if not drag or drag["region"] not in ("tree", "cell") or not self.tree.selection():
            return
        if not drag["active"] and abs(event.x_root - drag["x"]) + abs(event.y_root - drag["y"]) > 10:
            drag["active"] = True
            self.tree.configure(cursor="hand2")
        if drag["active"]:
            hover = self._drop_target(event.x_root, event.y_root)
            for name, listbox in self.queue_lists.items():
                listbox.configure(background="#e0f2fe" if name == hover else "white")

    def _drag_release(self, event: tk.Event) -> None:
        drag = getattr(self, "_drag", None)
        self._drag = None
        if not drag:
            return
        if drag["active"]:
            self.tree.configure(cursor="")
            for listbox in self.queue_lists.values():
                listbox.configure(background="white")
            name = self._drop_target(event.x_root, event.y_root)
            if name:
                self._add_to_queue(name)
        elif drag["row"] and self.tree.exists(drag["row"]):
            self.tree.selection_set(drag["row"])

    def _drop_target(self, x: int, y: int) -> str:
        widget = self.window.winfo_containing(x, y)
        boxes = {str(box): name for name, box in self.queue_boxes.items()}
        while widget is not None:
            if str(widget) in boxes:
                return boxes[str(widget)]
            widget = widget.master
        return ""

    def _reveal(self, rel: str) -> None:
        """Show a video in the table (clearing the filters if they hide it)."""
        if not self.library:
            return
        iid = "v:" + rel
        if rel in self.library.entries and not self.tree.exists(iid):
            self._clear_filters()
            self._render()
        if self.tree.exists(iid):
            parent = self.tree.parent(iid)
            while parent:
                self.tree.item(parent, open=True)
                parent = self.tree.parent(parent)
            self.tree.selection_set(iid)
            self.tree.see(iid)

    # ---------- edits ----------
    def _edit(self, action: Callable[[list[str]], None], need: int = 1) -> None:
        if self.worker and self.worker.is_alive():
            # A running scan saves the catalog when it ends and would drop this edit.
            self.status_var.set("Đang quét, chờ quét xong rồi sửa.")
            return
        entries = self._selected()
        if len(entries) < need or not self.library:
            messagebox.showinfo(
                "Chưa chọn video", f"Chọn ít nhất {need} video trong danh sách.", parent=self.window
            )
            return
        action([entry.rel for entry in entries])
        self.library.recompute()
        self._fill_filter_values()
        self._render()
        self.status_var.set(f"Đã lưu cho {len(entries)} video.")

    def _set_language(self) -> None:
        text = self.set_language_var.get().strip()
        code = "" if text in ("", AUTO) else text.split(" - ")[0].strip().lower()
        self._edit(lambda rels: self.library.set_field(rels, "language", code))  # type: ignore[union-attr]

    def _set_kind(self) -> None:
        value = KIND_CHOICES.get(self.set_kind_var.get(), "")
        self._edit(lambda rels: self.library.set_field(rels, "kind", value))  # type: ignore[union-attr]

    def _set_shorts(self) -> None:
        value = SHORT_CHOICES.get(self.set_shorts_var.get(), "")
        self._edit(lambda rels: self.library.set_field(rels, "shorts", value))  # type: ignore[union-attr]

    def _set_note(self) -> None:
        value = self.note_var.get().strip()
        self._edit(lambda rels: self.library.set_field(rels, "note", value))  # type: ignore[union-attr]

    def _link(self) -> None:
        self._edit(lambda rels: self.library.link(rels), need=2)  # type: ignore[union-attr]

    def _unlink(self) -> None:
        self._edit(lambda rels: self.library.unlink(rels))  # type: ignore[union-attr]

    # ---------- actions ----------
    def _on_double_click(self, event: tk.Event) -> None:
        iid = self.tree.identify_row(event.y)
        if iid.startswith("v:"):
            self._open_file()

    def _on_right_click(self, event: tk.Event) -> None:
        iid = self.tree.identify_row(event.y)
        if iid and iid not in self.tree.selection():
            self.tree.selection_set(iid)
        self.menu.tk_popup(event.x_root, event.y_root)

    def _open_file(self) -> None:
        entries = self._selected()
        if entries:
            os.startfile(entries[0].path)  # type: ignore[attr-defined]

    def _open_folder(self) -> None:
        entries = self._selected()
        if entries:
            subprocess.Popen(["explorer", "/select,", str(entries[0].path)])

    def _open_studio(self) -> None:
        entries = self._selected()
        if entries and entries[0].youtube_id:
            webbrowser.open(studio_url(entries[0].youtube_id))

    def _copy_paths(self) -> None:
        entries = self._selected()
        if not entries:
            return
        self.window.clipboard_clear()
        self.window.clipboard_append("\n".join(str(entry.path) for entry in entries))
        self.status_var.set(f"Đã copy {len(entries)} đường dẫn.")

    # ---------- localize with the TTS For Free API ----------
    def _localize_selected(self) -> None:
        entries = self._selected()
        if not entries:
            messagebox.showinfo("Chưa chọn video", "Chọn video (hoặc thư mục) cần localize trong bảng.", parent=self.window)
            return
        self._open_localize([SourceVideo(e.path, e.language, e.duration, None, e.rel) for e in entries])

    def _localize_queued(self) -> None:
        """Waiting items of "Chờ localize" (picked rows, else every item not done), each with its target."""
        if not self.library:
            return
        items = self.library.queue(QUEUE_LOCALIZE)
        indexes = self._queued_indexes(QUEUE_LOCALIZE)
        if not indexes:
            indexes = [
                i for i in self.queue_rows.get(QUEUE_LOCALIZE, [])
                if not self.library.queue_done(QUEUE_LOCALIZE, items[i])
            ]
        videos: dict[str, SourceVideo] = {}
        for index in indexes:
            item = items[index]
            entry = self.library.entries.get(item["rel"])
            if entry is None:
                continue
            video = videos.setdefault(entry.rel, SourceVideo(entry.path, entry.language, entry.duration, set(), entry.rel))
            assert video.only is not None
            video.only.add(item.get("target", DEFAULT_TARGET).lower())
        if not videos:
            self.status_var.set("Chờ localize không còn video nào chưa xong.")
            return
        self._open_localize(list(videos.values()))

    def _open_localize(self, videos: list[SourceVideo]) -> None:
        default = str(self.library.root / "localized") if self.library else ""
        LocalizeDialog(self.window, videos, on_done=self._localized, default_output=default)

    def _localized(self, results: list[tuple[SourceVideo, str, Path]]) -> None:
        """Link every new language version with its source (when it was saved inside the library
        folder), set its language, then rescan so the table and "Chờ localize" show it."""
        library = self.library
        if library is None:
            return
        root = library.root.resolve()
        linked = 0
        for video, language, path in results:
            try:
                rel = path.resolve().relative_to(root).as_posix()
            except ValueError:
                continue
            if not video.rel:
                continue
            library.set_field([rel], "language", language)
            library.link([video.rel, rel])
            linked += 1
        self._scan_note = (
            f"Localize xong {len(results)} video" + (f", đã ghép {linked} bản ngôn ngữ vào thư viện." if linked else ".")
        )
        if linked:
            self._start_scan()
        else:
            self.status_var.set(self._scan_note + " (Thư mục đích nằm ngoài thư viện nên không tự ghép.)")
            self._scan_note = ""

    def _upload(self) -> None:
        entries = self._selected()
        items = [items_from_meta(e.path, read_meta_json(e.meta) if e.meta else None) for e in entries]
        open_upload_dialog(self.window, items, "Thư viện video")

    def _on_close(self) -> None:
        self.closed = True
        self.cancel_event.set()
        if self._filter_job:
            self.window.after_cancel(self._filter_job)
        self._save_settings()
        self.window.destroy()


def main() -> None:
    root = tk.Tk()
    VideoLibraryWindow(root)
    root.mainloop()
