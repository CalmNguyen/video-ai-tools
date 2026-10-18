"""Review-then-upload window shared by every tool: check the list, fix titles/descriptions,
pick privacy/playlist, confirm, and the videos go to YouTube one after another."""

from __future__ import annotations

import json
import queue
import threading
import traceback
import webbrowser
from datetime import date, datetime
from pathlib import Path
from typing import Any, Sequence

import tkinter as tk
from tkinter import filedialog, messagebox, scrolledtext, simpledialog, ttk

from . import i18n
from .ui_fit import scroll_body
from .settings import SettingsStore
from .youtube_upload import (
    CATEGORIES,
    PRIVACY,
    SETTINGS_PATH,
    TITLE_LIMIT,
    Account,
    UploadItem,
    UploadOptions,
    YouTubeUploader,
    add_account,
    clean_tags,
    file_key,
    load_accounts,
    load_history,
    remember_upload,
    remove_account,
    save_accounts,
    studio_url,
    sync_account,
)
from .youtube_schedule import (
    DEFAULT_OFFSET,
    TIMEZONES,
    WEEKDAYS,
    build_slots,
    describe,
    format_days,
    last_scheduled,
    parse_date,
    parse_days,
    parse_times,
    tz_of,
)


NO_PLAYLIST = "(không thêm vào playlist)"
IMAGE_TYPES = (("Ảnh", "*.jpg *.jpeg *.png"), ("All files", "*.*"))
VIDEO_TYPES = (("Video", "*.mp4 *.mov *.mkv *.webm *.m4v"), ("All files", "*.*"))
CHECK = "☑"
UNCHECK = "☐"


def size_text(path: Path) -> str:
    try:
        size = path.stat().st_size
    except OSError:
        return "?"
    return f"{size / 1024 / 1024:.0f} MB" if size >= 1024 * 1024 else f"{size / 1024:.0f} KB"


def find_thumbnail(video: Path) -> Path | None:
    """An image next to the video with the same name is used as its thumbnail."""
    for suffix in (".jpg", ".jpeg", ".png"):
        for name in (video.stem + suffix, video.stem + "_thumbnail" + suffix, video.stem + "_thumb" + suffix):
            candidate = video.with_name(name)
            if candidate.is_file():
                return candidate
    return None


def open_upload_dialog(parent: tk.Misc, items: Sequence[UploadItem], source: str = "") -> None:
    if not items:
        messagebox.showinfo(
            "Chưa có video", "Chưa có video nào đã xuất để upload.", parent=parent
        )
        return
    UploadDialog(tk.Toplevel(parent), list(items), source)


class UploadDialog:
    def __init__(self, window: tk.Toplevel, items: list[UploadItem], source: str):
        self.window = window
        self.window.title(f"Upload YouTube{' - ' + source if source else ''}")
        self.window.geometry("1240x940")
        self.window.minsize(1000, 760)
        self.window.transient(window.master)
        self.events: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.cancel_event = threading.Event()
        self.worker: threading.Thread | None = None
        self.closed = False
        self.settings = SettingsStore(SETTINGS_PATH)
        self.uploader: YouTubeUploader | None = None
        self.accounts: list[Account] = []
        self.account: Account | None = None
        self.account_var = tk.StringVar()
        self.playlist_ids: dict[str, str] = {}
        self.items: dict[str, UploadItem] = {}
        self.current: str | None = None

        self.secret_var = tk.StringVar()
        self.channel_var = tk.StringVar(value="Chưa đăng nhập")
        self.privacy_var = tk.StringVar(value=PRIVACY["private"])
        self.category_var = tk.StringVar(value=CATEGORIES["22"])
        self.playlist_var = tk.StringVar(value=NO_PLAYLIST)
        self.kids_var = tk.BooleanVar(value=False)
        self.notify_var = tk.BooleanVar(value=False)
        self.language_var = tk.StringVar()
        # Batch schedule: start date + publish time(s) + weekdays, one slot per ticked video.
        self.schedule_on_var = tk.BooleanVar(value=False)
        self.start_var = tk.StringVar(value=date.today().isoformat())
        self.times_var = tk.StringVar(value="21:00")
        self.tz_var = tk.StringVar(value=next(k for k, v in TIMEZONES.items() if v == DEFAULT_OFFSET))
        self.day_vars = [tk.BooleanVar(value=True) for _ in WEEKDAYS]
        self.days_text_var = tk.StringVar()
        self.schedule_info_var = tk.StringVar()
        self.schedule_error = ""
        self.continue_after: datetime | None = None
        self._setting_start = False
        self._schedule_job: str | None = None
        self.title_var = tk.StringVar()
        self.title_count_var = tk.StringVar()
        self.tags_var = tk.StringVar()
        self.thumb_var = tk.StringVar()
        self.status_var = tk.StringVar(value="Kiểm tra danh sách, sửa nếu cần, rồi bấm Upload.")

        self._build_ui()
        self._load_settings()
        history = load_history()
        for item in items:
            item.thumbnail = item.thumbnail or find_thumbnail(item.path)
            previous = history.get(file_key(item.path))
            if previous:
                # Already uploaded: unticked so it is not uploaded twice by accident.
                item.selected = False
                item.video_id = str(previous.get("video_id", ""))
                item.publish_at = str(previous.get("publish_at", ""))
                item.status = f"Đã up trước đó ({previous.get('uploaded_at', '')[:10]})"
            iid = str(len(self.items))
            self.items[iid] = item
            self.tree.insert("", "end", iid=iid)
            self._refresh(iid)
        self._update_count()
        self._watch_schedule()
        self._recompute_schedule()
        children = self.tree.get_children()
        if children:
            self.tree.selection_set(children[0])
        self.window.protocol("WM_DELETE_WINDOW", self._on_close)
        self.window.after(120, self._flush_events)
        self.window.after(200, self._load_accounts)

    # ---------- UI ----------
    def _build_ui(self) -> None:
        main = ttk.Frame(scroll_body(self.window), padding=10)
        main.pack(fill="both", expand=True)
        main.columnconfigure(0, weight=1)
        main.rowconfigure(2, weight=1)

        account = ttk.LabelFrame(main, text="Tài khoản YouTube (YouTube Data API v3)", padding=6)
        account.grid(row=0, column=0, sticky="ew")
        account.columnconfigure(1, weight=1)
        ttk.Label(account, text="Tài khoản").grid(row=0, column=0, sticky="w", padx=(0, 6))
        self.account_combo = ttk.Combobox(account, textvariable=self.account_var, state="readonly")
        self.account_combo.grid(row=0, column=1, sticky="ew")
        self.account_combo.bind("<<ComboboxSelected>>", lambda _e: self._on_account_selected())
        self.login_button = ttk.Button(account, text="Thêm tài khoản...", command=self._add_account)
        self.login_button.grid(row=0, column=2, padx=(6, 0))
        ttk.Button(account, text="Ghi chú...", command=self._edit_note).grid(row=0, column=3, padx=(6, 0))
        ttk.Button(account, text="Xóa", command=self._remove_account).grid(row=0, column=4, padx=(6, 0))
        ttk.Label(account, text="OAuth client JSON").grid(row=1, column=0, sticky="w", padx=(0, 6), pady=(4, 0))
        ttk.Entry(account, textvariable=self.secret_var).grid(row=1, column=1, sticky="ew", pady=(4, 0))
        ttk.Button(account, text="Chọn...", command=self._choose_secret).grid(row=1, column=2, padx=(6, 0), pady=(4, 0))
        ttk.Label(account, text="Kênh:").grid(row=2, column=0, sticky="w", pady=(4, 0))
        ttk.Label(account, textvariable=self.channel_var, font=("Segoe UI", 10, "bold")).grid(
            row=2, column=1, columnspan=4, sticky="w", pady=(4, 0)
        )
        ttk.Label(
            account,
            text="Mỗi kênh đăng nhập 1 lần bằng 'Thêm tài khoản...', sau đó chỉ cần chọn trong danh sách. "
            "File OAuth JSON dùng khi thêm tài khoản (mỗi project Google Cloud ~6 video/ngày).",
            foreground="#666",
        ).grid(row=3, column=0, columnspan=5, sticky="w", pady=(4, 0))

        opts = ttk.LabelFrame(main, text="Áp dụng cho tất cả video", padding=6)
        opts.grid(row=1, column=0, sticky="ew", pady=(6, 6))
        row = ttk.Frame(opts)
        row.pack(fill="x")
        ttk.Label(row, text="Chế độ").pack(side="left")
        ttk.Combobox(row, textvariable=self.privacy_var, values=list(PRIVACY.values()), state="readonly", width=26).pack(
            side="left", padx=(4, 12)
        )
        ttk.Label(row, text="Danh mục").pack(side="left")
        ttk.Combobox(
            row, textvariable=self.category_var, values=list(CATEGORIES.values()), state="readonly", width=22
        ).pack(side="left", padx=(4, 12))
        ttk.Label(row, text="Playlist").pack(side="left")
        self.playlist_combo = ttk.Combobox(row, textvariable=self.playlist_var, values=[NO_PLAYLIST], state="readonly", width=32)
        self.playlist_combo.pack(side="left", padx=(4, 0))
        row2 = ttk.Frame(opts)
        row2.pack(fill="x", pady=(4, 0))
        ttk.Checkbutton(row2, text="Dành cho trẻ em", variable=self.kids_var).pack(side="left")
        ttk.Checkbutton(row2, text="Báo cho người đăng ký", variable=self.notify_var).pack(side="left", padx=(12, 0))
        ttk.Label(row2, text="Ngôn ngữ (vi, en...)").pack(side="left", padx=(12, 4))
        ttk.Entry(row2, textvariable=self.language_var, width=6).pack(side="left")

        plan = ttk.LabelFrame(opts, text="Lên lịch đăng hàng loạt", padding=4)
        plan.pack(fill="x", pady=(6, 0))
        line = ttk.Frame(plan)
        line.pack(fill="x")
        ttk.Checkbutton(
            line, text="Lên lịch (video để Riêng tư, tự công khai đúng giờ)", variable=self.schedule_on_var
        ).pack(side="left")
        ttk.Label(line, text="Bắt đầu từ ngày").pack(side="left", padx=(12, 4))
        ttk.Entry(line, textvariable=self.start_var, width=12).pack(side="left")
        ttk.Button(line, text="Tiếp nối lịch cuối của kênh", command=self._continue_schedule).pack(
            side="left", padx=(6, 0)
        )
        ttk.Label(line, text="Giờ đăng").pack(side="left", padx=(12, 4))
        ttk.Entry(line, textvariable=self.times_var, width=14).pack(side="left")
        ttk.Label(line, text="Múi giờ").pack(side="left", padx=(12, 4))
        ttk.Combobox(line, textvariable=self.tz_var, values=list(TIMEZONES), state="readonly", width=18).pack(
            side="left"
        )
        line2 = ttk.Frame(plan)
        line2.pack(fill="x", pady=(4, 0))
        ttk.Label(line2, text="Đăng vào").pack(side="left")
        for name, var in zip(WEEKDAYS, self.day_vars):
            ttk.Checkbutton(line2, text=name, variable=var).pack(side="left", padx=(6, 0))
        ttk.Label(line2, text="hoặc gõ nhanh").pack(side="left", padx=(12, 4))
        days_entry = ttk.Entry(line2, textvariable=self.days_text_var, width=14)
        days_entry.pack(side="left")
        days_entry.bind("<Return>", lambda _e: self._apply_days_text())
        days_entry.bind("<FocusOut>", lambda _e: self._apply_days_text())
        ttk.Label(line2, text="(vd: 2 4 6 7 CN; 8 = CN)", foreground="#666").pack(side="left", padx=(4, 0))
        ttk.Label(plan, textvariable=self.schedule_info_var, foreground="#0a5").pack(anchor="w", pady=(4, 0))

        panes = ttk.PanedWindow(main, orient="horizontal")
        panes.grid(row=2, column=0, sticky="nsew")
        left = ttk.Frame(panes)
        left.columnconfigure(0, weight=1)
        left.rowconfigure(0, weight=1)
        self.tree = ttk.Treeview(
            left, columns=("up", "file", "title", "schedule", "size", "status"), show="headings", selectmode="extended"
        )
        for column, title, width in (
            ("up", "Up", 40),
            ("file", "File", 170),
            ("title", "Title", 230),
            ("schedule", "Lịch đăng", 130),
            ("size", "Dung lượng", 70),
            ("status", "Trạng thái", 170),
        ):
            self.tree.heading(column, text=title)
            self.tree.column(column, width=width, stretch=column in {"title", "status"}, anchor="center" if column == "up" else "w")
        self.tree.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(left, orient="vertical", command=self.tree.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.bind("<<TreeviewSelect>>", self._on_select)
        self.tree.bind("<Button-1>", self._on_click)
        self.tree.bind("<Double-1>", self._open_studio)
        self.tree.bind("<space>", lambda _e: self._toggle(self.tree.selection()))
        bar = ttk.Frame(left)
        bar.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        ttk.Button(bar, text="Tick tất cả", command=lambda: self._set_all(True)).pack(side="left")
        ttk.Button(bar, text="Bỏ tick tất cả", command=lambda: self._set_all(False)).pack(side="left", padx=(6, 0))
        ttk.Button(bar, text="Lên", width=5, command=lambda: self._move(-1)).pack(side="left", padx=(10, 0))
        ttk.Button(bar, text="Xuống", width=6, command=lambda: self._move(1)).pack(side="left", padx=(4, 0))
        ttk.Label(bar, text="Click ô Up hoặc phím Space để tick; double-click = mở video trên Studio").pack(
            side="left", padx=(10, 0)
        )
        panes.add(left, weight=3)

        right = ttk.LabelFrame(panes, text="Video đang chọn", padding=6)
        right.columnconfigure(1, weight=1)
        right.rowconfigure(2, weight=1)
        ttk.Label(right, text="Title").grid(row=0, column=0, sticky="w", padx=(0, 6))
        title_entry = ttk.Entry(right, textvariable=self.title_var)
        title_entry.grid(row=0, column=1, sticky="ew")
        ttk.Label(right, textvariable=self.title_count_var).grid(row=0, column=2, padx=(6, 0))
        self.title_var.trace_add("write", lambda *_: self._commit())
        ttk.Label(right, text="Tags").grid(row=1, column=0, sticky="w", padx=(0, 6), pady=(6, 0))
        ttk.Entry(right, textvariable=self.tags_var).grid(row=1, column=1, columnspan=2, sticky="ew", pady=(6, 0))
        self.tags_var.trace_add("write", lambda *_: self._commit())
        ttk.Label(right, text="Description").grid(row=2, column=0, sticky="nw", padx=(0, 6), pady=(6, 0))
        self.desc_text = scrolledtext.ScrolledText(right, wrap="word", height=12)
        self.desc_text.grid(row=2, column=1, columnspan=2, sticky="nsew", pady=(6, 0))
        self.desc_text.bind("<KeyRelease>", lambda _e: self._commit())
        ttk.Label(right, text="Thumbnail").grid(row=3, column=0, sticky="w", padx=(0, 6), pady=(6, 0))
        thumb = ttk.Frame(right)
        thumb.grid(row=3, column=1, columnspan=2, sticky="ew", pady=(6, 0))
        ttk.Entry(thumb, textvariable=self.thumb_var, state="readonly").pack(side="left", fill="x", expand=True)
        ttk.Button(thumb, text="Chọn ảnh...", command=self._choose_thumb).pack(side="left", padx=(6, 0))
        ttk.Button(thumb, text="Bỏ", command=self._clear_thumb).pack(side="left", padx=(4, 0))
        ttk.Button(right, text="Đổi file video...", command=self._change_file).grid(
            row=4, column=1, sticky="w", pady=(6, 0)
        )
        ttk.Label(
            right,
            text="Ảnh cùng tên video (.jpg/.png) tự làm thumbnail. Thumbnail riêng cần kênh đã xác minh SĐT.",
            foreground="#666",
            wraplength=420,
        ).grid(row=5, column=0, columnspan=3, sticky="w", pady=(6, 0))
        panes.add(right, weight=2)

        actions = ttk.Frame(main)
        actions.grid(row=3, column=0, sticky="ew", pady=(8, 0))
        self.upload_button = ttk.Button(actions, text="Upload", command=self._start)
        self.upload_button.pack(side="left")
        self.stop_button = ttk.Button(actions, text="Dừng", command=self._stop, state="disabled")
        self.stop_button.pack(side="left", padx=(6, 0))
        self.progress = ttk.Progressbar(actions, mode="determinate", maximum=100, length=260)
        self.progress.pack(side="right")
        ttk.Label(main, textvariable=self.status_var).grid(row=4, column=0, sticky="w", pady=(6, 0))

    # ---------- settings ----------
    def _load_settings(self) -> None:
        data = self.settings.load()
        self.secret_var.set(str(data.get("client_secret", "")))
        self.privacy_var.set(PRIVACY.get(str(data.get("privacy", "")), PRIVACY["private"]))
        self.category_var.set(CATEGORIES.get(str(data.get("category", "")), CATEGORIES["22"]))
        self.kids_var.set(bool(data.get("made_for_kids", False)))
        self.notify_var.set(bool(data.get("notify", False)))
        self.language_var.set(str(data.get("language", "")))
        self._saved_playlist = str(data.get("playlist_id", ""))
        self._saved_account = str(data.get("last_account", ""))
        self.schedule_on_var.set(bool(data.get("schedule_on", False)))
        self.times_var.set(str(data.get("schedule_times", "")) or "21:00")
        if data.get("schedule_tz") in TIMEZONES:
            self.tz_var.set(str(data["schedule_tz"]))
        try:
            days = parse_days(str(data.get("schedule_days", "")))
        except ValueError:
            days = set()
        if days:
            for index, var in enumerate(self.day_vars):
                var.set(index in days)

    def _save_settings(self) -> None:
        self.settings.save(
            {
                "client_secret": self.secret_var.get().strip(),
                "privacy": self._key(PRIVACY, self.privacy_var.get(), "private"),
                "category": self._key(CATEGORIES, self.category_var.get(), "22"),
                "made_for_kids": self.kids_var.get(),
                "notify": self.notify_var.get(),
                "language": self.language_var.get().strip(),
                "playlist_id": self.playlist_ids.get(self.playlist_var.get(), ""),
                "last_account": self.account.channel_id if self.account else self._saved_account,
                "schedule_on": self.schedule_on_var.get(),
                "schedule_times": self.times_var.get().strip(),
                "schedule_tz": self.tz_var.get(),
                "schedule_days": format_days(self._days()),
            }
        )

    @staticmethod
    def _key(mapping: dict[str, str], label: str, default: str) -> str:
        return next((key for key, text in mapping.items() if text == label), default)

    # ---------- account ----------
    def _choose_secret(self) -> None:
        path = filedialog.askopenfilename(
            parent=self.window, title="File OAuth client (JSON) từ Google Cloud", filetypes=(("JSON", "*.json"),)
        )
        if path:
            self.secret_var.set(path)
            self._save_settings()

    def _load_accounts(self) -> None:
        self.accounts = load_accounts()
        self._refresh_accounts()
        if not self.accounts:
            self.channel_var.set("Chưa có tài khoản: chọn file OAuth JSON rồi bấm 'Thêm tài khoản...'")
            return
        saved = next((a for a in self.accounts if a.channel_id == self._saved_account), self.accounts[0])
        self._select_account(saved)

    def _refresh_accounts(self) -> None:
        self.account_combo.configure(values=[account.label() for account in self.accounts])
        self.account_var.set(self.account.label() if self.account in self.accounts else "")

    def _on_account_selected(self) -> None:
        label = self.account_var.get()
        account = next((a for a in self.accounts if a.label() == label), None)
        if account and account is not self.account:
            self._select_account(account)

    def _secret_for(self, account: Account | None) -> Path:
        raw = (account.client_secret if account and account.client_secret else "") or self.secret_var.get()
        return Path(raw.strip().strip('"'))

    def _select_account(self, account: Account) -> None:
        """Use a saved channel: its token logs in silently, no browser."""
        if self.worker and self.worker.is_alive():
            self._refresh_accounts()
            return
        try:
            uploader = YouTubeUploader(self._secret_for(account), self._log, account.token_path)
        except RuntimeError as exc:
            messagebox.showerror("Thiếu thư viện", str(exc), parent=self.window)
            self.channel_var.set("Thiếu thư viện YouTube API")
            return
        self.account = account
        self.uploader = None
        self._refresh_accounts()
        self.channel_var.set(f"Đang kết nối {account.channel}...")
        self._save_settings()
        self._run_worker(self._login_job, account, uploader)

    def _login_job(self, account: Account, uploader: YouTubeUploader) -> None:
        try:
            uploader.authorize(interactive=False)
        except Exception as exc:
            # Token revoked/expired for good: offer a fresh browser login for this channel.
            self.events.put(("relogin", (account, str(exc))))
            return
        sync_account(account, uploader, self.accounts)
        self._connected(account, uploader)

    def _connected(self, account: Account, uploader: YouTubeUploader) -> None:
        playlists = uploader.playlists()
        self.events.put(("connected", (account, uploader, playlists)))

    def _add_account(self) -> None:
        if self.worker and self.worker.is_alive():
            return
        secret = Path(self.secret_var.get().strip().strip('"'))
        if not secret.is_file():
            messagebox.showinfo(
                "Chọn file OAuth",
                "Chọn file OAuth client JSON (tải từ Google Cloud) trước khi thêm tài khoản.",
                parent=self.window,
            )
            return
        self._save_settings()
        self.channel_var.set("Đăng nhập trên trình duyệt (chọn đúng kênh)...")
        self._run_worker(self._add_account_job, secret)

    def _add_account_job(self, secret: Path) -> None:
        account, uploader = add_account(secret, self.accounts, self._log)
        self._connected(account, uploader)
        self.events.put(("ask_note", account))

    def _edit_note(self) -> None:
        if not self.account:
            return
        note = simpledialog.askstring(
            "Ghi chú tài khoản",
            f"Ghi chú cho kênh \"{self.account.channel}\" (ví dụ: Kênh 1 - hướng dẫn TTS):",
            initialvalue=self.account.note,
            parent=self.window,
        )
        if note is not None:
            self.account.note = note.strip()
            save_accounts(self.accounts)
            self._refresh_accounts()

    def _remove_account(self) -> None:
        if not self.account or (self.worker and self.worker.is_alive()):
            return
        if not messagebox.askyesno(
            "Xóa tài khoản", f"Xóa \"{self.account.label()}\" khỏi danh sách (xóa luôn token)?", parent=self.window
        ):
            return
        remove_account(self.account, self.accounts)
        self.account = None
        self.uploader = None
        self.channel_var.set("Chưa chọn tài khoản")
        self._refresh_accounts()
        if self.accounts:
            self._select_account(self.accounts[0])

    # ---------- batch schedule ----------
    def _watch_schedule(self) -> None:
        for var in (self.schedule_on_var, self.times_var, self.tz_var, *self.day_vars):
            var.trace_add("write", lambda *_: self._schedule_soon())
        self.start_var.trace_add("write", lambda *_: self._on_start_changed())

    def _on_start_changed(self) -> None:
        if not self._setting_start:
            # A date typed by hand replaces "continue after the last scheduled video".
            self.continue_after = None
        self._schedule_soon()

    def _schedule_soon(self) -> None:
        if self._schedule_job:
            self.window.after_cancel(self._schedule_job)
        self._schedule_job = self.window.after(250, self._recompute_schedule)

    def _days(self) -> set[int]:
        return {index for index, var in enumerate(self.day_vars) if var.get()}

    def _apply_days_text(self) -> None:
        text = self.days_text_var.get().strip()
        if not text:
            return
        try:
            days = parse_days(text)
        except ValueError as exc:
            self.schedule_info_var.set(str(exc))
            return
        for index, var in enumerate(self.day_vars):
            var.set(index in days)

    def _offset(self) -> float:
        return TIMEZONES.get(self.tz_var.get(), DEFAULT_OFFSET)

    def _continue_schedule(self) -> None:
        if not self.account:
            messagebox.showinfo("Chưa chọn tài khoản", "Chọn kênh trước.", parent=self.window)
            return
        last = last_scheduled(self.account.channel_id, self.account.channel)
        if last is None:
            messagebox.showinfo(
                "Chưa có lịch",
                "Kênh này chưa có video nào được tool lên lịch. Chọn ngày bắt đầu bằng tay.",
                parent=self.window,
            )
            return
        local = last.astimezone(tz_of(self._offset()))
        self._setting_start = True
        try:
            self.start_var.set(local.date().isoformat())
        finally:
            self._setting_start = False
        self.continue_after = last
        self.schedule_on_var.set(True)
        self._recompute_schedule()

    def _recompute_schedule(self) -> None:
        """Give every ticked video the next slot, in list order."""
        self._schedule_job = None
        ticked = [iid for iid in self.tree.get_children() if self.items[iid].selected]
        for iid, item in self.items.items():
            if not item.video_id:
                item.publish_at = ""
        self.schedule_error = ""
        if self.schedule_on_var.get() and ticked:
            try:
                days = self._days()
                if not days:
                    raise ValueError("Chọn ít nhất một thứ để đăng.")
                slots = build_slots(
                    len(ticked),
                    parse_date(self.start_var.get()),
                    days,
                    parse_times(self.times_var.get()),
                    self._offset(),
                    after=self.continue_after,
                )
            except ValueError as exc:
                self.schedule_error = str(exc)
                self.schedule_info_var.set(str(exc))
            else:
                for iid, slot in zip(ticked, slots):
                    self.items[iid].publish_at = slot.isoformat()
                english = i18n.english()
                after = f" (tiếp nối sau {describe(self.continue_after.astimezone(slots[0].tzinfo), english)})" if self.continue_after else ""
                self.schedule_info_var.set(
                    f"{len(slots)} video: {describe(slots[0], english)} → {describe(slots[-1], english)}, "
                    f"{self.tz_var.get()}{after}"
                )
        elif self.schedule_on_var.get():
            self.schedule_info_var.set("Tick video để xếp lịch.")
        else:
            self.schedule_info_var.set("")
        for iid in self.items:
            self._refresh(iid)

    def _move(self, delta: int) -> None:
        if self.worker and self.worker.is_alive():
            return
        children = list(self.tree.get_children())
        for iid in sorted(self.tree.selection(), key=children.index, reverse=delta > 0):
            target = self.tree.index(iid) + delta
            if 0 <= target < len(children):
                self.tree.move(iid, "", target)
        self._recompute_schedule()

    # ---------- list ----------
    def _refresh(self, iid: str) -> None:
        item = self.items[iid]
        schedule = "-"
        if item.publish_at:
            try:
                schedule = describe(datetime.fromisoformat(item.publish_at), i18n.english())
            except ValueError:
                schedule = item.publish_at
        self.tree.item(
            iid,
            values=(
                CHECK if item.selected else UNCHECK, item.path.name, item.title, schedule, size_text(item.path), item.status
            ),
        )

    def _update_count(self) -> None:
        count = sum(1 for item in self.items.values() if item.selected)
        self.upload_button.configure(text=f"Upload {count} video đã tick")

    def _toggle(self, iids: Sequence[str]) -> None:
        if self.worker and self.worker.is_alive():
            return
        for iid in iids:
            self.items[iid].selected = not self.items[iid].selected
            self._refresh(iid)
        self._update_count()
        self._recompute_schedule()

    def _set_all(self, value: bool) -> None:
        if self.worker and self.worker.is_alive():
            return
        for iid, item in self.items.items():
            item.selected = value
            self._refresh(iid)
        self._update_count()
        self._recompute_schedule()

    def _on_click(self, event: tk.Event) -> None:
        if self.tree.identify_column(event.x) == "#1" and self.tree.identify_region(event.x, event.y) == "cell":
            iid = self.tree.identify_row(event.y)
            if iid:
                self._toggle([iid])

    def _on_select(self, _event: object = None) -> None:
        selection = self.tree.selection()
        self.current = None  # stop _commit from writing while the fields are refilled
        item = self.items.get(selection[0]) if selection else None
        self.title_var.set(item.title if item else "")
        self.tags_var.set(", ".join(item.tags) if item else "")
        self.thumb_var.set(str(item.thumbnail) if item and item.thumbnail else "")
        self.desc_text.delete("1.0", "end")
        self.desc_text.insert("1.0", item.description if item else "")
        self.current = selection[0] if selection else None
        self._update_title_count()

    def _commit(self) -> None:
        if self.current is None:
            return
        item = self.items[self.current]
        item.title = self.title_var.get()
        item.tags = [tag.strip() for tag in self.tags_var.get().split(",") if tag.strip()]
        item.description = self.desc_text.get("1.0", "end-1c")
        self._refresh(self.current)
        self._update_title_count()

    def _update_title_count(self) -> None:
        length = len(" ".join(self.title_var.get().split()))
        self.title_count_var.set(f"{length}/{TITLE_LIMIT}" + (" (sẽ bị cắt)" if length > TITLE_LIMIT else ""))

    def _choose_thumb(self) -> None:
        if self.current is None:
            return
        path = filedialog.askopenfilename(parent=self.window, title="Ảnh thumbnail (1280x720)", filetypes=IMAGE_TYPES)
        if path:
            self.items[self.current].thumbnail = Path(path)
            self.thumb_var.set(path)

    def _clear_thumb(self) -> None:
        if self.current is not None:
            self.items[self.current].thumbnail = None
            self.thumb_var.set("")

    def _change_file(self) -> None:
        if self.current is None:
            return
        item = self.items[self.current]
        path = filedialog.askopenfilename(
            parent=self.window, title="Chọn file video để upload", filetypes=VIDEO_TYPES, initialdir=str(item.path.parent)
        )
        if path:
            item.path = Path(path)
            item.video_id = ""
            item.status = "-"
            item.selected = True
            item.publish_at = ""
            self._refresh(self.current)
            self._update_count()
            self._recompute_schedule()

    def _open_studio(self, event: tk.Event) -> None:
        iid = self.tree.identify_row(event.y)
        item = self.items.get(iid) if iid else None
        if item and item.video_id:
            webbrowser.open(studio_url(item.video_id))

    # ---------- upload ----------
    def _options(self) -> UploadOptions:
        return UploadOptions(
            privacy=self._key(PRIVACY, self.privacy_var.get(), "private"),
            category_id=self._key(CATEGORIES, self.category_var.get(), "22"),
            made_for_kids=self.kids_var.get(),
            notify_subscribers=self.notify_var.get(),
            playlist_id=self.playlist_ids.get(self.playlist_var.get(), ""),
            language=self.language_var.get().strip(),
        )

    def _start(self) -> None:
        if self.worker and self.worker.is_alive():
            return
        jobs = [iid for iid in self.tree.get_children() if self.items[iid].selected]
        try:
            if not jobs:
                raise ValueError("Chưa tick video nào.")
            if self.uploader is None or self.uploader.service is None:
                raise ValueError("Chọn tài khoản (hoặc Thêm tài khoản...) và chờ kết nối xong.")
            missing = [self.items[iid].path.name for iid in jobs if not self.items[iid].path.is_file()]
            if missing:
                raise ValueError("Không tìm thấy file:\n" + "\n".join(missing))
            no_title = [self.items[iid].path.name for iid in jobs if not self.items[iid].title.strip()]
            if no_title:
                raise ValueError("Các video sau chưa có title:\n" + "\n".join(no_title))
            options = self._options()
            # Slots are taken again now, so none of them has slipped into the past.
            self._recompute_schedule()
            if self.schedule_on_var.get() and self.schedule_error:
                raise ValueError(self.schedule_error)
        except ValueError as exc:
            messagebox.showerror("Chưa upload được", str(exc), parent=self.window)
            return
        self._save_settings()
        privacy = PRIVACY[options.privacy]
        scheduled = [self.items[iid] for iid in jobs if self.items[iid].publish_at]
        english = i18n.english()
        when = ""
        if scheduled:
            privacy = PRIVACY["private"]
            first = describe(datetime.fromisoformat(scheduled[0].publish_at), english)
            last = describe(datetime.fromisoformat(scheduled[-1].publish_at), english)
            when = f"\nLên lịch công khai: {first} → {last} ({self.tz_var.get()})"
        playlist = f"\nThêm vào playlist: {self.playlist_var.get()}" if options.playlist_id else ""

        def line(item: UploadItem) -> str:
            slot = describe(datetime.fromisoformat(item.publish_at), english) + " — " if item.publish_at else ""
            return f"  • {slot}{item.title[:60]}"

        lines = "\n".join(line(self.items[iid]) for iid in jobs[:12])
        more = f"\n  ... và {len(jobs) - 12} video nữa" if len(jobs) > 12 else ""
        if not messagebox.askyesno(
            "Xác nhận upload",
            f"Upload {len(jobs)} video lên kênh \"{self.account.label() if self.account else self.uploader.channel_title}\"\n"
            f"Chế độ: {privacy}{when}{playlist}\n\n{lines}{more}\n\nTiếp tục?",
            parent=self.window,
        ):
            return
        for iid in jobs:
            self.items[iid].status = "Đang chờ..."
            self._refresh(iid)
        self._run_worker(self._upload_job, jobs, options)

    def _upload_job(self, jobs: list[str], options: UploadOptions) -> None:
        assert self.uploader is not None
        done = failed = 0
        for position, iid in enumerate(jobs, start=1):
            if self.cancel_event.is_set():
                raise InterruptedError("Stopped by user.")
            item = self.items[iid]

            def progress(value: float, iid: str = iid, position: int = position) -> None:
                self.events.put(("row", (iid, {"status": f"Đang up {value * 100:.0f}%"})))
                self.events.put(("progress", ((position - 1) + value) / len(jobs) * 100))

            self._log(f"[{position}/{len(jobs)}] Đang upload {item.path.name}...")
            try:
                video_id, warnings = self.uploader.upload(item, options, progress, self.cancel_event)
            except InterruptedError:
                self.events.put(("row", (iid, {"status": "Đã dừng"})))
                raise
            except Exception as exc:
                failed += 1
                traceback.print_exc()
                self.events.put(("row", (iid, {"status": f"Lỗi: {exc}"})))
                if "quota" in str(exc).lower():
                    # Every following upload would fail the same way.
                    self.events.put(("idle", f"Dừng: {exc}"))
                    return
                continue
            done += 1
            remember_upload(
                item.path,
                video_id,
                item.title,
                self.uploader.channel_title,
                self.uploader.channel_id,
                item.publish_at,
            )
            note = f" ({'; '.join(warnings)})" if warnings else ""
            self.events.put(("row", (iid, {"status": f"Xong: {video_id}{note}", "video_id": video_id, "selected": False})))
        self.events.put(("idle", f"Upload xong {done} video" + (f", {failed} lỗi." if failed else ".")))

    def _run_worker(self, target: Any, *args: Any) -> None:
        self.cancel_event.clear()
        self._set_busy(True)

        def run() -> None:
            try:
                target(*args)
            except InterruptedError:
                self.events.put(("idle", "Đã dừng."))
            except Exception as exc:
                traceback.print_exc()
                self.events.put(("error", str(exc)))

        self.worker = threading.Thread(target=run, daemon=True)
        self.worker.start()

    def _log(self, message: str) -> None:
        self.events.put(("status", message))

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
                elif kind == "row":
                    iid, changes = payload
                    item = self.items[iid]
                    for key, value in changes.items():
                        setattr(item, key, value)
                    self._refresh(iid)
                    self._update_count()
                elif kind == "relogin":
                    account, error = payload
                    self._set_busy(False)
                    self.channel_var.set(f"{account.channel}: cần đăng nhập lại")
                    if messagebox.askyesno(
                        "Cần đăng nhập lại",
                        f"Không dùng được token đã lưu của \"{account.label()}\".\n({error})\n\n"
                        "Mở trình duyệt để đăng nhập lại kênh này?",
                        parent=self.window,
                    ):
                        secret = self._secret_for(account)
                        if not secret.is_file():
                            messagebox.showinfo("Chọn file OAuth", "Chọn file OAuth client JSON trước.", parent=self.window)
                        else:
                            self._run_worker(self._add_account_job, secret)
                elif kind == "ask_note":
                    self._refresh_accounts()
                    if not payload.note:
                        self._edit_note()
                elif kind == "connected":
                    account, uploader, playlists = payload
                    self.account, self.uploader = account, uploader
                    self._refresh_accounts()
                    self._set_busy(False)
                    self.channel_var.set(account.channel)
                    self.status_var.set(f"Đã kết nối kênh: {account.label()}")
                    self.playlist_ids = {NO_PLAYLIST: ""}
                    self.playlist_ids.update({title: pid for pid, title in playlists})
                    self.playlist_combo.configure(values=list(self.playlist_ids))
                    saved = next((t for t, pid in self.playlist_ids.items() if pid and pid == self._saved_playlist), None)
                    self.playlist_var.set(saved or NO_PLAYLIST)
                elif kind == "idle":
                    self._set_busy(False)
                    self.status_var.set(str(payload))
                elif kind == "error":
                    self._set_busy(False)
                    self.status_var.set("Lỗi.")
                    messagebox.showerror("Lỗi", str(payload), parent=self.window)
        except queue.Empty:
            pass
        self.window.after(120, self._flush_events)

    def _set_busy(self, busy: bool) -> None:
        state = "disabled" if busy else "normal"
        self.upload_button.configure(state=state)
        self.login_button.configure(state=state)
        self.stop_button.configure(state="normal" if busy else "disabled")
        if not busy:
            self.progress["value"] = 0

    def _stop(self) -> None:
        self.cancel_event.set()
        self.stop_button.configure(state="disabled")
        self.status_var.set("Đang dừng sau đoạn đang gửi...")

    def _on_close(self) -> None:
        if self.worker and self.worker.is_alive():
            if not messagebox.askyesno("Đang upload", "Đang upload. Dừng và đóng?", parent=self.window):
                return
            self.cancel_event.set()
        try:
            self._save_settings()
        except Exception:
            pass
        self.closed = True
        self.window.destroy()


def items_from_meta(video: Path, meta: dict[str, Any] | None, fallback_title: str = "") -> UploadItem:
    """Build an upload row from a *_meta.json written by the Gemini metadata step."""
    meta = meta or {}
    tags = meta.get("tags") if isinstance(meta.get("tags"), list) else []
    return UploadItem(
        path=video,
        title=str(meta.get("title", "")).strip() or fallback_title or video.stem,
        description=str(meta.get("description", "")).strip(),
        tags=clean_tags([str(tag) for tag in tags]),
    )


def items_from_short_plans(folder: Path) -> list[UploadItem]:
    """Every short listed in the shorts_plan.json files under `folder` (Cắt Short tool)."""
    items: list[UploadItem] = []
    for plan_file in sorted(folder.rglob("shorts_plan.json")):
        plan = read_meta_json(plan_file) or {}
        for short in plan.get("shorts", []) or []:
            if not isinstance(short, dict):
                continue
            video = Path(str(short.get("video_path", "")))
            if not video.is_file():
                video = plan_file.parent / video.name
            if video.is_file():
                items.append(items_from_meta(video, short))
    return items


def read_meta_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None
